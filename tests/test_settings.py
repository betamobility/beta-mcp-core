from __future__ import annotations

import pytest
from pydantic import ValidationError

from beta_mcp_core.settings import McpBaseSettings


def test_partial_auth_config_rejected():
    with pytest.raises(ValidationError, match="GOOGLE_CLIENT_SECRET"):
        McpBaseSettings(google_client_id="client")


def test_all_empty_auth_config_allowed_for_local_dev():
    settings = McpBaseSettings()
    assert settings.auth_enabled is False


def test_env_alias_mapping(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setenv("JWT_SIGNING_KEY", "a" * 64)
    settings = McpBaseSettings()
    assert settings.google_client_id == "client"
    assert settings.auth_enabled is True


@pytest.mark.parametrize("extra", [
    {"cf_access_aud": "one,two"}, {"cf_access_aud": '["one", "two"]'},
    {"cf_access_aud": "one two"}, {"cf_access_team_domain": "attacker.example"},
    {"google_client_id": "client", "google_client_secret": "secret", "jwt_signing_key": "x"*64},
    {"mcp_service_token": "old-token"},
])
def test_access_rejects_ambiguous_or_mixed_configuration(extra):
    values = dict(cf_access_team_domain="test.cloudflareaccess.com", cf_access_aud="one")
    values.update(extra)
    with pytest.raises(ValidationError):
        McpBaseSettings(**values)


def test_access_env_without_google(monkeypatch):
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", "test.cloudflareaccess.com")
    monkeypatch.setenv("CF_ACCESS_AUD", "one")
    settings = McpBaseSettings()
    assert settings.access_enabled
    assert settings.auth_enabled


def test_partial_access_rejected():
    with pytest.raises(ValidationError):
        McpBaseSettings(cf_access_team_domain="test.cloudflareaccess.com")

@pytest.mark.parametrize("field", ["google_client_secret", "mcp_service_token"])
def test_mixed_mode_error_does_not_print_credential_values(field):
    with pytest.raises(ValidationError) as caught:
        McpBaseSettings(cf_access_team_domain="test.cloudflareaccess.com", cf_access_aud="one",
                        **{field: "TEST_ONLY_SECRET"})
    assert "mutually exclusive" in str(caught.value)
    assert "TEST_ONLY_SECRET" not in str(caught.value)


# ---- gateway door settings ---------------------------------------------------------------

ACCESS = dict(cf_access_team_domain="test.cloudflareaccess.com", cf_access_aud="one")


@pytest.fixture
def statement_keys():
    from beta_mcp_core.testing import StatementSigner
    return StatementSigner("test-mcp.betamobility.ai", kid="2026-12-06").keys


def door(statement_keys, **extra):
    values = dict(ACCESS, gateway_access_client_id="gateway.access",
                  gateway_statement_keys=statement_keys,
                  gateway_statement_audience="test-mcp.betamobility.ai")
    values.update(extra)
    return values


def test_no_gateway_settings_is_the_default():
    settings = McpBaseSettings(**ACCESS)
    assert settings.gateway_access_client_id == ""
    assert settings.gateway_statement_keys == {}
    assert settings.gateway_statement_audience == ""
    assert settings.gateway_statement_only is False
    assert settings.gateway_enabled is False


def test_a_complete_gateway_door_is_accepted(statement_keys):
    settings = McpBaseSettings(**door(statement_keys, gateway_statement_only=True))
    assert settings.gateway_enabled is True


def test_gateway_door_from_env(monkeypatch, statement_keys):
    import json
    for name, value in {
        "CF_ACCESS_TEAM_DOMAIN": "test.cloudflareaccess.com", "CF_ACCESS_AUD": "one",
        "GATEWAY_ACCESS_CLIENT_ID": "gateway.access",
        "GATEWAY_STATEMENT_KEYS": json.dumps(statement_keys),
        "GATEWAY_STATEMENT_AUDIENCE": "test-mcp.betamobility.ai",
        "GATEWAY_STATEMENT_ONLY": "true",
    }.items():
        monkeypatch.setenv(name, value)
    settings = McpBaseSettings()
    assert settings.gateway_enabled and settings.gateway_statement_only
    assert list(settings.gateway_statement_keys) == ["2026-12-06"]


def test_empty_gateway_variables_are_the_same_as_unset(monkeypatch):
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", "test.cloudflareaccess.com")
    monkeypatch.setenv("CF_ACCESS_AUD", "one")
    for name in ("GATEWAY_ACCESS_CLIENT_ID", "GATEWAY_STATEMENT_KEYS",
                 "GATEWAY_STATEMENT_AUDIENCE", "GATEWAY_STATEMENT_ONLY"):
        monkeypatch.setenv(name, "")
    settings = McpBaseSettings()
    assert settings.gateway_statement_keys == {}
    assert settings.gateway_statement_only is False
    assert settings.gateway_enabled is False


@pytest.mark.parametrize("raw", ["not json", "[]", '"text"', '{"k": "not a jwk"}'])
def test_unreadable_statement_keys_in_the_environment_are_rejected(monkeypatch, raw):
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", "test.cloudflareaccess.com")
    monkeypatch.setenv("CF_ACCESS_AUD", "one")
    monkeypatch.setenv("GATEWAY_ACCESS_CLIENT_ID", "gateway.access")
    monkeypatch.setenv("GATEWAY_STATEMENT_AUDIENCE", "test-mcp.betamobility.ai")
    monkeypatch.setenv("GATEWAY_STATEMENT_KEYS", raw)
    with pytest.raises(Exception, match="gateway_statement_keys|GATEWAY_STATEMENT_KEYS"):
        McpBaseSettings()


@pytest.mark.parametrize("change, reason", [
    ({"gateway_statement_keys": {}}, "must be set together"),
    ({"gateway_statement_audience": ""}, "must be set together"),
    ({"gateway_statement_audience": "  "}, "must be set together"),
    ({"gateway_statement_keys": {}, "gateway_statement_audience": ""},
     "names a gateway token, so GATEWAY_STATEMENT_KEYS and GATEWAY_STATEMENT_AUDIENCE are"),
    ({"gateway_statement_keys": {"2026-12-06": {"kty": "EC"}}},
     "GATEWAY_STATEMENT_KEYS cannot be used"),
    ({"gateway_access_client_id": "gateway.access "}, "GATEWAY_ACCESS_CLIENT_ID must be"),
    ({"gateway_access_client_id": "", "gateway_statement_only": True},
     "need GATEWAY_ACCESS_CLIENT_ID in Access mode"),
    ({"gateway_access_client_id": "", "gateway_statement_audience": ""}, "must be set together"),
    ({"gateway_access_client_id": ""}, "need GATEWAY_ACCESS_CLIENT_ID in Access mode"),
    ({"gateway_access_client_id": "", "gateway_statement_keys": {}}, "must be set together"),
])
def test_an_incomplete_gateway_door_is_rejected(statement_keys, change, reason):
    with pytest.raises(ValidationError, match=reason):
        McpBaseSettings(**door(statement_keys, **change))


def test_a_gateway_token_outside_access_mode_is_rejected(statement_keys):
    values = door(statement_keys)
    del values["cf_access_team_domain"], values["cf_access_aud"]
    with pytest.raises(ValidationError, match="GATEWAY_ACCESS_CLIENT_ID"):
        McpBaseSettings(**values)


def test_statement_only_alone_is_rejected():
    with pytest.raises(ValidationError, match="GATEWAY_STATEMENT_ONLY"):
        McpBaseSettings(**ACCESS, gateway_statement_only=True)


def test_keys_and_audience_alone_configure_no_door_outside_access_mode(statement_keys):
    # A server with its own credential check in front of the statement (folk beside Google
    # sign-in) reads these two. In Access mode the pair without a token is refused instead.
    settings = McpBaseSettings(google_client_id="client", google_client_secret="secret",
                               jwt_signing_key="a" * 64, gateway_statement_keys=statement_keys,
                               gateway_statement_audience="folk-mcp.betamobility.ai")
    assert settings.gateway_enabled is False


def test_a_private_key_in_the_keys_setting_is_rejected_without_printing_it():
    import json
    import jwt
    from beta_mcp_core.testing import StatementSigner
    private = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(StatementSigner("x").private_key))
    with pytest.raises(ValidationError) as caught:
        McpBaseSettings(**door({"2026-12-06": private}))
    assert "GATEWAY_STATEMENT_KEYS" in str(caught.value)
    assert private["d"] not in str(caught.value)
