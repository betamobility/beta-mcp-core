"""Shared fail-closed MCP plumbing for Beta Mobility servers."""

from beta_mcp_core.app import build_asgi_app, run
from beta_mcp_core.audit import AuditMiddleware, register_feedback_tool
from beta_mcp_core.auth import (
    ALLOWED_CLIENT_REDIRECT_URIS,
    ALLOWED_DOMAIN,
    DomainGuardGoogleProvider,
    build_auth_provider,
    claims_allowed,
    resolve_identity,
)
from beta_mcp_core.branding import BETA_ICON_URL, BETA_WEBSITE_URL, apply_beta_branding, beta_icons
from beta_mcp_core.cache import Stamped, StampedCache, stamped_cache, ttl_cache
from beta_mcp_core.db import close_pool, create_pool, parse_pooler_dsn
from beta_mcp_core.gateway import (
    GatewayDoor,
    ReplayCache,
    Statement,
    StatementError,
    StatementStale,
    load_statement_keys,
    read_statement,
    sign_statement,
    verify_statement,
)
from beta_mcp_core.identity import CallerIdentity, get_caller, get_caller_identity
from beta_mcp_core.paths import McpPathAliasMiddleware, normalize_mcp_paths
from beta_mcp_core.settings import McpBaseSettings

__all__ = [
    "ALLOWED_CLIENT_REDIRECT_URIS",
    "ALLOWED_DOMAIN",
    "AuditMiddleware",
    "BETA_ICON_URL",
    "BETA_WEBSITE_URL",
    "CallerIdentity",
    "DomainGuardGoogleProvider",
    "GatewayDoor",
    "McpBaseSettings",
    "McpPathAliasMiddleware",
    "ReplayCache",
    "Statement",
    "StatementError",
    "StatementStale",
    "apply_beta_branding",
    "beta_icons",
    "build_asgi_app",
    "build_auth_provider",
    "claims_allowed",
    "close_pool",
    "create_pool",
    "get_caller",
    "get_caller_identity",
    "load_statement_keys",
    "normalize_mcp_paths",
    "parse_pooler_dsn",
    "read_statement",
    "register_feedback_tool",
    "resolve_identity",
    "run",
    "sign_statement",
    "Stamped",
    "StampedCache",
    "stamped_cache",
    "ttl_cache",
    "verify_statement",
]

__version__ = "0.10.0"
