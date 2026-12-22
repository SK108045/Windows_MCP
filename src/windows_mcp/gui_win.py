"""Windows desktop GUI automation, UI Automation (UIA), and screenshot tools."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import os
import shlex
import subprocess
import sys
import time
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import comtypes
import pyperclip
import win32con
import win32gui
import win32process
from PIL import Image, ImageDraw, ImageGrab
import warnings
warnings.filterwarnings('ignore', message='Revert to STA COM threading mode')
from pywinauto import Desktop

from .config import Settings

# ---------------------------------------------------------------------------
# DPI awareness (ensures ImageGrab, win32gui, UIA, and SendInput share 1:1 px)
# ---------------------------------------------------------------------------
def _enable_dpi_awareness() -> None:
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


VK_MAP: dict[str, int] = {
    "backspace": 0x08, "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12, "menu": 0x12,
    "pause": 0x13, "capslock": 0x14,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "insert": 0x2D, "ins": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C, "apps": 0x5D,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "numlock": 0x90, "scrolllock": 0x91,
    "-": 0xBD, "minus": 0xBD, "=": 0xBB, "plus": 0xBB,
    "[": 0xDB, "]": 0xDD, "\\": 0xDC, ";": 0xBA, "'": 0xDE,
    ",": 0xBC, ".": 0xBE, "/": 0xBF, "`": 0xC0,
}
for _c in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_c] = ord(_c.upper())
for _d in "0123456789":
    VK_MAP[_d] = ord(_d)

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}

INTERACTIVE_TYPES = {
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem",
    "MenuItem", "Menu", "RadioButton", "Slider", "TabItem", "TreeItem",
    "DataItem", "SplitButton", "Document", "Spinner", "ScrollBar", "List",
    "Tree", "Tab", "DataGrid", "ToolBar",
}


def _audit(settings: Settings | None, action: str, details: dict[str, Any]) -> None:
    if settings is None:
        return
    try:
        log_path = settings.command_audit_log
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "tool": action,
            **details,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _get_screen_size() -> tuple[int, int]:
    return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


def _get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _check_failsafe() -> None:
    cx, cy = _get_cursor_pos()
    if cx <= 0 and cy <= 0:
        raise RuntimeError(
            "GUI failsafe triggered: mouse cursor is at top-left corner (0, 0). "
            "Move cursor away from (0, 0) to resume."
        )


def _send_inputs(inputs: list[INPUT]) -> None:
    if not inputs:
        return
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _mouse_event(flags: int, mouse_data: int = 0) -> None:
    inp = INPUT(
        type=INPUT_MOUSE,
        mi=MOUSEINPUT(dx=0, dy=0, mouseData=mouse_data & 0xFFFFFFFF, dwFlags=flags, time=0, dwExtraInfo=0),
    )
    _send_inputs([inp])


def _key_vk(vk: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    return INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0),
    )


def _send_unicode_char(ch: str) -> None:
    code = ord(ch)
    down = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0))
    up = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0),
    )
    _send_inputs([down, up])


def _get_process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _window_info(hwnd: int, fg_hwnd: int) -> dict[str, Any]:
    title = win32gui.GetWindowText(hwnd) or ""
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    return {
        "hwnd": int(hwnd),
        "title": title,
        "process_name": _get_process_name(pid),
        "pid": int(pid),
        "rect": {
            "left": int(left),
            "top": int(top),
            "right": int(right),
            "bottom": int(bottom),
            "width": int(right - left),
            "height": int(bottom - top),
        },
        "is_minimized": bool(win32gui.IsIconic(hwnd)),
        "is_active": int(hwnd) == int(fg_hwnd),
    }


def _list_windows_sync(only_visible: bool = True, title_contains: str = "") -> dict[str, Any]:
    fg_hwnd = win32gui.GetForegroundWindow()
    needle = title_contains.strip().lower()
    results: list[dict[str, Any]] = []

    def _cb(hwnd: int, _extra: Any) -> bool:
        if only_visible and not win32gui.IsWindowVisible(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        if needle and needle not in title.lower():
            return True
        try:
            info = _window_info(hwnd, fg_hwnd)
            if only_visible and not info["is_minimized"] and (info["rect"]["width"] <= 0 or info["rect"]["height"] <= 0):
                return True
            results.append(info)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(_cb, None)
    sw, sh = _get_screen_size()
    cx, cy = _get_cursor_pos()
    return {
        "screen_width": sw,
        "screen_height": sh,
        "cursor_x": cx,
        "cursor_y": cy,
        "count": len(results),
        "windows": results,
    }


def _resolve_window_hwnd(title_contains: str = "", hwnd: int = 0) -> int:
    if hwnd and win32gui.IsWindow(hwnd):
        return int(hwnd)
    if title_contains.strip():
        listing = _list_windows_sync(only_visible=True, title_contains=title_contains)
        if listing["windows"]:
            return int(listing["windows"][0]["hwnd"])
        listing_all = _list_windows_sync(only_visible=False, title_contains=title_contains)
        if listing_all["windows"]:
            return int(listing_all["windows"][0]["hwnd"])
        raise ValueError(f"No window found matching title_contains={title_contains!r}")
    fg = int(win32gui.GetForegroundWindow())
    if not fg:
        raise ValueError("No active foreground window found.")
    return fg


def _focus_window_sync(
    title_contains: str = "",
    hwnd: int = 0,
    restore_if_minimized: bool = True,
    settings: Settings | None = None,
) -> dict[str, Any]:
    target = _resolve_window_hwnd(title_contains=title_contains, hwnd=hwnd)
    if restore_if_minimized and win32gui.IsIconic(target):
        win32gui.ShowWindow(target, win32con.SW_RESTORE)
        time.sleep(0.15)
    # Alt key tap reliably unlocks Windows' SetForegroundWindow restriction
    _send_inputs([_key_vk(0x12, False), _key_vk(0x12, True)])
    try:
        win32gui.BringWindowToTop(target)
    except Exception:
        pass
    try:
        win32gui.SetForegroundWindow(target)
    except Exception:
        # Fallback via AttachThreadInput
        fg = win32gui.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
        tgt_tid = win32process.GetWindowThreadProcessId(target)[0]
        if fg_tid and fg_tid != cur_tid:
            user32.AttachThreadInput(fg_tid, cur_tid, True)
        if tgt_tid and tgt_tid != cur_tid:
            user32.AttachThreadInput(tgt_tid, cur_tid, True)
        try:
            win32gui.SetForegroundWindow(target)
        finally:
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
            if tgt_tid and tgt_tid != cur_tid:
                user32.AttachThreadInput(tgt_tid, cur_tid, False)
    time.sleep(0.1)
    fg_now = win32gui.GetForegroundWindow()
    info = _window_info(target, fg_now)
    _audit(settings, "win_focus_window", {"hwnd": target, "title": info["title"]})
    return {"focused": info["is_active"], "window": info}


def _get_ui_tree_sync(
    title_contains: str = "",
    hwnd: int = 0,
    max_depth: int = 6,
    max_elements: int = 200,
    interactive_only: bool = True,
    timeout_seconds: float = 4.0,
) -> dict[str, Any]:
    comtypes.CoInitialize()
    try:
        target = _resolve_window_hwnd(title_contains=title_contains, hwnd=hwnd)
        fg = win32gui.GetForegroundWindow()
        win_meta = _window_info(target, fg)
        win = Desktop(backend="uia").window(handle=target)
        wrapper = win.wrapper_object()

        elements: list[dict[str, Any]] = []
        max_d = max(1, min(int(max_depth), 14))
        max_e = max(1, min(int(max_elements), 500))
        deadline = time.monotonic() + max(0.5, min(float(timeout_seconds), 15.0))
        timed_out = False
        visited = 0
        max_visited = 1500

        def _walk(ctrl: Any, depth: int) -> None:
            nonlocal timed_out, visited
            if len(elements) >= max_e or depth > max_d or visited >= max_visited:
                return
            if time.monotonic() >= deadline:
                timed_out = True
                return
            try:
                children = ctrl.children()
            except Exception:
                return
            for child in children:
                if len(elements) >= max_e or visited >= max_visited:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                visited += 1
                try:
                    ei = child.element_info
                    rect = ei.rectangle
                    w = int(rect.right - rect.left)
                    h = int(rect.bottom - rect.top)
                    if w <= 0 or h <= 0:
                        continue
                    ctype = getattr(ei, "control_type", "") or ""
                    name = (getattr(ei, "name", "") or "").strip()
                    auto_id = (getattr(ei, "automation_id", "") or "").strip()
                    enabled = bool(getattr(ei, "enabled", True))
                    include = (
                        (not interactive_only)
                        or (ctype in INTERACTIVE_TYPES)
                        or (ctype == "Text" and bool(name))
                    )
                    if include and (name or auto_id or ctype in {"Edit", "ComboBox", "CheckBox", "Button"}):
                        val = ""
                        if ctype in {"Edit", "ComboBox"}:
                            try:
                                val = (child.legacy_properties().get("Value") or "")[:200]
                            except Exception:
                                val = ""
                        elif ctype == "CheckBox":
                            try:
                                val = str(child.get_toggle_state())
                            except Exception:
                                val = ""
                        entry: dict[str, Any] = {
                            "index": len(elements),
                            "depth": depth,
                            "control_type": ctype,
                            "name": name[:160],
                            "automation_id": auto_id[:100],
                            "enabled": enabled,
                            "center_x": int((rect.left + rect.right) // 2),
                            "center_y": int((rect.top + rect.bottom) // 2),
                            "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                        }
                        if val:
                            entry["value"] = val
                        elements.append(entry)
                    _walk(child, depth + 1)
                except Exception:
                    continue

        _walk(wrapper, 1)
        sw, sh = _get_screen_size()
        return {
            "window": win_meta,
            "screen_width": sw,
            "screen_height": sh,
            "returned_count": len(elements),
            "visited_nodes": visited,
            "timed_out": timed_out,
            "truncated": len(elements) >= max_e or timed_out,
            "elements": elements,
        }
    finally:
        comtypes.CoUninitialize()

def _take_screenshot_sync(
    scale: float = 0.7,
    quality: int = 75,
    region: str = "",
    window_title: str = "",
    save_path: str = "",
    include_base64: bool = True,
    draw_cursor: bool = True,
    settings: Settings | None = None,
) -> dict[str, Any]:
    sw, sh = _get_screen_size()
    cx, cy = _get_cursor_pos()

    bbox: tuple[int, int, int, int] | None = None
    origin_x, origin_y = 0, 0
    if window_title.strip():
        hwnd = _resolve_window_hwnd(title_contains=window_title)
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        l = max(0, l)
        t = max(0, t)
        r = min(sw, r)
        b = min(sh, b)
        if r > l and b > t:
            bbox = (l, t, r, b)
            origin_x, origin_y = l, t
    elif region.strip():
        parts = [int(p.strip()) for p in region.split(",")]
        if len(parts) != 4:
            raise ValueError("region must be 'x,y,width,height'")
        rx, ry, rw, rh = parts
        bbox = (max(0, rx), max(0, ry), min(sw, rx + rw), min(sh, ry + rh))
        origin_x, origin_y = bbox[0], bbox[1]

    img = ImageGrab.grab(bbox=bbox, all_screens=False)
    orig_w, orig_h = img.size

    if draw_cursor:
        rel_x = cx - origin_x
        rel_y = cy - origin_y
        if 0 <= rel_x < orig_w and 0 <= rel_y < orig_h:
            draw = ImageDraw.Draw(img)
            r = 8
            draw.ellipse((rel_x - r, rel_y - r, rel_x + r, rel_y + r), outline=(255, 40, 40), width=2)
            draw.line((rel_x - 12, rel_y, rel_x + 12, rel_y), fill=(255, 40, 40), width=2)
            draw.line((rel_x, rel_y - 12, rel_x, rel_y + 12), fill=(255, 40, 40), width=2)

    clamped_scale = max(0.2, min(float(scale), 1.0))
    if clamped_scale < 0.999:
        new_w = max(1, int(round(orig_w * clamped_scale)))
        new_h = max(1, int(round(orig_h * clamped_scale)))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    img = img.convert("RGB")
    q = max(25, min(int(quality), 95))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=q, optimize=True)
    raw = buf.getvalue()

    # Keep inline base64 under ~42 KB so MCP JSON responses never truncate
    while include_base64 and len(raw) > 42000 and q > 35:
        q = max(35, q - 15)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q, optimize=True)
        raw = buf.getvalue()

    if save_path.strip():
        out_path = Path(os.path.expandvars(save_path.strip())).expanduser()
    else:
        base_dir = (
            settings.command_audit_log.parent
            if settings is not None
            else Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "windows-mcp"
        )
        out_path = base_dir / "screenshots" / "latest.jpg"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(raw)

    result: dict[str, Any] = {
        "screen_width": sw,
        "screen_height": sh,
        "capture_origin_x": origin_x,
        "capture_origin_y": origin_y,
        "capture_width": orig_w,
        "capture_height": orig_h,
        "image_width": img.width,
        "image_height": img.height,
        "scale": clamped_scale,
        "quality": q,
        "cursor_x": cx,
        "cursor_y": cy,
        "bytes": len(raw),
        "mime_type": "image/jpeg",
        "saved_path": str(out_path),
    }
    if include_base64:
        result["base64_data"] = base64.b64encode(raw).decode("ascii")
    _audit(settings, "win_screenshot", {"saved_path": str(out_path), "bytes": len(raw)})
    return result


def _click_sync(
    x: int = -1,
    y: int = -1,
    button: str = "left",
    clicks: int = 1,
    window_title: str = "",
    element_name: str = "",
    control_type: str = "",
    exact_match: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    _check_failsafe()
    btn = button.strip().lower()
    if btn not in {"left", "right", "middle"}:
        raise ValueError("button must be 'left', 'right', or 'middle'")
    click_count = max(1, min(int(clicks), 3))

    matched_element: dict[str, Any] | None = None
    target_x, target_y = int(x), int(y)

    if element_name.strip():
        if window_title.strip():
            _focus_window_sync(title_contains=window_title, settings=None)
        tree = _get_ui_tree_sync(
            title_contains=window_title,
            max_depth=6,
            max_elements=400,
            interactive_only=False,
        )
        needle = element_name.strip().lower()
        ctype_needle = control_type.strip().lower()
        for el in tree["elements"]:
            if ctype_needle and el["control_type"].lower() != ctype_needle:
                continue
            el_name = el["name"].lower()
            el_aid = el["automation_id"].lower()
            hit = (el_name == needle or el_aid == needle) if exact_match else (needle in el_name or needle in el_aid)
            if hit:
                matched_element = el
                target_x = el["center_x"]
                target_y = el["center_y"]
                break
        if matched_element is None:
            raise ValueError(
                f"Element matching name={element_name!r} control_type={control_type!r} not found in window {tree['window']['title']!r}"
            )
    elif window_title.strip() and target_x < 0 and target_y < 0:
        info = _focus_window_sync(title_contains=window_title, settings=None)["window"]
        r = info["rect"]
        target_x = (r["left"] + r["right"]) // 2
        target_y = (r["top"] + r["bottom"]) // 2

    if target_x < 0 or target_y < 0:
        raise ValueError("Provide either (x, y) screen coordinates or element_name.")

    user32.SetCursorPos(target_x, target_y)
    time.sleep(0.04)

    down_flag, up_flag = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }[btn]

    for i in range(click_count):
        _mouse_event(down_flag)
        time.sleep(0.03)
        _mouse_event(up_flag)
        if i + 1 < click_count:
            time.sleep(0.06)

    _audit(settings, "win_click", {"x": target_x, "y": target_y, "button": btn, "clicks": click_count, "element": element_name})
    return {
        "clicked": True,
        "x": target_x,
        "y": target_y,
        "button": btn,
        "clicks": click_count,
        "matched_element": matched_element,
    }


def _press_hotkey_sync(keys: list[str], settings: Settings | None = None) -> dict[str, Any]:
    _check_failsafe()
    if not keys:
        raise ValueError("keys must be a non-empty list, e.g. ['ctrl', 'c'] or ['enter']")
    vks: list[int] = []
    for k in keys:
        kn = k.strip().lower()
        if kn not in VK_MAP:
            raise ValueError(f"Unknown key name: {k!r}")
        vks.append(VK_MAP[kn])

    for vk in vks:
        _send_inputs([_key_vk(vk, False)])
        time.sleep(0.02)
    for vk in reversed(vks):
        _send_inputs([_key_vk(vk, True)])
        time.sleep(0.02)

    _audit(settings, "win_hotkey", {"keys": keys})
    return {"pressed": True, "keys": keys}


def _type_text_sync(
    text: str,
    press_enter: bool = False,
    clear_first: bool = False,
    use_clipboard: bool = True,
    interval: float = 0.01,
    settings: Settings | None = None,
) -> dict[str, Any]:
    _check_failsafe()
    if clear_first:
        _press_hotkey_sync(["ctrl", "a"], settings=None)
        time.sleep(0.03)
        _press_hotkey_sync(["backspace"], settings=None)
        time.sleep(0.03)

    if use_clipboard and text:
        prev_clip: str | None = None
        try:
            prev_clip = pyperclip.paste()
        except Exception:
            prev_clip = None
        pyperclip.copy(text)
        time.sleep(0.04)
        _press_hotkey_sync(["ctrl", "v"], settings=None)
        time.sleep(0.08)
        if prev_clip is not None:
            try:
                pyperclip.copy(prev_clip)
            except Exception:
                pass
    else:
        delay = max(0.0, min(float(interval), 0.2))
        for ch in text:
            if ch == "\n":
                _press_hotkey_sync(["enter"], settings=None)
            elif ch == "\t":
                _press_hotkey_sync(["tab"], settings=None)
            else:
                _send_unicode_char(ch)
            if delay > 0:
                time.sleep(delay)

    if press_enter:
        time.sleep(0.04)
        _press_hotkey_sync(["enter"], settings=None)

    _audit(settings, "win_type", {"length": len(text), "press_enter": press_enter, "clear_first": clear_first, "use_clipboard": use_clipboard})
    return {
        "typed": True,
        "length": len(text),
        "press_enter": press_enter,
        "clear_first": clear_first,
        "method": "clipboard" if (use_clipboard and text) else "unicode_sendinput",
    }


def _scroll_sync(
    clicks: int,
    x: int = -1,
    y: int = -1,
    horizontal: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    _check_failsafe()
    if x >= 0 and y >= 0:
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
    cx, cy = _get_cursor_pos()
    delta = int(clicks) * 120
    _mouse_event(MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL, mouse_data=delta)
    _audit(settings, "win_scroll", {"clicks": clicks, "x": cx, "y": cy, "horizontal": horizontal})
    return {"scrolled": True, "clicks": clicks, "x": cx, "y": cy, "horizontal": horizontal}


def _drag_sync(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    duration: float = 0.3,
    button: str = "left",
    settings: Settings | None = None,
) -> dict[str, Any]:
    _check_failsafe()
    btn = button.strip().lower()
    if btn not in {"left", "right"}:
        raise ValueError("button must be 'left' or 'right'")
    down_flag, up_flag = (
        (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        if btn == "left"
        else (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)
    )
    user32.SetCursorPos(int(start_x), int(start_y))
    time.sleep(0.04)
    _mouse_event(down_flag)
    steps = max(8, int(max(0.05, min(float(duration), 3.0)) / 0.015))
    for step in range(1, steps + 1):
        t = step / steps
        nx = int(round(start_x + (end_x - start_x) * t))
        ny = int(round(start_y + (end_y - start_y) * t))
        user32.SetCursorPos(nx, ny)
        time.sleep(max(0.005, float(duration) / steps))
    _mouse_event(up_flag)
    _audit(settings, "win_drag", {"start": [start_x, start_y], "end": [end_x, end_y], "button": btn})
    return {"dragged": True, "start_x": start_x, "start_y": start_y, "end_x": end_x, "end_y": end_y}


def _launch_app_sync(
    target: str,
    arguments: str = "",
    working_directory: str = "",
    wait_for_window: str = "",
    wait_timeout_seconds: float = 10.0,
    settings: Settings | None = None,
) -> dict[str, Any]:
    tgt = os.path.expandvars(target.strip())
    if not tgt:
        raise ValueError("target executable or file path is required.")
    cwd = os.path.expandvars(working_directory.strip()) if working_directory.strip() else None
    if cwd is None and Path(tgt).exists() and Path(tgt).is_file():
        cwd = str(Path(tgt).parent)

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = win32con.SW_SHOWNORMAL
    pid: int | None = None
    if arguments.strip():
        cmd = [tgt, *shlex.split(arguments, posix=False)]
        proc = subprocess.Popen(cmd, cwd=cwd, startupinfo=si, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)
        pid = int(proc.pid)
    else:
        try:
            proc = subprocess.Popen([tgt], cwd=cwd, startupinfo=si, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)
            pid = int(proc.pid)
        except OSError:
            os.startfile(tgt)  # Handles .lnk, URIs, documents, shell verbs

    found_window: dict[str, Any] | None = None
    if wait_for_window.strip():
        deadline = time.monotonic() + max(0.5, min(float(wait_timeout_seconds), 60.0))
        while time.monotonic() < deadline:
            listing = _list_windows_sync(only_visible=True, title_contains=wait_for_window)
            if listing["windows"]:
                found_window = listing["windows"][0]
                break
            time.sleep(0.25)

    _audit(settings, "win_launch_app", {"target": tgt, "pid": pid, "wait_for_window": wait_for_window})
    return {
        "launched": True,
        "target": tgt,
        "pid": pid,
        "window_found": found_window is not None,
        "window": found_window,
    }


# ---------------------------------------------------------------------------
# Async wrappers for MCPServer
# ---------------------------------------------------------------------------
async def gui_list_windows(only_visible: bool = True, title_contains: str = "") -> dict[str, Any]:
    return await asyncio.to_thread(_list_windows_sync, only_visible, title_contains)


async def gui_focus_window(
    title_contains: str = "",
    hwnd: int = 0,
    restore_if_minimized: bool = True,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(_focus_window_sync, title_contains, hwnd, restore_if_minimized, settings)


async def gui_get_ui_tree(
    title_contains: str = "",
    hwnd: int = 0,
    max_depth: int = 6,
    max_elements: int = 200,
    interactive_only: bool = True,
    timeout_seconds: float = 4.0,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _get_ui_tree_sync, title_contains, hwnd, max_depth, max_elements, interactive_only, timeout_seconds
    )


async def gui_take_screenshot(
    scale: float = 0.7,
    quality: int = 75,
    region: str = "",
    window_title: str = "",
    save_path: str = "",
    include_base64: bool = True,
    draw_cursor: bool = True,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _take_screenshot_sync,
        scale,
        quality,
        region,
        window_title,
        save_path,
        include_base64,
        draw_cursor,
        settings,
    )


async def gui_click(
    x: int = -1,
    y: int = -1,
    button: str = "left",
    clicks: int = 1,
    window_title: str = "",
    element_name: str = "",
    control_type: str = "",
    exact_match: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _click_sync, x, y, button, clicks, window_title, element_name, control_type, exact_match, settings
    )


async def gui_type_text(
    text: str,
    press_enter: bool = False,
    clear_first: bool = False,
    use_clipboard: bool = True,
    interval: float = 0.01,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(_type_text_sync, text, press_enter, clear_first, use_clipboard, interval, settings)


async def gui_press_hotkey(keys: list[str], settings: Settings | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(_press_hotkey_sync, keys, settings)


async def gui_scroll(
    clicks: int,
    x: int = -1,
    y: int = -1,
    horizontal: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(_scroll_sync, clicks, x, y, horizontal, settings)


async def gui_drag(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    duration: float = 0.3,
    button: str = "left",
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(_drag_sync, start_x, start_y, end_x, end_y, duration, button, settings)


async def gui_launch_app(
    target: str,
    arguments: str = "",
    working_directory: str = "",
    wait_for_window: str = "",
    wait_timeout_seconds: float = 10.0,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _launch_app_sync, target, arguments, working_directory, wait_for_window, wait_timeout_seconds, settings
    )



def _find_browser_exe(browser: str) -> str:
    b = browser.strip().lower()
    local_app = os.getenv("LOCALAPPDATA", "")
    pf = os.getenv("ProgramFiles", r"C:\Program Files")
    pf86 = os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)")
    candidates: dict[str, list[str]] = {
        "brave": [
            rf"{pf}\BraveSoftware\Brave-Browser\Application\brave.exe",
            rf"{pf86}\BraveSoftware\Brave-Browser\Application\brave.exe",
            rf"{local_app}\BraveSoftware\Brave-Browser\Application\brave.exe",
        ],
        "chrome": [
            rf"{pf}\Google\Chrome\Application\chrome.exe",
            rf"{pf86}\Google\Chrome\Application\chrome.exe",
            rf"{local_app}\Google\Chrome\Application\chrome.exe",
        ],
        "edge": [
            rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
            rf"{pf}\Microsoft\Edge\Application\msedge.exe",
        ],
    }
    if b in candidates:
        for c in candidates[b]:
            if c and Path(c).is_file():
                return c
    return ""


def _open_url_sync(
    url: str,
    browser: str = "brave",
    new_window: bool = False,
    wait_seconds: float = 1.5,
    settings: Settings | None = None,
) -> dict[str, Any]:
    target_url = url.strip()
    if not target_url:
        raise ValueError("url is required.")
    if not target_url.startswith(("http://", "https://", "brave://", "chrome://", "file://")):
        target_url = "https://" + target_url

    exe = _find_browser_exe(browser) if browser.strip().lower() != "default" else ""
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = win32con.SW_SHOWNORMAL

    if exe:
        args = [exe]
        if new_window:
            args.append("--new-window")
        args.append(target_url)
        subprocess.Popen(args, startupinfo=si, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)
    else:
        os.startfile(target_url)

    time.sleep(max(0.2, min(float(wait_seconds), 10.0)))
    title_hint = {"brave": "Brave", "chrome": "Chrome", "edge": "Edge"}.get(browser.strip().lower(), "")
    win_info = None
    if title_hint:
        try:
            win_info = _focus_window_sync(title_contains=title_hint, settings=None)["window"]
        except Exception:
            listing = _list_windows_sync(only_visible=True, title_contains=title_hint)
            if listing["windows"]:
                win_info = listing["windows"][0]

    _audit(settings, "win_open_url", {"url": target_url, "browser": browser, "exe": exe})
    return {
        "opened": True,
        "url": target_url,
        "browser": browser,
        "exe_path": exe or "system-default",
        "window": win_info,
    }


async def gui_open_url(
    url: str,
    browser: str = "brave",
    new_window: bool = False,
    wait_seconds: float = 1.5,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(_open_url_sync, url, browser, new_window, wait_seconds, settings)


if __name__ == "__main__":
    # Direct CLI entrypoint for local testing and immediate use:
    # python -m windows_mcp.gui_win <action> '<json_args>'
    _ACTIONS = {
        "list_windows": _list_windows_sync,
        "focus_window": _focus_window_sync,
        "ui_tree": _get_ui_tree_sync,
        "screenshot": _take_screenshot_sync,
        "click": _click_sync,
        "type": _type_text_sync,
        "hotkey": _press_hotkey_sync,
        "scroll": _scroll_sync,
        "drag": _drag_sync,
        "launch_app": _launch_app_sync,
        "open_url": _open_url_sync,
    }
    if len(sys.argv) < 2 or sys.argv[1] not in _ACTIONS:
        print(json.dumps({"error": f"Usage: gui_win <{'|'.join(_ACTIONS)}> [json_args]"}))
        sys.exit(2)
    action = sys.argv[1]
    kwargs = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    res = _ACTIONS[action](**kwargs)
    print(json.dumps(res, ensure_ascii=False))
