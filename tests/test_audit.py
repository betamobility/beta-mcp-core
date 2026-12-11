from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest
from fastmcp import Client, FastMCP

from beta_mcp_core.analytics import ToolAnalyticsMiddleware
from beta_mcp_core.audit import AuditMiddleware, register_feedback_tool
from beta_mcp_core.envelope import coded_error, is_event_id, wrap

KEY = "k" * 40
QUERY = "anbud Ruter bysykkel 2027"


def audited(*, clear_text=None, **kwargs):
    lines: list[dict] = []
    audit = AuditMiddleware(service="test-mcp", hmac_key=KEY, clear_text=clear_text or {},
                            writer=lines.append, **kwargs)
    server = FastMCP("test", middleware=[audit])

    @server.tool
    def search(query: str, limit: int = 5) -> dict:
        return wrap([{"title": "Tilbud"}])

    @server.tool
    def lookup(query: str) -> dict:
        return {"hits": []}

    @server.tool
    def boom(query: str) -> str:
        raise RuntimeError("upstream said: password=hunter2")

    @server.tool
    def refuse(query: str) -> dict:
        return coded_error("not_found", "no such document: secret-title.docx")

    register_feedback_tool(server, audit)
    return server, lines


def fingerprint(value) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "hmac-sha256:" + hmac.new(KEY.encode(), text.encode(), hashlib.sha256).hexdigest()


async def test_a_call_writes_one_line_with_hashed_arguments():
    server, lines = audited()
    async with Client(server) as client:
        result = await client.call_tool("search", {"query": QUERY, "limit": 3})
    assert len(lines) == 1
    line = lines[0]
    assert line["audit"] is True
    assert line["kind"] == "tool_call"
    assert line["service"] == "test-mcp"
    assert line["tool"] == "search"
    assert line["outcome"] == "success"
    assert line["caller"].startswith("local:")
    assert line["via_gateway"] is False
    assert line["client_kind"] == "local"
    assert line["arguments"] == {"query": fingerprint(QUERY), "limit": fingerprint(3)}
    assert line["arguments_clear"] == {}
    assert QUERY not in json.dumps(line)
    assert line["result_bytes"] > 0
    assert isinstance(line["duration_ms"], int)
    # The answer and the audit line carry the same event id.
    assert line["event_id"] == result.structured_content["event_id"]
    assert is_event_id(line["event_id"])


async def test_a_query_named_for_clear_text_is_logged_only_for_that_tool():
    server, lines = audited(clear_text={"search": ["query"]})
    async with Client(server) as client:
        await client.call_tool("search", {"query": QUERY, "limit": 3})
        await client.call_tool("lookup", {"query": QUERY})
    search, lookup = lines
    assert search["arguments_clear"] == {"query": QUERY}
    assert search["arguments"] == {"limit": fingerprint(3)}
    assert lookup["arguments_clear"] == {}
    assert lookup["arguments"] == {"query": fingerprint(QUERY)}


async def test_a_raising_tool_logs_an_error_code_and_no_message():
    server, lines = audited()
    async with Client(server) as client:
        await client.call_tool("boom", {"query": "x"}, raise_on_error=False)
    (line,) = lines
    assert line["outcome"] == "error"
    assert line["error_code"] == "internal_error"
    assert "hunter2" not in json.dumps(line)
    assert "upstream said" not in json.dumps(line)


async def test_a_coded_error_answer_logs_its_code_and_no_message():
    server, lines = audited()
    async with Client(server) as client:
        await client.call_tool("refuse", {"query": "x"})
    (line,) = lines
    assert (line["outcome"], line["error_code"]) == ("error", "not_found")
    assert "secret-title" not in json.dumps(line)


@pytest.mark.parametrize("environment", ["production", "development"])
def test_production_without_a_key_refuses_to_start(monkeypatch, environment):
    monkeypatch.delenv("AUDIT_HMAC_KEY", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    if environment == "development":
        # Cloud Run sets K_SERVICE, so a server mislabelled as development still refuses.
        monkeypatch.setenv("K_SERVICE", "beta-os")
    with pytest.raises(RuntimeError, match="AUDIT_HMAC_KEY"):
        AuditMiddleware(service="test-mcp", environment=environment)


def test_production_refuses_a_short_key(monkeypatch):
    with pytest.raises(RuntimeError, match="AUDIT_HMAC_KEY"):
        AuditMiddleware(service="test-mcp", environment="production", hmac_key="short")


def test_production_reads_the_key_from_the_environment(monkeypatch):
    monkeypatch.setenv("AUDIT_HMAC_KEY", KEY)
    AuditMiddleware(service="test-mcp", environment="production")


def test_development_without_a_key_starts_with_a_throwaway_key(monkeypatch):
    monkeypatch.delenv("AUDIT_HMAC_KEY", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    lines: list[dict] = []
    audit = AuditMiddleware(service="test-mcp", writer=lines.append)
    audit.record_call(tool="t", caller="c", via_gateway=False, client_kind="local",
                      event_id="0" * 32, outcome="success", arguments={"query": QUERY})
    assert QUERY not in json.dumps(lines[0])


async def test_report_feedback_logs_a_feedback_line_and_does_not_echo_the_reason():
    server, lines = audited()
    async with Client(server) as client:
        answer = (await client.call_tool("search", {"query": "x"})).structured_content
        reply = await client.call_tool("report_feedback", {
            "event_id": answer["event_id"], "helpful": False, "reason": "r" * 900})
    feedback = [line for line in lines if line["kind"] == "feedback"]
    assert len(feedback) == 1
    assert feedback[0]["event_id"] == answer["event_id"]
    assert feedback[0]["helpful"] is False
    assert feedback[0]["reason"] == "r" * 500
    assert feedback[0]["audit"] is True
    assert "rrrr" not in json.dumps(reply.structured_content)
    assert reply.structured_content["recorded"] is True


async def test_report_feedback_refuses_a_malformed_event_id():
    server, lines = audited()
    async with Client(server) as client:
        reply = await client.call_tool("report_feedback", {"event_id": "nope", "helpful": True})
    assert reply.structured_content["error_code"] == "invalid_input"
    assert [line for line in lines if line["kind"] == "feedback"] == []


async def test_analytics_alongside_audit_carries_no_caller():
    sent = []

    def receive(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "ok", "plausible": "ok"})

    sender = httpx.AsyncClient(transport=httpx.MockTransport(receive))
    analytics = ToolAnalyticsMiddleware(
        component_id="test-mcp", ingest_url="https://mc.example/analytics/event",
        ingest_token="t", enabled=True, environment="production", client=sender)
    server, lines = audited()
    server.add_middleware(analytics)
    async with sender, Client(server) as client:
        await client.call_tool("search", {"query": QUERY})
        await analytics.drain()
    assert len(sent) == 1 and len(lines) == 1
    text = json.dumps(sent[0])
    for value in (lines[0]["caller"], lines[0]["event_id"], QUERY, "caller", "via_gateway"):
        assert value not in text


async def test_a_gateway_statement_names_the_caller(keys, monkeypatch):
    from fastmcp.client.transports import StreamableHttpTransport
    from test_access import AUD, STATEMENT_AUDIENCE, gateway_assertion, gateway_settings, verifier

    import beta_mcp_core.app as app_module
    from beta_mcp_core.app import build_asgi_app
    from beta_mcp_core.testing import StatementSigner

    signer = StatementSigner(STATEMENT_AUDIENCE)
    monkeypatch.setattr(app_module, "AccessVerifier", lambda config: verifier(keys))
    server, lines = audited()
    application = build_asgi_app(server, settings=gateway_settings(signer))

    async def sign_each_request(request):
        request.headers["X-Gateway-Statement"] = signer.sign("Partner@BetaMobility.io")

    def factory(**kwargs):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=application), **kwargs)
        client.event_hooks["request"].append(sign_each_request)
        return client

    headers = {"Cf-Access-Jwt-Assertion": gateway_assertion(keys[0])}
    assert AUD
    async with application.router.lifespan_context(application):
        async with Client(StreamableHttpTransport("http://test/mcp", headers=headers,
                                                  httpx_client_factory=factory)) as client:
            await client.call_tool("search", {"query": "x"})
    (line,) = [line for line in lines if line["tool"] == "search"]
    assert line["caller"] == "partner@betamobility.io"
    assert line["via_gateway"] is True
    assert line["client_kind"] == "gateway"


@pytest.fixture
def keys():
    from cryptography.hazmat.primitives.asymmetric import rsa
    return [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]


async def test_a_coded_error_from_a_result_wrapped_tool_is_an_error():
    lines: list[dict] = []
    audit = AuditMiddleware(service="test-mcp", hmac_key=KEY, writer=lines.append)
    server = FastMCP("test", middleware=[audit])

    @server.tool
    def maybe(query: str) -> dict | None:
        return coded_error("not_found", "nothing")

    async with Client(server) as client:
        await client.call_tool("maybe", {"query": "x"})
    assert (lines[0]["outcome"], lines[0]["error_code"]) == ("error", "not_found")


async def test_a_refusal_carries_the_calls_event_id():
    server, lines = audited()
    async with Client(server) as client:
        reply = await client.call_tool("refuse", {"query": "x"})
    assert reply.structured_content["event_id"] == lines[0]["event_id"]


def test_coded_error_outside_a_call_has_no_event_id():
    assert "event_id" not in coded_error("not_found", "x")


async def test_clear_text_is_cut_and_non_strings_are_logged_as_json():
    server, lines = audited(clear_text={"search": ["query", "limit"]})
    async with Client(server) as client:
        await client.call_tool("search", {"query": "q" * 5_000, "limit": 7})
    assert lines[0]["arguments_clear"] == {"query": "q" * 1_000, "limit": "7"}


async def test_a_failing_writer_does_not_replace_the_answer(caplog):
    def broken(line):
        raise OSError("pipe closed")

    audit = AuditMiddleware(service="test-mcp", hmac_key=KEY, writer=broken)
    server = FastMCP("test", middleware=[audit])

    @server.tool
    def ok() -> dict:
        return {"fine": True}

    async with Client(server) as client:
        reply = await client.call_tool("ok", {})
    assert reply.structured_content == {"fine": True}
    assert "audit line could not be written" in caplog.text
