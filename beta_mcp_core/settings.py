"""Shared pydantic settings base for Beta Mobility MCP servers."""

from __future__ import annotations

from datetime import datetime
import json
import re
from typing import Any

from beta_mcp_core.access import AccessConfig
from beta_mcp_core.gateway import load_statement_keys

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class McpBaseSettings(BaseSettings):
    """Base env settings for remote-capable FastMCP servers.

    All-empty auth config is allowed for local stdio development. Partial auth
    config is rejected because deployed servers must not drift into an
    accidentally unauthenticated state.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    cf_access_team_domain: str = ""
    cf_access_aud: str = ""
    cf_access_service_tokens: tuple[str, ...] = ()
    gateway_access_client_id: str = ""
    # `| str` lets an empty GATEWAY_STATEMENT_KEYS reach the validator below as "unset".
    gateway_statement_keys: dict[str, dict[str, Any]] | str = {}
    gateway_statement_audience: str = ""
    gateway_statement_only: bool = False
    # Customer opt-ins, both off by default: a server that sets neither admits Beta only.
    gateway_customer_statements: bool = False
    cf_access_customer_aud: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    jwt_signing_key: str = ""
    mcp_base_url: str = "http://localhost:8000"
    mcp_service_token: str = ""
    mcp_service_token_expires_at: datetime | None = None
    allowed_domain: str = "betamobility.io"
    database_url: str = ""
    port: int = 8000
    token_expiry_seconds: int = 3600

    @field_validator("gateway_statement_keys", mode="before")
    @classmethod
    def _statement_keys_from_text(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if not value.strip():
            return {}
        try:
            keys = json.loads(value)
        except ValueError:
            raise ValueError("GATEWAY_STATEMENT_KEYS is not JSON") from None
        if not isinstance(keys, dict):
            raise ValueError("GATEWAY_STATEMENT_KEYS must be a JSON object of kid to public JWK")
        return keys

    @field_validator("gateway_statement_only", "gateway_customer_statements", mode="before")
    @classmethod
    def _empty_statement_only_is_false(cls, value: Any) -> Any:
        return False if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _auth_config_all_or_none(self) -> "McpBaseSettings":
        values = {
            "GOOGLE_CLIENT_ID": self.google_client_id,
            "GOOGLE_CLIENT_SECRET": self.google_client_secret,
            "JWT_SIGNING_KEY": self.jwt_signing_key,
        }
        if self.cf_access_team_domain or self.cf_access_aud or self.cf_access_service_tokens:
            if any(values.values()) or self.mcp_service_token:
                raise ValueError("Access and Google/service bearer authentication are mutually exclusive")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", self.cf_access_aud):
                raise ValueError("CF_ACCESS_AUD must contain exactly one audience")
            AccessConfig(self.cf_access_team_domain, self.cf_access_aud)
        self._gateway_door_complete_or_absent()
        self._customer_opt_ins_hold()
        if any(values.values()) and not all(values.values()):
            missing = ", ".join(name for name, value in values.items() if not value)
            raise ValueError(
                f"Partial auth configuration (missing: {missing}). Set all of "
                "GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, JWT_SIGNING_KEY — or none "
                "of them for local development without auth."
            )
        return self

    def _gateway_door_complete_or_absent(self) -> None:
        """Refuse to start on a half-configured gateway door: it must never fail open."""
        client_id = self.gateway_access_client_id
        keys, audience = self.gateway_statement_keys, self.gateway_statement_audience
        if keys or audience:
            if not keys or not audience or audience != audience.strip():
                raise ValueError(
                    "GATEWAY_STATEMENT_KEYS and GATEWAY_STATEMENT_AUDIENCE must be set together"
                )
            try:
                load_statement_keys(keys)
            except ValueError as err:
                raise ValueError(f"GATEWAY_STATEMENT_KEYS cannot be used: {err}") from None
            if self.access_enabled and not client_id:
                # Without the token named, the gateway's token would be judged by the
                # service allowlist alone. In Access mode nothing else reads these two.
                raise ValueError(
                    "GATEWAY_STATEMENT_KEYS and GATEWAY_STATEMENT_AUDIENCE need "
                    "GATEWAY_ACCESS_CLIENT_ID in Access mode"
                )
        if client_id:
            if client_id != client_id.strip() or not self.access_enabled:
                raise ValueError(
                    "GATEWAY_ACCESS_CLIENT_ID must be an Access service token Client ID and "
                    "needs Access mode (CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD)"
                )
            if not keys or not audience:
                raise ValueError(
                    "GATEWAY_ACCESS_CLIENT_ID names a gateway token, so GATEWAY_STATEMENT_KEYS "
                    "and GATEWAY_STATEMENT_AUDIENCE are required"
                )
        elif self.gateway_statement_only:
            raise ValueError("GATEWAY_STATEMENT_ONLY needs GATEWAY_ACCESS_CLIENT_ID")

    def _customer_opt_ins_hold(self) -> None:
        """Refuse a customer opt-in that would not do what it says, or would do more."""
        if self.gateway_customer_statements and not self.gateway_access_client_id:
            raise ValueError("GATEWAY_CUSTOMER_STATEMENTS needs GATEWAY_ACCESS_CLIENT_ID")
        audience = self.cf_access_customer_aud
        if not audience:
            return
        if not self.access_enabled:
            raise ValueError("CF_ACCESS_CUSTOMER_AUD needs Access mode")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", audience):
            raise ValueError("CF_ACCESS_CUSTOMER_AUD must contain exactly one audience")
        if audience == self.cf_access_aud:
            raise ValueError("CF_ACCESS_CUSTOMER_AUD must differ from CF_ACCESS_AUD")
        if self.gateway_statement_only:
            raise ValueError("CF_ACCESS_CUSTOMER_AUD cannot be used with GATEWAY_STATEMENT_ONLY")

    @property
    def gateway_enabled(self) -> bool:
        """True when Access mode has a gateway door."""
        return bool(self.gateway_access_client_id)

    @property
    def auth_enabled(self) -> bool:
        return self.access_enabled or bool(self.google_client_id and self.google_client_secret and self.jwt_signing_key)


    @property
    def access_enabled(self) -> bool:
        return bool(self.cf_access_team_domain and self.cf_access_aud)
