"""End-to-end OAuth 2.1 tests verifying Gemini Enterprise, Google Connected Apps, and PKCE."""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from windows_mcp import server
from windows_mcp.config import Settings

PUBLIC = "https://win-mcp.example.com"
PASSPHRASE = "correct horse battery staple"
REDIRECT = "https://chatgpt.com/connector/oauth/abc123"
GEMINI_ENTERPRISE_REDIRECT = "https://vertexaisearch.cloud.google.com/oauth-redirect"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("MCP_PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("OAUTH_OWNER_PASSWORD", PASSPHRASE)
    monkeypatch.setenv("OAUTH_DB_PATH", str(tmp_path / "oauth.sqlite3"))
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "win-mcp.example.com")
    monkeypatch.setenv(
        "OAUTH_ALLOWED_REDIRECT_HOSTS",
        "vertexaisearch.cloud.google.com,chatgpt.com,"
        "oauth-redirect.googleusercontent.com,"
        "oauth-redirect-sandbox.googleusercontent.com,"
        "oauth-redirect-test.googleusercontent.com",
    )
    monkeypatch.setenv("DEFAULT_WORKING_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("COMMAND_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    settings = Settings.from_env()
    settings.validate_http()
    security = server.TransportSecuritySettings(allowed_hosts=list(settings.allowed_hosts))
    app = server.build_oauth_app(settings, security)
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as test_client:
        yield test_client


def _register(client, name="Gemini Enterprise", redirect=REDIRECT):
    return client.post(
        "/register",
        json={
            "client_name": name,
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    return verifier, challenge


def _start_login(client, info, challenge, resource=f"{PUBLIC}/mcp", redirect=REDIRECT):
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": info["client_id"],
            "redirect_uri": redirect,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "state-xyz",
            "resource": resource,
        },
    )
    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    assert location.path == "/oauth/login"
    return parse_qs(location.query)["request_id"][0]


def _full_login(client, redirect=REDIRECT):
    info = _register(client, redirect=redirect).json()
    verifier, challenge = _pkce()
    request_id = _start_login(client, info, challenge, redirect=redirect)
    approve = client.post(
        "/oauth/login",
        content=f"request_id={request_id}&password={PASSPHRASE.replace(' ', '+')}",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert approve.status_code == 302
    query = parse_qs(urlparse(approve.headers["location"]).query)
    assert query["state"] == ["state-xyz"]
    return info, verifier, query["code"][0], query


def _exchange(client, info, verifier, code, redirect=REDIRECT):
    return client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "code_verifier": verifier,
        },
    )


def test_mcp_endpoint_requires_oauth(client):
    response = client.post("/mcp", json={})
    assert response.status_code == 401
    assert "resource_metadata" in response.headers["www-authenticate"]


def test_discovery_and_health(client):
    assert client.get("/health").json() == {"status": "ok", "service": "windows-terminal-mcp"}

    resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{PUBLIC}/mcp"

    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["registration_endpoint"].endswith("/register")
    assert "S256" in metadata["code_challenge_methods_supported"]
    assert metadata["authorization_response_iss_parameter_supported"] is True


def test_gemini_enterprise_oauth_flow_and_stateless_mcp(client):
    info, verifier, code, query = _full_login(client, redirect=GEMINI_ENTERPRISE_REDIRECT)
    # vertexaisearch.cloud.google.com expects no iss parameter in the callback query
    assert "iss" not in query

    tokens = _exchange(client, info, verifier, code, redirect=GEMINI_ENTERPRISE_REDIRECT).json()
    assert tokens["token_type"].lower() == "bearer"
    assert tokens["refresh_token"]

    # Stateless initialize + tools/list without session ID
    headers = {
        "authorization": f"Bearer {tokens['access_token']}",
        "accept": "application/json, text/event-stream",
    }
    init = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "gemini-test", "version": "1"},
            },
        },
        headers=headers,
    )
    assert init.status_code != 401
    assert "mcp-session-id" not in init.headers

    tools = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        headers=headers,
    )
    assert tools.status_code not in (401, 404)

    # Refresh token stays persistent for Gemini Enterprise
    refreshed = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
        },
    ).json()
    assert refreshed["refresh_token"] == tokens["refresh_token"]
    assert refreshed["access_token"] != tokens["access_token"]


def test_google_connected_apps_includes_issuer(client):
    google_redirect = "https://oauth-redirect.googleusercontent.com/r/win-mcp-test"
    _, _, _, query = _full_login(client, redirect=google_redirect)
    assert query["iss"] == [PUBLIC + "/"]


def test_lockout_and_xss_escaping(client):
    info = _register(client, name="<script>alert(1)</script>").json()
    _, challenge = _pkce()
    request_id = _start_login(client, info, challenge)
    page = client.get("/oauth/login", params={"request_id": request_id})
    assert "<script>" not in page.text
    assert "&lt;script&gt;" in page.text

    headers = {"content-type": "application/x-www-form-urlencoded"}
    for _ in range(5):
        assert (
            client.post(
                "/oauth/login", content=f"request_id={request_id}&password=wrong", headers=headers
            ).status_code
            == 401
        )
    assert (
        client.post(
            "/oauth/login",
            content=f"request_id={request_id}&password={PASSPHRASE.replace(' ', '+')}",
            headers=headers,
        ).status_code
        == 429
    )


def test_tokens_are_stored_hashed(client, tmp_path):
    info, verifier, code, _ = _full_login(client)
    tokens = _exchange(client, info, verifier, code).json()
    raw = (tmp_path / "oauth.sqlite3").read_bytes()
    assert tokens["access_token"].encode() not in raw
    assert tokens["refresh_token"].encode() not in raw
    assert code.encode() not in raw
