"""Tests for the safe Playwright MCP bridge and workflow validation."""

import asyncio
from types import SimpleNamespace

import pytest

from windows_mcp.playwright_bridge import (
    PLAYWRIGHT_MCP_PACKAGE,
    PLAYWRIGHT_TOOL_ALLOWLIST,
    PlaywrightMCPBridge,
    _playwright_subprocess_env,
    _resolve_cached_playwright_cli,
    _text_from_result,
)


def test_playwright_package_is_pinned():
    assert PLAYWRIGHT_MCP_PACKAGE == "@playwright/mcp@0.0.88"


def test_playwright_subprocess_prefers_ipv4_for_extension_relay(monkeypatch):
    monkeypatch.setenv("NODE_OPTIONS", "--trace-warnings")
    env = _playwright_subprocess_env()
    assert env["NODE_OPTIONS"] == "--trace-warnings --dns-result-order=ipv4first"


def test_playwright_subprocess_does_not_duplicate_ipv4_option(monkeypatch):
    monkeypatch.setenv("NODE_OPTIONS", "--dns-result-order=ipv4first --trace-warnings")
    env = _playwright_subprocess_env()
    assert env["NODE_OPTIONS"].count("--dns-result-order=ipv4first") == 1


def test_remote_allowlist_excludes_arbitrary_execution_and_uploads():
    assert "browser_navigate" in PLAYWRIGHT_TOOL_ALLOWLIST
    assert "browser_snapshot" in PLAYWRIGHT_TOOL_ALLOWLIST
    assert "browser_run_code_unsafe" not in PLAYWRIGHT_TOOL_ALLOWLIST
    assert "browser_evaluate" not in PLAYWRIGHT_TOOL_ALLOWLIST
    assert "browser_file_upload" not in PLAYWRIGHT_TOOL_ALLOWLIST
    assert "browser_drop" not in PLAYWRIGHT_TOOL_ALLOWLIST


def test_text_from_result_truncates():
    result = SimpleNamespace(content=[SimpleNamespace(text="A" * 12, type="text")])
    text = _text_from_result(result, limit=8)
    assert text.startswith("A" * 8)
    assert "[output truncated]" in text


def test_text_from_result_marks_omitted_images():
    result = SimpleNamespace(content=[SimpleNamespace(text=None, type="image")])
    assert "Image output omitted" in _text_from_result(result, limit=100)


def test_status_does_not_launch_browser():
    bridge = PlaywrightMCPBridge(enabled=True)
    result = bridge.status()
    assert result["enabled"] is True
    assert result["running"] is False
    assert result["browser_mode"] == "dedicated-brave-profile"

def test_status_identifies_existing_brave_extension_mode():
    bridge = PlaywrightMCPBridge(
        enabled=True,
        cdp_endpoint="extension://chrome?executablePath=C:/Brave/brave.exe",
    )
    assert bridge.status()["browser_mode"] == "brave-extension"


def test_lifespan_start_keeps_the_bridge_managed_outside_request_scopes(monkeypatch):
    bridge = PlaywrightMCPBridge()

    async def fake_start_locked():
        bridge._session = object()
        bridge._available_tools = {"browser_navigate", "browser_snapshot"}

    monkeypatch.setattr(bridge, "_start_locked", fake_start_locked)
    asyncio.run(bridge.start())

    assert bridge._startup_managed is True
    assert bridge.status()["running"] is True


def test_failed_lifespan_start_does_not_retry_inside_a_tool_request(monkeypatch):
    bridge = PlaywrightMCPBridge()

    async def fail_start_locked():
        raise OSError("relay startup failed")

    monkeypatch.setattr(bridge, "_start_locked", fail_start_locked)

    async def run():
        with pytest.raises(OSError, match="relay startup failed"):
            await bridge.start()
        with pytest.raises(RuntimeError, match="service lifespan"):
            await bridge.call("browser_navigate", {"url": "https://example.com"})

    asyncio.run(run())
    assert bridge._startup_managed is True
    assert "relay startup failed" in bridge._startup_error


def test_disabled_bridge_rejects_calls_before_start():
    bridge = PlaywrightMCPBridge(enabled=False)

    async def run():
        with pytest.raises(RuntimeError, match="disabled"):
            await bridge.call("browser_navigate", {"url": "https://example.com"})

    asyncio.run(run())


def test_workflow_batches_safe_calls_and_preserves_order(monkeypatch):
    bridge = PlaywrightMCPBridge()

    async def fake_call(tool_name, arguments=None):
        return {"ok": True, "content": f"{tool_name}:{arguments}"}

    monkeypatch.setattr(bridge, "_call_locked", fake_call)

    result = asyncio.run(
        bridge.workflow(
            [
                {"tool": "browser_navigate", "arguments": {"url": "https://example.com"}},
                {"tool": "browser_snapshot", "arguments": {"depth": 4}},
            ]
        )
    )

    assert result["ok"] is True
    assert result["completed_steps"] == 2
    assert [item["tool"] for item in result["results"]] == [
        "browser_navigate",
        "browser_snapshot",
    ]


@pytest.mark.parametrize(
    "steps",
    [
        [{"tool": "browser_run_code_unsafe", "arguments": {"code": "() => 1"}}],
        [{"tool": "browser_evaluate", "arguments": {"function": "() => 1"}}],
        [{"tool": "browser_file_upload", "arguments": {"paths": ["secret.txt"]}}],
    ],
)
def test_workflow_rejects_unsafe_tool_names(steps):
    bridge = PlaywrightMCPBridge()

    async def run():
        with pytest.raises(ValueError, match="disabled Playwright tool"):
            await bridge.workflow(steps)

    asyncio.run(run())


def test_workflow_enforces_step_limit():
    bridge = PlaywrightMCPBridge()
    steps = [{"tool": "browser_snapshot", "arguments": {}}] * 21

    async def run():
        with pytest.raises(ValueError, match="at most 20"):
            await bridge.workflow(steps)

    asyncio.run(run())


def test_resolve_cached_playwright_cli_matches_exact_version(tmp_path, monkeypatch):
    pkg_dir = tmp_path / "npm-cache" / "_npx" / "abc123" / "node_modules" / "@playwright" / "mcp"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(
        '{"name": "@playwright/mcp", "version": "0.0.88"}', encoding="utf-8"
    )
    cli_js = pkg_dir / "cli.js"
    cli_js.write_text("// stub", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert _resolve_cached_playwright_cli("@playwright/mcp@0.0.88") == cli_js
    assert _resolve_cached_playwright_cli("@playwright/mcp@0.0.89") is None
