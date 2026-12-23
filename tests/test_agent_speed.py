"""Tests for the model-facing result shaping and fewer-retry behaviour.

These run on any OS: Windows APIs are replaced with small fakes.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from windows_mcp import desktop_worker as dw
from windows_mcp import server
from windows_mcp.results import shape_result, shaped

ELEMENT = {
    "ref": "e3",
    "index": 2,
    "depth": 4,
    "control_type": "Button",
    "name": "Save",
    "automation_id": "btnSave",
    "enabled": True,
    "center_x": 412,
    "center_y": 88,
    "rect": [380, 70, 444, 106],
}
META = {"hwnd": 7, "title": "App", "rect": {"left": 0, "top": 0, "right": 800, "bottom": 600}}
RECT = (0, 0, 800, 600)


def test_elements_become_one_line_each() -> None:
    out = json.loads(shape_result({"elements": [ELEMENT, {**ELEMENT, "enabled": False}]}))
    assert out["elements"] == ['e3 Button "Save" (412,88)', 'e3 Button "Save" (412,88) disabled']


def test_screenshot_is_an_image_not_text() -> None:
    raw = b"\xff\xd8" + b"x" * 40_000
    shot = {"scale": 0.6, "base64_data": base64.b64encode(raw).decode()}
    text, image = shape_result({"final_snapshot": {"screenshot": shot}})
    assert len(text) < 400 and "base64" not in text
    assert image.data == raw


def test_successful_input_steps_drop_their_detail() -> None:
    results = [
        {"action": "click", "status": "ok", "result": {"x": 1}},
        {"action": "click", "status": "failed", "error": "boom"},
        {"action": "launch_app", "status": "ok", "result": {"window_found": False}},
    ]
    out = json.loads(shape_result({"results": results}))["results"]
    assert "result" not in out[0]
    assert out[1]["error"] == "boom"
    assert out[2]["result"] == {"window_found": False}


def test_result_is_sent_once_and_inputs_are_unchanged() -> None:
    async def run() -> None:
        built = server.build_server()
        tools = {tool.name: tool for tool in await built.list_tools()}
        assert all(tool.output_schema is None for tool in tools.values())
        sequence = tools["win_run_sequence"]
        assert sequence.input_schema["properties"]["final_snapshot"]["default"] is True
        assert set(sequence.input_schema["required"]) == {"steps"}
        snapshot = tools["win_snapshot"].input_schema["properties"]
        assert snapshot["include_screenshot"]["default"] is False

        async def echo(value: str) -> dict[str, Any]:
            return {"value": value}

        built.add_tool(shaped(echo), structured_output=False)
        result = await built.call_tool("echo", {"value": "hi"})
        assert result.structured_content is None
        assert result.content[0].text == '{"value":"hi"}'

    asyncio.run(run())


def test_bad_step_field_is_named() -> None:
    with pytest.raises(ValueError, match="'key'.*Valid fields: .*keys"):
        dw.validate_sequence_steps([{"action": "hotkey", "key": "enter"}])


def _element(ref: str = "e1") -> dw.CachedElement:
    return dw.CachedElement(ref, 0, 1, "Button", "Go", "", True, 10, 10, (0, 0, 20, 20))


def test_refs_outlive_model_thinking_time_but_not_window_changes() -> None:
    cache = dw.WindowElementCache(ttl_seconds=0.02, ref_ttl_seconds=5)
    cache.store(7, "App", RECT, META, [_element()])
    assert cache.ref_still_safe("changed", RECT)  # fresh refs behave as before
    time.sleep(0.05)
    assert cache.get_by_ref("e1") is not None
    assert cache.get_snapshot(7, "App", RECT) is None
    assert cache.ref_still_safe("App", RECT)
    assert not cache.ref_still_safe("Other page", RECT)


def test_partial_list_is_not_served_as_a_ui_tree() -> None:
    cache = dw.WindowElementCache()
    cache.store(7, "App", RECT, META, [_element()], full=False)
    assert cache.get_by_ref("e1") is not None
    assert cache.get_snapshot(7, "App", RECT) is None


class _Array:
    def __init__(self, items: list[Any]) -> None:
        self.items = items
        self.Length = len(items)

    def GetElement(self, index: int) -> Any:
        return self.items[index]


def _node(name: str) -> Any:
    return SimpleNamespace(
        CachedBoundingRectangle=SimpleNamespace(left=0, top=0, right=20, bottom=20),
        CachedControlType=50005,
        CachedName=name,
        CachedAutomationId="",
        CachedIsEnabled=True,
    )


def test_page_links_are_clickable_and_refs_are_never_reused(monkeypatch: Any) -> None:
    root = SimpleNamespace(
        FindFirstBuildCache=lambda *a: None,
        FindAllBuildCache=lambda *a: _Array([_node("Docs"), _node("Blog")]),
    )
    worker = dw.DesktopWorker()
    worker._uia = SimpleNamespace(
        ElementFromHandle=lambda h: root,
        CreatePropertyCondition=lambda *a: None,
        CreateTrueCondition=lambda: None,
    )
    worker._uia_mod = SimpleNamespace(TreeScope_Descendants=4)
    monkeypatch.setattr(dw, "win32gui", SimpleNamespace(GetForegroundWindow=lambda: 7))
    monkeypatch.setattr(dw, "_window_info", lambda *a: META)
    monkeypatch.setattr(worker, "_resolve_hwnd", lambda **k: 7)
    monkeypatch.setattr(worker, "_build_cache_request", lambda **k: None)

    first = [link["ref"] for link in worker._read_page_text()["interactive_links"]]
    assert first == ["e1", "e2"]
    assert worker._cache.get_by_ref("e2")[1].name == "Blog"
    second = [link["ref"] for link in worker._read_page_text()["interactive_links"]]
    assert second == ["e3", "e4"]
    assert worker._cache.get_by_ref("e2") is None


def test_wait_until_stable(monkeypatch: Any) -> None:
    worker = dw.DesktopWorker()
    frames = iter([0, 0, 0b1111, 0b111111])
    monkeypatch.setattr(worker, "_screen_hash", lambda: next(frames, 0b111111))
    started = time.monotonic()
    worker._wait_until_stable(0, quiet_seconds=0.2)
    assert 0.4 <= time.monotonic() - started < 1.5

    # a screen that never settles (video) is capped by the timeout
    counter = iter(range(10_000))
    monkeypatch.setattr(worker, "_screen_hash", lambda: 0 if next(counter) % 2 else 0xFF)
    started = time.monotonic()
    worker._wait_until_stable(timeout_seconds=0.5)
    assert time.monotonic() - started < 0.8


def test_sequence_returns_final_elements(monkeypatch: Any) -> None:
    worker = dw.DesktopWorker()
    monkeypatch.setattr(worker, "_wait_until_stable", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_snapshot", lambda **k: {"elements": [ELEMENT]})
    out = worker._run_sequence(
        dw.validate_sequence_steps([{"action": "wait", "seconds": 0}]),
        show_hud=False,
        respect_user_input=False,
        final_snapshot=True,
    )
    assert out["ok"] and out["final_snapshot"]["elements"] == [ELEMENT]


def test_click_by_old_ref_refuses_a_changed_window(monkeypatch: Any) -> None:
    worker = dw.DesktopWorker()
    worker._cache = dw.WindowElementCache(ttl_seconds=0.0, ref_ttl_seconds=60)
    worker._cache.store(7, "Old page", RECT, META, [_element()])
    fake = SimpleNamespace(IsWindow=lambda h: True, GetForegroundWindow=lambda: 7)
    monkeypatch.setattr(dw, "win32gui", fake)
    monkeypatch.setattr(dw, "_window_info", lambda *a: META)  # title is now "App"
    monkeypatch.setattr(worker, "_check_failsafe", lambda: None)
    time.sleep(0.02)
    with pytest.raises(ValueError, match="Window changed"):
        worker._click(ref="e1")


def test_ui_tree_refs_are_unique_between_listings(monkeypatch: Any) -> None:
    root = SimpleNamespace(GetCachedChildren=lambda: _Array([_node("Docs")]))
    worker = dw.DesktopWorker()
    worker._uia = SimpleNamespace(ElementFromHandleBuildCache=lambda *a: root)
    monkeypatch.setattr(dw, "win32gui", SimpleNamespace(GetForegroundWindow=lambda: 7))
    monkeypatch.setattr(dw, "_window_info", lambda *a: META)
    monkeypatch.setattr(dw, "_get_screen_size", lambda: (800, 600))
    monkeypatch.setattr(worker, "_resolve_hwnd", lambda **k: 7)
    monkeypatch.setattr(worker, "_build_cache_request", lambda **k: None)

    def refs() -> list[str]:
        tree = worker._get_ui_tree(use_cache=False, max_depth=1)
        return [element["ref"] for element in tree["elements"]]

    assert refs() == ["e1"]
    assert refs() == ["e2"]
