"""Customer callers: servers that opt in admit people outside Beta, and only those servers.

Two ways in, both off by default:

- a gateway statement carrying ``kind: customer`` (``GATEWAY_CUSTOMER_STATEMENTS``);
- a human Access token from the customer Access application (``CF_ACCESS_CUSTOMER_AUD``).

Every key here is generated when the test runs; no real key is ever in this file.
"""
from __future__ import annotations

import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from beta_mcp_core.access import AccessConfig, AccessMiddleware, AccessVerifier, JWKSCache
from beta_mcp_core.gateway import (
    GatewayDoor,
    ReplayCache,
    StatementError,
    StatementStale,
    load_statement_keys,
    read_statement,
    sign_statement,
    verify_statement,
)
from beta_mcp_core.settings import McpBaseSettings
from beta_mcp_core.testing import StatementSigner

TEAM = "test.cloudflareaccess.com"
AUD = "staff-audience"
CUSTOMER_AUD = "customer-audience"
GATEWAY = "gateway.access"
STATEMENT_AUDIENCE = "mi-mcp.betamobility.ai"
CUSTOMER = "ana@ruter.no"
UNAUTHORIZED = {"error": "Unauthorized"}


@pytest.fixture
def signer():
    return StatementSigner(STATEMENT_AUDIENCE)


@pytest.fixture
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


# --- statements -------------------------------------------------------------------------


def read(statement, signer, *, allow_customer, replay=None):
    return read_statement(statement, keys=load_statement_keys(signer.keys),
                          audience=STATEMENT_AUDIENCE, allow_customer=allow_customer,
                          replay=ReplayCache() if replay is None else replay)


def test_a_customer_statement_is_read_as_a_customer_when_allowed(signer):
    found = read(signer.sign(" Ana@Ruter.no ", kind="customer"), signer, allow_customer=True)
    assert (found.email, found.kind) == (CUSTOMER, "customer")


def test_a_customer_statement_is_refused_when_not_allowed(signer):
    with pytest.raises(StatementError):
        read(signer.sign(CUSTOMER, kind="customer"), signer, allow_customer=False)
    # A Beta address does not make a customer statement acceptable either.
    with pytest.raises(StatementError):
        read(signer.sign("person@betamobility.io", kind="customer"), signer,
             allow_customer=False)


def test_a_statement_without_a_kind_keeps_the_domain_rule_when_customers_are_allowed(signer):
    with pytest.raises(StatementError):
        read(signer.sign(CUSTOMER), signer, allow_customer=True)
    found = read(signer.sign("person@betamobility.io"), signer, allow_customer=True)
    assert (found.email, found.kind) == ("person@betamobility.io", None)


@pytest.mark.parametrize("kind", ["partner", "Customer", "", 1, True, ["customer"]])
def test_an_unknown_kind_is_refused(signer, kind):
    now = int(time.time())
    statement = jwt.encode(
        {"email": CUSTOMER, "aud": STATEMENT_AUDIENCE, "iat": now, "exp": now + 60,
         "jti": "raw-kind", "kind": kind},
        signer.private_key, algorithm="ES256", headers={"kid": signer.kid})
    with pytest.raises(StatementError):
        read(statement, signer, allow_customer=True)


@pytest.mark.parametrize("email", ["", "no-at-sign", "two@@ruter.no", "@ruter.no", "ana@",
                                   "ana@localhost", "a na@ruter.no", "ana@.no", "ana@...",
                                   "a" * 250 + "@ruter.no"])
def test_a_customer_statement_still_needs_a_usable_address(signer, email):
    with pytest.raises(StatementError):
        read(signer.sign(email, kind="customer"), signer, allow_customer=True)


def test_a_replayed_customer_statement_is_refused_as_stale(signer):
    replay = ReplayCache()
    statement = signer.sign(CUSTOMER, kind="customer")
    read(statement, signer, allow_customer=True, replay=replay)
    with pytest.raises(StatementStale):
        read(statement, signer, allow_customer=True, replay=replay)


def test_verify_statement_refuses_customer_statements_by_default(signer):
    with pytest.raises(StatementError):
        verify_statement(signer.sign(CUSTOMER, kind="customer"),
                         keys=load_statement_keys(signer.keys), audience=STATEMENT_AUDIENCE,
                         replay=ReplayCache())


def test_sign_statement_refuses_a_kind_no_door_reads(signer):
    with pytest.raises(ValueError):
        sign_statement(signer.private_key, kid=signer.kid, email=CUSTOMER,
                       audience=STATEMENT_AUDIENCE, kind="partner")
    claims = jwt.decode(signer.sign(CUSTOMER), options={"verify_signature": False})
    assert "kind" not in claims


# --- the Access middleware --------------------------------------------------------------


def assertion(key, *, aud, **overrides):
    claims = dict(iss=f"https://{TEAM}", aud=[aud], sub="human-id", email=CUSTOMER,
                  iat=int(time.time()), exp=int(time.time()) + 300)
    claims.update(overrides)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "one"})


def service_assertion(key, client_id, *, aud=AUD):
    return assertion(key, aud=aud, sub="", email=None, common_name=client_id)


def verifier(key, audience):
    document = {"keys": [dict(json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())),
                              kid="one")]}
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=document)))
    return AccessVerifier(AccessConfig(TEAM, audience), cache=JWKSCache(client=client))


def middleware(rsa_key, signer, *, customer_statements=False, customer_aud=False,
               statement_only=False):
    async def identity(request):
        found = request.state.access_identity
        return JSONResponse({"caller": found.actor_id, "kind": found.kind,
                             "customer": found.customer, "via_gateway": found.via_gateway})
    inner = Starlette(routes=[Route("/mcp", identity)])
    door = GatewayDoor(client_id=GATEWAY, audience=STATEMENT_AUDIENCE,
                       keys=load_statement_keys(signer.keys), statement_only=statement_only,
                       allow_customer=customer_statements)
    return AccessMiddleware(
        inner, verifier=verifier(rsa_key, AUD), allowed_domain="betamobility.io",
        service_tokens=("machine.access",), gateway=door,
        customer_verifier=verifier(rsa_key, CUSTOMER_AUD) if customer_aud else None)


def gateway_headers(rsa_key, statement):
    return {"Cf-Access-Jwt-Assertion": service_assertion(rsa_key, GATEWAY),
            "X-Gateway-Statement": statement}


def test_the_gateway_door_admits_a_customer_statement_when_opted_in(rsa_key, signer):
    response = TestClient(middleware(rsa_key, signer, customer_statements=True)).get(
        "/mcp", headers=gateway_headers(rsa_key, signer.sign(CUSTOMER, kind="customer")))
    assert response.status_code == 200
    assert response.json() == {"caller": CUSTOMER, "kind": "human", "customer": True,
                               "via_gateway": True}


def test_the_gateway_door_refuses_a_customer_statement_by_default(rsa_key, signer):
    response = TestClient(middleware(rsa_key, signer)).get(
        "/mcp", headers=gateway_headers(rsa_key, signer.sign(CUSTOMER, kind="customer")))
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)


def test_a_beta_statement_through_an_opted_in_door_is_not_a_customer(rsa_key, signer):
    response = TestClient(middleware(rsa_key, signer, customer_statements=True)).get(
        "/mcp", headers=gateway_headers(rsa_key, signer.sign("person@betamobility.io")))
    assert response.json()["customer"] is False


def test_a_human_token_from_the_customer_application_is_a_customer(rsa_key, signer):
    response = TestClient(middleware(rsa_key, signer, customer_aud=True)).get(
        "/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(rsa_key, aud=CUSTOMER_AUD)})
    assert response.status_code == 200
    assert response.json() == {"caller": CUSTOMER, "kind": "human", "customer": True,
                               "via_gateway": False}


@pytest.mark.parametrize("aud", [AUD, "another-application"])
def test_a_non_beta_human_token_from_any_other_application_is_refused(rsa_key, signer, aud):
    response = TestClient(middleware(rsa_key, signer, customer_aud=True)).get(
        "/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(rsa_key, aud=aud)})
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)


def test_a_customer_application_token_is_refused_without_the_opt_in(rsa_key, signer):
    response = TestClient(middleware(rsa_key, signer)).get(
        "/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(rsa_key, aud=CUSTOMER_AUD)})
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)


def test_a_token_for_both_applications_keeps_the_staff_rules(rsa_key, signer):
    client = TestClient(middleware(rsa_key, signer, customer_aud=True))
    both = jwt.encode(dict(iss=f"https://{TEAM}", aud=[CUSTOMER_AUD, AUD], sub="human-id",
                           email=CUSTOMER, iat=int(time.time()), exp=int(time.time()) + 300),
                      rsa_key, algorithm="RS256", headers={"kid": "one"})
    response = client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": both})
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)


@pytest.mark.parametrize("token", ["not-a-jwt", "a.b.c"])
def test_an_unreadable_token_is_refused_with_a_customer_application(rsa_key, signer, token):
    response = TestClient(middleware(rsa_key, signer, customer_aud=True)).get(
        "/mcp", headers={"Cf-Access-Jwt-Assertion": token})
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)


def test_the_middleware_refuses_a_customer_audience_equal_to_its_own(rsa_key):
    with pytest.raises(ValueError):
        AccessMiddleware(Starlette(), verifier=verifier(rsa_key, AUD),
                         allowed_domain="betamobility.io",
                         customer_verifier=verifier(rsa_key, AUD))


def test_the_package_exports_the_statement_reader():
    import beta_mcp_core
    assert beta_mcp_core.read_statement is read_statement
    assert beta_mcp_core.Statement.__name__ == "Statement"


def test_staff_tokens_keep_working_beside_the_customer_application(rsa_key, signer):
    client = TestClient(middleware(rsa_key, signer, customer_aud=True))
    staff = client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(
        rsa_key, aud=AUD, email="person@betamobility.io")})
    assert staff.json() == {"caller": "person@betamobility.io", "kind": "human",
                            "customer": False, "via_gateway": False}


@pytest.mark.parametrize("client_id", ["machine.access", GATEWAY, "unlisted.access"])
def test_a_service_token_is_never_admitted_as_a_customer(rsa_key, signer, client_id):
    client = TestClient(middleware(rsa_key, signer, customer_statements=True, customer_aud=True))
    # A service token from the customer application, with or without a person's headers.
    for headers in [
        {"Cf-Access-Jwt-Assertion": service_assertion(rsa_key, client_id, aud=CUSTOMER_AUD)},
        {"Cf-Access-Jwt-Assertion": service_assertion(rsa_key, client_id, aud=CUSTOMER_AUD),
         "X-Gateway-Statement": signer.sign(CUSTOMER, kind="customer"),
         "Cf-Access-Authenticated-User-Email": CUSTOMER},
    ]:
        response = client.get("/mcp", headers=headers)
        assert (response.status_code, response.json()) == (401, UNAUTHORIZED)
    # An allowlisted staff service token with a customer statement beside it stays a service.
    response = client.get("/mcp", headers={
        "Cf-Access-Jwt-Assertion": service_assertion(rsa_key, "machine.access"),
        "X-Gateway-Statement": signer.sign(CUSTOMER, kind="customer")})
    assert response.json() == {"caller": "machine.access", "kind": "service",
                               "customer": False, "via_gateway": False}


def test_a_statement_only_door_refuses_the_customer_application(rsa_key, signer):
    response = TestClient(middleware(rsa_key, signer, customer_aud=True,
                                     statement_only=True)).get(
        "/mcp", headers={"Cf-Access-Jwt-Assertion": assertion(rsa_key, aud=CUSTOMER_AUD)})
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)


# --- settings and a real server ---------------------------------------------------------


def settings(signer, **extra):
    values = dict(cf_access_team_domain=TEAM, cf_access_aud=AUD,
                  gateway_access_client_id=GATEWAY, gateway_statement_keys=signer.keys,
                  gateway_statement_audience=STATEMENT_AUDIENCE)
    values.update(extra)
    return McpBaseSettings(**values)


def test_both_opt_ins_are_off_by_default(signer):
    found = settings(signer)
    assert found.gateway_customer_statements is False
    assert found.cf_access_customer_aud == ""


@pytest.mark.parametrize("bad", [
    {"cf_access_customer_aud": AUD},
    {"cf_access_customer_aud": "two audiences"},
    {"cf_access_customer_aud": CUSTOMER_AUD, "gateway_statement_only": True},
    {"gateway_customer_statements": True, "gateway_access_client_id": "",
     "gateway_statement_keys": {}, "gateway_statement_audience": ""},
])
def test_settings_refuse_a_customer_opt_in_that_cannot_hold(signer, bad):
    with pytest.raises(ValidationError):
        settings(signer, **bad)


def test_the_customer_audience_needs_access_mode():
    with pytest.raises(ValidationError):
        McpBaseSettings(cf_access_customer_aud=CUSTOMER_AUD)


def test_settings_read_both_opt_ins_from_the_environment(signer, monkeypatch):
    monkeypatch.setenv("GATEWAY_CUSTOMER_STATEMENTS", "true")
    monkeypatch.setenv("CF_ACCESS_CUSTOMER_AUD", CUSTOMER_AUD)
    found = settings(signer)
    assert found.gateway_customer_statements is True
    assert found.cf_access_customer_aud == CUSTOMER_AUD
    assert GatewayDoor.from_settings(found).allow_customer is True


@pytest.mark.asyncio
async def test_a_real_server_tells_customer_callers_apart(rsa_key, signer, monkeypatch):
    from fastmcp import Client, FastMCP
    from fastmcp.client.transports import StreamableHttpTransport
    import beta_mcp_core.app as app_module
    from beta_mcp_core.app import build_asgi_app
    from beta_mcp_core.identity import get_caller_identity

    monkeypatch.setattr(app_module, "AccessVerifier",
                        lambda config: verifier(rsa_key, config.audience))
    mcp = FastMCP("customer-test")

    @mcp.tool
    def whoami() -> dict:
        found = get_caller_identity()
        return {"caller": found.caller, "via_gateway": found.via_gateway,
                "client_kind": found.client_kind}

    application = build_asgi_app(mcp, settings=settings(
        signer, gateway_customer_statements=True, cf_access_customer_aud=CUSTOMER_AUD))

    async def sign_each_request(request):
        request.headers["X-Gateway-Statement"] = signer.sign(CUSTOMER, kind="customer")

    def gateway_client(**kwargs):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=application), **kwargs)
        client.event_hooks["request"].append(sign_each_request)
        return client

    def plain_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=application), **kwargs)

    async with application.router.lifespan_context(application):
        async with Client(StreamableHttpTransport(
                "http://test/mcp", httpx_client_factory=gateway_client,
                headers={"Cf-Access-Jwt-Assertion": service_assertion(rsa_key, GATEWAY)})) as c:
            assert (await c.call_tool("whoami")).data == {
                "caller": CUSTOMER, "via_gateway": True, "client_kind": "customer"}
        async with Client(StreamableHttpTransport(
                "http://test/mcp", httpx_client_factory=plain_client,
                headers={"Cf-Access-Jwt-Assertion": assertion(rsa_key, aud=CUSTOMER_AUD)})) as c:
            assert (await c.call_tool("whoami")).data == {
                "caller": CUSTOMER, "via_gateway": False, "client_kind": "customer"}
        async with Client(StreamableHttpTransport(
                "http://test/mcp", httpx_client_factory=plain_client,
                headers={"Cf-Access-Jwt-Assertion": assertion(
                    rsa_key, aud=AUD, email="person@betamobility.io")})) as c:
            assert (await c.call_tool("whoami")).data == {
                "caller": "person@betamobility.io", "via_gateway": False,
                "client_kind": "human"}
