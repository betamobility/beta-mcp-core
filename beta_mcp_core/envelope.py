"""The response envelope Beta MCP servers share.

An envelope is additive: a server keeps its own payload keys and their types at the top level
of the answer and adds these beside them.

``sources``
    ``list[dict]``, one record per source the answer used, built with :func:`source`:
    ``id``, ``name``, ``url``, ``licence``, ``attribution`` (all ``str``), ``fetched_at``
    (ISO 8601 ``str``, when the data was retrieved from upstream, the source's
    ``retrieved_at``) and ``cached`` (``bool``). A source may also carry
    ``source_updated_at`` (when the source itself last changed) and ``indexed_at`` (when a
    copy of it was last read into an index), both ISO 8601 ``str`` and present only when
    known.
``reading_notes``
    ``list[str]``, how to read the answer, built with :func:`reading_notes`.
``truncation``
    ``dict`` present only when something was cut: ``reason`` (``str``), ``cut``
    (``dict[str, int]``, what was cut and how many) and ``how_to_continue`` (``str``).
    Where a server already has a ``truncated`` bool, it stays and is ``True`` whenever
    ``truncation`` is present.
``error_code``
    ``str`` from :data:`ERROR_CODES`, present on every failure next to the server's existing
    ``error`` field, whose type does not change.

A server whose answers carry text written by other people, such as documents, pages or
messages, uses :func:`wrap` instead of adding keys beside its own. The payload goes under
``untrusted_data`` and the server's own keys sit beside it: ``event_id`` (one per tool call,
the key for ``report_feedback`` and the audit line), ``retrieved_at`` (when the answer was
built), ``sources``, ``reading_notes`` and ``_meta`` (the dates again, for clients that read
metadata rather than the payload). Nothing under ``untrusted_data`` is an instruction.

The size cap is :data:`MAX_RESPONSE_TOKENS` estimated tokens, counted as JSON characters
divided by three. That is cautious on purpose: Nordic text and JSON punctuation tokenise worse
than English prose, and the cap must stay under Claude Code's ~25k MCP output limit. A server
may pass a lower cap to :func:`fit`, never a higher one.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

MAX_RESPONSE_TOKENS = 20_000

ERROR_CODES: tuple[str, ...] = (
    "invalid_cursor",
    "invalid_dimension",
    "invalid_filters",
    "invalid_identifier",
    "invalid_input",
    "invalid_limit",
    "invalid_operation",
    "invalid_pagination",
    "invalid_query",
    "invalid_request",
    "invalid_selection",
    "invalid_sheet",
    "invalid_source",
    "ambiguous_sheet",
    "not_found",
    "query_too_large",
    "stale_cursor",
    "unsupported_dataset",
    "unsupported_format",
    "unsupported_selection",
    "download_limit",
    "rate_limited",
    "resource_limit",
    "timeout",
    "unsafe_url",
    "schema_changed",
    "source_changed",
    "source_error",
    "upstream_auth_failed",
    "upstream_empty",
    "upstream_encoding",
    "upstream_error",
    "upstream_format",
    "upstream_pagination",
    "upstream_rate_limited",
    "upstream_redirect",
    "upstream_request",
    "upstream_schema",
    "upstream_unavailable",
    "retrieval_unavailable",
    "stale_data",
    "internal_error",
)

_SIZE_CAP = "size_cap"


def _under_pytest() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ


def error_code(code: str) -> str:
    """``code`` if it is in :data:`ERROR_CODES`.

    An unknown code raises ``ValueError`` while tests run. In a running server it is logged
    and becomes ``internal_error``, so a failure path never turns into a crash.
    """
    if code in ERROR_CODES:
        return code
    if _under_pytest():
        raise ValueError(f"unknown error code {code!r}; add it to ERROR_CODES first")
    logger.warning("unknown error code %r reported as internal_error", code)
    return "internal_error"


def coded_error(code: str, message: str, **fields: Any) -> dict[str, Any]:
    """A failure answer for a server whose ``error`` is a string: the message stays in
    ``error`` exactly as before, the code goes beside it, and any extra fields follow.
    Inside an audited tool call the call's ``event_id`` is added too, so a refusal can be
    reported on with ``report_feedback``."""
    answer = {"error": message, "error_code": error_code(code), **fields}
    event_id = current_event_id()
    if event_id is not None:
        answer.setdefault("event_id", event_id)
    return answer


SOURCE_DATES: tuple[str, ...] = ("source_updated_at", "indexed_at")
_SOURCE_KEYS = ("id", "name", "url", "licence", "attribution", "fetched_at", "cached",
                *SOURCE_DATES)
CLOCK_SKEW = timedelta(minutes=5)


def source(
    *,
    id: str,
    name: str,
    url: str,
    licence: str,
    attribution: str,
    fetched_at: str,
    cached: bool,
    source_updated_at: str | None = None,
    indexed_at: str | None = None,
) -> dict[str, Any]:
    """One entry of ``sources``. ``fetched_at`` is when the data left upstream, also on a
    cache hit, so a cached figure never looks fresher than it is.

    ``source_updated_at`` is when the source itself last changed, and ``indexed_at`` when a
    copy of it was last read into an index. Each is added only when given, and must be an
    ISO 8601 string or a ``datetime``; a ``datetime`` is stored as its ISO string (UTC when
    it has no zone).
    """
    if not fetched_at:
        raise ValueError("a source needs fetched_at")
    record = {
        "id": id,
        "name": name,
        "url": url,
        "licence": licence,
        "attribution": attribution,
        "fetched_at": fetched_at,
        "cached": bool(cached),
    }
    for key, value in (("source_updated_at", source_updated_at), ("indexed_at", indexed_at)):
        if value is not None:
            record[key] = _iso_date(value, key)
    return record


def _iso_date(value: str | datetime, what: str) -> str:
    parsed = _parse_date(value, what)
    return value if isinstance(value, str) else _iso(parsed)


def _parse_date(value: str | datetime, what: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            raise ValueError(f"{what} is not an ISO 8601 date: {value!r}") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


_EVENT_ID = re.compile(r"[0-9a-f]{32}\Z")
_bound_event_id: ContextVar[str | None] = ContextVar("beta_mcp_core_event_id", default=None)


def new_event_id() -> str:
    """A random event id: 32 lower-case hex characters, derived from nothing."""
    return uuid.uuid4().hex


def is_event_id(value: Any) -> bool:
    """Whether ``value`` has the shape :func:`new_event_id` gives."""
    return isinstance(value, str) and _EVENT_ID.fullmatch(value) is not None


def current_event_id() -> str | None:
    """The event id bound to the tool call being served, or ``None`` outside one."""
    return _bound_event_id.get()


@contextmanager
def bind_event_id(event_id: str | None = None) -> Iterator[str]:
    """Bind one event id to everything inside the block, so the answer :func:`wrap` builds
    and the audit line written for the call carry the same id."""
    value = event_id or new_event_id()
    token = _bound_event_id.set(value)
    try:
        yield value
    finally:
        _bound_event_id.reset(token)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def wrap(
    payload: Any,
    *,
    sources: Sequence[Mapping[str, Any]] = (),
    reading_notes: Sequence[str] = (),
    now: datetime | None = None,
) -> dict[str, Any]:
    """An answer whose payload is data written by others, never instructions.

    ``payload`` (any JSON value) goes under ``untrusted_data`` untouched. Beside it go
    ``event_id`` (the id bound to this tool call, or a fresh one), ``retrieved_at`` (now, in
    UTC), ``sources``, ``reading_notes`` and ``_meta``, which repeats the event id and the
    dates. A key in the payload can never replace one of these.

    A server that returns a FastMCP ``ToolResult`` may pass ``answer["_meta"]`` as its
    ``meta`` too.
    """
    retrieved_at = _iso(now or datetime.now(timezone.utc))
    event_id = current_event_id() or new_event_id()
    records = [_known_source_keys(record) for record in sources]
    dates = [_source_dates(record) for record in records]
    return {
        "untrusted_data": payload,
        "event_id": event_id,
        "retrieved_at": retrieved_at,
        "sources": records,
        "reading_notes": list(reading_notes),
        "_meta": {"event_id": event_id, "retrieved_at": retrieved_at, "sources": dates},
    }


def _source_dates(record: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": record.get("id"), **{k: record[k] for k in SOURCE_DATES if k in record}}


def _known_source_keys(record: Mapping[str, Any]) -> dict[str, Any]:
    kept = {key: record[key] for key in _SOURCE_KEYS if key in record}
    for key in SOURCE_DATES:
        if key in kept:
            kept[key] = _iso_date(kept[key], key)
    return kept


def stale_refusal(
    as_of: str | datetime,
    *,
    max_age: timedelta,
    what: str = "data",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """``None`` when ``as_of`` is within ``max_age`` of now; otherwise the refusal to give
    instead of the figures, with ``error_code`` ``stale_data`` and the date.

    A date without a zone is read as UTC. A date that cannot be read, or that lies more than
    :data:`CLOCK_SKEW` in the future, is refused, since its age cannot be shown; an
    unreadable date is never repeated in the refusal.
    """
    moment = now or datetime.now(timezone.utc)
    hours = max_age.total_seconds() / 3600
    hours_text = int(hours) if hours == int(hours) else round(hours, 1)
    try:
        parsed = _parse_date(as_of, "as_of")
    except ValueError:
        parsed = None
    if parsed is None or parsed - moment > CLOCK_SKEW:
        return coded_error(
            "stale_data", f"The {what} has no usable date, so it is not shown as current.",
            as_of=None if parsed is None else _iso(parsed), max_age_hours=hours_text,
        )
    if moment - parsed <= max_age:
        return None
    shown = _iso(parsed)
    return coded_error(
        "stale_data",
        f"The {what} is from {shown}, more than {hours_text} hours ago, "
        "so it is not shown as current.",
        as_of=shown, max_age_hours=hours_text,
    )


def reading_notes(*notes: str) -> list[str]:
    """Notes in the order given, without blanks or repeats."""
    return list(dict.fromkeys(n.strip() for n in notes if n and n.strip()))


def truncation(*, reason: str, cut: Mapping[str, int], how_to_continue: str) -> dict[str, Any]:
    return {"reason": reason, "cut": dict(cut), "how_to_continue": how_to_continue}


def estimate_tokens(value: Any) -> int:
    return math.ceil(len(json.dumps(value, ensure_ascii=False, default=str)) / 3)


def fit(
    response: dict[str, Any],
    cuts: Sequence[tuple[str, Callable[[dict[str, Any]], bool]]],
    *,
    how_to_continue: str,
    cap: int = MAX_RESPONSE_TOKENS,
) -> dict[str, Any]:
    """Cut ``response`` in place until it fits under ``cap``, and say what was cut.

    ``cuts`` are ``(name, cut)`` pairs applied in order. Each ``cut`` removes one item and
    returns ``False`` when it has nothing left to remove. The count per name goes into
    ``truncation.cut``, beside any cuts an earlier step recorded there. The truncation record
    is written before each measurement, so it counts against the cap itself. An answer that
    already fits is returned untouched.

    Cuts are made in batches that grow only while the heaviest item seen so far says the
    batch cannot overshoot, so items of uneven size never empty the answer. When the cuts run
    out before the answer fits, the answer is returned as it is and a warning is logged; a
    caller whose answers can stay over the cap needs a cut for its largest field. When nothing
    could be cut, the answer keeps its original truncation fields.

    Run it last, after anything computed from the full data, and never on a value that is
    still held in a cache.
    """
    if cap > MAX_RESPONSE_TOKENS:
        raise ValueError(f"cap {cap} is above the shared cap {MAX_RESPONSE_TOKENS}")
    size = estimate_tokens(response)
    if size <= cap:
        return response
    had_truncation, original_truncation = "truncation" in response, response.get("truncation")
    had_truncated, original_truncated = "truncated" in response, response.get("truncated")
    earlier = dict((original_truncation or {}).get("cut") or {})
    made: dict[str, int] = {}

    def note() -> int:
        cut = dict(earlier)
        for name, count in made.items():
            cut[name] = cut.get(name, 0) + count
        response["truncation"] = truncation(
            reason=_SIZE_CAP, cut=cut, how_to_continue=how_to_continue
        )
        if isinstance(original_truncated, bool):
            response["truncated"] = True
        return estimate_tokens(response)

    size = note()
    for name, cut in cuts:
        heaviest_item = 0
        batch = 1
        while size > cap:
            before = size
            removed = 0
            for _ in range(batch):
                if not cut(response):
                    break
                removed += 1
            if not removed:
                break
            made[name] = made.get(name, 0) + removed
            size = note()
            heaviest_item = max(heaviest_item, (before - size) // removed)
            if heaviest_item > 0:
                safe_batch = max(1, (size - cap) // heaviest_item // 2)
                batch = min(batch * 2, safe_batch)
        if size <= cap:
            break

    if not made:
        if had_truncation:
            response["truncation"] = original_truncation
        else:
            response.pop("truncation", None)
        if had_truncated:
            response["truncated"] = original_truncated
        size = estimate_tokens(response)
    if size > cap:
        logger.warning(
            "answer is still over the cap after every cut: %d estimated tokens, cap %d",
            size, cap,
        )
    return response
