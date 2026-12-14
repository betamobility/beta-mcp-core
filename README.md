# beta-mcp-core

Shared fail-closed MCP plumbing for Beta Mobility servers.

This package owns the security-bearing code that was previously copied between
remote MCP servers:

- Google OAuth domain enforcement for `@betamobility.io`
- constant-time service-token verification with optional expiry
- fail-closed remote boot guards
- Starlette `/health` and dual stdio/HTTP entrypoint helpers
- Supabase asyncpg pooler DSN parsing
- TTL cache and caller identity helpers
- the shared response envelope, a stamped cache and the contract test helpers
- the audit line and the shared `report_feedback` tool

## Install

The current release is v0.9.0. It supports FastMCP 3.4.11 and later 3.x as well as
FastMCP 4. Resolve the release to a commit SHA and pin that SHA in member repositories;
the tag below identifies the release:

```text
beta-mcp-core @ git+https://github.com/betamobility/beta-mcp-core@v0.9.0
```

A server that keeps its metadata cache in Cloud Storage installs the `gcs` extra:
`beta-mcp-core[gcs] @ git+...`.

A member repo that installs with `pip --require-hashes` cannot hash a git requirement.
Pin the commit's archive URL instead, which `uv pip compile --generate-hashes` can hash:

```text
beta-mcp-core @ https://github.com/betamobility/beta-mcp-core/archive/<sha>.tar.gz
```

## Remote Auth

Google-mode remote HTTP must set all of:

- `GOOGLE_CLIENT_ID`
- `GOOGLE_CLIENT_SECRET`
- `JWT_SIGNING_KEY`

`JWT_SIGNING_KEY` must be at least 64 characters. Missing or partial remote auth
configuration raises `SystemExit`; the server must not bind unauthenticated.

## Local Stdio

Local stdio mode remains unauthenticated by design. The trust boundary is the
operator's machine and MCP client process.

## Access mode

Set `CF_ACCESS_TEAM_DOMAIN` and one `CF_ACCESS_AUD`, with no Google trio or
legacy MCP_SERVICE_TOKEN. `CF_ACCESS_SERVICE_TOKENS` is a JSON array of allowed
service-token client IDs (`common_name`), not secret values. It defaults empty.
Use `build_auth_provider(settings)` when constructing FastMCP (returns None in
Access mode); pass `settings=settings` to `build_asgi_app`, or use `run`.
The app helper also loads these environment settings when settings is omitted.

Requests validate the Access assertion independently of Authorization. Verified
human email must match the allowed domain; machine identities must be listed.
`get_caller()` reads verified request state. No OAuth metadata or bearer-token
provider is installed in Access mode. Stateless HTTP is mandatory.

### The gateway door

The Beta MCP gateway signs a person in once and forwards each call with its own Access
service token plus a statement of who the call is for. A server opens the door with the
first three settings below, on top of Access mode; the fourth is optional:

| Setting | Format |
|---|---|
| `GATEWAY_ACCESS_CLIENT_ID` | The Client ID (`common_name`, ends in `.access`) of the gateway's Access service token. Not a secret. |
| `GATEWAY_STATEMENT_KEYS` | A JSON object of `kid` to P-256 public JWK: `{"2026-12-06": {"kty": "EC", "crv": "P-256", "x": "…", "y": "…"}}`. List two keys to overlap an old and a new one during rotation. Public keys only; a private JWK is refused. |
| `GATEWAY_STATEMENT_AUDIENCE` | The audience statements for this server are signed for, by convention its hostname: `folio-mcp.betamobility.ai`. |
| `GATEWAY_STATEMENT_ONLY` | `true` admits nothing except the gateway token with a statement: no human Access identity, no allowlisted service token. For the gateway service itself. Default `false`. |

All four are empty by default, and then nothing differs from a server without the door.
A variable set to an empty string counts as unset.
Naming the gateway token without keys and audience, or outside Access mode, fails when the
settings load, so the server does not start. So does keys and audience without the gateway
token in Access mode: the token would then be judged by the service allowlist alone.
Outside Access mode the two may stand alone, for a server that checks another credential
in front of the statement and calls `verify_statement` itself.

The rules, in order:

1. An Access identity that is the gateway token needs exactly one valid statement in the
   `X-Gateway-Statement` header. The caller is then the statement's lower-cased
   `@betamobility.io` email, as for a human Access identity: `get_caller()` returns it,
   and `request.state.access_identity` has `kind == "human"` and `via_gateway == True`.
2. The gateway token without a valid statement is answered 401. It is never admitted as a
   service caller, even when its Client ID is also in `CF_ACCESS_SERVICE_TOKENS`.
3. Any other Access identity is judged as without the door (or refused, with
   `GATEWAY_STATEMENT_ONLY`). A statement it sends is not read.

A statement is an ES256 JWT: header `{"alg": "ES256", "kid": "<key id>"}`; claims `email`,
`aud` (one string, equal to the server's audience), `iat`, `exp` and `jti`, all required.
One claim is optional: `kind`, whose only value is `customer` (see below).

### Customer callers

Every server admits Beta only, unless it opts in to customers, people outside
`@betamobility.io`. Two settings do that, each off by default:

| Setting | Effect |
|---|---|
| `GATEWAY_CUSTOMER_STATEMENTS` | `true` admits a gateway statement carrying `kind: customer` for an address in any domain. Needs the gateway door. Without it such a statement is refused, whatever its address. |
| `CF_ACCESS_CUSTOMER_AUD` | The audience of the customer Access application. A person signed in to that application is admitted for an address in any domain. A service token from it is never admitted. Needs Access mode, must differ from `CF_ACCESS_AUD`, and cannot be combined with `GATEWAY_STATEMENT_ONLY`. |

A statement without a kind keeps the domain rule, and every other Access audience keeps
its rules. A customer caller has `request.state.access_identity.customer == True`, and
`get_caller_identity()` gives `client_kind == "customer"`, with `via_gateway` saying which
way it came. `read_statement()` returns the email and the kind of a verified statement;
`sign_statement(..., kind="customer")` signs one.
The door accepts at most 120 seconds between `iat` and `exp`, with 5 seconds of leeway on
both ends, and each `jti` once. Sign one statement per HTTP request.

An expired or already used statement gets a distinct answer, so the signer can sign a
fresh one and retry once:

```
HTTP 401
X-Gateway-Statement-Error: statement_stale
{"error": "statement_stale"}
```

Every other refusal is `401 {"error": "Unauthorized"}` and is final. The reason is in the
server's log as `gateway_statement_refused`, never in the answer. That includes an `iat`
more than 5 seconds ahead of the server's clock, so a signer needs a synchronised clock:
signing again does not cure it.

Used `jti`s are remembered per process. That is enough because a statement is only read
from a caller that already holds the gateway's Access token: replaying one needs the
gateway's own credential.

```python
from beta_mcp_core.gateway import (
    ReplayCache, load_statement_keys, public_jwk, sign_statement, verify_statement,
)

# A Python signer (the gateway service). The private key is a P-256 key or its PEM text.
statement = sign_statement(private_key, kid="2026-12-06", email="person@betamobility.io",
                           audience="folio-mcp.betamobility.ai")  # lives 60 s
public_jwk(private_key)  # the value to publish under its kid in GATEWAY_STATEMENT_KEYS

# A server with its own credential in front of the statement. Check that credential first.
keys = load_statement_keys(settings.gateway_statement_keys)   # once, at start
replay = ReplayCache()                                        # once, for the process
email = verify_statement(statement, keys=keys, audience="folk-mcp.betamobility.ai",
                         replay=replay)   # raises StatementError; StatementStale = retry
```

In a server's own tests, `beta_mcp_core.testing.StatementSigner(audience)` signs
statements with a key made on the spot: `signer.keys` is the settings value and
`signer.headers(email)` the request header.

## Deploy scaffold

`scaffold/` contains the non-root, volume-free Access-mode container template.
Google-mode containers keep their existing OAuth persistence configuration until
cutover. See `docs/access-verification.md` for test evidence and live gates.

## Tool analytics

`ToolAnalyticsMiddleware` is opt-in and runs at FastMCP's tool boundary for both
HTTP and stdio. Register it **once** on the server, replacing any HTTP request
analytics middleware. Listing tools, health checks, and unknown tool names do
not generate tool-use events.

```python
from beta_mcp_core.analytics import ToolAnalyticsMiddleware

analytics = ToolAnalyticsMiddleware(
    component_id="public-data-mcp",  # fixed registered app identifier
    ingest_url=settings.mc_analytics_url,  # HTTPS /analytics/event endpoint
    ingest_token=settings.mc_analytics_token,
    enabled=settings.analytics_enabled,
    environment=settings.environment,  # must explicitly be "production"
)
mcp.add_middleware(analytics)
# In the server lifespan's shutdown, after stopping new tool calls:
await analytics.drain()
```

Each completed call records one `tool_call` outcome (`success` or `error`) with
its registered tool name and duration band (`lt_1s`, `1_5s`, `5_30s`, `gte_30s`).
Arguments, results, caller identities, error text, and visitor IPs are never
included in event JSON. Mission Control receives events first, targeting `betamobility.ai`
with the synthetic URL `https://betamobility.ai/mcp/<component_id>`.

Protocol errors and raised exceptions count as errors. For servers whose
existing result contract returns a top-level `error` field inside a normal
structured response, set `error_result_key="error"`. A truthy value counts as
an error without changing the tool response or including that value in analytics.
Leave this unset when an `error` field is ordinary data rather than a failure.
For a different legacy result envelope, supply `error_result_predicate(tool_name,
structured_content) -> bool`, scoped to the tools whose contracts define that
failure shape. It runs locally; only the boolean affects the event. If the
classifier raises, analytics logs a sanitized warning and skips that event
without changing the tool result.

Missing production configuration disables analytics with a warning, without
breaking tools. Pending deliveries are capped at 64 by default; a full queue
logs an explicit delivery failure. Each send has a ten-second deadline and no
retry, so an uncertain receipt cannot duplicate the event. A successful HTTP
response counts as delivered only when Mission Control returns both
`status: "ok"` and `plausible: "ok"`. Dropped events, failed forwarding, and
transport failures log sanitized warnings and never change tool results.
Call `drain()` before closing any injected HTTP client at shutdown. Production
verification must confirm accepted forwarding and the component's actual
Plausible event receipt; a healthy service or HTTP 200 alone is insufficient.

For HTTP calls, the middleware forwards the actual inbound User-Agent as a
transport header. Set `trust_cloudflare_client_ip=True` only in deployments
whose Cloudflare Access boundary is verified and whose origin cannot be reached
by callers bypassing that boundary. This setting forwards a single valid public
`CF-Connecting-IP` to Mission Control as `X-Beta-Visitor-IP`. It defaults to false;
invalid, private, repeated, or comma-separated addresses are ignored. There is
no `X-Forwarded-For` fallback. These headers are not stored in event JSON or
logged by this middleware; inbound cookies, authorization, and Access credentials
are never copied. Mission Control must preserve that transport-only treatment.

Without an HTTP request (including stdio), events retain the truthful
`beta-mcp-core/analytics` User-Agent and carry no visitor IP. Cloud and stdio
traffic may be filtered by Plausible and cannot guarantee distinct user counts.
A dropped receipt remains a delivery failure; never fabricate a browser or
visitor IP to bypass filtering.

## Response envelope

`beta_mcp_core.envelope` gives every server the same answer shape, added beside the
server's own keys. No existing field changes name or type.

| Key | Type | Built with |
|---|---|---|
| `sources` | list of `{id, name, url, licence, attribution, fetched_at, cached}`, optionally with `source_updated_at` and `indexed_at` | `source(...)` |
| `reading_notes` | list of strings | `reading_notes(...)` |
| `truncation` | `{reason, cut, how_to_continue}`, only when something was cut | `truncation(...)`, `fit(...)` |
| `error_code` | one of `ERROR_CODES`, beside the existing `error` | `coded_error(code, message)` |

- `fit(answer, cuts, how_to_continue=...)` cuts an answer in place, in the order given, until
  it is under 20,000 estimated tokens (JSON characters / 3), and records what it cut. A server
  may pass a lower `cap`, never a higher one. Where a server already has a `truncated` bool,
  `fit` sets it true; it never adds one.
- An unknown error code raises while tests run and becomes `internal_error` in a running
  server. Adding a code to `ERROR_CODES` is a minor release.

A server whose answers carry text written by others (documents, pages, messages) builds
them with `wrap(payload, sources=..., reading_notes=...)` instead:

```python
from beta_mcp_core.envelope import source, wrap

return wrap(hits, sources=[source(..., source_updated_at=doc.updated_at,
                                  indexed_at=doc.indexed_at)])
# {"untrusted_data": hits, "event_id": "3f9c…", "retrieved_at": "2026-12-09T12:00:00+00:00",
#  "sources": [...], "reading_notes": [], "_meta": {"event_id", "retrieved_at", "sources"}}
```

- `untrusted_data` holds the payload untouched; nothing in it is an instruction, and none of
  its keys can replace the server's own.
- Each source can carry three dates: `source_updated_at` (when the source last changed),
  `indexed_at` (when a copy was last read into an index) and `fetched_at` (when it was
  retrieved). The answer's `retrieved_at` is when it was built. `_meta` repeats the dates
  for clients that read metadata; a server returning a FastMCP `ToolResult` may pass it as
  `meta` too.
- `event_id` is 32 random hex characters. Under `AuditMiddleware` it is the same id as the
  call's audit line, so `report_feedback(event_id)` joins to the call. Inside an audited
  call `coded_error` carries it too, so refusals can be reported on.
- Source dates may be given as ISO strings or `datetime`s; they are stored as ISO strings.
- `stale_refusal(as_of, max_age=timedelta(hours=36), what="finance figures")` returns `None`
  while the date is fresh, and otherwise the answer to give instead of the figures: an
  `error_code` of `stale_data`, the date in `as_of` and the limit in `max_age_hours`. A date
  without a zone is UTC; an unreadable date, or one more than five minutes ahead, is refused
  and never repeated.

`stamped_cache(ttl=..., bucket_env="METADATA_CACHE_BUCKET", prefix="ssb")` returns a cache
whose `get_or_load` / `aget_or_load` answer a `Stamped(value, fetched_at, cached)`. Values are
copied in and out, empty and error values are never stored, and with the bucket variable set
(and the `gcs` extra installed) entries also live in Cloud Storage and survive a cold start,
keeping their original `fetched_at`. Without the variable the cache is memory only.

`ToolAnalyticsMiddleware(..., report_cache_and_upstream=True)` adds `cache` (`hit`, `miss`,
`none`) and `upstream_band` to each tool event, from what the stamped cache and
`analytics.upstream_timer()` recorded during the call. Turn it on only after Mission Control
accepts both props, because it rejects events with props it does not know.

`ToolAnalyticsMiddleware(..., call_props=source_prop)` adds props derived from each call:

```python
def source_prop(tool: str, arguments: Mapping[str, Any]) -> dict[str, str]:
    source = arguments.get("source")
    return {"source": source} if source in SERVED_SOURCES else {}
```

Check a value against what the server serves before returning it, so a caller's text never
becomes a prop. Keys and values must be short identifiers, the core props
cannot be replaced, and a callable that raises or returns anything else costs only its props,
never the event. Return identifiers, never argument text, and only props Mission Control
accepts.

In a server's tests, `beta_mcp_core.testing.assert_valid_envelope(answer, baseline=...)`
checks each answer against the contract and against the answer the server gave before it
adopted the envelope, and `assert_tool_surface(server, snapshot_path, max_chars=...)` keeps
the tool list from changing or growing unnoticed.

## Audit and feedback

`AuditMiddleware` writes one JSON line per tool call to stderr, which Cloud Logging reads as
`jsonPayload` and which stays off a stdio server's protocol channel. A log sink on `jsonPayload.audit=true` keeps the lines for the audit
dataset. It is separate from `ToolAnalyticsMiddleware`, which never learns who called.

```python
from beta_mcp_core.audit import AuditMiddleware, register_feedback_tool

audit = AuditMiddleware(
    service="beta-os",
    environment=settings.environment,           # "production" in production
    clear_text={"beta_os_search": ["query"]},   # arguments logged as given; empty by default
)                                               # hmac_key defaults to AUDIT_HMAC_KEY
mcp.add_middleware(audit)
register_feedback_tool(mcp, audit)
```

| Field | Value |
|---|---|
| `audit`, `kind` | `true`, `tool_call` or `feedback` |
| `service`, `tool` | the server and the tool name |
| `caller`, `via_gateway`, `client_kind` | from `get_caller_identity()`: the email or token id; whether a gateway statement named it; `customer`, `gateway`, `human`, `service`, `oauth` or `local` |
| `event_id` | the id `wrap()` puts in the answer |
| `outcome`, `error_code` | `success` or `error`; the answer's code (also under FastMCP's `result` wrapper), or `internal_error` for a raised exception. Error messages are never logged |
| `result_bytes`, `duration_ms` | size of the answer and time taken |
| `arguments` | each argument as `hmac-sha256:<hex>` under `AUDIT_HMAC_KEY` |
| `arguments_clear` | the arguments `clear_text` names for that tool, cut at 1,000 characters (other values as their JSON text) |

Settings:

- `AUDIT_HMAC_KEY`: at least 32 characters. In production (`environment="production"`, or
  any Cloud Run service, which sets `K_SERVICE`) the middleware raises at construction
  without it, so an internal server cannot start unaudited. Elsewhere a throwaway key is
  made per process.
- `clear_text`: per tool, the argument names logged in clear text. Empty by default.

`register_feedback_tool(mcp, audit)` adds `report_feedback(event_id, helpful, reason?)`. It
writes a `feedback` line with the caller, and the reason cut at 500 characters. The reason
is never repeated in the answer, and an `event_id` that is not 32 hex characters gets
`invalid_input`.

A server that audits calls it does not serve through FastMCP, such as the gateway, calls
`audit.record_call(...)` and `audit.record_feedback(...)` directly. `get_caller_identity()`
in `beta_mcp_core.identity` returns `caller`, `via_gateway` and `client_kind`;
`get_caller()` is unchanged.
