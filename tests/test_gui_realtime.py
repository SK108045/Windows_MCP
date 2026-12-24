"""Unit and Windows integration tests for real-time desktop automation and /preview."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

from windows_mcp.config import Settings
from windows_mcp.desktop_worker import (
    CachedElement,
    WindowElementCache,
    get_desktop_worker,
    validate_sequence_steps,
)
from windows_mcp.preview import PreviewSessionManager
from windows_mcp.server import build_oauth_app, build_server


def _test_settings(tmp_path: Path) -> Settings:
    return Settings(
        mcp_transport="streamable-http",
        mcp_host="localhost",
        mcp_port=5099,
        public_url="https://test-win.example.com",
        allowed_hosts=("test-win.example.com", "testserver", "localhost"),
        oauth_owner_password="test-owner-password-12345",
        oauth_allowed_redirect_hosts=("localhost",),
        oauth_db_path=tmp_path / "oauth.sqlite3",
        oauth_access_token_ttl=3600,
        oauth_refresh_token_ttl=86400,
        default_shell="powershell",
        default_working_directory=tmp_path,
        allowed_roots=(),
        command_timeout_seconds=30,
        command_max_timeout_seconds=120,
        max_command_length=32768,
        max_output_bytes=65536,
        max_file_bytes=1024 * 1024,
        command_audit_log=tmp_path / "audit.jsonl",
        log_level="INFO",
    )


# ---------------------------------------------------------------------------
# Sequence validation tests
# ---------------------------------------------------------------------------
def test_validate_sequence_steps_valid() -> None:
    steps = validate_sequence_steps(
        [
            {"action": "focus_window", "title_contains": "Notepad"},
            {"action": "click", "ref": "e3", "retries": 2},
            {"action": "type", "text": "hello", "clear_first": True, "press_enter": True},
            {"action": "wait_for_change", "timeout_seconds": 3.0},
        ]
    )
    assert len(steps) == 4
    assert steps[0].action == "focus_window"
    assert steps[1].ref == "e3"
    assert steps[1].retries == 2
    assert steps[2].clear_first is True


def test_browser_role_normalization_and_name_matching() -> None:
    from windows_mcp.desktop_worker import DesktopWorker

    assert DesktopWorker._normalize_browser_role("textbox") == "edit"
    assert DesktopWorker._normalize_browser_role("link") == "hyperlink"
    assert DesktopWorker._normalize_browser_role("button") == "button"
    assert DesktopWorker._browser_name_matches("Search YouTube", "search", False)
    assert DesktopWorker._browser_name_matches("Search", "Search", True)
    assert not DesktopWorker._browser_name_matches("Search YouTube", "search", True)
    with pytest.raises(ValueError, match="Unsupported browser role"):
        DesktopWorker._normalize_browser_role("not-a-browser-role")


def test_browser_sequence_steps_are_validated() -> None:
    steps = validate_sequence_steps(
        [
            {
                "action": "browser_action",
                "browser_cmd": "wait_for_element",
                "query": "Search",
                "control_type": "Edit",
                "timeout_seconds": 3.0,
                "poll_interval_ms": 50,
            },
            {
                "action": "browser_action",
                "browser_cmd": "fill_element",
                "query": "Search",
                "control_type": "Edit",
                "text": "Windows MCP browser benchmark",
                "clear_first": True,
            },
            {
                "action": "browser_action",
                "browser_cmd": "click_element",
                "query": "Search",
                "control_type": "Button",
                "exact_match": True,
            },
        ]
    )
    assert len(steps) == 3
    assert steps[0].browser_cmd == "wait_for_element"
    assert steps[1].text == "Windows MCP browser benchmark"
    assert steps[2].exact_match is True


def test_browser_sequence_raises_when_wait_condition_is_not_met(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from windows_mcp.desktop_worker import DesktopWorker

    worker = DesktopWorker.__new__(DesktopWorker)
    monkeypatch.setattr(
        worker,
        "_browser_action",
        lambda **_kwargs: {"ok": False, "error": "Element did not appear."},
    )
    step = validate_sequence_steps(
        [
            {
                "action": "browser_action",
                "browser_cmd": "wait_for_element",
                "query": "Missing button",
                "control_type": "Button",
                "timeout_seconds": 0.2,
            }
        ]
    )[0]
    with pytest.raises(RuntimeError, match="Element did not appear"):
        worker._execute_single_step(step, None)


def test_validate_sequence_steps_rejects_empty_and_extra_fields() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        validate_sequence_steps([])
    with pytest.raises(ValueError, match="invalid"):
        validate_sequence_steps([{"action": "click", "eval": "__import__('os')"}])
    with pytest.raises(ValueError, match="invalid"):
        validate_sequence_steps([{"action": "arbitrary_python_exec"}])
    with pytest.raises(ValueError, match="exceed"):
        validate_sequence_steps([{"action": "wait", "seconds": 0.01}] * 45)


# ---------------------------------------------------------------------------
# Element cache tests
# ---------------------------------------------------------------------------
def test_window_element_cache_lookup_and_invalidation() -> None:
    cache = WindowElementCache(ttl_seconds=5.0)
    el1 = CachedElement(
        ref="e1",
        index=0,
        depth=2,
        control_type="Button",
        name="Import Mod(s)",
        automation_id="btnImport",
        enabled=True,
        center_x=100,
        center_y=200,
        rect=(50, 180, 150, 220),
    )
    el2 = CachedElement(
        ref="e2",
        index=1,
        depth=2,
        control_type="Edit",
        name="File name:",
        automation_id="1148",
        enabled=True,
        center_x=300,
        center_y=400,
        rect=(200, 380, 400, 420),
        value="",
    )
    cache.store(1001, "FIFA Mod Manager", (0, 0, 800, 600), {"hwnd": 1001}, [el1, el2])

    # Ref hit
    ref_hit = cache.get_by_ref("e1")
    assert ref_hit is not None
    assert ref_hit[0] == 1001
    assert ref_hit[1].name == "Import Mod(s)"

    # Name substring & control_type hit
    name_hit = cache.find_by_name(
        1001, "FIFA Mod Manager", (0, 0, 800, 600), "import", control_type="Button"
    )
    assert name_hit is not None and name_hit.ref == "e1"

    # Title change invalidates snapshot/name lookup
    assert cache.find_by_name(1001, "Different Title", (0, 0, 800, 600), "import") is None
    # Rect resize invalidates snapshot/name lookup
    assert cache.get_snapshot(1001, "FIFA Mod Manager", (0, 0, 900, 600)) is None

    # TTL expiration invalidates ref lookup
    short_cache = WindowElementCache(ttl_seconds=0.05)
    short_cache.store(1001, "Win", (0, 0, 100, 100), {"hwnd": 1001}, [el1])
    time.sleep(0.08)
    assert short_cache.get_by_ref("e1") is None


# ---------------------------------------------------------------------------
# Tool registration & Preview auth/lifecycle tests
# ---------------------------------------------------------------------------
def test_server_registers_desktop_and_browser_tools() -> None:
    srv = build_server()
    tools = asyncio.run(srv.list_tools())
    names = {t.name for t in tools}
    expected = {
        "get_pc_info",
        "win_exec",
        "win_read_file",
        "win_write_file",
        "win_write_files",
        "win_list_directory",
        "win_get_file_info",
        "win_list_windows",
        "win_focus_window",
        "win_ui_tree",
        "win_screenshot",
        "win_click",
        "win_type",
        "win_hotkey",
        "win_scroll",
        "win_drag",
        "win_launch_app",
        "win_open_url",
        "win_run_sequence",
        "win_snapshot",
        "win_preview_control",
        "win_browser_action",
    }
    expected_browser = {
        "browser_status",
        "browser_navigate",
        "browser_navigate_back",
        "browser_snapshot",
        "browser_find",
        "browser_click",
        "browser_hover",
        "browser_drag",
        "browser_select_option",
        "browser_type",
        "browser_press_key",
        "browser_fill_form",
        "browser_wait_for",
        "browser_handle_dialog",
        "browser_tabs",
        "browser_close",
        "browser_resize",
        "browser_workflow",
    }
    assert expected.issubset(names)
    assert expected_browser.issubset(names)
    assert len(names) == 40


def test_preview_manager_lifecycle_and_cookie() -> None:
    mgr = PreviewSessionManager(
        owner_password="super-secret-password-99",
        enabled_by_default=False,
        default_fps=6,
        max_fps=12,
    )
    assert mgr.active is False
    st = mgr.start(fps=99, scale=0.5, quality=70)
    assert st["active"] is True
    assert st["fps"] == 12  # clamped to max_fps
    assert st["ephemeral_no_recording"] is True

    cookie = mgr.create_session_cookie()
    assert mgr.verify_session_cookie(cookie) is True
    assert mgr.verify_session_cookie(cookie + "tampered") is False
    assert mgr.verify_session_cookie("bad:cookie") is False

    st2 = mgr.stop()
    assert st2["active"] is False


def test_preview_routes_require_auth(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    security = TransportSecuritySettings(allowed_hosts=list(settings.allowed_hosts))
    app = build_oauth_app(settings, security)

    with TestClient(app, base_url="http://localhost") as client:
        # Unauthenticated /preview redirects to login; /preview/stream returns 401
        r_page = client.get("/preview", follow_redirects=False)
        assert r_page.status_code == 302
        assert r_page.headers["location"] == "/preview/login"

        r_stream = client.get("/preview/stream")
        assert r_stream.status_code == 401

        # Wrong passphrase rejected
        r_bad = client.post("/preview/login", data={"password": "wrong"})
        assert "Wrong passphrase" in r_bad.text

        # Correct owner passphrase sets session cookie and unlocks /preview
        r_ok = client.post(
            "/preview/login",
            data={"password": settings.oauth_owner_password},
            follow_redirects=False,
        )
        assert r_ok.status_code == 302
        assert r_ok.headers["location"] == "/preview"

        # Preview starts OFF by default -> /preview/stream returns 409 until started
        r_stopped = client.get("/preview/stream")
        assert r_stopped.status_code == 409

        # Health route untouched
        r_health = client.get("/health")
        assert r_health.status_code == 200


# ---------------------------------------------------------------------------
# Live Windows integration smoke tests
# ---------------------------------------------------------------------------
@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop integration tests")
def test_windows_worker_live_smoke() -> None:
    async def _run() -> None:
        w = get_desktop_worker()
        w.start()
        lw = await w.list_windows()
        assert lw["screen_width"] > 0 and lw["screen_height"] > 0
        assert isinstance(lw["windows"], list)

        ss = await w.take_screenshot(scale=0.5, quality=60, include_base64=False)
        assert ss["capture_backend"] == "mss"
        assert ss["bytes"] > 1000

        # Non-destructive batched sequence (wait + screenshot)
        seq = await w.run_sequence(
            [
                {"action": "wait", "seconds": 0.05},
                {"action": "screenshot", "scale": 0.5, "quality": 60, "include_base64": False},
            ],
            show_hud=False,
            respect_user_input=False,
        )
        assert seq["ok"] is True
        assert seq["steps_executed"] == 2

    asyncio.run(_run())
