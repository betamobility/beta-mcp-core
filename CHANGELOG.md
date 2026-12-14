# Changelog

## v0.10.0

- Customer callers, off by default. A server that sets neither new setting admits exactly
  what it admitted on v0.9.0.
  - `GATEWAY_CUSTOMER_STATEMENTS=true` admits gateway statements that carry
    `kind: customer`, for an address in any domain. Without it such a statement is
    refused. A statement without a kind keeps the domain rule.
  - `CF_ACCESS_CUSTOMER_AUD` names the customer Access application. A person signed in to
    it is admitted for any address and marked a customer; a service token from it is never
    admitted. Every other audience keeps its rules.
- `sign_statement(..., kind="customer")` signs a customer statement; any other kind is
  refused. `read_statement()` returns a `Statement` with `email` and `kind`;
  `verify_statement()` and `GatewayDoor.email()` still return the email and take
  `allow_customer`. `GatewayDoor` takes `allow_customer` and gains `statement()`. Both
  `read_statement` and `Statement` are exported from `beta_mcp_core`.
- A statement carrying any `kind` claim is now refused unless that kind is `customer` and
  the server opted in. v0.9.0 ignored the claim. No current signer sets it, and the gateway
  must not sign customer statements for any server still on v0.9.0, which would read such a
  statement as an ordinary Beta person when its address is in the allowed domain.
- `AccessIdentity.customer` and `client_kind == "customer"` from `get_caller_identity()`
  tell customer callers apart, so the audit line records them as customers.

## v0.9.0

- `source()` takes two optional dates, `source_updated_at` (when the source itself last
  changed) and `indexed_at` (when a copy was last read into an index). Each is added only
  when given, as an ISO 8601 string or a `datetime` (stored as its ISO string), so existing
  sources and their tests are unchanged.
  `fetched_at` stays required and is the source's retrieval time.
- `wrap(payload, *, sources, reading_notes)` builds an answer for servers whose data was
  written by others: the payload goes under `untrusted_data`, beside a random `event_id`,
  `retrieved_at`, `sources`, `reading_notes` and `_meta`, which repeats the event id and
  each source's dates. A payload key can never replace these. `bind_event_id()` binds one
  id to a tool call so the answer and the audit line share it; `new_event_id`,
  `is_event_id` and `current_event_id` go with it. Event ids are 32 lower-case hex
  characters.
- `stale_data` joins `ERROR_CODES`. `stale_refusal(as_of, *, max_age, what)` returns
  `None` for a date within `max_age` and otherwise the refusal to give instead of the
  figures, with the normalised date in `as_of`. A date without a zone is read as UTC. An
  unreadable date, or one more than five minutes in the future, is refused and never
  repeated in the answer.
- `wrap()` keeps only the keys `source()` writes in each source and checks their dates.
- `assert_valid_envelope` checks wrapped answers: a well-formed `event_id`, an ISO
  `retrieved_at` and ISO source dates. Its `baseline` is compared with the payload under
  `untrusted_data`.
- `AuditMiddleware` in the new `beta_mcp_core.audit` writes one JSON line per tool call to
  stderr with `audit=true`: tool, caller, `via_gateway`, `client_kind`, `event_id`,
  outcome, `error_code` on errors, result size, duration and the arguments as HMAC
  fingerprints. Error messages and results are never logged. `record_call` and
  `record_feedback` write lines directly for servers that audit outside FastMCP.
- New settings: `AUDIT_HMAC_KEY` (the fingerprint key, at least 32 characters; in
  production, or on any Cloud Run service, the middleware refuses to start without it) and
  `clear_text` (per tool, the arguments logged as given; empty by default).
- Inside an audited call, `coded_error` adds the call's `event_id`, so a refusal can be
  reported on. Outside one its answer is unchanged.
- A tool answer FastMCP wraps under `result` (a return type that is not an object) is
  still read for its `error_code`. A failing audit writer is logged and never replaces the
  tool's answer or error.
- `register_feedback_tool(mcp, audit)` adds `report_feedback(event_id, helpful, reason?)`,
  which writes a feedback line keyed by the event id. The reason is cut at 500 characters
  and never repeated back.
- `get_caller_identity()` returns the caller with `via_gateway` and `client_kind`
  (`gateway`, `human`, `service`, `oauth`, `local`). `get_caller()` is unchanged.

## v0.8.0

- The gateway door, in the new `beta_mcp_core.gateway` and inside Access mode. A server
  that names the gateway's Cloudflare Access service token admits that token only with a
  valid statement in `X-Gateway-Statement`, as the person the statement names:
  `get_caller()` returns the lower-cased email, exactly as for a human Access identity.
  The gateway token without a valid statement is answered 401 and is never a service
  caller, even when it is also listed in `CF_ACCESS_SERVICE_TOKENS`. A statement that
  arrives with any other identity is not read.
- Four settings on `McpBaseSettings`, all empty by default:
  `GATEWAY_ACCESS_CLIENT_ID` (the Client ID of the gateway's Access service token),
  `GATEWAY_STATEMENT_KEYS` (a JSON object of `kid` to P-256 public JWK; several keys may
  overlap during rotation), `GATEWAY_STATEMENT_AUDIENCE` (the audience statements must be
  signed for) and `GATEWAY_STATEMENT_ONLY` (admit nothing but the gateway token with a
  statement; the gateway service itself runs so). Naming the token without keys and
  audience, or outside Access mode, makes the settings refuse to load, so the app does not
  start. So does keys and audience without the token in Access mode.
- A statement is an ES256 JWT with header `kid` and claims `email`, `aud`, `iat`, `exp`
  and `jti`. The door accepts at most 120 s between `iat` and `exp`, with 5 s leeway, and
  each `jti` once per process. An expired or already used statement is answered 401 with
  the body `{"error": "statement_stale"}` and the header
  `X-Gateway-Statement-Error: statement_stale`: the signer signs a fresh one and retries
  once. Every other refusal is the usual `{"error": "Unauthorized"}`.
- `verify_statement(statement, *, keys, audience, replay, allowed_domain, now)` is the
  same check as a plain function, with `load_statement_keys` and `ReplayCache`, for a
  server with another credential in front of the statement. `sign_statement` signs for
  Python signers and defaults to 60 s; `public_jwk` gives a key's entry for
  `GATEWAY_STATEMENT_KEYS`.
- `beta_mcp_core.testing.StatementSigner` signs test statements with a throwaway key.
- `AccessIdentity` has a new field, `via_gateway`, false unless the email came from a
  statement.
- With none of the four settings, nothing changes from v0.7.0: no door is installed and
  the existing Access tests pass unchanged.

## v0.7.0

- `ToolAnalyticsMiddleware(call_props=...)` adds props derived from each tool call. The
  callable gets the tool name and the call's arguments and returns a small dict of short
  identifiers, for example `{"source": "ssb"}` for a server that serves several sources.
  It cannot replace the core props. If it raises or returns anything else, the event is
  still sent, without its props. Off by default, so events are unchanged until a server
  opts in, and Mission Control must accept a prop before a server sends it.

## v0.6.1

- Remove an unreachable copy of the old cut loop left after `fit()`'s final return in
  v0.6.0. No behaviour change: the block could never run. Servers on v0.6.0 need not move.

## v0.6.0

- A shared response envelope in `beta_mcp_core.envelope`: `source`, `reading_notes`,
  `truncation`, `coded_error`, `error_code`, `fit`, `estimate_tokens`, the closed
  `ERROR_CODES` list and `MAX_RESPONSE_TOKENS` (20,000). It is additive: servers keep their
  own keys and types, and `error_code` sits beside the existing `error`.
- `stamped_cache`, `StampedCache` and `Stamped` in `beta_mcp_core.cache`: a TTL cache that
  stamps each value with its fetch time, reports hits and misses, copies values in and out,
  and never stores empty or error values. `GcsStore` keeps entries in Cloud Storage behind
  the new `gcs` extra. `ttl_cache` is unchanged.
- `ToolAnalyticsMiddleware(report_cache_and_upstream=True)` adds `cache` and `upstream_band`
  to tool events, from `record_cache` and the new `upstream_timer` in
  `beta_mcp_core.analytics`. Off by default, so events stay `{tool, duration_band}` until a
  server opts in.
- Contract test helpers in `beta_mcp_core.testing`: `assert_valid_envelope` and
  `assert_tool_surface`.

## v0.5.0

- One MCP path for the fleet. `build_asgi_app(..., legacy_paths=["/folio"])` keeps old
  paths working as aliases of `mcp_path` (default `/mcp`), and the trailing-slash form of
  every path is accepted without a redirect. Before this, `/<path>/` answered 307 to an
  `http://` URL behind Cloud Run, which MCP clients cannot follow. Servers that build
  their own app wrap it with `normalize_mcp_paths(app, mcp_path=..., legacy_paths=...)`.
  The rewrite runs outermost, so Access still checks every alias.
- The Beta icon and website in the MCP handshake. `build_asgi_app` sets them where the
  server set none (`branding=False` turns it off); `apply_beta_branding(mcp)` does the
  same for a server that builds its own app.

## v0.4.0

- Widen the FastMCP requirement to `fastmcp>=3.4.11,<5`. No change to the package's own
  code or API: Access mode, Google mode and the ASGI scaffold work unchanged on FastMCP 4.
- The lock resolves fastmcp 4.1.6; CI also runs the full suite on fastmcp 3.4.11 (lower
  bound) and 4.1.2, so both majors stay supported.

## v0.3.0

- Add fail-closed Cloudflare Access middleware with bounded JWKS refresh,
  exact human-domain checks, explicit machine identity allowlist and caller state.
- Configure Access with one audience, mutually exclusive with Google OAuth and
  legacy bearer credentials; Access HTTP is stateless.
- Add a non-root container scaffold without OAuth volumes or signing keys.
- Require fastmcp>=3.4.11,<4. Existing Google mode remains supported.

## v0.2.0

- Lift the `starlette<1` cap: the package now requires `starlette>=1.0.1,<2`. Starlette
  1.0.1 is the first release with the fix for GHSA-86qp-5c8j-p5mr (CVE-2026-48710, missing
  Host header validation).
- Require `fastmcp>=3.4.8,<4` (was `>=3.1`). fastmcp from 3.4.1 needs `starlette>=1.0.1`,
  which the old cap made unreachable, so every server on v0.1.1 was held to fastmcp 3.4.0 or
  lower. GHSA-rww4-4w9c-7733 (CVE-2026-27124, OAuth proxy consent) is fixed from 3.2.0.
- No change to the package's own code or API. A member repo that pins `fastmcp` below 3.4.8
  or `starlette` below 1 must raise its own pin before moving to this tag, and can drop any
  `starlette` override it carried.
- Tests run on fastmcp 3.4.8 and Starlette 1.7.0. Starlette's test client warns that using it
  with `httpx` is deprecated in favour of `httpx2`; the dev dependency is unchanged here.

## v0.1.1

- Allow shared ASGI scaffold consumers to pass through FastMCP `json_response`
  and `stateless_http` options.

## v0.1.0

- Initial shared MCP auth/scaffold package.
