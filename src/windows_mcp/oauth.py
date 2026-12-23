"""Single-owner OAuth 2.1 provider for remote MCP clients (Gemini Enterprise, Claude, ChatGPT).

The `mcp` SDK handles client registration, PKCE verification, and the /authorize,
/token, /revoke, and /register routes. This module provides:

* SQLite persistence for clients, pending approvals, one-time authorization codes,
  and SHA-256 hashed access/refresh tokens;
* an owner passphrase approval page at /oauth/login;
* Gemini Enterprise / Google Connected Apps compatibility (RFC 9207 issuer handling
  and persistent non-rotating refresh tokens for Google callback hosts).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import secrets
import sqlite3
import time
from collections import deque
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

OWNER_SUBJECT = "owner"
CODE_TTL_SECONDS = 300
PENDING_TTL_SECONDS = 600
MAX_CLIENTS = 200
MAX_PENDING = 200
# After this many wrong passphrases inside the window, the login page locks for everyone.
MAX_FAILED_LOGINS = 5
LOCKOUT_WINDOW_SECONDS = 900
ACCESS_TOKEN_CACHE_TTL_SECONDS = 60.0
ACCESS_TOKEN_CACHE_MAX_SIZE = 256

GOOGLE_CALLBACK_HOSTS = frozenset(
    {
        "oauth-redirect.googleusercontent.com",
        "oauth-redirect-sandbox.googleusercontent.com",
        "oauth-redirect-test.googleusercontent.com",
        "vertexaisearch.cloud.google.com",
    }
)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _same(a: str, b: str) -> bool:
    """Compare two secrets without leaking timing. Hash first so lengths match."""
    return hmac.compare_digest(_hash(a), _hash(b))


def _normalize_url(value: str) -> str:
    return value.strip().rstrip("/")


class OwnerOAuthProvider:
    """Implements the `mcp` library's OAuthAuthorizationServerProvider for one owner."""

    def __init__(
        self,
        *,
        db_path: Path,
        public_url: str,
        resource_url: str,
        owner_password: str,
        allowed_redirect_hosts: tuple[str, ...],
        access_token_ttl: int = 3600,
        refresh_token_ttl: int = 30 * 24 * 3600,
    ) -> None:
        self.db_path = db_path
        self.public_url = _normalize_url(public_url)
        self.resource_url = _normalize_url(resource_url)
        self._owner_password = owner_password
        self.allowed_redirect_hosts = tuple(host.lower() for host in allowed_redirect_hosts)
        self.access_token_ttl = access_token_ttl
        self.refresh_token_ttl = refresh_token_ttl
        self._failed_logins: deque[float] = deque()
        self._access_token_cache: dict[str, tuple[AccessToken, float]] = {}

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    info_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_pending (
                    request_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    data_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    token_hash TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    pair_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    resource TEXT,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS oauth_tokens_pair ON oauth_tokens (pair_id);
                """
            )

    # ------------------------------------------------------------------ storage

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _purge_expired(self, db: sqlite3.Connection) -> None:
        now = time.time()
        db.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (now,))
        db.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now,))
        db.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (now,))

    # ---------------------------------------------------------------- redirects

    def _redirect_host_allowed(self, redirect_uri: str) -> bool:
        host = (urlparse(redirect_uri).hostname or "").lower()
        return any(
            host == allowed or host.endswith("." + allowed)
            for allowed in self.allowed_redirect_hosts
        )

    # ---------------------------------------------------------------- clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT info_json FROM oauth_clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        if row is None:
            return None
        return OAuthClientInformationFull.model_validate_json(row["info_json"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not self._redirect_host_allowed(str(uri)):
                host = urlparse(str(uri)).hostname
                raise RegistrationError(
                    "invalid_redirect_uri",
                    f"Redirect host {host!r} is not allowed. "
                    "Add it to OAUTH_ALLOWED_REDIRECT_HOSTS if you trust it.",
                )
        with closing(self._connect()) as db, db:
            self._purge_expired(db)
            db.execute(
                "INSERT OR REPLACE INTO oauth_clients (client_id, info_json, created_at) "
                "VALUES (?, ?, ?)",
                (client_info.client_id, client_info.model_dump_json(), time.time()),
            )
            db.execute(
                """
                DELETE FROM oauth_clients WHERE client_id IN (
                    SELECT client_id FROM oauth_clients ORDER BY created_at DESC LIMIT -1 OFFSET ?
                )
                """,
                (MAX_CLIENTS,),
            )

    # -------------------------------------------------------------- authorize

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Park the request and send the browser to the owner passphrase page."""
        if params.resource and _normalize_url(params.resource) != self.resource_url:
            raise AuthorizeError("invalid_target", "Unknown resource.")
        request_id = secrets.token_urlsafe(32)
        with closing(self._connect()) as db, db:
            self._purge_expired(db)
            count = db.execute("SELECT COUNT(*) FROM oauth_pending").fetchone()[0]
            if count >= MAX_PENDING:
                raise AuthorizeError(
                    "temporarily_unavailable", "Too many login requests. Try again later."
                )
            db.execute(
                "INSERT INTO oauth_pending (request_id, client_id, params_json, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    request_id,
                    client.client_id,
                    params.model_dump_json(),
                    time.time() + PENDING_TTL_SECONDS,
                ),
            )
        return f"{self.public_url}/oauth/login?request_id={request_id}"

    # ------------------------------------------------------------ login page

    def _locked_out(self) -> bool:
        cutoff = time.time() - LOCKOUT_WINDOW_SECONDS
        while self._failed_logins and self._failed_logins[0] < cutoff:
            self._failed_logins.popleft()
        return len(self._failed_logins) >= MAX_FAILED_LOGINS

    def _load_pending(
        self, request_id: str
    ) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT client_id, params_json, expires_at FROM oauth_pending WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        if row is None or row["expires_at"] < time.time():
            return None
        with closing(self._connect()) as db:
            client_row = db.execute(
                "SELECT info_json FROM oauth_clients WHERE client_id = ?", (row["client_id"],)
            ).fetchone()
        if client_row is None:
            return None
        return (
            OAuthClientInformationFull.model_validate_json(client_row["info_json"]),
            AuthorizationParams.model_validate_json(row["params_json"]),
        )

    @staticmethod
    def _page(body: str, status: int = 200) -> HTMLResponse:
        document = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>Approve Windows PC access</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:30rem;margin:3rem auto;"
            "padding:0 1rem;color:#111}input,button{font-size:1rem;padding:.6rem;width:100%;"
            "box-sizing:border-box;margin-top:.6rem}button{cursor:pointer}"
            ".warn{background:#fff4e5;padding:.8rem;border-radius:.4rem}"
            ".err{color:#b00020}</style></head><body>" + body + "</body></html>"
        )
        return HTMLResponse(
            document,
            status_code=status,
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
                ),
            },
        )

    def _form(
        self,
        request_id: str,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
        error: str = "",
        status: int = 200,
    ) -> HTMLResponse:
        name = html.escape(client.client_name or "An application")
        host = html.escape(urlparse(str(params.redirect_uri)).hostname or "unknown")
        error_html = f"<p class='err'>{html.escape(error)}</p>" if error else ""
        return self._page(
            "<h1>Approve Windows PC access</h1>"
            f"<p><strong>{name}</strong> (returns to <code>{host}</code>) "
            "wants to access your Windows PC terminal and files.</p>"
            "<p class='warn'>Only approve this if you started the connection yourself.</p>"
            f"{error_html}"
            "<form method='post' action='/oauth/login'>"
            f"<input type='hidden' name='request_id' value='{html.escape(request_id)}'>"
            "<label>Owner passphrase<input type='password' name='password' "
            "autocomplete='current-password' autofocus required></label>"
            "<button type='submit'>Approve</button></form>",
            status,
        )

    async def login_page(self, request: Request) -> Response:
        """GET shows the passphrase form. POST validates it and finishes the OAuth login."""
        if request.method == "POST":
            body = await request.body()
            if len(body) > 4096:
                return self._page("<h1>Request too large</h1>", 413)
            data = parse_qs(body.decode("utf-8", "replace"))
            request_id = (data.get("request_id") or [""])[0]
            password = (data.get("password") or [""])[0]
        else:
            request_id = request.query_params.get("request_id", "")
            password = ""

        pending = self._load_pending(request_id) if request_id else None
        if pending is None:
            return self._page(
                "<h1>This link has expired</h1>"
                "<p>Go back to your AI client and start the connection again.</p>",
                400,
            )
        client, params = pending

        if request.method != "POST":
            return self._form(request_id, client, params)

        if self._locked_out():
            return self._form(
                request_id,
                client,
                params,
                error="Too many wrong attempts. Wait 15 minutes and try again.",
                status=429,
            )
        if not _same(password, self._owner_password):
            self._failed_logins.append(time.time())
            return self._form(request_id, client, params, error="Wrong passphrase.", status=401)

        code = secrets.token_urlsafe(32)
        with closing(self._connect()) as db, db:
            deleted = db.execute(
                "DELETE FROM oauth_pending WHERE request_id = ?", (request_id,)
            ).rowcount
            if deleted != 1:
                return self._page("<h1>This link was already used</h1>", 400)
            record = AuthorizationCode(
                code="stored-as-hash",
                scopes=params.scopes or [],
                expires_at=time.time() + CODE_TTL_SECONDS,
                client_id=client.client_id,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=self.resource_url,
                subject=OWNER_SUBJECT,
            )
            db.execute(
                "INSERT INTO oauth_codes (code_hash, data_json, expires_at) VALUES (?, ?, ?)",
                (_hash(code), record.model_dump_json(), record.expires_at),
            )
        redirect_host = (urlparse(str(params.redirect_uri)).hostname or "").lower()
        extra_params = (
            {}
            if redirect_host == "vertexaisearch.cloud.google.com"
            else {"iss": f"{self.public_url}/"}  # must match metadata issuer exactly (RFC 9207)
        )
        target = construct_redirect_uri(
            str(params.redirect_uri),
            code=code,
            state=params.state,
            **extra_params,
        )
        return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ tokens

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT data_json, expires_at FROM oauth_codes WHERE code_hash = ?",
                (_hash(authorization_code),),
            ).fetchone()
        if row is None or row["expires_at"] < time.time():
            return None
        record = AuthorizationCode.model_validate_json(row["data_json"])
        if record.client_id != client.client_id:
            return None
        return record.model_copy(update={"code": authorization_code})

    def _issue_pair(
        self, db: sqlite3.Connection, *, client_id: str, scopes: list[str]
    ) -> OAuthToken:
        access = secrets.token_urlsafe(48)
        refresh = secrets.token_urlsafe(48)
        pair_id = secrets.token_hex(16)
        now = time.time()
        rows = [
            (
                _hash(access),
                "access",
                pair_id,
                client_id,
                json.dumps(scopes),
                self.resource_url,
                now + self.access_token_ttl,
            ),
            (
                _hash(refresh),
                "refresh",
                pair_id,
                client_id,
                json.dumps(scopes),
                self.resource_url,
                now + self.refresh_token_ttl,
            ),
        ]
        db.executemany("INSERT INTO oauth_tokens VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=self.access_token_ttl,
            scope=" ".join(scopes) or None,
            refresh_token=refresh,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with closing(self._connect()) as db, db:
            deleted = db.execute(
                "DELETE FROM oauth_codes WHERE code_hash = ?", (_hash(authorization_code.code),)
            ).rowcount
            if deleted != 1:
                raise TokenError("invalid_grant", "Authorization code was already used.")
            return self._issue_pair(
                db, client_id=client.client_id, scopes=authorization_code.scopes
            )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT client_id, scopes_json, resource, expires_at FROM oauth_tokens "
                "WHERE token_hash = ? AND kind = 'refresh'",
                (_hash(refresh_token),),
            ).fetchone()
        if row is None or row["expires_at"] < time.time() or row["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=OWNER_SUBJECT,
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        granted = scopes or refresh_token.scopes
        if not set(granted).issubset(set(refresh_token.scopes)):
            raise TokenError("invalid_scope", "Cannot widen the original scope.")
        self._access_token_cache.clear()
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT pair_id FROM oauth_tokens WHERE token_hash = ? AND kind = 'refresh' "
                "AND client_id = ?",
                (_hash(refresh_token.token), client.client_id),
            ).fetchone()
            if row is None:
                raise TokenError("invalid_grant", "Refresh token is no longer valid.")

            is_google_connected_app = any(
                (urlparse(str(uri)).hostname or "").lower() in GOOGLE_CALLBACK_HOSTS
                for uri in (client.redirect_uris or [])
            )
            if not is_google_connected_app:
                db.execute("DELETE FROM oauth_tokens WHERE pair_id = ?", (row["pair_id"],))
                return self._issue_pair(db, client_id=client.client_id, scopes=granted)

            # Google Connected Apps / Gemini Enterprise uses persistent linking: keep the same
            # refresh token, extend its expiry, and replace the previous access token.
            pair_id = row["pair_id"]
            now = time.time()
            access = secrets.token_urlsafe(48)
            db.execute(
                "DELETE FROM oauth_tokens WHERE pair_id = ? AND kind = 'access'", (pair_id,)
            )
            db.execute(
                "INSERT INTO oauth_tokens VALUES (?, 'access', ?, ?, ?, ?, ?)",
                (
                    _hash(access),
                    pair_id,
                    client.client_id,
                    json.dumps(granted),
                    self.resource_url,
                    now + self.access_token_ttl,
                ),
            )
            db.execute(
                "UPDATE oauth_tokens SET scopes_json = ?, expires_at = ? "
                "WHERE token_hash = ? AND kind = 'refresh'",
                (
                    json.dumps(granted),
                    now + self.refresh_token_ttl,
                    _hash(refresh_token.token),
                ),
            )
            return OAuthToken(
                access_token=access,
                token_type="Bearer",
                expires_in=self.access_token_ttl,
                scope=" ".join(granted) or None,
                refresh_token=refresh_token.token,
            )

    def _evict_expired_or_oldest_token(self, now: float) -> None:
        expired = [k for k, (_, until) in self._access_token_cache.items() if until <= now]
        for key in expired:
            self._access_token_cache.pop(key, None)
        if len(self._access_token_cache) >= ACCESS_TOKEN_CACHE_MAX_SIZE:
            oldest_key = next(iter(self._access_token_cache), None)
            if oldest_key is not None:
                self._access_token_cache.pop(oldest_key, None)

    async def load_access_token(self, token: str) -> AccessToken | None:
        token_hash = _hash(token)
        now = time.time()
        cached = self._access_token_cache.get(token_hash)
        if cached is not None:
            cached_token, cache_until = cached
            if cache_until > now:
                return cached_token
            self._access_token_cache.pop(token_hash, None)

        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT client_id, scopes_json, resource, expires_at FROM oauth_tokens "
                "WHERE token_hash = ? AND kind = 'access'",
                (token_hash,),
            ).fetchone()
        if row is None or row["expires_at"] < now:
            return None
        access_token = AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=OWNER_SUBJECT,
        )
        if len(self._access_token_cache) >= ACCESS_TOKEN_CACHE_MAX_SIZE:
            self._evict_expired_or_oldest_token(now)
        self._access_token_cache[token_hash] = (
            access_token,
            min(float(row["expires_at"]), now + ACCESS_TOKEN_CACHE_TTL_SECONDS),
        )
        return access_token

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._access_token_cache.clear()
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT pair_id FROM oauth_tokens WHERE token_hash = ?", (_hash(token.token),)
            ).fetchone()
            if row is not None:
                db.execute("DELETE FROM oauth_tokens WHERE pair_id = ?", (row["pair_id"],))


def register_owner_routes(server: Any, provider: OwnerOAuthProvider) -> None:
    """Register the passphrase login page, registration help, and /health routes."""

    @server.custom_route("/oauth/login", methods=["GET", "POST"])
    async def oauth_login(request: Request) -> Response:
        return await provider.login_page(request)

    @server.custom_route("/register", methods=["GET"])
    async def registration_help(request: Request) -> Response:
        return Response(
            json.dumps(
                {
                    "endpoint": "/register",
                    "method": "POST",
                    "content_type": "application/json",
                    "description": "OAuth 2.0 Dynamic Client Registration (RFC 7591).",
                    "required_fields": ["client_name", "redirect_uris"],
                    "note": (
                        "Opening this URL in a browser sends GET. "
                        "OAuth clients register by POSTing JSON here."
                    ),
                }
            ),
            media_type="application/json",
        )

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> Response:
        return Response(
            json.dumps({"status": "ok", "service": "windows-terminal-mcp"}),
            media_type="application/json",
        )
