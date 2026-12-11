"""Caller identity helpers for FastMCP tools."""

from __future__ import annotations

import getpass
from dataclasses import dataclass
from typing import Literal

from fastmcp.server.dependencies import get_access_token, get_http_request

ClientKind = Literal["gateway", "human", "service", "oauth", "local"]


@dataclass(frozen=True, slots=True)
class CallerIdentity:
    """Who is calling and how they reached the server.

    ``client_kind`` is ``gateway`` for a person named by a gateway statement, ``human`` or
    ``service`` for a Cloudflare Access identity, ``oauth`` for a FastMCP OAuth token and
    ``local`` for a stdio or unauthenticated call.
    """

    caller: str
    via_gateway: bool
    client_kind: ClientKind


def get_caller_identity(*, local_prefix: str = "local") -> CallerIdentity:
    """Return the verified FastMCP caller with how it arrived, with a local fallback."""

    try:
        identity = getattr(get_http_request().state, "access_identity", None)
        if identity is not None:
            if identity.via_gateway:
                return CallerIdentity(identity.actor_id, True, "gateway")
            return CallerIdentity(identity.actor_id, False, identity.kind)
    except RuntimeError:
        pass

    try:
        token = get_access_token()
    except Exception:
        return _local(local_prefix)
    client_id = getattr(token, "client_id", None)
    if client_id:
        return CallerIdentity(str(client_id), False, "oauth")
    return _local(local_prefix)


def _local(local_prefix: str) -> CallerIdentity:
    return CallerIdentity(f"{local_prefix}:{getpass.getuser()}", False, "local")


def get_caller(*, local_prefix: str = "local") -> str:
    """Return the verified FastMCP caller, with a local stdio fallback."""

    return get_caller_identity(local_prefix=local_prefix).caller
