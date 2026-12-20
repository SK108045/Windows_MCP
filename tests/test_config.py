"""Unit tests for Windows MCP configuration validation."""

import pytest

from windows_mcp.config import Settings


def test_defaults_include_gemini_enterprise_redirect_host(monkeypatch):
    monkeypatch.delenv("OAUTH_ALLOWED_REDIRECT_HOSTS", raising=False)
    settings = Settings.from_env()
    assert "vertexaisearch.cloud.google.com" in settings.oauth_allowed_redirect_hosts
    assert "oauth-redirect.googleusercontent.com" in settings.oauth_allowed_redirect_hosts
    assert settings.default_shell == "powershell"


def test_validate_http_requires_https_and_long_password(monkeypatch):
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://win-mcp.example.com")
    monkeypatch.setenv("OAUTH_OWNER_PASSWORD", "a-very-long-owner-passphrase")
    with pytest.raises(ValueError, match="https://"):
        Settings.from_env().validate_http()

    monkeypatch.setenv("MCP_PUBLIC_URL", "https://win-mcp.example.com")
    monkeypatch.setenv("OAUTH_OWNER_PASSWORD", "short")
    with pytest.raises(ValueError, match="16 characters"):
        Settings.from_env().validate_http()


def test_validate_rejects_unknown_shell(monkeypatch):
    monkeypatch.setenv("DEFAULT_SHELL", "fish")
    with pytest.raises(ValueError, match="DEFAULT_SHELL"):
        Settings.from_env().validate_common()


def test_allowed_roots_parses_semicolon_list(monkeypatch, tmp_path):
    a = tmp_path / "proj_a"
    b = tmp_path / "proj_b"
    a.mkdir()
    b.mkdir()
    monkeypatch.setenv("ALLOWED_ROOTS", f"{a}; {b}")
    settings = Settings.from_env()
    assert settings.allowed_roots == (a.resolve(), b.resolve())
