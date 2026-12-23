"""Before/After performance benchmark suite for Windows_MCP desktop automation."""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil


def _stats(samples_ms: list[float]) -> dict[str, float]:
    s = sorted(samples_ms)
    n = len(s)
    if n == 0:
        return {"count": 0, "avg_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "min_ms": 0.0, "max_ms": 0.0}
    p50 = statistics.median(s)
    p95_idx = min(n - 1, max(0, int(round(0.95 * (n - 1)))))
    return {
        "count": n,
        "avg_ms": round(statistics.mean(s), 2),
        "p50_ms": round(p50, 2),
        "p95_ms": round(s[p95_idx], 2),
        "min_ms": round(s[0], 2),
        "max_ms": round(s[-1], 2),
    }


def _launch_clean_notepad() -> tuple[int, int]:
    """Launch a fresh Notepad window and return (pid, hwnd)."""
    import win32con
    import win32gui
    import win32process

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = win32con.SW_SHOWNORMAL
    proc = subprocess.Popen(
        ["notepad.exe"],
        startupinfo=si,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    deadline = time.monotonic() + 10.0
    found_hwnd = 0
    found_pid = proc.pid
    while time.monotonic() < deadline:
        def _cb(hwnd: int, _extra: Any) -> bool:
            nonlocal found_hwnd, found_pid
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if "notepad" in title.lower():
                _, wpid = win32process.GetWindowThreadProcessId(hwnd)
                found_hwnd = hwnd
                found_pid = wpid
                return False
            return True
        try:
            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass
        if found_hwnd:
            time.sleep(0.4)
            return found_pid, found_hwnd
        time.sleep(0.15)
    raise RuntimeError("Timed out waiting for Notepad window for benchmark.")


def _kill_pid(pid: int) -> None:
    try:
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except Exception:
        pass


async def run_before() -> dict[str, Any]:
    from windows_mcp.gui_win import (
        gui_click,
        gui_focus_window,
        gui_get_ui_tree,
        gui_list_windows,
        gui_press_hotkey,
        gui_take_screenshot,
        gui_type_text,
    )

    proc = psutil.Process()
    proc.cpu_percent(interval=None)
    rss_start_mb = round(proc.memory_info().rss / (1024 * 1024), 2)

    pid, hwnd = _launch_clean_notepad()
    try:
        await gui_focus_window(hwnd=hwnd)
        time.sleep(0.2)

        # 1. Window discovery
        win_ms: list[float] = []
        for _ in range(15):
            t0 = time.perf_counter()
            await gui_list_windows()
            win_ms.append((time.perf_counter() - t0) * 1000)

        # 2. UIA tree inspection
        uia_ms: list[float] = []
        doc_name = "Text editor"
        for _ in range(6):
            t0 = time.perf_counter()
            tree = await gui_get_ui_tree(hwnd=hwnd, max_depth=5, max_elements=100, interactive_only=True)
            uia_ms.append((time.perf_counter() - t0) * 1000)
            for e in tree["elements"]:
                if e["control_type"] in ("Document", "Edit") and e["name"]:
                    doc_name = e["name"]
                    break

        # 3. Element-based clicking (by name -> triggers full tree scan in old code!)
        click_ms: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            await gui_click(window_title="Notepad", element_name=doc_name)
            click_ms.append((time.perf_counter() - t0) * 1000)

        # 4. Keyboard execution (type + clear hotkey)
        kbd_ms: list[float] = []
        for i in range(5):
            t0 = time.perf_counter()
            await gui_type_text(f"bench-{i}", press_enter=False, clear_first=True, use_clipboard=True)
            kbd_ms.append((time.perf_counter() - t0) * 1000)

        # 5. Screenshot capture (PIL ImageGrab)
        ss_ms: list[float] = []
        ss_bytes = 0
        for _ in range(10):
            t0 = time.perf_counter()
            ss = await gui_take_screenshot(scale=0.65, quality=70, include_base64=True)
            ss_ms.append((time.perf_counter() - t0) * 1000)
            ss_bytes = ss["bytes"]

        # 6. Multi-action 6-step workflow (separate calls, local-only time)
        seq_ms: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            await gui_focus_window(hwnd=hwnd)
            await gui_get_ui_tree(hwnd=hwnd, max_depth=5, max_elements=100, interactive_only=True)
            await gui_click(window_title="Notepad", element_name=doc_name)
            await gui_type_text("sequence-before", press_enter=False, clear_first=True, use_clipboard=True)
            await gui_press_hotkey(["ctrl", "a"])
            await gui_press_hotkey(["backspace"])
            await gui_take_screenshot(scale=0.65, quality=70, include_base64=False)
            seq_ms.append((time.perf_counter() - t0) * 1000)

        cpu_pct = round(proc.cpu_percent(interval=None), 2)
        rss_end_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
        ss_stats = _stats(ss_ms)
        est_fps = round(1000.0 / ss_stats["avg_ms"], 1) if ss_stats["avg_ms"] > 0 else 0.0

        return {
            "mode": "before",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "window_discovery": _stats(win_ms),
            "ui_tree_inspection": _stats(uia_ms),
            "element_click_by_name": _stats(click_ms),
            "keyboard_type_clear": _stats(kbd_ms),
            "screenshot_capture": {**ss_stats, "bytes": ss_bytes, "max_single_thread_fps": est_fps},
            "multi_action_7step_local": _stats(seq_ms),
            "mcp_round_trips_for_7step": 7,
            "process_rss_start_mb": rss_start_mb,
            "process_rss_end_mb": rss_end_mb,
            "process_cpu_pct": cpu_pct,
        }
    finally:
        await gui_press_hotkey(["ctrl", "a"])
        await gui_press_hotkey(["backspace"])
        _kill_pid(pid)


async def run_after() -> dict[str, Any]:
    from windows_mcp.desktop_worker import get_desktop_worker, shutdown_desktop_worker

    worker = get_desktop_worker()
    worker.start()

    proc = psutil.Process()
    proc.cpu_percent(interval=None)
    rss_start_mb = round(proc.memory_info().rss / (1024 * 1024), 2)

    pid, hwnd = _launch_clean_notepad()
    try:
        await worker.focus_window(hwnd=hwnd)
        time.sleep(0.2)

        # 1. Window discovery
        win_ms: list[float] = []
        for _ in range(15):
            t0 = time.perf_counter()
            await worker.list_windows()
            win_ms.append((time.perf_counter() - t0) * 1000)

        # 2. UIA tree / snapshot inspection (fresh vs cached)
        uia_fresh_ms: list[float] = []
        doc_ref = ""
        doc_name = "Text editor"
        for _ in range(6):
            worker.invalidate_cache()
            t0 = time.perf_counter()
            tree = await worker.get_ui_tree(hwnd=hwnd, max_depth=5, max_elements=100, interactive_only=True)
            uia_fresh_ms.append((time.perf_counter() - t0) * 1000)
            for e in tree["elements"]:
                if e["control_type"] in ("Document", "Edit"):
                    doc_ref = e["ref"]
                    if e["name"]:
                        doc_name = e["name"]
                    break

        uia_cached_ms: list[float] = []
        for _ in range(10):
            t0 = time.perf_counter()
            await worker.get_ui_tree(hwnd=hwnd, max_depth=5, max_elements=100, interactive_only=True)
            uia_cached_ms.append((time.perf_counter() - t0) * 1000)

        # 3a. Element click via cached ref (zero re-scan!)
        click_ref_ms: list[float] = []
        for _ in range(6):
            t0 = time.perf_counter()
            await worker.click(ref=doc_ref)
            click_ref_ms.append((time.perf_counter() - t0) * 1000)

        # 3b. Element click via targeted name lookup (uncached!)
        click_name_ms: list[float] = []
        for _ in range(5):
            worker.invalidate_cache()
            t0 = time.perf_counter()
            await worker.click(window_title="Notepad", element_name=doc_name)
            click_name_ms.append((time.perf_counter() - t0) * 1000)

        # 4. Keyboard execution
        kbd_ms: list[float] = []
        for i in range(5):
            t0 = time.perf_counter()
            await worker.type_text(f"bench-{i}", press_enter=False, clear_first=True, use_clipboard=True)
            kbd_ms.append((time.perf_counter() - t0) * 1000)

        # 5. Fast screenshot capture (mss)
        ss_ms: list[float] = []
        ss_bytes = 0
        for _ in range(15):
            t0 = time.perf_counter()
            ss = await worker.take_screenshot(scale=0.65, quality=70, include_base64=True)
            ss_ms.append((time.perf_counter() - t0) * 1000)
            ss_bytes = ss["bytes"]

        # 6. Continuous capture burst (30 frames via mss -> real FPS & dropped frames)
        t_stream0 = time.perf_counter()
        stream_frames = 0
        stream_bytes = 0
        for _ in range(30):
            frame = await worker.capture_jpeg_frame(scale=0.6, quality=65)
            if frame:
                stream_frames += 1
                stream_bytes += len(frame)
        stream_dur = time.perf_counter() - t_stream0
        stream_fps = round(stream_frames / stream_dur, 1) if stream_dur > 0 else 0.0

        # 7. Batched 7-step workflow via win_run_sequence (1 single MCP call!)
        seq_steps = [
            {"action": "focus_window", "hwnd": hwnd},
            {"action": "ui_tree", "hwnd": hwnd, "max_depth": 5, "max_elements": 100},
            {"action": "click", "window_title": "Notepad", "element_name": doc_name},
            {"action": "type", "text": "sequence-after", "clear_first": True, "use_clipboard": True},
            {"action": "hotkey", "keys": ["ctrl", "a"]},
            {"action": "hotkey", "keys": ["backspace"]},
            {"action": "screenshot", "scale": 0.65, "quality": 70, "include_base64": False},
        ]
        seq_ms: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            res = await worker.run_sequence(seq_steps, show_hud=False)
            if not res["ok"]:
                raise RuntimeError(f"Sequence failed: {res}")
            seq_ms.append((time.perf_counter() - t0) * 1000)

        cpu_pct = round(proc.cpu_percent(interval=None), 2)
        rss_end_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
        ss_stats = _stats(ss_ms)
        est_fps = round(1000.0 / ss_stats["avg_ms"], 1) if ss_stats["avg_ms"] > 0 else 0.0

        return {
            "mode": "after",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "window_discovery": _stats(win_ms),
            "ui_tree_inspection_fresh": _stats(uia_fresh_ms),
            "ui_tree_inspection_cached": _stats(uia_cached_ms),
            "element_click_by_ref_cached": _stats(click_ref_ms),
            "element_click_by_name_targeted": _stats(click_name_ms),
            "keyboard_type_clear": _stats(kbd_ms),
            "screenshot_capture_mss": {**ss_stats, "bytes": ss_bytes, "max_single_thread_fps": est_fps},
            "continuous_mjpeg_burst_30f": {
                "frames": stream_frames,
                "dropped_frames": 30 - stream_frames,
                "duration_s": round(stream_dur, 3),
                "fps": stream_fps,
                "avg_frame_bytes": round(stream_bytes / max(1, stream_frames)),
            },
            "batched_7step_win_run_sequence": _stats(seq_ms),
            "mcp_round_trips_for_7step": 1,
            "process_rss_start_mb": rss_start_mb,
            "process_rss_end_mb": rss_end_mb,
            "process_cpu_pct": cpu_pct,
        }
    finally:
        await worker.press_hotkey(["ctrl", "a"])
        await worker.press_hotkey(["backspace"])
        _kill_pid(pid)
        shutdown_desktop_worker()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("before", "after"), required=True)
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    data = asyncio.run(run_before() if args.mode == "before" else run_after())
    text = json.dumps(data, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
