"""Optional, on-demand, OAuth/owner-protected MJPEG live desktop preview viewer.

Design goals:
- Off by default (`ENABLE_LIVE_PREVIEW=false`) and uses 0% CPU/GPU when stopped or when no
  viewer tab is open.
- Ephemeral: streams compressed JPEG frames directly in memory over existing HTTPS/ngrok
  (`multipart/x-mixed-replace`) without ever writing screen recordings to disk.
- Authenticated: requires either a valid OAuth Bearer token (verified by OwnerOAuthProvider)
  or an owner-passphrase signed HttpOnly session cookie (`/preview/login`).
- Explicit lifecycle: start/stop via `win_preview_control` MCP tool or viewer UI Stop button,
  with automatic idle timeout.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import secrets
import time
from typing import Any
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from .desktop_worker import get_desktop_worker
from .oauth import OwnerOAuthProvider, _same

PREVIEW_COOKIE_NAME = "winmcp_preview_session"
SESSION_TTL_SECONDS = 3600


class PreviewSessionManager:
    """Tracks live preview opt-in state, rate limits, and active viewer metrics."""

    def __init__(
        self,
        *,
        owner_password: str,
        enabled_by_default: bool = False,
        default_fps: int = 6,
        max_fps: int = 15,
        default_scale: float = 0.6,
        default_quality: int = 65,
        idle_timeout_seconds: int = 300,
    ) -> None:
        self._owner_password = owner_password
        self._signing_key = secrets.token_bytes(32)
        self.active: bool = enabled_by_default
        self.fps: int = max(1, min(default_fps, max_fps))
        self.max_fps: int = max(1, min(max_fps, 20))
        self.scale: float = max(0.25, min(default_scale, 1.0))
        self.quality: int = max(30, min(default_quality, 90))
        self.idle_timeout_seconds: int = max(30, idle_timeout_seconds)
        self.started_at: float | None = time.time() if enabled_by_default else None
        self.last_frame_at: float | None = None
        self.active_viewers: int = 0
        self.frames_sent: int = 0
        self.dropped_frames: int = 0
        self._stop_generation: int = 0

    def start(
        self,
        *,
        fps: int | None = None,
        scale: float | None = None,
        quality: int | None = None,
    ) -> dict[str, Any]:
        if fps is not None:
            self.fps = max(1, min(int(fps), self.max_fps))
        if scale is not None:
            self.scale = max(0.25, min(float(scale), 1.0))
        if quality is not None:
            self.quality = max(30, min(int(quality), 90))
        self.active = True
        self.started_at = time.time()
        self.last_frame_at = self.started_at
        return self.status()

    def stop(self) -> dict[str, Any]:
        self.active = False
        self._stop_generation += 1
        self.started_at = None
        return self.status()

    def status(self, public_url: str = "") -> dict[str, Any]:
        now = time.time()
        if (
            self.active
            and self.active_viewers == 0
            and self.last_frame_at is not None
            and (now - self.last_frame_at) > self.idle_timeout_seconds
        ):
            self.active = False
            self.started_at = None
        return {
            "active": self.active,
            "fps": self.fps,
            "max_fps": self.max_fps,
            "scale": self.scale,
            "quality": self.quality,
            "active_viewers": self.active_viewers,
            "frames_sent": self.frames_sent,
            "dropped_frames": self.dropped_frames,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "ephemeral_no_recording": True,
            "preview_url": f"{public_url.rstrip('/')}/preview" if public_url else "/preview",
        }

    # ------------------------------------------------------------------ auth
    def create_session_cookie(self) -> str:
        exp = int(time.time()) + SESSION_TTL_SECONDS
        payload = f"owner:{exp}".encode()
        sig = hmac.new(self._signing_key, payload, hashlib.sha256).hexdigest()
        return f"owner:{exp}:{sig}"

    def verify_session_cookie(self, raw: str | None) -> bool:
        if not raw:
            return False
        parts = raw.split(":")
        if len(parts) != 3 or parts[0] != "owner":
            return False
        try:
            exp = int(parts[1])
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        expected = hmac.new(self._signing_key, f"owner:{exp}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(parts[2], expected)

    async def is_authenticated(self, request: Request, provider: OwnerOAuthProvider) -> bool:
        if self.verify_session_cookie(request.cookies.get(PREVIEW_COOKIE_NAME)):
            return True
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
            if token and await provider.load_access_token(token) is not None:
                return True
        return False


_GLOBAL_PREVIEW: PreviewSessionManager | None = None


def get_preview_manager(
    *,
    owner_password: str = "",
    enabled_by_default: bool = False,
    default_fps: int = 6,
    max_fps: int = 15,
    default_scale: float = 0.6,
    default_quality: int = 65,
    idle_timeout_seconds: int = 300,
) -> PreviewSessionManager:
    global _GLOBAL_PREVIEW
    if _GLOBAL_PREVIEW is None:
        _GLOBAL_PREVIEW = PreviewSessionManager(
            owner_password=owner_password,
            enabled_by_default=enabled_by_default,
            default_fps=default_fps,
            max_fps=max_fps,
            default_scale=default_scale,
            default_quality=default_quality,
            idle_timeout_seconds=idle_timeout_seconds,
        )
    return _GLOBAL_PREVIEW


def _login_html(error: str = "") -> HTMLResponse:
    err_html = f"<p class='err'>{html.escape(error)}</p>" if error else ""
    doc = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Windows MCP Live Preview — Sign In</title>"
        "<style>body{font-family:system-ui,sans-serif;background:#0f1419;color:#e7e9ea;"
        "max-width:26rem;margin:4rem auto;padding:1.5rem}input,button{font-size:1rem;"
        "padding:.65rem;width:100%;box-sizing:border-box;margin-top:.7rem;border-radius:.4rem;"
        "border:1px solid #38444d;background:#192734;color:#fff}button{background:#1d9bf0;"
        "border:none;font-weight:600;cursor:pointer}.err{color:#f4212e}</style></head><body>"
        "<h2>Windows MCP Live Preview</h2>"
        "<p>Sign in with your MCP owner passphrase to view your desktop live. "
        "Streams are ephemeral and never recorded.</p>"
        f"{err_html}"
        "<form method='post' action='/preview/login'>"
        "<label>Owner passphrase<input type='password' name='password' required autofocus></label>"
        "<button type='submit'>Open Live Preview</button></form></body></html>"
    )
    return HTMLResponse(
        doc,
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


def _viewer_html(mgr: PreviewSessionManager) -> HTMLResponse:
    state = "ACTIVE" if mgr.active else "STOPPED"
    badge_color = "#00ba7c" if mgr.active else "#71767b"
    stream_html = (
        "<img id='feed' src='/preview/stream' alt='Live Desktop Stream'>"
        if mgr.active
        else (
            "<div class='paused'>Preview is currently <strong>STOPPED</strong> (0% CPU). "
            "Click <strong>Start Preview</strong> below to begin streaming.</div>"
        )
    )
    doc = f"""<!doctype html>
<html lang='en'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Windows MCP Live Preview</title>
<style>
  body{{margin:0;background:#0b0f14;color:#e7e9ea;font-family:system-ui,sans-serif}}
  header{{display:flex;flex-wrap:wrap;gap:.75rem;align-items:center;justify-content:space-between;
          padding:.75rem 1rem;background:#15202b;border-bottom:1px solid #2f3336}}
  .badge{{display:inline-block;padding:.2rem .6rem;border-radius:999px;font-size:.8rem;
          font-weight:700;background:{badge_color};color:#fff}}
  .controls{{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}}
  button,select{{background:#192734;color:#fff;border:1px solid #38444d;border-radius:.35rem;
                 padding:.4rem .75rem;cursor:pointer;font-size:.9rem}}
  button.primary{{background:#00ba7c;border:none;font-weight:600}}
  button.danger{{background:#f4212e;border:none;font-weight:600}}
  main{{display:flex;justify-content:center;align-items:center;padding:1rem}}
  #feed{{max-width:100%;max-height:85vh;border:1px solid #2f3336;border-radius:.5rem}}
  .paused{{padding:3rem 1.5rem;border:1px dashed #38444d;color:#8b98a5;text-align:center}}
</style></head><body>
<header>
  <div><strong>Windows MCP Live Preview</strong> <span class='badge'>{state}</span>
       <small style='color:#8b98a5'>Ephemeral MJPEG &bull; Not Recorded &bull; {mgr.fps} FPS</small>
  </div>
  <div class='controls'>
    <form method='post' action='/preview/control' style='display:inline'>
      <input type='hidden' name='action' value='start'>
      <select name='fps'>
        <option value='4' {"selected" if mgr.fps == 4 else ""}>4 FPS</option>
        <option value='6' {"selected" if mgr.fps == 6 else ""}>6 FPS</option>
        <option value='10' {"selected" if mgr.fps == 10 else ""}>10 FPS</option>
      </select>
      <button class='primary' type='submit'>Start Preview</button>
    </form>
    <form method='post' action='/preview/control' style='display:inline'>
      <input type='hidden' name='action' value='stop'>
      <button class='danger' type='submit'>Stop Preview</button>
    </form>
    <form method='post' action='/preview/logout' style='display:inline'>
      <button type='submit'>Sign Out</button>
    </form>
  </div>
</header>
<main>{stream_html}</main>
</body></html>"""
    return HTMLResponse(
        doc,
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


def register_preview_routes(
    server: Any,
    provider: OwnerOAuthProvider,
    manager: PreviewSessionManager,
) -> None:
    """Attach optional OAuth/owner-authenticated MJPEG live preview routes to MCPServer."""

    @server.custom_route("/preview/login", methods=["GET", "POST"])
    async def preview_login(request: Request) -> Response:
        if request.method == "GET":
            return _login_html()
        if provider._locked_out():
            return _login_html("Too many wrong attempts. Wait 15 minutes and try again.")
        body = await request.body()
        if len(body) > 4096:
            return HTMLResponse("Request too large", status_code=413)
        data = parse_qs(body.decode("utf-8", "replace"))
        password = (data.get("password") or [""])[0]
        if not _same(password, manager._owner_password):
            provider._failed_logins.append(time.time())
            return _login_html("Wrong passphrase.")
        resp = RedirectResponse("/preview", status_code=302)
        resp.set_cookie(
            PREVIEW_COOKIE_NAME,
            manager.create_session_cookie(),
            httponly=True,
            secure=(
                request.url.scheme == "https"
                or request.headers.get("x-forwarded-proto", "").lower() == "https"
            ),
            samesite="lax",
            max_age=SESSION_TTL_SECONDS,
        )
        return resp

    @server.custom_route("/preview/logout", methods=["POST"])
    async def preview_logout(request: Request) -> Response:
        manager.stop()
        resp = RedirectResponse("/preview/login", status_code=302)
        resp.delete_cookie(PREVIEW_COOKIE_NAME)
        return resp

    @server.custom_route("/preview", methods=["GET"])
    async def preview_page(request: Request) -> Response:
        if not await manager.is_authenticated(request, provider):
            return RedirectResponse("/preview/login", status_code=302)
        return _viewer_html(manager)

    @server.custom_route("/preview/status", methods=["GET"])
    async def preview_status(request: Request) -> Response:
        if not await manager.is_authenticated(request, provider):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse(manager.status(public_url=provider.public_url))

    @server.custom_route("/preview/control", methods=["POST"])
    async def preview_control_route(request: Request) -> Response:
        if not await manager.is_authenticated(request, provider):
            return RedirectResponse("/preview/login", status_code=302)
        body = await request.body()
        ctype = request.headers.get("content-type", "")
        if "application/json" in ctype:
            payload = json.loads(body.decode("utf-8", "replace") or "{}")
            action = str(payload.get("action", "")).lower()
            fps = payload.get("fps")
        else:
            form = parse_qs(body.decode("utf-8", "replace"))
            action = (form.get("action") or [""])[0].lower()
            fps_raw = (form.get("fps") or [""])[0]
            fps = int(fps_raw) if fps_raw.isdigit() else None
        if action == "start":
            manager.start(fps=fps)
        elif action == "stop":
            manager.stop()
        if "application/json" in ctype:
            return JSONResponse(manager.status(public_url=provider.public_url))
        return RedirectResponse("/preview", status_code=302)

    @server.custom_route("/preview/stream", methods=["GET"])
    async def preview_stream(request: Request) -> Response:
        if not await manager.is_authenticated(request, provider):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not manager.active:
            return JSONResponse({"error": "preview_not_active"}, status_code=409)

        gen_id = manager._stop_generation
        worker = get_desktop_worker()

        async def _mjpeg_generator() -> Any:
            manager.active_viewers += 1
            try:
                while manager.active and manager._stop_generation == gen_id:
                    if await request.is_disconnected():
                        break
                    t0 = time.monotonic()
                    try:
                        frame = await worker.capture_jpeg_frame(
                            scale=manager.scale,
                            quality=manager.quality,
                            draw_cursor=True,
                        )
                        manager.frames_sent += 1
                        manager.last_frame_at = time.time()
                        yield (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                            + frame
                            + b"\r\n"
                        )
                    except Exception:
                        manager.dropped_frames += 1
                        await asyncio.sleep(0.25)
                        continue
                    interval = 1.0 / max(1, manager.fps)
                    remaining = interval - (time.monotonic() - t0)
                    if remaining > 0.005:
                        await asyncio.sleep(remaining)
            finally:
                manager.active_viewers = max(0, manager.active_viewers - 1)

        return StreamingResponse(
            _mjpeg_generator(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store, no-cache"},
        )
