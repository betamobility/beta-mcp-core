"""Gateway statements: who a call from the Beta MCP gateway is for.

The gateway signs in a person once and forwards each call to a server with its own service
credential. The credential says "this is the gateway"; the statement says which person the
call is for. A statement is an ES256 JWT in the ``X-Gateway-Statement`` header:

- header: ``alg`` ``ES256`` and ``kid``, the id of the signing key;
- claims, all required: ``email``, ``aud`` (one string, the receiving server's audience),
  ``iat``, ``exp`` (at most 120 seconds after ``iat``) and ``jti`` (used once);
- one optional claim, ``kind``: ``customer`` for a person outside Beta. Such a statement is
  refused unless the receiving server opted in to customers, and only then may its address
  be outside the allowed domain. Any other value is refused.

A server holds the signer's public keys by ``kid`` and never a private key. Everything here
fails closed, and a statement is only ever read after the caller has proved to be the gateway:
:class:`~beta_mcp_core.access.AccessMiddleware` does that with the designated Cloudflare
Access service token, and a server with another credential in front calls
:func:`verify_statement` itself.
"""

from __future__ import annotations

import json
import math
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ec import (
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
)

STATEMENT_HEADER = "X-Gateway-Statement"
STATEMENT_ERROR_HEADER = "X-Gateway-Statement-Error"
STATEMENT_STALE = "statement_stale"
STATEMENT_ALGORITHM = "ES256"
STATEMENT_REQUIRED_CLAIMS = ("email", "aud", "iat", "exp", "jti")
STATEMENT_LIFETIME_SECONDS = 60
STATEMENT_MAX_LIFETIME_SECONDS = 120
STATEMENT_LEEWAY_SECONDS = 5
STATEMENT_MAX_CHARS = 4096
REPLAY_CACHE_MAX_ENTRIES = 10_000
KIND_CLAIM = "kind"
CUSTOMER_KIND = "customer"
_MAX_ID_CHARS = 128
_MAX_EMAIL_CHARS = 254


class StatementError(Exception):
    """A statement is refused. The message is for the server's log, never for the caller."""


class StatementStale(StatementError):
    """A correctly signed statement that has expired or was used before.

    The one refusal a signer can cure: it signs a fresh statement and retries once.
    """


def _public_key(kid: Any, jwk: Any) -> EllipticCurvePublicKey:
    if not isinstance(kid, str) or not 1 <= len(kid) <= _MAX_ID_CHARS:
        raise ValueError("a key id must be 1 to 128 characters")
    if not isinstance(jwk, Mapping) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise ValueError(f"key {kid!r} is not a P-256 public JWK")
    if "d" in jwk:
        raise ValueError(f"key {kid!r} is a private key; a verifier holds public keys only")
    try:
        key = jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(dict(jwk)))
    except Exception:
        raise ValueError(f"key {kid!r} cannot be read as a P-256 public JWK") from None
    if not isinstance(key, EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise ValueError(f"key {kid!r} is not a P-256 public JWK")
    return key


def load_statement_keys(raw: str | Mapping[str, Any]) -> dict[str, EllipticCurvePublicKey]:
    """Read the signer's public keys: a JSON object (or mapping) of ``kid`` to public JWK.

    ``{"2026-12-06": {"kty": "EC", "crv": "P-256", "x": "...", "y": "..."}}``. Several keys
    may be listed, so an old and a new key overlap during rotation. Raises ``ValueError`` for
    anything else, including an empty object and a private key.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ValueError("statement keys are not JSON") from None
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError("statement keys must be a non-empty JSON object of kid to public JWK")
    return {kid: _public_key(kid, jwk) for kid, jwk in raw.items()}


class ReplayCache:
    """Statement ids seen by this process, each held until it can no longer be replayed.

    Bounded: when it is full of live ids a new statement is refused, never an old id
    forgotten. It is per process, which is enough because a statement is only read from a
    caller that already holds the gateway's own credential.
    """

    def __init__(self, *, max_entries: int = REPLAY_CACHE_MAX_ENTRIES) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max_entries = max_entries
        self._seen: dict[str, float] = {}
        self._next_sweep = 0.0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._seen)

    def consume(self, jti: str, forget_at: float, now: float) -> None:
        """Remember ``jti`` until ``forget_at``; refuse one already seen, or a full cache."""
        with self._lock:
            if len(self._seen) >= self._max_entries // 2 and now >= self._next_sweep:
                # At most one sweep a second, so a busy or full cache is not scanned per call.
                self._next_sweep = now + 1.0
                for old in [key for key, until in self._seen.items() if until < now]:
                    del self._seen[old]
            if jti in self._seen and self._seen[jti] >= now:
                raise StatementStale("the statement has been used already")
            if len(self._seen) >= self._max_entries:
                raise StatementError("too many statements in flight")
            self._seen[jti] = forget_at


def _seconds(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StatementError("the statement has unreadable times")
    try:
        seconds = float(value)
    except OverflowError:
        raise StatementError("the statement has unreadable times") from None
    if not math.isfinite(seconds):
        raise StatementError("the statement has unreadable times")
    return seconds


def _email_in_domain(value: Any, allowed_domain: str) -> str:
    email = value.strip().lower() if isinstance(value, str) else ""
    local, _, domain = email.rpartition("@")
    if email.count("@") != 1 or not local or domain != allowed_domain:
        raise StatementError("the statement names no address in the allowed domain")
    return email


def _customer_email(value: Any) -> str:
    email = value.strip().lower() if isinstance(value, str) else ""
    local, _, domain = email.rpartition("@")
    if (email.count("@") != 1 or not local or "." not in domain.strip(".")
            or len(email) > _MAX_EMAIL_CHARS or any(c.isspace() for c in email)):
        raise StatementError("the customer statement names no usable address")
    return email


@dataclass(frozen=True, slots=True)
class Statement:
    """What a verified statement says: the person, and ``customer`` for one outside Beta."""

    email: str
    kind: str | None = None

    @property
    def customer(self) -> bool:
        return self.kind == CUSTOMER_KIND


def verify_statement(
    statement: str,
    *,
    keys: Mapping[str, EllipticCurvePublicKey],
    audience: str,
    replay: ReplayCache,
    allowed_domain: str = "betamobility.io",
    allow_customer: bool = False,
    now: float | None = None,
) -> str:
    """Return the lower-cased email a statement names, or raise :class:`StatementError`.

    Call this only after the caller has proved to be the gateway. ``keys`` comes from
    :func:`load_statement_keys`, ``audience`` is this server's own, and ``replay`` is the one
    :class:`ReplayCache` the server keeps for its lifetime. :class:`StatementStale` is raised
    only for a statement that is otherwise good and has expired or been used: the signer may
    retry once with a fresh one. Every other refusal is final. :func:`read_statement` gives
    the kind as well.
    """
    return read_statement(statement, keys=keys, audience=audience, replay=replay,
                          allowed_domain=allowed_domain, allow_customer=allow_customer,
                          now=now).email


def read_statement(
    statement: str,
    *,
    keys: Mapping[str, EllipticCurvePublicKey],
    audience: str,
    replay: ReplayCache,
    allowed_domain: str = "betamobility.io",
    allow_customer: bool = False,
    now: float | None = None,
) -> Statement:
    """Verify a statement as :func:`verify_statement` does, and return what it says.

    A statement with ``kind: customer`` is refused unless ``allow_customer`` is set; with it,
    the address may be in any domain. A statement without a kind keeps the domain rule.
    """
    if not keys or not isinstance(audience, str) or not audience.strip():
        raise StatementError("statement keys and audience are not configured")
    if not isinstance(statement, str) or not 0 < len(statement) <= STATEMENT_MAX_CHARS:
        raise StatementError("no usable statement")
    try:
        header = jwt.get_unverified_header(statement)
        kid = header.get("kid")
        key = keys.get(kid) if isinstance(kid, str) else None
        if header.get("alg") != STATEMENT_ALGORITHM or key is None:
            raise StatementError("the statement is signed with a key this server does not hold")
        # The times are judged below against `now`, so that expiry is the last thing
        # checked and only an otherwise good statement is called stale.
        claims = jwt.decode(
            statement,
            key,
            algorithms=[STATEMENT_ALGORITHM],
            options={
                "require": list(STATEMENT_REQUIRED_CLAIMS),
                "verify_aud": False,
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
            },
        )
    except StatementError:
        raise
    except Exception as err:
        raise StatementError(f"the statement is refused ({type(err).__name__})") from None

    # One audience, as a string: a statement good for two servers could be replayed
    # from one to the other.
    if claims["aud"] != audience:
        raise StatementError("the statement is for another audience")
    now = time.time() if now is None else now
    issued, expires = _seconds(claims["iat"]), _seconds(claims["exp"])
    if not 0 < expires - issued <= STATEMENT_MAX_LIFETIME_SECONDS:
        raise StatementError("the statement lives longer than allowed")
    if issued > now + STATEMENT_LEEWAY_SECONDS:
        raise StatementError("the statement is dated in the future")
    kind = claims.get(KIND_CLAIM)
    if KIND_CLAIM in claims and kind != CUSTOMER_KIND:
        raise StatementError("the statement names an unknown caller kind")
    if kind == CUSTOMER_KIND:
        if not allow_customer:
            raise StatementError("this server does not admit customer statements")
        email = _customer_email(claims["email"])
    else:
        email = _email_in_domain(claims["email"], allowed_domain.lower())
    jti = claims["jti"]
    if not isinstance(jti, str) or not 1 <= len(jti) <= _MAX_ID_CHARS:
        raise StatementError("the statement has no usable id")
    if now > expires + STATEMENT_LEEWAY_SECONDS:
        raise StatementStale("the statement has expired")
    replay.consume(jti, expires + STATEMENT_LEEWAY_SECONDS, now)
    return Statement(email=email, kind=kind)


class GatewayDoor:
    """What a server in Access mode needs to admit the gateway.

    ``client_id`` is the Client ID of the gateway's Cloudflare Access service token. An
    Access identity with that id is admitted only with a valid statement, as the person the
    statement names, and is never a service caller. With ``statement_only`` nothing else is
    admitted at all, which is how the gateway service itself runs. With ``allow_customer``
    a statement with ``kind: customer`` is admitted for an address in any domain; without
    it, such a statement is refused. A door cannot be built without its token, keys and
    audience.
    """

    def __init__(
        self,
        *,
        client_id: str,
        keys: Mapping[str, EllipticCurvePublicKey],
        audience: str,
        statement_only: bool = False,
        replay: ReplayCache | None = None,
        allow_customer: bool = False,
    ) -> None:
        if not isinstance(client_id, str) or not client_id or client_id != client_id.strip():
            raise ValueError("the gateway door needs the gateway's Access client id")
        if not keys or not all(isinstance(k, EllipticCurvePublicKey) for k in keys.values()):
            raise ValueError("the gateway door needs at least one statement public key")
        if not isinstance(audience, str) or not audience or audience != audience.strip():
            raise ValueError("the gateway door needs a statement audience")
        self.client_id = client_id
        self.keys = dict(keys)
        self.audience = audience
        self.statement_only = statement_only
        self.allow_customer = allow_customer
        self.replay = replay if replay is not None else ReplayCache()

    @classmethod
    def from_settings(cls, settings: Any) -> GatewayDoor | None:
        """The door a server's settings describe, or None when they name no gateway token."""
        if not settings.gateway_access_client_id:
            return None
        return cls(
            client_id=settings.gateway_access_client_id,
            keys=load_statement_keys(settings.gateway_statement_keys),
            audience=settings.gateway_statement_audience,
            statement_only=settings.gateway_statement_only,
            allow_customer=settings.gateway_customer_statements,
        )

    def email(self, statement: str, *, allowed_domain: str, now: float | None = None) -> str:
        return self.statement(statement, allowed_domain=allowed_domain, now=now).email

    def statement(
        self, statement: str, *, allowed_domain: str, now: float | None = None
    ) -> Statement:
        return read_statement(
            statement,
            keys=self.keys,
            audience=self.audience,
            replay=self.replay,
            allowed_domain=allowed_domain,
            allow_customer=self.allow_customer,
            now=now,
        )


def sign_statement(
    private_key: EllipticCurvePrivateKey | str | bytes,
    *,
    kid: str,
    email: str,
    audience: str,
    lifetime: int = STATEMENT_LIFETIME_SECONDS,
    now: float | None = None,
    jti: str | None = None,
    kind: str | None = None,
) -> str:
    """Sign a statement that ``email`` is the caller, for one receiving server.

    For Python signers (the gateway service). ``private_key`` is a P-256 private key or its
    PEM text. Sign one statement per HTTP request: each can be used once. ``kind`` is
    ``customer`` for a person outside Beta, or None.
    """
    if kind not in (None, CUSTOMER_KIND):
        raise ValueError(f"kind must be {CUSTOMER_KIND!r} or None")
    if not isinstance(kid, str) or not 1 <= len(kid) <= _MAX_ID_CHARS:
        raise ValueError("kid must be 1 to 128 characters")
    if not 0 < lifetime <= STATEMENT_MAX_LIFETIME_SECONDS:
        raise ValueError(f"lifetime must be 1 to {STATEMENT_MAX_LIFETIME_SECONDS} seconds")
    issued = int(time.time() if now is None else now)
    claims = {
        "email": email,
        "aud": audience,
        "iat": issued,
        "exp": issued + lifetime,
        "jti": jti or secrets.token_urlsafe(16),
    }
    if kind is not None:
        claims[KIND_CLAIM] = kind
    return jwt.encode(claims, private_key, algorithm=STATEMENT_ALGORITHM, headers={"kid": kid})


def public_jwk(key: EllipticCurvePrivateKey | EllipticCurvePublicKey) -> dict[str, str]:
    """The public JWK of a statement key: one value of the ``GATEWAY_STATEMENT_KEYS`` object."""
    public = key.public_key() if isinstance(key, EllipticCurvePrivateKey) else key
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(public))
    return {name: jwk[name] for name in ("kty", "crv", "x", "y")}
