"""Synthetic signatures over documented Access claim shapes; never live credentials."""
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from beta_mcp_core.access import AccessConfig, AccessMiddleware, AccessVerifier, JWKSCache

TEAM = "test.cloudflareaccess.com"
AUD = "production-audience"


@pytest.fixture
def keys():
    return [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]


def assertion(key, kid="one", **overrides):
    claims = dict(iss=f"https://{TEAM}", aud=[AUD], sub="human-id",
                  email="person@betamobility.io", iat=int(time.time()), exp=int(time.time())+300)
    claims.update(overrides)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def jwk(key, kid):
    return dict(json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), kid=kid)


def verifier(keys):
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"keys": [jwk(keys[0], "one")]})))
    return AccessVerifier(AccessConfig(TEAM, AUD), cache=JWKSCache(client=client))


def app(keys):
    async def identity(request):
        return JSONResponse({"caller": request.state.access_identity.actor_id})
    async def health(request):
        return JSONResponse({"ok": True})
    inner = Starlette(routes=[Route("/mcp", identity), Route("/health", health)])
    return AccessMiddleware(inner, verifier=verifier(keys), allowed_domain="betamobility.io",
                            service_tokens=("machine.access",))


@pytest.mark.parametrize("path", ["/mcp", "/health/", "/health-more", "/%2e%2e/health"])
def test_missing_assertion_denied_except_exact_health(keys, path):
    response = TestClient(app(keys)).get(path, follow_redirects=False)
    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized"}
    assert TestClient(app(keys)).get("/health").status_code == 200


def test_human_and_machine_identity(keys):
    client = TestClient(app(keys))
    human = client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(keys[0])})
    machine = client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(
        keys[0], sub="", email=None, common_name="machine.access", aud=AUD)})
    assert human.json() == {"caller": "person@betamobility.io"}
    assert machine.json() == {"caller": "machine.access"}


@pytest.mark.parametrize("overrides", [
    {"aud": "staging-audience"}, {"iss": "https://other.cloudflareaccess.com"},
    {"exp": 1}, {"email": "person@evilbetamobility.io"},
    {"email": None, "sub": "", "common_name": "unlisted.access"},
    {"email": None, "sub": ""},
])
def test_invalid_claims_have_constant_denial(keys, overrides):
    response = TestClient(app(keys)).get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": assertion(keys[0], **overrides)})
    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized"}


def test_unknown_key_and_wrong_signature_denied(keys):
    client = TestClient(app(keys))
    for token in [assertion(keys[0], kid="missing"), assertion(keys[1])]:
        assert client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": token}).status_code == 401


@pytest.mark.asyncio
async def test_rotated_key_refreshes_once(keys, monkeypatch):
    import asyncio

    # A freshly booted runner can have a monotonic clock below 30 seconds.
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: 5.0)
    reads = []
    def fetch(request):
        reads.append(request.url)
        index = 0 if len(reads) == 1 else 1
        return httpx.Response(200, json={"keys": [jwk(keys[index], ["one", "two"][index])]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as client:
        check = AccessVerifier(AccessConfig(TEAM, AUD), cache=JWKSCache(client=client))
        await check.verify(assertion(keys[0]))
        assert (await check.verify(assertion(keys[1], kid="two"))).email == "person@betamobility.io"
        await check.verify(assertion(keys[1], kid="two"))
    assert len(reads) == 2

@pytest.mark.asyncio
@pytest.mark.parametrize("machine", [False, True])
async def test_real_fastmcp_request_preserves_verified_caller(keys, monkeypatch, machine):
    from fastmcp import Client, FastMCP
    from fastmcp.client.transports import StreamableHttpTransport
    from beta_mcp_core.app import build_asgi_app
    from beta_mcp_core.identity import get_caller
    from beta_mcp_core.settings import McpBaseSettings
    import beta_mcp_core.app as app_module

    monkeypatch.setattr(app_module, "AccessVerifier", lambda config: verifier(keys))
    mcp = FastMCP("access-test")
    @mcp.tool
    def whoami() -> str:
        return get_caller()
    async def extra(request):
        return JSONResponse({"protected": True})
    application = build_asgi_app(mcp, settings=McpBaseSettings(
        cf_access_team_domain=TEAM, cf_access_aud=AUD,
        cf_access_service_tokens=("machine.access",)),
        extra_routes=[Route("/extra", extra)])
    overrides = dict(sub="", email=None, common_name="machine.access", aud=AUD) if machine else {}
    headers = {"Cf-Access-Jwt-Assertion": assertion(keys[0], **overrides),
               "Authorization": "Bearer opaque-client-token-ignored"}
    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=application), **kwargs)
    async with application.router.lifespan_context(application):
        async with Client(StreamableHttpTransport("http://test/mcp", headers=headers,
                                                  httpx_client_factory=factory)) as client:
            result = await client.call_tool("whoami")
            assert result.data == ("machine.access" if machine else "person@betamobility.io")
        async with factory(base_url="http://test") as http:
            assert (await http.get("/extra")).status_code == 401
            assert (await http.get("/extra", headers=headers)).status_code == 200

@pytest.mark.asyncio
async def test_concurrent_jwks_outage_shares_denial_and_recovers(keys):
    import asyncio
    from beta_mcp_core.access import AccessAuthError
    calls = []
    healthy = False
    async def fetch(request):
        calls.append(request.url)
        await asyncio.sleep(0.001)
        if not healthy:
            raise httpx.ReadTimeout("synthetic outage")
        return httpx.Response(200, json={"keys": [jwk(keys[0], "one")]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as client:
        check = AccessVerifier(AccessConfig(TEAM, AUD), cache=JWKSCache(client=client))
        results = await asyncio.gather(*(check.verify(assertion(keys[0])) for _ in range(10)),
                                       return_exceptions=True)
        assert all(isinstance(result, AccessAuthError) for result in results)
        assert len(calls) == 1
        healthy = True
        await asyncio.sleep(5.01)
        assert (await check.verify(assertion(keys[0]))).actor_id == "person@betamobility.io"
        assert len(calls) == 2


@pytest.mark.parametrize("failure", ["timeout", "http_error", "invalid_json", "invalid_keys", "oversized"])
def test_jwks_failures_deny_without_calling_handler(keys, failure):
    reached = []
    def fetch(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic outage")
        if failure == "http_error":
            return httpx.Response(503)
        if failure == "invalid_json":
            return httpx.Response(200, content=b"not json")
        if failure == "invalid_keys":
            return httpx.Response(200, json={"keys": []})
        return httpx.Response(200, content=b" " * 256001)
    async def protected(request):
        reached.append(True)
        return JSONResponse({"wrong": True})
    client = httpx.AsyncClient(transport=httpx.MockTransport(fetch))
    check = AccessVerifier(AccessConfig(TEAM, AUD), cache=JWKSCache(client=client))
    application = AccessMiddleware(Starlette(routes=[Route("/mcp", protected)]),
                                   verifier=check, allowed_domain="betamobility.io")
    response = TestClient(application).get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": assertion(keys[0])})
    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized"}
    assert reached == []

@pytest.mark.asyncio
async def test_google_mode_from_env_still_serves_authenticated_tools(monkeypatch, tmp_path):
    import fastmcp
    from fastmcp import Client, FastMCP
    from fastmcp.client.transports import StreamableHttpTransport
    from beta_mcp_core.app import build_asgi_app
    from beta_mcp_core.auth import build_auth_provider
    from beta_mcp_core.identity import get_caller
    from beta_mcp_core.settings import McpBaseSettings

    monkeypatch.setattr(fastmcp.settings, "home", tmp_path)
    for name, value in {"GOOGLE_CLIENT_ID": "test-client", "GOOGLE_CLIENT_SECRET": "test-secret",
                        "JWT_SIGNING_KEY": "a" * 64, "MCP_SERVICE_TOKEN": "test-machine"}.items():
        monkeypatch.setenv(name, value)
    settings = McpBaseSettings()
    provider = build_auth_provider(settings)
    mcp = FastMCP("google-test", auth=provider)
    @mcp.tool
    def whoami() -> str:
        return get_caller()
    application = build_asgi_app(mcp, auth_provider=provider, settings=settings)
    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=application), **kwargs)
    async with application.router.lifespan_context(application):
        async with Client(StreamableHttpTransport("http://test/mcp",
                headers={"Authorization": "Bearer test-machine"},
                httpx_client_factory=factory)) as client:
            assert (await client.call_tool("whoami")).data == "mcp-service"


# ---- the gateway door -------------------------------------------------------------------

GATEWAY = "gateway.access"
STATEMENT_AUDIENCE = "access-test-mcp.betamobility.ai"
UNAUTHORIZED = {"error": "Unauthorized"}
STALE = {"error": "statement_stale"}


def gateway_assertion(key, client_id=GATEWAY):
    return assertion(key, sub="", email=None, common_name=client_id, aud=AUD)


def door_app(keys, signer, *, service_tokens=("machine.access",), statement_only=False,
             extra_keys=None):
    from beta_mcp_core.gateway import GatewayDoor, load_statement_keys

    async def identity(request):
        found = request.state.access_identity
        return JSONResponse({"caller": found.actor_id, "kind": found.kind,
                             "via_gateway": found.via_gateway})
    async def health(request):
        return JSONResponse({"ok": True})
    inner = Starlette(routes=[Route("/mcp", identity), Route("/health", health)])
    door = GatewayDoor(client_id=GATEWAY, audience=STATEMENT_AUDIENCE,
                       keys=load_statement_keys({**signer.keys, **(extra_keys or {})}),
                       statement_only=statement_only)
    return AccessMiddleware(inner, verifier=verifier(keys), allowed_domain="betamobility.io",
                            service_tokens=service_tokens, gateway=door)


@pytest.fixture
def signer():
    from beta_mcp_core.testing import StatementSigner
    return StatementSigner(STATEMENT_AUDIENCE)


def through_gateway(keys, statement=None):
    headers = {"Cf-Access-Jwt-Assertion": gateway_assertion(keys[0])}
    if statement is not None:
        headers["X-Gateway-Statement"] = statement
    return headers


def test_gateway_token_with_a_valid_statement_is_the_statements_person(keys, signer):
    response = TestClient(door_app(keys, signer)).get(
        "/mcp", headers=through_gateway(keys, signer.sign("Partner@BetaMobility.io")))
    assert response.status_code == 200
    assert response.json() == {"caller": "partner@betamobility.io", "kind": "human",
                               "via_gateway": True}


@pytest.mark.parametrize("service_tokens", [("machine.access",), ("machine.access", GATEWAY)])
def test_gateway_token_without_a_statement_is_refused_even_when_allowlisted(
        keys, signer, service_tokens):
    client = TestClient(door_app(keys, signer, service_tokens=service_tokens))
    for headers in [through_gateway(keys), through_gateway(keys, ""),
                    through_gateway(keys, "not-a-statement")]:
        response = client.get("/mcp", headers=headers)
        assert response.status_code == 401
        assert response.json() == UNAUTHORIZED


def test_gateway_token_with_a_non_ascii_statement_is_refused(keys, signer):
    response = TestClient(door_app(keys, signer)).get("/mcp", headers=[
        ("Cf-Access-Jwt-Assertion", gateway_assertion(keys[0])),
        (b"X-Gateway-Statement", "st\u00e5tement".encode("utf-8")),
    ])
    assert response.status_code == 401
    assert response.json() == UNAUTHORIZED


def test_gateway_token_with_two_statement_headers_is_refused(keys, signer):
    response = TestClient(door_app(keys, signer)).get("/mcp", headers=[
        ("Cf-Access-Jwt-Assertion", gateway_assertion(keys[0])),
        ("X-Gateway-Statement", signer.sign("one@betamobility.io")),
        ("X-Gateway-Statement", signer.sign("two@betamobility.io")),
    ])
    assert response.status_code == 401
    assert response.json() == UNAUTHORIZED


def refused_statements(signer):
    from beta_mcp_core.testing import StatementSigner
    now = int(time.time())
    return {
        "wrong audience": signer.sign("p@betamobility.io", audience="other-mcp.betamobility.ai"),
        "unknown kid": signer.sign("p@betamobility.io", kid="unknown"),
        "another key": StatementSigner(STATEMENT_AUDIENCE, kid=signer.kid).sign("p@betamobility.io"),
        "lifetime over 120 s": jwt.encode(
            {"email": "p@betamobility.io", "aud": STATEMENT_AUDIENCE, "iat": now,
             "exp": now + 121, "jti": "long"},
            signer.private_key, algorithm="ES256", headers={"kid": signer.kid}),
        "future iat": signer.sign("p@betamobility.io", now=now + 30),
        "outside the domain": signer.sign("p@evilbetamobility.io"),
    }


@pytest.mark.parametrize("case", ["wrong audience", "unknown kid", "another key",
                                  "lifetime over 120 s", "future iat", "outside the domain"])
def test_gateway_token_with_a_refused_statement_gets_the_constant_denial(keys, signer, case):
    response = TestClient(door_app(keys, signer, service_tokens=(GATEWAY,))).get(
        "/mcp", headers=through_gateway(keys, refused_statements(signer)[case]))
    assert response.status_code == 401
    assert response.json() == UNAUTHORIZED
    assert "x-gateway-statement-error" not in response.headers


def test_an_expired_statement_gets_the_retry_error(keys, signer):
    response = TestClient(door_app(keys, signer)).get(
        "/mcp", headers=through_gateway(keys, signer.sign("p@betamobility.io",
                                                          now=time.time() - 300)))
    assert response.status_code == 401
    assert response.json() == STALE
    assert response.headers["x-gateway-statement-error"] == "statement_stale"


def test_a_repeated_statement_gets_the_retry_error_and_a_fresh_one_passes(keys, signer):
    client = TestClient(door_app(keys, signer))
    statement = signer.sign("p@betamobility.io")
    assert client.get("/mcp", headers=through_gateway(keys, statement)).status_code == 200
    second = client.get("/mcp", headers=through_gateway(keys, statement))
    assert second.status_code == 401
    assert second.json() == STALE
    assert second.headers["x-gateway-statement-error"] == "statement_stale"
    fresh = client.get("/mcp", headers=through_gateway(keys, signer.sign("p@betamobility.io")))
    assert fresh.json()["caller"] == "p@betamobility.io"


def test_a_statement_beside_any_other_identity_is_ignored(keys, signer):
    client = TestClient(door_app(keys, signer))
    statement = signer.sign("someone-else@betamobility.io")
    human = client.get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": assertion(keys[0]), "X-Gateway-Statement": statement})
    machine = client.get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": gateway_assertion(keys[0], "machine.access"),
        "X-Gateway-Statement": statement})
    unlisted = client.get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": gateway_assertion(keys[0], "unlisted.access"),
        "X-Gateway-Statement": statement})
    outsider = client.get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": assertion(keys[0], email="person@evilbetamobility.io"),
        "X-Gateway-Statement": statement})
    assert human.json() == {"caller": "person@betamobility.io", "kind": "human",
                            "via_gateway": False}
    assert machine.json() == {"caller": "machine.access", "kind": "service",
                              "via_gateway": False}
    assert unlisted.status_code == outsider.status_code == 401
    # The ignored statement was never read, so it is still unused.
    assert client.get("/mcp", headers=through_gateway(keys, statement)).json()["caller"] == (
        "someone-else@betamobility.io")


def test_a_statement_alone_is_refused(keys, signer):
    response = TestClient(door_app(keys, signer)).get(
        "/mcp", headers={"X-Gateway-Statement": signer.sign("p@betamobility.io")})
    assert response.status_code == 401
    assert response.json() == UNAUTHORIZED


def test_statement_only_mode_refuses_humans_and_allowlisted_service_tokens(keys, signer):
    client = TestClient(door_app(keys, signer, statement_only=True))
    human = client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(keys[0])})
    machine = client.get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": gateway_assertion(keys[0], "machine.access")})
    for response in (human, machine, client.get("/mcp", headers=through_gateway(keys))):
        assert response.status_code == 401
        assert response.json() == UNAUTHORIZED
    admitted = client.get("/mcp", headers=through_gateway(keys, signer.sign("p@betamobility.io")))
    assert admitted.json() == {"caller": "p@betamobility.io", "kind": "human",
                               "via_gateway": True}
    assert client.get("/health").status_code == 200


def test_statements_signed_with_either_of_two_configured_keys_pass(keys, signer):
    from beta_mcp_core.testing import StatementSigner
    incoming = StatementSigner(STATEMENT_AUDIENCE, kid="2027-12-06")
    client = TestClient(door_app(keys, signer, extra_keys=incoming.keys))
    for key in (signer, incoming):
        response = client.get("/mcp", headers=through_gateway(keys, key.sign("p@betamobility.io")))
        assert response.json()["caller"] == "p@betamobility.io"


def gateway_settings(signer, **extra):
    from beta_mcp_core.settings import McpBaseSettings
    values = dict(cf_access_team_domain=TEAM, cf_access_aud=AUD,
                  cf_access_service_tokens=("machine.access",),
                  gateway_access_client_id=GATEWAY, gateway_statement_keys=signer.keys,
                  gateway_statement_audience=STATEMENT_AUDIENCE)
    values.update(extra)
    return McpBaseSettings(**values)


@pytest.mark.asyncio
@pytest.mark.parametrize("statement_only", [False, True])
async def test_real_fastmcp_request_through_the_gateway_door(keys, signer, monkeypatch,
                                                             statement_only):
    from fastmcp import Client, FastMCP
    from fastmcp.client.transports import StreamableHttpTransport
    from beta_mcp_core.app import build_asgi_app
    from beta_mcp_core.identity import get_caller
    import beta_mcp_core.app as app_module

    monkeypatch.setattr(app_module, "AccessVerifier", lambda config: verifier(keys))
    mcp = FastMCP("gateway-door-test")
    @mcp.tool
    def whoami() -> str:
        return get_caller()
    application = build_asgi_app(
        mcp, settings=gateway_settings(signer, gateway_statement_only=statement_only))

    sent = []
    async def sign_each_request(request):
        # One statement per HTTP request, as the gateway signs them.
        request.headers["X-Gateway-Statement"] = signer.sign("Partner@BetaMobility.io")
        sent.append(request.headers["X-Gateway-Statement"])
    def factory(sign=True, **kwargs):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=application), **kwargs)
        if sign:
            client.event_hooks["request"].append(sign_each_request)
        return client
    gateway = {"Cf-Access-Jwt-Assertion": gateway_assertion(keys[0])}
    async with application.router.lifespan_context(application):
        async with Client(StreamableHttpTransport("http://test/mcp", headers=gateway,
                                                  httpx_client_factory=factory)) as client:
            assert (await client.call_tool("whoami")).data == "partner@betamobility.io"
            assert (await client.call_tool("whoami")).data == "partner@betamobility.io"
        assert len(sent) > 2
        async with factory(sign=False, base_url="http://test") as http:
            bare = await http.post("/mcp", headers=gateway, json={})
            assert (bare.status_code, bare.json()) == (401, UNAUTHORIZED)
            replayed = await http.post("/mcp", headers={**gateway, "X-Gateway-Statement": sent[0]},
                                       json={})
            assert (replayed.status_code, replayed.json()) == (401, STALE)
            machine = await http.post("/mcp", json={}, headers={
                "Cf-Access-Jwt-Assertion": gateway_assertion(keys[0], "machine.access")})
            assert (machine.status_code == 401) is statement_only


def test_build_asgi_app_installs_no_door_without_gateway_settings(keys, monkeypatch):
    from fastmcp import FastMCP
    from beta_mcp_core.app import build_asgi_app
    from beta_mcp_core.settings import McpBaseSettings
    import beta_mcp_core.app as app_module

    monkeypatch.setattr(app_module, "AccessVerifier", lambda config: verifier(keys))
    application = build_asgi_app(FastMCP("no-door"), settings=McpBaseSettings(
        cf_access_team_domain=TEAM, cf_access_aud=AUD, cf_access_service_tokens=(GATEWAY,)))
    access = [m for m in application.user_middleware if m.cls is AccessMiddleware]
    assert len(access) == 1 and access[0].kwargs.get("gateway") is None
    # With no door, the same client id is an ordinary allowlisted service, as on v0.7.0.
    with TestClient(application) as client:
        response = client.post("/mcp", json={}, headers={
            "Cf-Access-Jwt-Assertion": gateway_assertion(keys[0])})
    assert response.status_code not in (401, 500)


@pytest.mark.parametrize("missing", [
    {"gateway_statement_keys": {}}, {"gateway_statement_audience": ""},
    {"gateway_statement_keys": {}, "gateway_statement_audience": ""},
])
def test_app_refuses_to_start_when_the_gateway_token_lacks_keys_or_audience(
        signer, monkeypatch, missing):
    from fastmcp import FastMCP
    from pydantic import ValidationError
    from beta_mcp_core.app import build_asgi_app

    with pytest.raises(ValidationError, match="GATEWAY_"):
        build_asgi_app(FastMCP("half-door"), settings=gateway_settings(signer, **missing))
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("CF_ACCESS_AUD", AUD)
    monkeypatch.setenv("GATEWAY_ACCESS_CLIENT_ID", GATEWAY)
    with pytest.raises(ValidationError, match="GATEWAY_"):
        build_asgi_app(FastMCP("half-door-from-env"))
