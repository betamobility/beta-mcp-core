"""Gateway statements: verification, the replay cache and the signing helper.

Every key here is generated when the test runs; no real key is ever in this file.
"""
from __future__ import annotations

import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from beta_mcp_core.gateway import (
    STATEMENT_HEADER,
    STATEMENT_LIFETIME_SECONDS,
    GatewayDoor,
    ReplayCache,
    StatementError,
    StatementStale,
    load_statement_keys,
    public_jwk,
    sign_statement,
    verify_statement,
)
from beta_mcp_core.testing import StatementSigner

AUDIENCE = "folio-mcp.betamobility.ai"
EMAIL = "person@betamobility.io"


@pytest.fixture
def signer():
    return StatementSigner(AUDIENCE)


def check(statement, signer, *, replay=None, now=None, audience=AUDIENCE, keys=None):
    return verify_statement(
        statement,
        keys=load_statement_keys(signer.keys if keys is None else keys),
        audience=audience,
        replay=ReplayCache() if replay is None else replay,
        now=now,
    )


def raw_statement(signer, *, kid=None, algorithm="ES256", key=None, drop=(), **claims):
    """A statement built claim by claim, for shapes the signing helper refuses to make."""
    now = int(time.time())
    body = {"email": EMAIL, "aud": AUDIENCE, "iat": now, "exp": now + 60, "jti": "raw-1"}
    body.update(claims)
    for name in drop:
        del body[name]
    return jwt.encode(body, key or signer.private_key, algorithm=algorithm,
                      headers={"kid": kid or signer.kid})


def test_a_valid_statement_gives_the_lower_cased_email(signer):
    assert check(signer.sign("  Person@BetaMobility.io "), signer) == EMAIL


def test_the_header_name_and_default_lifetime_are_the_documented_ones(signer):
    assert STATEMENT_HEADER == "X-Gateway-Statement"
    assert signer.headers(EMAIL).keys() == {STATEMENT_HEADER}
    claims = jwt.decode(signer.sign(EMAIL), options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] == STATEMENT_LIFETIME_SECONDS == 60
    assert set(claims) == {"email", "aud", "iat", "exp", "jti"}
    assert jwt.get_unverified_header(signer.sign(EMAIL)) == {
        "alg": "ES256", "kid": signer.kid, "typ": "JWT"}


def test_a_statement_for_another_audience_is_refused(signer):
    with pytest.raises(StatementError) as caught:
        check(signer.sign(EMAIL, audience="radar-mcp.betamobility.ai"), signer)
    assert not isinstance(caught.value, StatementStale)


def test_a_statement_naming_several_audiences_is_refused(signer):
    with pytest.raises(StatementError):
        check(raw_statement(signer, aud=[AUDIENCE, "radar-mcp.betamobility.ai"]), signer)


def test_an_unknown_kid_is_refused(signer):
    with pytest.raises(StatementError) as caught:
        check(signer.sign(EMAIL, kid="2020-01-01"), signer)
    assert not isinstance(caught.value, StatementStale)


def test_a_signature_from_another_key_is_refused(signer):
    other = StatementSigner(AUDIENCE, kid=signer.kid)
    with pytest.raises(StatementError) as caught:
        check(other.sign(EMAIL), signer)
    assert not isinstance(caught.value, StatementStale)


def test_an_expired_statement_is_refused_as_stale(signer):
    old = signer.sign(EMAIL, now=time.time() - 300)
    with pytest.raises(StatementStale):
        check(old, signer)


def test_a_statement_is_good_until_exp_plus_the_leeway(signer):
    issued = 1_800_000_000
    statement = signer.sign(EMAIL, now=issued)
    assert check(statement, signer, now=issued + 64) == EMAIL
    with pytest.raises(StatementStale):
        check(statement, signer, now=issued + 66)


def test_an_expired_statement_from_another_key_is_not_called_stale(signer):
    other = StatementSigner(AUDIENCE, kid=signer.kid)
    with pytest.raises(StatementError) as caught:
        check(other.sign(EMAIL, now=time.time() - 300), signer)
    assert not isinstance(caught.value, StatementStale)


def test_a_lifetime_of_120_seconds_is_accepted_and_121_is_refused(signer):
    now = int(time.time())
    assert check(raw_statement(signer, iat=now, exp=now + 120), signer) == EMAIL
    with pytest.raises(StatementError) as caught:
        check(raw_statement(signer, iat=now, exp=now + 121, jti="raw-2"), signer)
    assert not isinstance(caught.value, StatementStale)


def test_a_statement_that_expires_at_or_before_its_issue_is_refused(signer):
    now = int(time.time())
    for exp in (now, now - 10):
        with pytest.raises(StatementError) as caught:
            check(raw_statement(signer, iat=now, exp=exp), signer)
        assert not isinstance(caught.value, StatementStale)


def test_a_correctly_signed_statement_over_the_size_cap_is_refused(signer):
    under = raw_statement(signer, pad="x" * 2500)
    assert 3000 < len(under) <= 4096
    assert check(under, signer) == EMAIL
    oversized = raw_statement(signer, pad="x" * 5000, jti="raw-big")
    assert len(oversized) > 4096
    with pytest.raises(StatementError):
        check(oversized, signer)


def test_a_statement_dated_in_the_future_is_refused(signer):
    later = int(time.time()) + 30
    with pytest.raises(StatementError) as caught:
        check(raw_statement(signer, iat=later, exp=later + 60), signer)
    assert not isinstance(caught.value, StatementStale)


@pytest.mark.parametrize("email", [
    "person@evilbetamobility.io", "person@betamobility.io.example", "person@gmail.com",
    "a@b@betamobility.io", "@betamobility.io", "betamobility.io", "", None, 7,
    ["person@betamobility.io"],
])
def test_an_email_outside_the_domain_is_refused(signer, email):
    with pytest.raises(StatementError) as caught:
        check(raw_statement(signer, email=email), signer)
    assert not isinstance(caught.value, StatementStale)


@pytest.mark.parametrize("claim", ["email", "aud", "iat", "exp", "jti"])
def test_a_statement_missing_a_claim_is_refused(signer, claim):
    with pytest.raises(StatementError):
        check(raw_statement(signer, drop=(claim,)), signer)


@pytest.mark.parametrize("claims", [
    {"jti": ""}, {"jti": 5}, {"jti": "x" * 129}, {"iat": "now"}, {"exp": True},
    {"iat": float("nan")}, {"iat": 10**400}, {"exp": 10**400},
])
def test_a_statement_with_an_unusable_claim_is_refused(signer, claims):
    with pytest.raises(StatementError):
        check(raw_statement(signer, **claims), signer)


@pytest.mark.parametrize("statement", ["", None, b"bytes", "not-a-jwt", "a.b.c", "x" * 5000])
def test_something_that_is_not_a_statement_is_refused(signer, statement):
    with pytest.raises(StatementError):
        check(statement, signer)


def test_a_statement_with_another_algorithm_is_refused(signer):
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(StatementError):
        check(raw_statement(signer, algorithm="RS256", key=rsa_key), signer)
    unsigned = jwt.encode({"email": EMAIL, "aud": AUDIENCE, "iat": int(time.time()),
                           "exp": int(time.time()) + 60, "jti": "none-1"}, None,
                          algorithm="none", headers={"kid": signer.kid})
    with pytest.raises(StatementError):
        check(unsigned, signer)


def test_a_repeated_jti_is_refused_as_stale(signer):
    replay = ReplayCache()
    statement = signer.sign(EMAIL)
    assert check(statement, signer, replay=replay) == EMAIL
    with pytest.raises(StatementStale):
        check(statement, signer, replay=replay)
    assert check(signer.sign(EMAIL), signer, replay=replay) == EMAIL


def test_a_seen_statement_stays_refused_for_its_whole_life(signer):
    replay = ReplayCache()
    issued = 1_800_000_000
    statement = signer.sign(EMAIL, now=issued)
    check(statement, signer, replay=replay, now=issued)
    for later in (issued + 1, issued + 59, issued + 65):
        with pytest.raises(StatementStale):
            check(statement, signer, replay=replay, now=later)


def test_a_refused_statement_does_not_use_up_its_jti(signer):
    replay = ReplayCache()
    statement = signer.sign(EMAIL)
    with pytest.raises(StatementError):
        check(statement, signer, replay=replay, audience="radar-mcp.betamobility.ai")
    assert check(statement, signer, replay=replay) == EMAIL


def test_the_replay_cache_is_bounded_and_fails_closed(signer):
    replay = ReplayCache(max_entries=4)
    issued = 1_800_000_000
    for index in range(4):
        check(signer.sign(EMAIL, now=issued, jti=f"id-{index}"), signer, replay=replay, now=issued)
    with pytest.raises(StatementError) as caught:
        check(signer.sign(EMAIL, now=issued, jti="id-5"), signer, replay=replay, now=issued)
    assert not isinstance(caught.value, StatementStale)
    # Once the first four can no longer be replayed, they are forgotten and room returns.
    later = issued + 200
    assert check(signer.sign(EMAIL, now=later, jti="id-6"), signer, replay=replay,
                 now=later) == EMAIL
    assert len(replay) == 1


def test_two_public_keys_overlap_during_rotation():
    old, new = StatementSigner(AUDIENCE, kid="2026-12-06"), StatementSigner(AUDIENCE, kid="2027-12-06")
    keys = {**old.keys, **new.keys}
    assert check(old.sign(EMAIL), old, keys=keys) == EMAIL
    assert check(new.sign(EMAIL), new, keys=keys) == EMAIL
    with pytest.raises(StatementError):
        check(old.sign(EMAIL), old, keys=new.keys)


def test_keys_load_from_the_environment_string_form(signer):
    loaded = load_statement_keys(json.dumps(signer.keys))
    assert list(loaded) == [signer.kid]
    assert check(signer.sign(EMAIL), signer, keys=json.dumps(signer.keys)) == EMAIL


@pytest.mark.parametrize("bad", ["", "{}", "[]", "not json", '{"k": "not a jwk"}', '{"": {}}'])
def test_unreadable_keys_are_refused(bad):
    with pytest.raises(ValueError):
        load_statement_keys(bad)


def test_a_private_key_or_another_curve_is_refused_as_a_verification_key(signer):
    private = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(signer.private_key))
    with pytest.raises(ValueError):
        load_statement_keys({"k": private})
    p384 = ec.generate_private_key(ec.SECP384R1()).public_key()
    with pytest.raises(ValueError):
        load_statement_keys({"k": json.loads(jwt.algorithms.ECAlgorithm.to_jwk(p384))})
    rsa_public = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    with pytest.raises(ValueError):
        load_statement_keys({"k": json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rsa_public))})


def test_an_error_never_carries_the_statement(signer):
    statement = signer.sign("person@gmail.com")
    with pytest.raises(StatementError) as caught:
        check(statement, signer)
    assert statement not in str(caught.value)
    assert "gmail" not in str(caught.value)


def test_sign_statement_takes_a_pem_key_and_public_jwk_gives_the_verifier_entry():
    private_key = ec.generate_private_key(ec.SECP256R1())
    pem = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    statement = sign_statement(pem, kid="2026-12-06", email=EMAIL, audience=AUDIENCE)
    entry = public_jwk(private_key)
    assert "d" not in entry and entry["crv"] == "P-256"
    assert verify_statement(statement, keys=load_statement_keys({"2026-12-06": entry}),
                            audience=AUDIENCE, replay=ReplayCache()) == EMAIL


def test_sign_statement_refuses_a_lifetime_the_door_would_refuse(signer):
    for lifetime in (0, -1, 121):
        with pytest.raises(ValueError):
            sign_statement(signer.private_key, kid="k", email=EMAIL, audience=AUDIENCE,
                           lifetime=lifetime)
    with pytest.raises(ValueError):
        sign_statement(signer.private_key, kid="", email=EMAIL, audience=AUDIENCE)


def test_each_signed_statement_has_its_own_jti(signer):
    ids = {jwt.decode(signer.sign(EMAIL), options={"verify_signature": False})["jti"]
           for _ in range(20)}
    assert len(ids) == 20


@pytest.mark.parametrize("missing", ["client_id", "keys", "audience"])
def test_a_door_without_its_token_keys_or_audience_cannot_be_built(signer, missing):
    values = dict(client_id="gateway.access", keys=load_statement_keys(signer.keys),
                  audience=AUDIENCE)
    values[missing] = {} if missing == "keys" else " "
    with pytest.raises(ValueError):
        GatewayDoor(**values)


def test_a_door_judges_a_statement_with_its_own_replay_cache(signer):
    door = GatewayDoor(client_id="gateway.access", keys=load_statement_keys(signer.keys),
                       audience=AUDIENCE)
    statement = signer.sign(EMAIL)
    assert door.email(statement, allowed_domain="betamobility.io") == EMAIL
    with pytest.raises(StatementStale):
        door.email(statement, allowed_domain="betamobility.io")
