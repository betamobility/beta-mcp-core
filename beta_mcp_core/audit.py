"""One audit line per tool call, and the shared ``report_feedback`` tool.

Audit is separate from analytics on purpose. Analytics reaches Plausible and must never know
who called; the audit line names the caller and goes only to the service's own log, where a
log sink copies lines with ``audit=true`` into an admin-only store.

Each line is one JSON object on stderr, the shape Cloud Logging reads as ``jsonPayload``,
whatever log formatter the server uses. Stderr keeps the lines off a stdio server's protocol
channel. Arguments are HMAC fingerprints under
``AUDIT_HMAC_KEY``, so equal arguments can be matched without being readable. A per-tool
``clear_text`` setting names arguments logged as given; it is empty by default. Error
messages and results are never logged, only an error code and the result's size.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from fastmcp.server.middleware import Middleware

from beta_mcp_core.envelope import (
    ERROR_CODES,
    bind_event_id,
    coded_error,
    is_event_id,
)
from beta_mcp_core.envelope import error_code as closed_error_code
from beta_mcp_core.identity import get_caller_identity

logger = logging.getLogger(__name__)

MIN_KEY_LENGTH = 32
MAX_REASON_CHARS = 500
MAX_CLEAR_TEXT_CHARS = 1_000
_SERVICE = re.compile(r"[A-Za-z0-9_-]{1,120}\Z")
_MAX_TOOL_NAME = 128

Writer = Callable[[dict[str, Any]], None]
_stderr_lock = threading.Lock()


def _write_stderr(line: dict[str, Any]) -> None:
    text = json.dumps(line, ensure_ascii=False, separators=(",", ":"), default=str)
    with _stderr_lock:
        sys.stderr.write(text + "\n")
        sys.stderr.flush()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _on_cloud_run() -> bool:
    return bool(os.environ.get("K_SERVICE"))


def _in_production(environment: str) -> bool:
    return environment == "production" or _on_cloud_run()


def _result_bytes(result: Any) -> int:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return len(json.dumps(structured, ensure_ascii=False, default=str).encode())
    total = 0
    for block in getattr(result, "content", None) or ():
        text = getattr(block, "text", None)
        if isinstance(text, str):
            total += len(text.encode())
    return total


def _error_code(result: Any) -> str | None:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, Mapping) and set(structured) == {"result"}:
        # FastMCP puts the answer of a tool whose return type is not an object under "result".
        structured = structured["result"]
    if isinstance(structured, Mapping) and structured.get("error_code") in ERROR_CODES:
        return structured["error_code"]
    if getattr(result, "is_error", False) or getattr(result, "isError", False):
        return "internal_error"
    return None


class AuditMiddleware(Middleware):
    """Write one audit line for every tool call the server serves.

    Register once on the FastMCP instance, beside any analytics middleware. The line holds
    the tool, the caller from ``get_caller_identity()`` (``caller``, ``via_gateway``,
    ``client_kind``), the call's ``event_id`` (the same id ``wrap()`` puts in the answer),
    ``outcome`` (``success`` or ``error``), ``error_code`` on errors, ``result_bytes``,
    ``duration_ms`` and the arguments as fingerprints.

    ``hmac_key`` defaults to ``AUDIT_HMAC_KEY``. In production, meaning
    ``environment="production"`` or any Cloud Run service, a missing key or one shorter
    than 32 characters stops the server from starting, so an internal server cannot deploy
    unaudited. Elsewhere a throwaway key is made per process.

    ``clear_text`` maps a tool name to the arguments logged as given, for example
    ``{"beta_os_search": ["query"]}``. Values are cut at 1,000 characters; a value that is
    not a string is logged as its JSON text.

    ``record_call`` and ``record_feedback`` write lines directly, for a server such as the
    gateway that audits calls it does not serve through this middleware.
    """

    def __init__(
        self,
        *,
        service: str,
        hmac_key: str | None = None,
        environment: str = "development",
        clear_text: Mapping[str, Iterable[str]] | None = None,
        writer: Writer | None = None,
    ) -> None:
        if not _SERVICE.fullmatch(service):
            raise ValueError("service must be a short identifier")
        key = hmac_key if hmac_key is not None else os.environ.get("AUDIT_HMAC_KEY", "")
        if _in_production(environment):
            if len(key) < MIN_KEY_LENGTH:
                raise RuntimeError(
                    f"AUDIT_HMAC_KEY of at least {MIN_KEY_LENGTH} characters is required in "
                    "production; refusing to start unaudited"
                )
        elif not key:
            key = secrets.token_hex(32)
        self._service = service
        self._key = key.encode()
        self._clear_text = {tool: frozenset(names) for tool, names in (clear_text or {}).items()}
        self._write = writer or _write_stderr

    def fingerprint(self, value: Any) -> str:
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                          default=str)
        return "hmac-sha256:" + hmac.digest(self._key, text.encode(), hashlib.sha256).hex()

    def _arguments(
        self, tool: str, arguments: Mapping[str, Any] | None,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        clear_names = self._clear_text.get(tool, frozenset())
        hashed: dict[str, str] = {}
        clear: dict[str, Any] = {}
        for name, value in (arguments or {}).items():
            if name in clear_names:
                text = value if isinstance(value, str) else json.dumps(
                    value, ensure_ascii=False, default=str)
                clear[name] = text[:MAX_CLEAR_TEXT_CHARS]
            else:
                hashed[name] = self.fingerprint(value)
        return hashed, clear

    def record_call(
        self,
        *,
        tool: str,
        caller: str,
        via_gateway: bool,
        client_kind: str,
        event_id: str,
        outcome: str,
        error_code: str | None = None,
        result_bytes: int = 0,
        duration_ms: int = 0,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write one ``tool_call`` line and return it. ``error_code`` outside
        ``ERROR_CODES`` is written as ``internal_error``."""
        tool = tool[:_MAX_TOOL_NAME]
        hashed, clear = self._arguments(tool, arguments)
        line: dict[str, Any] = {
            "audit": True,
            "kind": "tool_call",
            "severity": "INFO",
            "message": f"audit tool_call {tool}",
            "time": _now(),
            "service": self._service,
            "tool": tool,
            "caller": caller,
            "via_gateway": bool(via_gateway),
            "client_kind": client_kind,
            "event_id": event_id,
            "outcome": outcome,
            "result_bytes": int(result_bytes),
            "duration_ms": int(duration_ms),
            "arguments": hashed,
            "arguments_clear": clear,
        }
        if error_code is not None:
            line["error_code"] = closed_error_code(error_code)
        self._write(line)
        return line

    def record_feedback(
        self,
        *,
        event_id: str,
        helpful: bool,
        reason: str | None,
        caller: str,
        via_gateway: bool,
        client_kind: str,
    ) -> dict[str, Any]:
        """Write one ``feedback`` line keyed by ``event_id`` and return it. The reason is
        cut at 500 characters."""
        line = {
            "audit": True,
            "kind": "feedback",
            "severity": "INFO",
            "message": "audit feedback",
            "time": _now(),
            "service": self._service,
            "event_id": event_id,
            "helpful": bool(helpful),
            "reason": reason[:MAX_REASON_CHARS] if reason else None,
            "caller": caller,
            "via_gateway": bool(via_gateway),
            "client_kind": client_kind,
        }
        self._write(line)
        return line

    async def on_call_tool(self, context, call_next):
        name = str(context.message.name)
        arguments = context.message.arguments
        identity = get_caller_identity()
        with bind_event_id() as event_id:
            started = time.monotonic()
            result = None
            error_code: str | None = "internal_error"
            try:
                result = await call_next(context)
                error_code = _error_code(result)
                return result
            finally:
                try:
                    self.record_call(
                        tool=name,
                        caller=identity.caller,
                        via_gateway=identity.via_gateway,
                        client_kind=identity.client_kind,
                        event_id=event_id,
                        outcome="success" if error_code is None else "error",
                        error_code=error_code,
                        result_bytes=_result_bytes(result) if result is not None else 0,
                        duration_ms=round((time.monotonic() - started) * 1000),
                        arguments=arguments,
                    )
                except Exception:
                    # The answer, or the tool's own error, must reach the caller.
                    logger.exception("audit line could not be written for %s", name)


def register_feedback_tool(mcp: Any, audit: AuditMiddleware) -> None:
    """Add ``report_feedback(event_id, helpful, reason?)`` to ``mcp``. Each call writes a
    feedback line through ``audit`` for the answer that carried ``event_id``. The reason is
    never repeated back."""

    @mcp.tool(name="report_feedback")
    def report_feedback(event_id: str, helpful: bool, reason: str | None = None) -> dict:
        """Tell Beta whether an answer helped. event_id is the event_id of that answer;
        reason is optional, up to 500 characters."""
        if not is_event_id(event_id):
            return coded_error("invalid_input",
                               "event_id must be the event_id of an earlier answer.")
        identity = get_caller_identity()
        audit.record_feedback(
            event_id=event_id, helpful=helpful, reason=reason, caller=identity.caller,
            via_gateway=identity.via_gateway, client_kind=identity.client_kind,
        )
        return {"recorded": True, "event_id": event_id}
