"""High-speed persistent Windows desktop automation worker.

Architecture highlights:
- Dedicated daemon STA thread initialized once with a warm raw IUIAutomation COM client
  (UIAutomationCore.dll) using IUIAutomationCacheRequest so element properties are fetched
  in minimal cross-process IPC calls instead of slow recursive Python wrapper trees.
- Short-TTL element ref cache (e1, e2, ...) keyed by (hwnd, title, rect) with automatic
  invalidation on window/layout change; zero stale COM references stored across calls.
- Fast on-demand screen capture via `mss` with perceptual dhash frame-change detection
  (`wait_for_change`) for zero-sleep synchronization.
- Batched, Pydantic-validated `win_run_sequence` execution engine supporting retries,
  bounded waits, conditionals, verification checkpoints, cancellation, and timeouts.
- Real user-input preemption (`GetLastInputInfo` + cursor-drift check) + top-left (0, 0)
  emergency failsafe + lightweight click-through Win32 active-automation HUD pill.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import concurrent.futures
import ctypes
import io
import json
import logging
import os
import queue
import shlex
import subprocess
import sys
import threading
import time
import warnings
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Settings

logger = logging.getLogger(__name__)

# Conditional Windows imports so pure unit tests can still import schemas on non-Windows
IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    warnings.filterwarnings("ignore", message="Revert to STA COM threading mode")
    import comtypes
    import comtypes.client
    import mss
    import pyperclip
    import win32con
    import win32gui
    import win32process
    from PIL import Image, ImageDraw
else:  # pragma: no cover
    comtypes = None  # type: ignore[assignment]
    mss = None  # type: ignore[assignment]
    pyperclip = None  # type: ignore[assignment]
    win32con = None  # type: ignore[assignment]
    win32gui = None  # type: ignore[assignment]
    win32process = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# DPI awareness & Win32 structures
# ---------------------------------------------------------------------------
def _enable_dpi_awareness() -> None:
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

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

if IS_WINDOWS:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    gdi32 = ctypes.windll.gdi32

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
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "-": 0xBD,
    "minus": 0xBD,
    "=": 0xBB,
    "plus": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
}
for _c in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_c] = ord(_c.upper())
for _d in "0123456789":
    VK_MAP[_d] = ord(_d)

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}

# Standard UI Automation ControlType IDs -> canonical names
UIA_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}
UIA_NAME_TO_CONTROL_TYPE: dict[str, int] = {v.lower(): k for k, v in UIA_CONTROL_TYPE_NAMES.items()}

INTERACTIVE_TYPES = {
    "Button",
    "CheckBox",
    "ComboBox",
    "Edit",
    "Hyperlink",
    "ListItem",
    "MenuItem",
    "Menu",
    "RadioButton",
    "Slider",
    "TabItem",
    "TreeItem",
    "DataItem",
    "SplitButton",
    "Document",
    "Spinner",
    "ScrollBar",
    "List",
    "Tree",
    "Tab",
    "DataGrid",
    "ToolBar",
}

# UIA Property & Pattern IDs
UIA_NAME_PROP = 30005
UIA_CONTROL_TYPE_PROP = 30003
UIA_AUTOMATION_ID_PROP = 30011
UIA_BOUNDING_RECT_PROP = 30001
UIA_IS_ENABLED_PROP = 30010
UIA_VALUE_VALUE_PROP = 30045
UIA_HAS_KEYBOARD_FOCUS_PROP = 30008
UIA_TOGGLE_STATE_PROP = 30086
UIA_INVOKE_PATTERN = 10000
UIA_VALUE_PATTERN = 10002

UI_CACHE_TTL_SECONDS = 8.0
MAX_SEQUENCE_STEPS = 40


# ---------------------------------------------------------------------------
# Validated Pydantic schema for win_run_sequence (zero eval / arbitrary code)
# ---------------------------------------------------------------------------
SequenceActionType = Literal[
    "focus_window",
    "launch_app",
    "open_url",
    "browser_action",
    "open_path",
    "click",
    "double_click",
    "right_click",
    "type",
    "hotkey",
    "scroll",
    "drag",
    "wait",
    "wait_for_window",
    "wait_for_element",
    "wait_for_change",
    "ui_tree",
    "snapshot",
    "screenshot",
    "verify_window",
    "verify_element",
]


class SequenceStep(BaseModel):
    """Strict, declarative action step for `win_run_sequence`."""

    model_config = ConfigDict(extra="forbid")

    action: SequenceActionType
    # Window / target selectors
    title_contains: str = ""
    window_title: str = ""
    hwnd: int = 0
    # Element selectors
    ref: str = ""
    element_name: str = ""
    control_type: str = ""
    exact_match: bool = False
    use_uia_invoke: bool = False
    # Coordinates / drag / scroll
    x: int = -1
    y: int = -1
    start_x: int = -1
    start_y: int = -1
    end_x: int = -1
    end_y: int = -1
    button: Literal["left", "right", "middle"] = "left"
    clicks: int = 1
    horizontal: bool = False
    duration: float = Field(default=0.25, ge=0.05, le=3.0)
    # Text / hotkey
    text: str = ""
    keys: list[str] = Field(default_factory=list)
    press_enter: bool = False
    clear_first: bool = False
    use_clipboard: bool = True
    interval: float = Field(default=0.004, ge=0.0, le=0.2)
    # Launch / URL / Path
    target: str = ""
    arguments: str = ""
    working_directory: str = ""
    url: str = ""
    browser: str = "brave"
    browser_cmd: str = ""
    query: str = ""
    direction: str = "down"
    tab_index: int = 0
    dom_only: bool = False
    new_window: bool = False
    wait_for_window: str = ""
    # Wait / change / UI tree / screenshot params
    seconds: float = Field(default=0.3, ge=0.0, le=15.0)
    timeout_seconds: float = Field(default=8.0, ge=0.2, le=30.0)
    poll_interval_ms: int = Field(default=100, ge=25, le=1000)
    min_diff_bits: int = Field(default=3, ge=1, le=64)
    max_depth: int = Field(default=6, ge=1, le=14)
    max_elements: int = Field(default=150, ge=1, le=500)
    interactive_only: bool = True
    scale: float = Field(default=0.65, ge=0.2, le=1.0)
    quality: int = Field(default=70, ge=25, le=95)
    include_base64: bool = False
    include_screenshot: bool = False
    region: str = ""
    # Reliability / conditionals
    retries: int = Field(default=0, ge=0, le=5)
    retry_delay_ms: int = Field(default=200, ge=20, le=3000)
    optional: bool = False
    if_window_exists: str = ""
    if_window_not_exists: str = ""
    if_element_exists: str = ""


def validate_sequence_steps(raw_steps: list[dict[str, Any]]) -> list[SequenceStep]:
    """Validate a raw list of step dicts before touching the desktop."""
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("steps must be a non-empty list of action objects.")
    if len(raw_steps) > MAX_SEQUENCE_STEPS:
        raise ValueError(f"steps cannot exceed {MAX_SEQUENCE_STEPS} actions per sequence.")
    validated: list[SequenceStep] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            raise ValueError(f"steps[{idx}] must be an object.")
        try:
            validated.append(SequenceStep.model_validate(item))
        except ValidationError as exc:
            raise ValueError(f"steps[{idx}] invalid: {exc.errors()[0]['msg']}") from exc
    return validated


# ---------------------------------------------------------------------------
# Pure element cache (no COM objects stored across calls!)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CachedElement:
    ref: str
    index: int
    depth: int
    control_type: str
    name: str
    automation_id: str
    enabled: bool
    center_x: int
    center_y: int
    rect: tuple[int, int, int, int]
    value: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "ref": self.ref,
            "index": self.index,
            "depth": self.depth,
            "control_type": self.control_type,
            "name": self.name,
            "automation_id": self.automation_id,
            "enabled": self.enabled,
            "center_x": self.center_x,
            "center_y": self.center_y,
            "rect": list(self.rect),
        }
        if self.value:
            d["value"] = self.value
        return d


class WindowElementCache:
    """Short-TTL metadata cache keyed by hwnd, invalidated on title/rect/TTL change."""

    def __init__(self, ttl_seconds: float = UI_CACHE_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._hwnd: int = 0
        self._title: str = ""
        self._rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._created_at: float = 0.0
        self._by_ref: dict[str, CachedElement] = {}
        self._ordered: list[CachedElement] = []
        self._window_meta: dict[str, Any] = {}

    def store(
        self,
        hwnd: int,
        title: str,
        rect: tuple[int, int, int, int],
        window_meta: dict[str, Any],
        elements: list[CachedElement],
    ) -> None:
        with self._lock:
            self._hwnd = hwnd
            self._title = title
            self._rect = rect
            self._created_at = time.monotonic()
            self._window_meta = window_meta
            self._ordered = list(elements)
            self._by_ref = {el.ref: el for el in elements}

    def invalidate(self) -> None:
        with self._lock:
            self._hwnd = 0
            self._created_at = 0.0
            self._by_ref.clear()
            self._ordered.clear()

    def is_valid(self, hwnd: int, title: str, rect: tuple[int, int, int, int]) -> bool:
        with self._lock:
            if not self._hwnd or self._hwnd != hwnd:
                return False
            if (time.monotonic() - self._created_at) > self.ttl_seconds:
                return False
            return self._title == title and self._rect == rect

    def get_snapshot(
        self, hwnd: int, title: str, rect: tuple[int, int, int, int]
    ) -> tuple[dict[str, Any], list[CachedElement]] | None:
        with self._lock:
            if not self._hwnd or self._hwnd != hwnd:
                return None
            if (time.monotonic() - self._created_at) > self.ttl_seconds:
                return None
            if self._title != title or self._rect != rect:
                return None
            return dict(self._window_meta), list(self._ordered)

    def get_by_ref(self, ref: str, *, expected_hwnd: int = 0) -> tuple[int, CachedElement] | None:
        with self._lock:
            if not self._hwnd or (time.monotonic() - self._created_at) > self.ttl_seconds:
                return None
            if expected_hwnd and self._hwnd != expected_hwnd:
                return None
            el = self._by_ref.get(ref.strip().lower())
            if el is None:
                return None
            return self._hwnd, el

    def find_by_name(
        self,
        hwnd: int,
        title: str,
        rect: tuple[int, int, int, int],
        element_name: str,
        control_type: str = "",
        exact_match: bool = False,
    ) -> CachedElement | None:
        with self._lock:
            if not self._hwnd or self._hwnd != hwnd:
                return None
            if (time.monotonic() - self._created_at) > self.ttl_seconds:
                return None
            if self._title != title or self._rect != rect:
                return None
            needle = element_name.strip().lower()
            ct_needle = control_type.strip().lower()
            for el in self._ordered:
                if ct_needle and el.control_type.lower() != ct_needle:
                    continue
                nm = el.name.lower()
                aid = el.automation_id.lower()
                if exact_match:
                    if nm == needle or aid == needle:
                        return el
                else:
                    if needle in nm or needle in aid:
                        return el
            return None


# ---------------------------------------------------------------------------
# Lightweight click-through Win32 HUD indicator (0% idle CPU)
# ---------------------------------------------------------------------------
class _AutomationHUD:
    """Tiny translucent top-right status pill shown only during automated sequences."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._stop_event = threading.Event()
        self._label: str = "MCP Automation Active"
        self._lock = threading.Lock()

    def show(self, label: str = "MCP Automation Active  â€¢  Move mouse to stop") -> None:
        if not IS_WINDOWS:
            return
        with self._lock:
            self._label = label
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="winmcp-hud", daemon=True)
            self._thread.start()

    def hide(self) -> None:
        if not IS_WINDOWS:
            return
        self._stop_event.set()
        hwnd = self._hwnd
        if hwnd:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass

    def _run(self) -> None:
        try:
            cls_name = f"WinMCPHud_{os.getpid()}_{int(time.monotonic() * 1000)}"

            def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                if msg == win32con.WM_PAINT:
                    hdc, ps = win32gui.BeginPaint(hwnd)
                    try:
                        rc = win32gui.GetClientRect(hwnd)
                        bg = win32gui.CreateSolidBrush(0x00241A15)  # Dark slate BGR
                        win32gui.FillRect(hdc, rc, bg)
                        gdi32.DeleteObject(bg)
                        # Accent dot
                        dot_brush = win32gui.CreateSolidBrush(0x0050C820)  # Green BGR
                        old_b = gdi32.SelectObject(hdc, dot_brush)
                        gdi32.Ellipse(hdc, 10, 9, 20, 19)
                        gdi32.SelectObject(hdc, old_b)
                        gdi32.DeleteObject(dot_brush)
                        win32gui.SetBkMode(hdc, win32con.TRANSPARENT)
                        win32gui.SetTextColor(hdc, 0x00FFFFFF)
                        text_rc = (26, 0, rc[2] - 8, rc[3])
                        win32gui.DrawText(
                            hdc,
                            self._label,
                            -1,
                            text_rc,
                            win32con.DT_LEFT | win32con.DT_VCENTER | win32con.DT_SINGLELINE,
                        )
                    finally:
                        win32gui.EndPaint(hwnd, ps)
                    return 0
                if msg == win32con.WM_DESTROY:
                    win32gui.PostQuitMessage(0)
                    return 0
                return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

            wc = win32gui.WNDCLASS()
            wc.lpfnWndProc = _wndproc
            wc.lpszClassName = cls_name
            wc.hInstance = win32gui.GetModuleHandle(None)
            try:
                win32gui.RegisterClass(wc)
            except Exception:
                return

            sw = int(user32.GetSystemMetrics(0))
            width, height = 310, 28
            x = max(10, sw - width - 16)
            y = 12
            ex_style = (
                win32con.WS_EX_TOPMOST
                | win32con.WS_EX_LAYERED
                | win32con.WS_EX_TRANSPARENT
                | win32con.WS_EX_TOOLWINDOW
                | win32con.WS_EX_NOACTIVATE
            )
            hwnd = win32gui.CreateWindowEx(
                ex_style,
                cls_name,
                "WinMCP HUD",
                win32con.WS_POPUP,
                x,
                y,
                width,
                height,
                0,
                0,
                wc.hInstance,
                None,
            )
            self._hwnd = hwnd
            win32gui.SetLayeredWindowAttributes(hwnd, 0, 215, win32con.LWA_ALPHA)
            win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
            win32gui.UpdateWindow(hwnd)

            while not self._stop_event.is_set():
                win32gui.PumpWaitingMessages()
                time.sleep(0.05)

            if win32gui.IsWindow(hwnd):
                win32gui.DestroyWindow(hwnd)
            win32gui.UnregisterClass(cls_name, wc.hInstance)
        except Exception:
            pass
        finally:
            self._hwnd = 0


# ---------------------------------------------------------------------------
# Fast Win32 helpers
# ---------------------------------------------------------------------------
def _audit(settings: Settings | None, action: str, details: dict[str, Any]) -> None:
    if settings is None:
        return
    try:
        log_path = settings.command_audit_log
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": datetime.now(UTC).isoformat(), "tool": action, **details}
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _get_screen_size() -> tuple[int, int]:
    return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


def _get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _get_last_input_tick() -> int:
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if user32.GetLastInputInfo(ctypes.byref(info)):
        return int(info.dwTime)
    return 0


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


def _dhash_64(img: Any) -> int:
    """Compute a 64-bit perceptual difference hash in ~1 ms."""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(small.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if px[offset + col] > px[offset + col + 1] else 0)
    return bits


def _hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


# ---------------------------------------------------------------------------
# Persistent STA DesktopWorker
# ---------------------------------------------------------------------------
class DesktopWorker:
    """Persistent single-threaded STA COM desktop automation & fast capture worker."""

    def __init__(self) -> None:
        self._queue: queue.Queue[
            tuple[Any, tuple[Any, ...], dict[str, Any], concurrent.futures.Future[Any]] | None
        ] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._cache = WindowElementCache()
        self._hud = _AutomationHUD()
        self._cancel_event = threading.Event()
        self._sequence_running = False
        self._sequence_lock = threading.Lock()
        self._browser_ref_counter = 0
        # Refs store selectors, not COM elements. Each use re-resolves in the live
        # accessibility DOM so SPA rerenders cannot leave stale element pointers.
        self._browser_refs: dict[str, dict[str, Any]] = {}

        # Worker-thread-owned objects (only touched on STA worker thread!)
        self._uia: Any = None
        self._uia_mod: Any = None
        self._mss: Any = None
        self._last_auto_tick: int = 0
        self._last_auto_cursor: tuple[int, int] | None = None

    def start(self) -> None:
        if not IS_WINDOWS:
            return
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            ready = threading.Event()
            self._thread = threading.Thread(
                target=self._worker_loop,
                args=(ready,),
                name="winmcp-sta-worker",
                daemon=True,
            )
            self._thread.start()
            ready.wait(timeout=5.0)

    def shutdown(self) -> None:
        self._cancel_event.set()
        self._hud.hide()
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                self._queue.put(None)
                self._thread.join(timeout=3.0)
            self._thread = None

    def cancel_sequence(self) -> None:
        self._cancel_event.set()

    def invalidate_cache(self) -> None:
        self._cache.invalidate()

    def _init_sta_resources(self) -> None:
        comtypes.CoInitialize()
        try:
            self._uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
            self._uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=self._uia_mod.IUIAutomation,
            )
        except Exception:
            logger.exception("Failed to initialize raw IUIAutomation COM client.")
            self._uia = None
            self._uia_mod = None
        try:
            self._mss = mss.MSS()
        except Exception:
            logger.exception("Failed to initialize mss capture instance.")
            self._mss = None

    def _cleanup_sta_resources(self) -> None:
        if self._mss is not None:
            try:
                self._mss.close()
            except Exception:
                pass
            self._mss = None
        self._uia = None
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass

    def _worker_loop(self, ready: threading.Event) -> None:
        self._init_sta_resources()
        ready.set()
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                fn, args, kwargs, fut = item
                if fut.cancelled():
                    continue
                try:
                    result = fn(*args, **kwargs)
                    if not fut.done():
                        fut.set_result(result)
                except Exception as exc:
                    if not fut.done():
                        fut.set_exception(exc)
        finally:
            self._cleanup_sta_resources()

    async def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if not IS_WINDOWS:
            raise RuntimeError("Desktop automation is only supported on Windows.")
        self.start()
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._queue.put((fn, args, kwargs, fut))
        return await asyncio.wrap_future(fut)

    def _call_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if not IS_WINDOWS:
            raise RuntimeError("Desktop automation is only supported on Windows.")
        self.start()
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._queue.put((fn, args, kwargs, fut))
        return fut.result()

    # ------------------------------------------------------------------
    # Low-level input primitives (STA worker thread)
    # ------------------------------------------------------------------
    def _check_failsafe(self) -> None:
        cx, cy = _get_cursor_pos()
        if cx <= 0 and cy <= 0:
            raise RuntimeError(
                "GUI failsafe triggered: mouse cursor is at top-left corner (0, 0). "
                "Move cursor away from (0, 0) to resume."
            )

    def _record_auto_input(self, cursor: tuple[int, int] | None = None) -> None:
        self._last_auto_tick = _get_last_input_tick()
        self._last_auto_cursor = cursor if cursor is not None else _get_cursor_pos()

    def _detect_user_interrupt(self) -> bool:
        if self._last_auto_tick <= 0:
            return False
        cur_tick = _get_last_input_tick()
        # Any human keyboard/mouse input advances dwTime past our last synthetic input
        if cur_tick > self._last_auto_tick + 30:
            return True
        if self._last_auto_cursor is not None:
            cx, cy = _get_cursor_pos()
            lx, ly = self._last_auto_cursor
            if abs(cx - lx) > 35 or abs(cy - ly) > 35:
                return True
        return False

    def _send_inputs(self, inputs: list[INPUT]) -> None:
        if not inputs:
            return
        arr = (INPUT * len(inputs))(*inputs)
        user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
        self._record_auto_input()

    def _mouse_event(self, flags: int, mouse_data: int = 0) -> None:
        inp = INPUT(
            type=INPUT_MOUSE,
            mi=MOUSEINPUT(
                dx=0, dy=0, mouseData=mouse_data & 0xFFFFFFFF, dwFlags=flags, time=0, dwExtraInfo=0
            ),
        )
        self._send_inputs([inp])

    @staticmethod
    def _key_vk(vk: int, key_up: bool = False) -> INPUT:
        flags = KEYEVENTF_KEYUP if key_up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return INPUT(
            type=INPUT_KEYBOARD,
            ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0),
        )

    def _send_unicode_text(self, text: str, interval: float = 0.0) -> None:
        if interval <= 0.0005:
            # Batch all characters in one SendInput call for near-instant typing!
            batch: list[INPUT] = []
            for ch in text:
                if ch == "\n":
                    batch.append(self._key_vk(0x0D, False))
                    batch.append(self._key_vk(0x0D, True))
                elif ch == "\t":
                    batch.append(self._key_vk(0x09, False))
                    batch.append(self._key_vk(0x09, True))
                else:
                    code = ord(ch)
                    batch.append(
                        INPUT(
                            type=INPUT_KEYBOARD,
                            ki=KEYBDINPUT(
                                wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0
                            ),
                        )
                    )
                    batch.append(
                        INPUT(
                            type=INPUT_KEYBOARD,
                            ki=KEYBDINPUT(
                                wVk=0,
                                wScan=code,
                                dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                                time=0,
                                dwExtraInfo=0,
                            ),
                        )
                    )
            self._send_inputs(batch)
            return
        for ch in text:
            self._send_unicode_text(ch, interval=0.0)
            time.sleep(interval)

    # ------------------------------------------------------------------
    # Window discovery & focusing
    # ------------------------------------------------------------------
    def _list_windows(self, only_visible: bool = True, title_contains: str = "") -> dict[str, Any]:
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
                if (
                    only_visible
                    and not info["is_minimized"]
                    and (info["rect"]["width"] <= 0 or info["rect"]["height"] <= 0)
                ):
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

    def _resolve_hwnd(self, title_contains: str = "", hwnd: int = 0) -> int:
        if hwnd and win32gui.IsWindow(hwnd):
            return int(hwnd)
        if title_contains.strip():
            vis = self._list_windows(only_visible=True, title_contains=title_contains)
            if vis["windows"]:
                return int(vis["windows"][0]["hwnd"])
            all_w = self._list_windows(only_visible=False, title_contains=title_contains)
            if all_w["windows"]:
                return int(all_w["windows"][0]["hwnd"])
            raise ValueError(f"No window found matching title_contains={title_contains!r}")
        fg = int(win32gui.GetForegroundWindow())
        if not fg:
            raise ValueError("No active foreground window found.")
        return fg

    def _focus_window(
        self,
        title_contains: str = "",
        hwnd: int = 0,
        restore_if_minimized: bool = True,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        target = self._resolve_hwnd(title_contains=title_contains, hwnd=hwnd)
        fg_before = win32gui.GetForegroundWindow()
        if int(fg_before) == target and not win32gui.IsIconic(target):
            info = _window_info(target, target)
            return {"focused": True, "already_active": True, "window": info}

        if restore_if_minimized and win32gui.IsIconic(target):
            win32gui.ShowWindow(target, win32con.SW_RESTORE)
            time.sleep(0.06)

        self._send_inputs([self._key_vk(0x12, False), self._key_vk(0x12, True)])
        try:
            win32gui.BringWindowToTop(target)
        except Exception:
            pass
        try:
            win32gui.SetForegroundWindow(target)
        except Exception:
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
        time.sleep(0.04)
        fg_now = win32gui.GetForegroundWindow()
        info = _window_info(target, fg_now)
        _audit(settings, "win_focus_window", {"hwnd": target, "title": info["title"]})
        return {"focused": info["is_active"], "already_active": False, "window": info}

    # ------------------------------------------------------------------
    # Raw IUIAutomation + CacheRequest (5x-15x faster than pywinauto!)
    # ------------------------------------------------------------------
    def _build_cache_request(self, *, include_children: bool = False) -> Any:
        cr = self._uia.CreateCacheRequest()
        cr.AddProperty(UIA_NAME_PROP)
        cr.AddProperty(UIA_CONTROL_TYPE_PROP)
        cr.AddProperty(UIA_AUTOMATION_ID_PROP)
        cr.AddProperty(UIA_BOUNDING_RECT_PROP)
        cr.AddProperty(UIA_IS_ENABLED_PROP)
        cr.AddProperty(UIA_VALUE_VALUE_PROP)
        cr.AddProperty(UIA_TOGGLE_STATE_PROP)
        if include_children:
            cr.TreeScope = self._uia_mod.TreeScope_Element | self._uia_mod.TreeScope_Children
        else:
            cr.TreeScope = self._uia_mod.TreeScope_Element
        return cr

    @staticmethod
    def _extract_cached_element(el: Any, index: int, depth: int) -> CachedElement | None:
        try:
            rc = el.CachedBoundingRectangle
            left, top, right, bottom = int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
            if (right - left) <= 0 or (bottom - top) <= 0:
                return None
            ct_id = int(el.CachedControlType)
            ctype = UIA_CONTROL_TYPE_NAMES.get(ct_id, str(ct_id))
            name = (el.CachedName or "").strip()[:160]
            aid = (el.CachedAutomationId or "").strip()[:100]
            enabled = bool(el.CachedIsEnabled)
            val = ""
            if ctype in {"Edit", "ComboBox", "Document"}:
                try:
                    raw_v = el.GetCachedPropertyValue(UIA_VALUE_VALUE_PROP)
                    if isinstance(raw_v, str) and raw_v:
                        val = raw_v[:200]
                except Exception:
                    pass
            elif ctype == "CheckBox":
                try:
                    raw_t = el.GetCachedPropertyValue(UIA_TOGGLE_STATE_PROP)
                    if raw_t is not None:
                        val = str(raw_t)
                except Exception:
                    pass
            return CachedElement(
                ref=f"e{index + 1}",
                index=index,
                depth=depth,
                control_type=ctype,
                name=name,
                automation_id=aid,
                enabled=enabled,
                center_x=(left + right) // 2,
                center_y=(top + bottom) // 2,
                rect=(left, top, right, bottom),
                value=val,
            )
        except Exception:
            return None

    def _get_ui_tree(
        self,
        title_contains: str = "",
        hwnd: int = 0,
        max_depth: int = 6,
        max_elements: int = 200,
        interactive_only: bool = True,
        timeout_seconds: float = 4.0,
        use_cache: bool = True,
        dom_only: bool = False,
    ) -> dict[str, Any]:
        target = self._resolve_hwnd(title_contains=title_contains, hwnd=hwnd)
        fg = win32gui.GetForegroundWindow()
        win_meta = _window_info(target, fg)
        r_dict = win_meta["rect"]
        rect_tuple = (r_dict["left"], r_dict["top"], r_dict["right"], r_dict["bottom"])

        if use_cache and not dom_only:
            cached = self._cache.get_snapshot(target, win_meta["title"], rect_tuple)
            if cached is not None:
                c_meta, c_elems = cached
                sw, sh = _get_screen_size()
                return {
                    "window": c_meta,
                    "screen_width": sw,
                    "screen_height": sh,
                    "returned_count": len(c_elems),
                    "visited_nodes": 0,
                    "cache_hit": True,
                    "timed_out": False,
                    "truncated": False,
                    "elements": [e.to_dict() for e in c_elems[:max_elements]],
                }

        if self._uia is None:
            raise RuntimeError("IUIAutomation COM client is unavailable.")

        max_d = max(1, min(int(max_depth), 14))
        max_e = max(1, min(int(max_elements), 500))
        deadline = time.monotonic() + max(0.5, min(float(timeout_seconds), 15.0))

        cr = self._build_cache_request(include_children=True)
        root = self._uia.ElementFromHandleBuildCache(target, cr)
        if dom_only:
            try:
                doc_cond = self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, 50030)
                doc_el = root.FindFirstBuildCache(self._uia_mod.TreeScope_Descendants, doc_cond, cr)
                if doc_el:
                    root = doc_el
            except Exception:
                pass
        elements: list[CachedElement] = []
        visited = 0
        max_visited = 1800
        timed_out = False

        # Iterative BFS so shallow toolbar/top-level controls are always captured first!
        frontier: list[tuple[Any, int]] = [(root, 0)]
        idx_ptr = 0
        while idx_ptr < len(frontier) and len(elements) < max_e and visited < max_visited:
            if time.monotonic() >= deadline:
                timed_out = True
                break
            node, depth = frontier[idx_ptr]
            idx_ptr += 1
            if depth >= max_d:
                continue
            children = None
            try:
                children = node.GetCachedChildren()
            except Exception:
                children = None
            if not children:
                try:
                    children = node.FindAllBuildCache(
                        self._uia_mod.TreeScope_Children,
                        self._uia.CreateTrueCondition(),
                        cr,
                    )
                except Exception:
                    continue
            if not children:
                continue
            try:
                count = int(children.Length)
            except Exception:
                continue
            for i in range(count):
                if len(elements) >= max_e or visited >= max_visited:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                visited += 1
                try:
                    child = children.GetElement(i)
                except Exception:
                    continue
                ce = self._extract_cached_element(child, len(elements), depth + 1)
                if ce is None:
                    continue
                include = (
                    (not interactive_only)
                    or (ce.control_type in INTERACTIVE_TYPES)
                    or (ce.control_type == "Text" and bool(ce.name))
                )
                if include and (
                    ce.name
                    or ce.automation_id
                    or ce.control_type in {"Edit", "ComboBox", "CheckBox", "Button", "Document"}
                ):
                    elements.append(ce)
                if depth + 1 < max_d:
                    # Only pre-fetch children on next level when still inside depth budget
                    try:
                        updated = child.BuildUpdatedCache(cr)
                        frontier.append((updated, depth + 1))
                    except Exception:
                        frontier.append((child, depth + 1))

        self._cache.store(target, win_meta["title"], rect_tuple, win_meta, elements)
        sw, sh = _get_screen_size()
        return {
            "window": win_meta,
            "screen_width": sw,
            "screen_height": sh,
            "returned_count": len(elements),
            "visited_nodes": visited,
            "cache_hit": False,
            "timed_out": timed_out,
            "truncated": len(elements) >= max_e or timed_out,
            "elements": [e.to_dict() for e in elements],
        }

    def _find_target_element(
        self,
        hwnd: int,
        element_name: str,
        control_type: str = "",
        exact_match: bool = False,
    ) -> tuple[CachedElement, Any | None]:
        """Targeted lookup: cache first (<1ms), then raw UIA FindFirst/FindAll."""
        fg = win32gui.GetForegroundWindow()
        win_meta = _window_info(hwnd, fg)
        r_dict = win_meta["rect"]
        rect_tuple = (r_dict["left"], r_dict["top"], r_dict["right"], r_dict["bottom"])

        cached = self._cache.find_by_name(
            hwnd, win_meta["title"], rect_tuple, element_name, control_type, exact_match
        )
        if cached is not None:
            return cached, None

        if self._uia is None:
            raise RuntimeError("IUIAutomation COM client is unavailable.")

        cr = self._build_cache_request(include_children=False)
        root = self._uia.ElementFromHandle(hwnd)
        needle = element_name.strip()
        ct_id = UIA_NAME_TO_CONTROL_TYPE.get(control_type.strip().lower(), 0)

        # Fast path 1: exact UIA server-side PropertyCondition (Name or AutomationId)
        for prop_id in (UIA_NAME_PROP, UIA_AUTOMATION_ID_PROP):
            cond = self._uia.CreatePropertyCondition(prop_id, needle)
            if ct_id:
                cond = self._uia.CreateAndCondition(
                    cond, self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, ct_id)
                )
            try:
                found = root.FindFirstBuildCache(self._uia_mod.TreeScope_Descendants, cond, cr)
            except Exception:
                found = None
            if found:
                ce = self._extract_cached_element(found, 0, 1)
                if ce is not None:
                    return ce, found

        if exact_match:
            raise ValueError(
                f"Element exact_match {element_name!r} ({control_type!r}) "
                f"not found in {win_meta['title']!r}"
            )

        # Fast path 2: targeted FindAll filtered by ControlType with CacheRequest
        cond2 = (
            self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, ct_id)
            if ct_id
            else self._uia.CreateTrueCondition()
        )
        arr = root.FindAllBuildCache(self._uia_mod.TreeScope_Descendants, cond2, cr)
        needle_l = needle.lower()
        if arr:
            limit = min(arr.Length, 600)
            for i in range(limit):
                el = arr.GetElement(i)
                ce = self._extract_cached_element(el, i, 1)
                if ce is None:
                    continue
                if needle_l in ce.name.lower() or needle_l in ce.automation_id.lower():
                    return ce, el

        raise ValueError(
            f"Element {element_name!r} ({control_type!r}) not found in {win_meta['title']!r}"
        )

    # ------------------------------------------------------------------
    # Fast screen capture via mss
    # ------------------------------------------------------------------
    def _grab_pil_image(
        self,
        *,
        window_title: str = "",
        hwnd: int = 0,
        region: str = "",
    ) -> tuple[Any, int, int, int, int]:
        sw, sh = _get_screen_size()
        origin_x, origin_y = 0, 0
        mon: dict[str, int] = {"left": 0, "top": 0, "width": sw, "height": sh}

        if hwnd or window_title.strip():
            target = self._resolve_hwnd(title_contains=window_title, hwnd=hwnd)
            left, top, right, bottom = win32gui.GetWindowRect(target)
            left, top = max(0, left), max(0, top)
            right, bottom = min(sw, right), min(sh, bottom)
            if right > left and bottom > top:
                mon = {"left": left, "top": top, "width": right - left, "height": bottom - top}
                origin_x, origin_y = left, top
        elif region.strip():
            parts = [int(p.strip()) for p in region.split(",")]
            if len(parts) != 4:
                raise ValueError("region must be 'x,y,width,height'")
            rx, ry, rw, rh = parts
            left, top = max(0, rx), max(0, ry)
            right, bottom = min(sw, rx + rw), min(sh, ry + rh)
            mon = {
                "left": left,
                "top": top,
                "width": max(1, right - left),
                "height": max(1, bottom - top),
            }
            origin_x, origin_y = left, top

        if self._mss is None:
            self._mss = mss.MSS()
        shot = self._mss.grab(mon)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return img, origin_x, origin_y, sw, sh

    def _capture_jpeg_frame(
        self,
        scale: float = 0.6,
        quality: int = 65,
        window_title: str = "",
        region: str = "",
        draw_cursor: bool = True,
    ) -> bytes:
        img, origin_x, origin_y, _sw, _sh = self._grab_pil_image(
            window_title=window_title, region=region
        )
        if draw_cursor:
            cx, cy = _get_cursor_pos()
            rel_x, rel_y = cx - origin_x, cy - origin_y
            if 0 <= rel_x < img.width and 0 <= rel_y < img.height:
                draw = ImageDraw.Draw(img)
                draw.ellipse(
                    (rel_x - 6, rel_y - 6, rel_x + 6, rel_y + 6), outline=(255, 40, 40), width=2
                )
        clamped_scale = max(0.2, min(float(scale), 1.0))
        if clamped_scale < 0.999:
            img = img.resize(
                (
                    max(1, int(round(img.width * clamped_scale))),
                    max(1, int(round(img.height * clamped_scale))),
                ),
                Image.Resampling.BILINEAR,
            )
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=max(25, min(int(quality), 95)))
        return buf.getvalue()

    def _take_screenshot(
        self,
        scale: float = 0.7,
        quality: int = 75,
        region: str = "",
        window_title: str = "",
        save_path: str = "",
        include_base64: bool = True,
        draw_cursor: bool = True,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        cx, cy = _get_cursor_pos()
        img, origin_x, origin_y, sw, sh = self._grab_pil_image(
            window_title=window_title, region=region
        )
        orig_w, orig_h = img.size

        if draw_cursor:
            rel_x, rel_y = cx - origin_x, cy - origin_y
            if 0 <= rel_x < orig_w and 0 <= rel_y < orig_h:
                draw = ImageDraw.Draw(img)
                r = 8
                draw.ellipse(
                    (rel_x - r, rel_y - r, rel_x + r, rel_y + r), outline=(255, 40, 40), width=2
                )
                draw.line((rel_x - 12, rel_y, rel_x + 12, rel_y), fill=(255, 40, 40), width=2)
                draw.line((rel_x, rel_y - 12, rel_x, rel_y + 12), fill=(255, 40, 40), width=2)

        clamped_scale = max(0.2, min(float(scale), 1.0))
        if clamped_scale < 0.999:
            img = img.resize(
                (
                    max(1, int(round(orig_w * clamped_scale))),
                    max(1, int(round(orig_h * clamped_scale))),
                ),
                Image.Resampling.BILINEAR,
            )

        q = max(25, min(int(quality), 95))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q)
        raw = buf.getvalue()

        while include_base64 and len(raw) > 42000 and q > 35:
            q = max(35, q - 15)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=q)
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
            "capture_backend": "mss",
        }
        if include_base64:
            result["base64_data"] = base64.b64encode(raw).decode("ascii")
        _audit(settings, "win_screenshot", {"saved_path": str(out_path), "bytes": len(raw)})
        return result

    # ------------------------------------------------------------------
    # Fast actions: click, hotkey, type, scroll, drag, launch, open_url
    # ------------------------------------------------------------------
    def _click(
        self,
        x: int = -1,
        y: int = -1,
        button: str = "left",
        clicks: int = 1,
        window_title: str = "",
        element_name: str = "",
        control_type: str = "",
        exact_match: bool = False,
        ref: str = "",
        use_uia_invoke: bool = False,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        self._check_failsafe()
        btn = button.strip().lower()
        if btn not in {"left", "right", "middle"}:
            raise ValueError("button must be 'left', 'right', or 'middle'")
        click_count = max(1, min(int(clicks), 3))

        matched: dict[str, Any] | None = None
        target_x, target_y = int(x), int(y)
        uia_el: Any = None
        method = "coordinates"

        if ref.strip():
            hit = self._cache.get_by_ref(ref)
            if hit is None:
                raise ValueError(
                    f"Cached ref {ref!r} not found or expired; run win_ui_tree/win_snapshot first."
                )
            cached_hwnd, ce = hit
            if win32gui.IsWindow(cached_hwnd) and win32gui.GetForegroundWindow() != cached_hwnd:
                self._focus_window(hwnd=cached_hwnd)
            matched = ce.to_dict()
            target_x, target_y = ce.center_x, ce.center_y
            method = "cached_ref"
        elif element_name.strip():
            target_hwnd = self._resolve_hwnd(title_contains=window_title)
            if win32gui.GetForegroundWindow() != target_hwnd:
                self._focus_window(hwnd=target_hwnd)
            ce, uia_el = self._find_target_element(
                target_hwnd, element_name, control_type=control_type, exact_match=exact_match
            )
            matched = ce.to_dict()
            target_x, target_y = ce.center_x, ce.center_y
            method = "uia_targeted"
        elif window_title.strip() and target_x < 0 and target_y < 0:
            info = self._focus_window(title_contains=window_title)["window"]
            rc = info["rect"]
            target_x = (rc["left"] + rc["right"]) // 2
            target_y = (rc["top"] + rc["bottom"]) // 2
            method = "window_center"

        if use_uia_invoke and uia_el is not None and btn == "left" and click_count == 1:
            try:
                inv = uia_el.GetCurrentPattern(UIA_INVOKE_PATTERN)
                if inv:
                    inv.QueryInterface(self._uia_mod.IUIAutomationInvokePattern).Invoke()
                    self._record_auto_input()
                    _audit(settings, "win_click", {"method": "uia_invoke", "element": element_name})
                    return {
                        "clicked": True,
                        "x": target_x,
                        "y": target_y,
                        "button": btn,
                        "clicks": click_count,
                        "method": "uia_invoke",
                        "matched_element": matched,
                    }
            except Exception:
                pass

        if target_x < 0 or target_y < 0:
            raise ValueError("Provide (x, y) coordinates, ref, or element_name.")

        user32.SetCursorPos(target_x, target_y)
        self._record_auto_input((target_x, target_y))
        time.sleep(0.01)

        down_flag, up_flag = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }[btn]

        for i in range(click_count):
            self._mouse_event(down_flag)
            time.sleep(0.01)
            self._mouse_event(up_flag)
            if i + 1 < click_count:
                time.sleep(0.03)

        _audit(
            settings,
            "win_click",
            {"x": target_x, "y": target_y, "button": btn, "clicks": click_count, "method": method},
        )
        return {
            "clicked": True,
            "x": target_x,
            "y": target_y,
            "button": btn,
            "clicks": click_count,
            "method": method,
            "matched_element": matched,
        }

    def _press_hotkey(self, keys: list[str], settings: Settings | None = None) -> dict[str, Any]:
        self._check_failsafe()
        if not keys:
            raise ValueError("keys must be a non-empty list, e.g. ['ctrl', 'c'] or ['enter']")
        vks: list[int] = []
        for k in keys:
            kn = k.strip().lower()
            if kn not in VK_MAP:
                raise ValueError(f"Unknown key name: {k!r}")
            vks.append(VK_MAP[kn])

        inputs: list[INPUT] = [self._key_vk(vk, False) for vk in vks]
        inputs.extend(self._key_vk(vk, True) for vk in reversed(vks))
        self._send_inputs(inputs)
        time.sleep(0.015)

        _audit(settings, "win_hotkey", {"keys": keys})
        return {"pressed": True, "keys": keys}

    def _type_text(
        self,
        text: str,
        press_enter: bool = False,
        clear_first: bool = False,
        use_clipboard: bool = True,
        interval: float = 0.004,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        self._check_failsafe()
        if clear_first:
            self._press_hotkey(["ctrl", "a"])
            self._press_hotkey(["backspace"])

        method = "unicode_sendinput"
        if use_clipboard and text and len(text) > 20:
            # Clipboard paste for long strings; short strings use batched Unicode SendInput
            prev_clip: str | None = None
            try:
                prev_clip = pyperclip.paste()
            except Exception:
                prev_clip = None
            pyperclip.copy(text)
            time.sleep(0.015)
            self._press_hotkey(["ctrl", "v"])
            time.sleep(0.025)
            if prev_clip is not None:
                try:
                    pyperclip.copy(prev_clip)
                except Exception:
                    pass
            method = "clipboard"
        elif text:
            self._send_unicode_text(
                text, interval=0.0 if use_clipboard else max(0.0, min(float(interval), 0.2))
            )
            time.sleep(0.01)

        if press_enter:
            self._press_hotkey(["enter"])

        _audit(
            settings,
            "win_type",
            {"length": len(text), "press_enter": press_enter, "method": method},
        )
        return {
            "typed": True,
            "length": len(text),
            "press_enter": press_enter,
            "clear_first": clear_first,
            "method": method,
        }

    def _scroll(
        self,
        clicks: int,
        x: int = -1,
        y: int = -1,
        horizontal: bool = False,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        self._check_failsafe()
        if x >= 0 and y >= 0:
            user32.SetCursorPos(int(x), int(y))
            self._record_auto_input((int(x), int(y)))
            time.sleep(0.01)
        cx, cy = _get_cursor_pos()
        self._mouse_event(
            MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL, mouse_data=int(clicks) * 120
        )
        _audit(
            settings, "win_scroll", {"clicks": clicks, "x": cx, "y": cy, "horizontal": horizontal}
        )
        return {"scrolled": True, "clicks": clicks, "x": cx, "y": cy, "horizontal": horizontal}

    def _drag(
        self,
        start_x: int,
        start_y: int,
        end_x: int,
        end_y: int,
        duration: float = 0.25,
        button: str = "left",
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        self._check_failsafe()
        btn = button.strip().lower()
        if btn not in {"left", "right"}:
            raise ValueError("button must be 'left' or 'right'")
        down_flag, up_flag = (
            (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
            if btn == "left"
            else (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)
        )
        user32.SetCursorPos(int(start_x), int(start_y))
        self._record_auto_input((int(start_x), int(start_y)))
        time.sleep(0.02)
        self._mouse_event(down_flag)
        steps = max(6, int(max(0.05, min(float(duration), 3.0)) / 0.015))
        for step in range(1, steps + 1):
            t = step / steps
            nx = int(round(start_x + (end_x - start_x) * t))
            ny = int(round(start_y + (end_y - start_y) * t))
            user32.SetCursorPos(nx, ny)
            self._record_auto_input((nx, ny))
            time.sleep(max(0.005, float(duration) / steps))
        self._mouse_event(up_flag)
        _audit(
            settings,
            "win_drag",
            {"start": [start_x, start_y], "end": [end_x, end_y], "button": btn},
        )
        return {
            "dragged": True,
            "start_x": start_x,
            "start_y": start_y,
            "end_x": end_x,
            "end_y": end_y,
        }

    def _launch_app(
        self,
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
        popen_kwargs: dict[str, Any] = {
            "cwd": cwd,
            "startupinfo": si,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP,
            "close_fds": True,
        }
        pid: int | None = None
        if arguments.strip():
            proc = subprocess.Popen([tgt, *shlex.split(arguments, posix=False)], **popen_kwargs)
            pid = int(proc.pid)
        else:
            try:
                proc = subprocess.Popen([tgt], **popen_kwargs)
                pid = int(proc.pid)
            except OSError:
                os.startfile(tgt)

        self._cache.invalidate()
        found_window: dict[str, Any] | None = None
        if wait_for_window.strip():
            found_window = self._wait_for_window(
                wait_for_window, timeout_seconds=wait_timeout_seconds
            )["window"]

        _audit(
            settings,
            "win_launch_app",
            {"target": tgt, "pid": pid, "wait_for_window": wait_for_window},
        )
        return {
            "launched": True,
            "target": tgt,
            "pid": pid,
            "window_found": found_window is not None,
            "window": found_window,
        }

    @staticmethod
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
        for c in candidates.get(b, []):
            if c and Path(c).is_file():
                return c
        return ""

    def _open_url(
        self,
        url: str,
        browser: str = "brave",
        new_window: bool = False,
        wait_seconds: float = 1.2,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        target_url = url.strip()
        if not target_url:
            raise ValueError("url is required.")
        if not target_url.startswith(("http://", "https://", "brave://", "chrome://", "file://")):
            target_url = "https://" + target_url

        exe = self._find_browser_exe(browser) if browser.strip().lower() != "default" else ""
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = win32con.SW_SHOWNORMAL
        if exe:
            args = [exe, "--new-window", target_url] if new_window else [exe, target_url]
            subprocess.Popen(
                args,
                startupinfo=si,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
        else:
            os.startfile(target_url)

        self._cache.invalidate()
        time.sleep(max(0.15, min(float(wait_seconds), 10.0)))
        title_hint = {"brave": "Brave", "chrome": "Chrome", "edge": "Edge"}.get(
            browser.strip().lower(), ""
        )
        win_info = None
        if title_hint:
            try:
                win_info = self._focus_window(title_contains=title_hint)["window"]
            except Exception:
                listing = self._list_windows(only_visible=True, title_contains=title_hint)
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

    # ------------------------------------------------------------------
    # Wait / change / snapshot primitives
    # ------------------------------------------------------------------
    def _wait_for_window(
        self, title_contains: str, timeout_seconds: float = 8.0, poll_interval_ms: int = 100
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.2, min(float(timeout_seconds), 30.0))
        poll = max(0.025, poll_interval_ms / 1000.0)
        while time.monotonic() < deadline:
            listing = self._list_windows(only_visible=True, title_contains=title_contains)
            if listing["windows"]:
                return {"found": True, "window": listing["windows"][0]}
            time.sleep(poll)
        return {"found": False, "window": None}

    def _wait_for_element(
        self,
        element_name: str,
        window_title: str = "",
        hwnd: int = 0,
        control_type: str = "",
        exact_match: bool = False,
        timeout_seconds: float = 8.0,
        poll_interval_ms: int = 120,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.2, min(float(timeout_seconds), 30.0))
        poll = max(0.04, poll_interval_ms / 1000.0)
        while time.monotonic() < deadline:
            try:
                target = self._resolve_hwnd(title_contains=window_title, hwnd=hwnd)
                self._cache.invalidate()
                ce, _ = self._find_target_element(
                    target, element_name, control_type=control_type, exact_match=exact_match
                )
                return {"found": True, "element": ce.to_dict()}
            except Exception:
                time.sleep(poll)
        return {"found": False, "element": None}

    def _wait_for_change(
        self,
        window_title: str = "",
        region: str = "",
        timeout_seconds: float = 6.0,
        poll_interval_ms: int = 100,
        min_diff_bits: int = 3,
    ) -> dict[str, Any]:
        img0, *_ = self._grab_pil_image(window_title=window_title, region=region)
        h0 = _dhash_64(img0)
        t0 = time.monotonic()
        deadline = t0 + max(0.2, min(float(timeout_seconds), 20.0))
        poll = max(0.03, poll_interval_ms / 1000.0)
        while time.monotonic() < deadline:
            time.sleep(poll)
            img1, *_ = self._grab_pil_image(window_title=window_title, region=region)
            diff = _hamming_distance(h0, _dhash_64(img1))
            if diff >= min_diff_bits:
                self._cache.invalidate()
                return {
                    "changed": True,
                    "diff_bits": diff,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
        return {
            "changed": False,
            "diff_bits": 0,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }

    def _snapshot(
        self,
        title_contains: str = "",
        hwnd: int = 0,
        max_depth: int = 6,
        max_elements: int = 150,
        interactive_only: bool = True,
        include_screenshot: bool = True,
        scale: float = 0.6,
        quality: int = 65,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        tree = self._get_ui_tree(
            title_contains=title_contains,
            hwnd=hwnd,
            max_depth=max_depth,
            max_elements=max_elements,
            interactive_only=interactive_only,
            use_cache=False,
        )
        out: dict[str, Any] = {
            "window": tree["window"],
            "screen_width": tree["screen_width"],
            "screen_height": tree["screen_height"],
            "element_count": tree["returned_count"],
            "elements": tree["elements"],
        }
        if include_screenshot:
            out["screenshot"] = self._take_screenshot(
                scale=scale,
                quality=quality,
                window_title=title_contains,
                include_base64=True,
                draw_cursor=True,
                settings=settings,
            )
        out["duration_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        return out

    def _read_page_text(
        self,
        title_contains: str = "Brave",
        hwnd: int = 0,
        max_chars: int = 6000,
        max_items: int = 250,
        timeout_seconds: float = 4.0,
    ) -> dict[str, Any]:
        """Extract visible webpage text, comments, and clickable links from browser DOM."""
        target = self._resolve_hwnd(title_contains=title_contains, hwnd=hwnd)
        fg = win32gui.GetForegroundWindow()
        win_meta = _window_info(target, fg)
        if self._uia is None:
            raise RuntimeError("IUIAutomation COM client is unavailable.")

        cr = self._build_cache_request(include_children=False)
        root = self._uia.ElementFromHandle(target)
        doc_cond = self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, 50030)
        doc = root.FindFirstBuildCache(self._uia_mod.TreeScope_Descendants, doc_cond, cr)
        search_root = doc if doc else root

        deadline = time.monotonic() + max(0.5, min(float(timeout_seconds), 12.0))
        arr = search_root.FindAllBuildCache(
            self._uia_mod.TreeScope_Descendants,
            self._uia.CreateTrueCondition(),
            cr,
        )
        texts: list[str] = []
        links: list[dict[str, Any]] = []
        seen_text: set[str] = set()
        total_chars = 0
        if arr:
            total = min(int(arr.Length), 1200)
            for i in range(total):
                if (
                    time.monotonic() >= deadline
                    or total_chars >= max_chars
                    or len(texts) >= max_items
                ):
                    break
                try:
                    el = arr.GetElement(i)
                    ce = self._extract_cached_element(el, len(links), 1)
                    if ce is None or not ce.name:
                        continue
                    if ce.control_type in {"Text", "Heading", "Document"}:
                        if ce.name not in seen_text:
                            seen_text.add(ce.name)
                            texts.append(ce.name)
                            total_chars += len(ce.name) + 1
                    elif (
                        ce.control_type in {"Hyperlink", "Button", "TabItem", "Edit"}
                        and len(links) < 80
                    ):
                        links.append(
                            {
                                "ref": ce.ref,
                                "type": ce.control_type,
                                "name": ce.name,
                                "center_x": ce.center_x,
                                "center_y": ce.center_y,
                            }
                        )
                except Exception:
                    continue
        return {
            "window": win_meta,
            "doc_found": bool(doc),
            "text_count": len(texts),
            "link_count": len(links),
            "text": "\n".join(texts)[:max_chars],
            "interactive_links": links,
        }

    @staticmethod
    def _normalize_browser_role(role: str) -> str:
        """Map common web roles to Windows UI Automation control types."""
        value = (role or "").strip().lower().replace("_", " ")
        aliases = {
            "textbox": "edit",
            "text box": "edit",
            "input": "edit",
            "searchbox": "edit",
            "search box": "edit",
            "link": "hyperlink",
            "a": "hyperlink",
            "checkbox": "checkbox",
            "combobox": "combobox",
            "select": "combobox",
        }
        normalized = aliases.get(value, value)
        if normalized and normalized not in UIA_NAME_TO_CONTROL_TYPE:
            raise ValueError(
                f"Unsupported browser role {role!r}. Use a UIA role such as "
                "Button, Edit, Hyperlink, CheckBox, ComboBox, TabItem, or Text."
            )
        return normalized

    @staticmethod
    def _browser_name_matches(name: str, query: str, exact_match: bool) -> bool:
        if not query:
            return True
        candidate = (name or "").strip().casefold()
        needle = query.strip().casefold()
        return candidate == needle if exact_match else needle in candidate

    def _find_browser_elements(
        self,
        *,
        title_contains: str = "Brave",
        hwnd: int = 0,
        query: str = "",
        role: str = "",
        exact_match: bool = False,
        max_results: int = 10,
        timeout_seconds: float = 2.0,
    ) -> tuple[int, dict[str, Any], list[tuple[CachedElement, Any]]]:
        """Find visible page elements in the browser's accessibility DOM (not chrome)."""
        target = self._resolve_hwnd(title_contains=title_contains, hwnd=hwnd)
        win_meta = _window_info(target, win32gui.GetForegroundWindow())
        if self._uia is None:
            raise RuntimeError("IUIAutomation COM client is unavailable.")

        role_name = self._normalize_browser_role(role)
        role_id = UIA_NAME_TO_CONTROL_TYPE.get(role_name, 0)
        root = self._uia.ElementFromHandle(target)
        cache_request = self._build_cache_request(include_children=False)

        # Browsers expose the web content as a Document subtree. Restricting the
        # search to it prevents a page query like "Search" from matching Brave chrome.
        document_condition = self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, 50030)
        document = root.FindFirstBuildCache(
            self._uia_mod.TreeScope_Descendants,
            document_condition,
            cache_request,
        )
        # Never fall back to the top-level browser window: that would expose
        # the address bar and toolbar as false page-DOM matches while a page loads.
        if not document:
            return target, win_meta, []
        search_root = document

        conditions = []
        if role_id:
            conditions.append(self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, role_id))
        if query and exact_match:
            conditions.append(self._uia.CreatePropertyCondition(UIA_NAME_PROP, query.strip()))
        if not conditions:
            condition = self._uia.CreateTrueCondition()
        elif len(conditions) == 1:
            condition = conditions[0]
        else:
            condition = self._uia.CreateAndCondition(*conditions)

        arr = search_root.FindAllBuildCache(
            self._uia_mod.TreeScope_Descendants, condition, cache_request
        )
        matches: list[tuple[CachedElement, Any]] = []
        max_scan = min(int(arr.Length), 1800) if arr else 0
        deadline = time.monotonic() + max(0.2, min(float(timeout_seconds), 8.0))
        for index in range(max_scan):
            if time.monotonic() >= deadline or len(matches) >= max(1, min(max_results, 50)):
                break
            try:
                element = arr.GetElement(index)
                cached = self._extract_cached_element(element, index, 1)
                if cached is None or not cached.enabled:
                    continue
                if role_name and cached.control_type.lower() != role_name:
                    continue
                if not self._browser_name_matches(
                    cached.name or cached.automation_id, query, exact_match
                ):
                    continue
                matches.append((cached, element))
            except Exception:
                continue
        return target, win_meta, matches

    def _store_browser_ref(
        self,
        hwnd: int,
        title: str,
        element: CachedElement,
    ) -> str:
        self._browser_ref_counter += 1
        ref = f"b{self._browser_ref_counter}"
        self._browser_refs[ref] = {
            "hwnd": hwnd,
            "title": title,
            "query": element.name,
            "role": element.control_type,
            "created_at": time.monotonic(),
        }
        # Keep the cache bounded even during long-lived browser sessions.
        if len(self._browser_refs) > 256:
            oldest = sorted(
                self._browser_refs,
                key=lambda key: self._browser_refs[key]["created_at"],
            )[:128]
            for key in oldest:
                self._browser_refs.pop(key, None)
        return ref

    def _resolve_browser_selector(
        self,
        *,
        title_hint: str,
        query: str,
        role: str,
        ref: str,
    ) -> tuple[str, str, bool]:
        if not ref:
            if not query.strip():
                raise ValueError("Browser element action requires query or a fresh browser ref.")
            return query, role, False
        cached = self._browser_refs.get(ref)
        if cached is None:
            raise ValueError(f"Browser ref {ref!r} is unknown or expired; run find_element again.")
        if time.monotonic() - float(cached["created_at"]) > 8.0:
            self._browser_refs.pop(ref, None)
            raise ValueError(f"Browser ref {ref!r} expired; run find_element again.")
        hwnd = int(cached["hwnd"])
        if not win32gui.IsWindow(hwnd):
            self._browser_refs.pop(ref, None)
            raise ValueError(f"Browser ref {ref!r} refers to a closed window.")
        current_title = (win32gui.GetWindowText(hwnd) or "").strip()
        if current_title != cached["title"]:
            self._browser_refs.pop(ref, None)
            raise ValueError(
                f"Browser ref {ref!r} is stale after navigation; find the element again."
            )
        if title_hint and title_hint.lower() not in current_title.lower():
            raise ValueError(f"Browser ref {ref!r} belongs to a different browser window.")
        return str(cached["query"]), str(cached["role"]), True

    def _browser_element_value(self, element: Any, cached: CachedElement) -> str:
        """Return live ValuePattern text when exposed by a browser control."""
        try:
            current = element.GetCurrentPropertyValue(UIA_VALUE_VALUE_PROP)
            if isinstance(current, str):
                return current[:1000]
        except Exception:
            pass
        try:
            pattern = element.GetCurrentPattern(UIA_VALUE_PATTERN)
            if pattern:
                value_pattern = pattern.QueryInterface(self._uia_mod.IUIAutomationValuePattern)
                current = value_pattern.CurrentValue
                if isinstance(current, str):
                    return current[:1000]
        except Exception:
            pass
        return cached.value[:1000]

    def _browser_dom_find(
        self,
        *,
        title_hint: str,
        query: str,
        role: str,
        exact_match: bool,
        max_results: int,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        hwnd, win_meta, matches = self._find_browser_elements(
            title_contains=title_hint,
            query=query,
            role=role,
            exact_match=exact_match,
            max_results=max_results,
            timeout_seconds=timeout_seconds,
        )
        items = []
        for cached, element in matches:
            ref = self._store_browser_ref(hwnd, win_meta["title"], cached)
            item = {**cached.to_dict(), "ref": ref}
            if cached.control_type in {"Edit", "ComboBox", "Document"}:
                item["value"] = self._browser_element_value(element, cached)
            items.append(item)
        return {
            "ok": True,
            "action": "find_element",
            "window": win_meta,
            "query": query,
            "role": self._normalize_browser_role(role),
            "count": len(items),
            "matches": items,
        }

    def _browser_dom_click(
        self,
        *,
        title_hint: str,
        query: str,
        role: str,
        exact_match: bool,
        ref: str,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        selector, selector_role, selector_exact = self._resolve_browser_selector(
            title_hint=title_hint, query=query, role=role, ref=ref
        )
        deadline = time.monotonic() + max(0.1, min(float(timeout_seconds), 12.0))
        hwnd = 0
        win_meta: dict[str, Any] = {}
        matches: list[tuple[CachedElement, Any]] = []
        while time.monotonic() < deadline:
            hwnd, win_meta, matches = self._find_browser_elements(
                title_contains=title_hint,
                query=selector,
                role=selector_role,
                exact_match=selector_exact or exact_match,
                max_results=1,
                timeout_seconds=min(1.0, timeout_seconds),
            )
            if matches:
                break
            time.sleep(0.025)
        if not matches:
            raise ValueError(
                f"Browser element {selector!r} ({selector_role or 'any role'}) "
                "was not found before timeout."
            )
        cached, element = matches[0]
        if win32gui.GetForegroundWindow() != hwnd:
            self._focus_window(hwnd=hwnd)
        try:
            pattern = element.GetCurrentPattern(UIA_INVOKE_PATTERN)
            if pattern:
                pattern.QueryInterface(self._uia_mod.IUIAutomationInvokePattern).Invoke()
                self._record_auto_input()
                method = "uia_invoke"
            else:
                result = self._click(
                    x=cached.center_x,
                    y=cached.center_y,
                    button="left",
                    clicks=1,
                )
                method = result["method"]
        except Exception:
            result = self._click(
                x=cached.center_x,
                y=cached.center_y,
                button="left",
                clicks=1,
            )
            method = result["method"]
        self._browser_refs.clear()
        return {
            "ok": True,
            "action": "click_element",
            "query": selector,
            "matched": cached.to_dict(),
            "method": method,
            "window": win_meta,
        }

    def _browser_dom_fill(
        self,
        *,
        title_hint: str,
        query: str,
        role: str,
        exact_match: bool,
        ref: str,
        value: str,
        clear_first: bool,
        press_enter: bool,
        timeout_seconds: float,
        settings: Settings | None,
    ) -> dict[str, Any]:
        self._check_failsafe()
        selector, selector_role, selector_exact = self._resolve_browser_selector(
            title_hint=title_hint, query=query, role=role or "Edit", ref=ref
        )
        hwnd, win_meta, matches = self._find_browser_elements(
            title_contains=title_hint,
            query=selector,
            role=selector_role or "Edit",
            exact_match=selector_exact or exact_match,
            max_results=1,
            timeout_seconds=timeout_seconds,
        )
        if not matches:
            raise ValueError(
                f"Browser input {selector!r} ({selector_role or 'Edit'}) was not found."
            )
        cached, element = matches[0]
        if cached.control_type not in {"Edit", "ComboBox", "Document"}:
            raise ValueError(f"Refusing to fill non-input browser element {cached.control_type!r}.")
        if win32gui.GetForegroundWindow() != hwnd:
            self._focus_window(hwnd=hwnd)
        method = "uia_value"
        value_set = False
        if cached.control_type == "ComboBox":
            # Chromium may report HasKeyboardFocus before the search input is
            # genuinely focused. Always click the freshly resolved UIA bounds
            # before batched Unicode input; never rely on a stale focus flag.
            self._click(
                x=cached.center_x,
                y=cached.center_y,
                button="left",
                clicks=1,
                settings=settings,
            )
            focus_deadline = time.monotonic() + 0.5
            has_focus = False
            while time.monotonic() < focus_deadline:
                try:
                    has_focus = bool(element.GetCurrentPropertyValue(UIA_HAS_KEYBOARD_FOCUS_PROP))
                except Exception:
                    has_focus = False
                if has_focus:
                    break
                time.sleep(0.01)
            if not has_focus:
                raise RuntimeError(f"Browser input {selector!r} did not receive keyboard focus.")
            self._type_text(
                value,
                press_enter=False,
                clear_first=clear_first,
                use_clipboard=False,
                interval=0.0,
                settings=settings,
            )
            method = "uia_bounds_unicode"
        else:
            try:
                value_pattern = element.GetCurrentPattern(UIA_VALUE_PATTERN)
                if not value_pattern:
                    raise RuntimeError("ValuePattern unavailable.")
                value_pattern.QueryInterface(self._uia_mod.IUIAutomationValuePattern).SetValue(
                    value
                )
                value_set = True
            except Exception:
                # ContentEditable controls may not expose ValuePattern. Use the
                # same live-focus + Unicode path as Chromium ComboBox inputs;
                # browser DOM automation must not replace the user's clipboard.
                try:
                    element.SetFocus()
                except Exception:
                    pass
                focus_deadline = time.monotonic() + 0.5
                has_focus = False
                while time.monotonic() < focus_deadline:
                    try:
                        has_focus = bool(
                            element.GetCurrentPropertyValue(UIA_HAS_KEYBOARD_FOCUS_PROP)
                        )
                    except Exception:
                        has_focus = False
                    if has_focus:
                        break
                    time.sleep(0.01)
                if not has_focus:
                    self._click(
                        x=cached.center_x,
                        y=cached.center_y,
                        button="left",
                        clicks=1,
                        settings=settings,
                    )
                    focus_deadline = time.monotonic() + 0.5
                    has_focus = False
                while not has_focus and time.monotonic() < focus_deadline:
                    try:
                        has_focus = bool(
                            element.GetCurrentPropertyValue(UIA_HAS_KEYBOARD_FOCUS_PROP)
                        )
                    except Exception:
                        has_focus = False
                    if has_focus:
                        break
                    time.sleep(0.01)
                if not has_focus:
                    raise RuntimeError(
                        f"Browser input {selector!r} did not receive keyboard focus."
                    ) from None
                self._type_text(
                    value,
                    press_enter=False,
                    clear_first=clear_first,
                    use_clipboard=False,
                    interval=0.0,
                    settings=settings,
                )
                method = "uia_focus_unicode"
        # Chromium publishes ValuePattern changes asynchronously after SendInput.
        # Poll the live property, not a stale cache or a blind fixed sleep.
        verify_deadline = time.monotonic() + 0.8
        current_value = self._browser_element_value(element, cached)
        while current_value != value and time.monotonic() < verify_deadline:
            time.sleep(0.025)
            current_value = self._browser_element_value(element, cached)
        value_verified = current_value == value
        verification_method = "uia_value" if value_verified else ""
        if not value_verified:
            raise RuntimeError(
                f"Browser input {selector!r} was filled but its value could not be verified."
            )
        if press_enter:
            self._press_hotkey(["enter"], settings=settings)
        self._browser_refs.clear()
        return {
            "ok": True,
            "action": "fill_element",
            "query": selector,
            "length": len(value),
            "method": method,
            "value_verified": value_verified,
            "verification_method": verification_method,
            "value_set_by_uia": value_set,
            "window": win_meta,
        }

    def _browser_action(
        self,
        action: str,
        browser: str = "brave",
        url: str = "",
        query: str = "",
        direction: str = "down",
        amount: int = 5,
        tab_index: int = 0,
        max_chars: int = 6000,
        text: str = "",
        role: str = "",
        exact_match: bool = False,
        ref: str = "",
        press_enter: bool = False,
        clear_first: bool = True,
        timeout_seconds: float = 2.0,
        poll_interval_ms: int = 75,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Control browser navigation and its accessible page DOM."""
        from urllib.parse import quote_plus

        act = action.strip().lower()
        title_hint = {"brave": "Brave", "chrome": "Chrome", "edge": "Edge"}.get(
            browser.strip().lower(), "Brave"
        )

        if act == "open_url" or (
            act == "goto" and not self._list_windows(True, title_hint)["windows"]
        ):
            self._browser_refs.clear()
            return self._open_url(url=url, browser=browser, settings=settings)

        if act == "youtube_search":
            q = quote_plus(query.strip())
            if not q:
                raise ValueError("youtube_search requires query.")
            self._browser_refs.clear()
            return self._open_url(
                url=f"https://www.youtube.com/results?search_query={q}",
                browser=browser,
                wait_seconds=2.0,
                settings=settings,
            )

        win_res = self._focus_window(title_contains=title_hint, settings=None)
        win_rect = win_res["window"]["rect"]
        cx = (win_rect["left"] + win_rect["right"]) // 2
        cy = (win_rect["top"] + win_rect["bottom"]) // 2

        if act == "goto":
            if not url.strip():
                raise ValueError("goto requires url.")
            self._press_hotkey(["ctrl", "l"])
            time.sleep(0.05)
            self._type_text(url.strip(), press_enter=True, clear_first=False, use_clipboard=True)
            self._cache.invalidate()
            self._browser_refs.clear()
            return {"ok": True, "action": act, "url": url.strip()}
        if act == "new_tab":
            self._press_hotkey(["ctrl", "t"])
            if url.strip():
                time.sleep(0.1)
                self._type_text(url.strip(), press_enter=True, use_clipboard=True)
            self._cache.invalidate()
            self._browser_refs.clear()
            return {"ok": True, "action": act, "url": url.strip()}
        if act == "close_tab":
            self._press_hotkey(["ctrl", "w"])
            self._cache.invalidate()
            self._browser_refs.clear()
            return {"ok": True, "action": act}
        if act == "switch_tab":
            if 1 <= int(tab_index) <= 8:
                self._press_hotkey(["ctrl", str(int(tab_index))])
            elif direction.strip().lower() == "prev":
                self._press_hotkey(["ctrl", "shift", "tab"])
            else:
                self._press_hotkey(["ctrl", "tab"])
            self._cache.invalidate()
            self._browser_refs.clear()
            return {"ok": True, "action": act, "tab_index": tab_index, "direction": direction}
        if act == "back":
            self._press_hotkey(["alt", "left"])
            self._cache.invalidate()
            self._browser_refs.clear()
            return {"ok": True, "action": act}
        if act == "forward":
            self._press_hotkey(["alt", "right"])
            self._cache.invalidate()
            self._browser_refs.clear()
            return {"ok": True, "action": act}
        if act == "reload":
            self._press_hotkey(["ctrl", "r"])
            self._cache.invalidate()
            self._browser_refs.clear()
            return {"ok": True, "action": act}
        if act == "find":
            if not query.strip():
                raise ValueError("find requires query.")
            self._press_hotkey(["ctrl", "f"])
            time.sleep(0.05)
            self._type_text(query.strip(), press_enter=True, clear_first=True, use_clipboard=True)
            return {"ok": True, "action": act, "query": query.strip()}
        if act == "scroll_page":
            d = direction.strip().lower()
            if d == "top":
                self._press_hotkey(["home"])
            elif d == "bottom":
                self._press_hotkey(["end"])
            elif d == "up":
                self._scroll(clicks=abs(int(amount)), x=cx, y=cy)
            else:
                self._scroll(clicks=-abs(int(amount)), x=cx, y=cy)
            self._cache.invalidate()
            return {"ok": True, "action": act, "direction": d, "amount": amount}
        if act == "read_page_text":
            return self._read_page_text(title_contains=title_hint, max_chars=max_chars)
        if act == "find_element":
            if not query.strip() and not role.strip():
                raise ValueError("find_element requires query or role.")
            return self._browser_dom_find(
                title_hint=title_hint,
                query=query,
                role=role,
                exact_match=exact_match,
                max_results=max(1, min(int(amount), 50)),
                timeout_seconds=timeout_seconds,
            )
        if act == "wait_for_element":
            started = time.perf_counter()
            deadline = started + max(0.1, min(float(timeout_seconds), 15.0))
            poll = max(0.025, min(int(poll_interval_ms) / 1000.0, 0.5))
            last_error = ""
            while time.perf_counter() < deadline:
                try:
                    found = self._browser_dom_find(
                        title_hint=title_hint,
                        query=query,
                        role=role,
                        exact_match=exact_match,
                        max_results=1,
                        timeout_seconds=min(1.0, timeout_seconds),
                    )
                    if found["count"]:
                        return {
                            **found,
                            "action": act,
                            "waited_ms": round((time.perf_counter() - started) * 1000, 2),
                        }
                except Exception as exc:
                    last_error = str(exc)
                time.sleep(poll)
            return {
                "ok": False,
                "action": act,
                "query": query,
                "role": role,
                "waited_ms": round((time.perf_counter() - started) * 1000, 2),
                "error": last_error or "Element did not appear before timeout.",
            }
        if act == "click_element":
            return self._browser_dom_click(
                title_hint=title_hint,
                query=query,
                role=role,
                exact_match=exact_match,
                ref=ref,
                timeout_seconds=timeout_seconds,
            )
        if act == "fill_element":
            if not text:
                raise ValueError("fill_element requires text (the value to enter).")
            return self._browser_dom_fill(
                title_hint=title_hint,
                query=query,
                role=role,
                exact_match=exact_match,
                ref=ref,
                value=text,
                clear_first=clear_first,
                press_enter=press_enter,
                timeout_seconds=timeout_seconds,
                settings=settings,
            )

        yt_keys: dict[str, list[str]] = {
            "youtube_play_pause": ["k"],
            "youtube_mute": ["m"],
            "youtube_fullscreen": ["f"],
            "youtube_theater": ["t"],
            "youtube_seek_forward": ["l"],
            "youtube_seek_back": ["j"],
            "youtube_captions": ["c"],
            "youtube_next": ["shift", "n"],
        }
        if act in yt_keys:
            self._press_hotkey(yt_keys[act])
            return {"ok": True, "action": act, "keys": yt_keys[act]}

        raise ValueError(f"Unknown browser action {action!r}.")

    # ------------------------------------------------------------------
    # Batched Sequence Engine (`win_run_sequence`)
    # ------------------------------------------------------------------
    def _execute_single_step(self, step: SequenceStep, settings: Settings | None) -> dict[str, Any]:
        act = step.action
        if act == "focus_window":
            return self._focus_window(
                title_contains=step.title_contains or step.window_title,
                hwnd=step.hwnd,
                settings=settings,
            )
        if act == "launch_app":
            return self._launch_app(
                target=step.target,
                arguments=step.arguments,
                working_directory=step.working_directory,
                wait_for_window=step.wait_for_window,
                wait_timeout_seconds=step.timeout_seconds,
                settings=settings,
            )
        if act == "open_url":
            return self._open_url(
                url=step.url,
                browser=step.browser,
                new_window=step.new_window,
                wait_seconds=step.seconds if step.seconds > 0 else 1.2,
                settings=settings,
            )
        if act == "browser_action":
            result = self._browser_action(
                action=step.browser_cmd,
                browser=step.browser,
                url=step.url,
                query=step.query or (step.text if step.browser_cmd != "fill_element" else ""),
                direction=step.direction,
                amount=step.clicks if step.clicks else 5,
                tab_index=step.tab_index,
                text=step.text,
                role=step.control_type,
                exact_match=step.exact_match,
                ref=step.ref,
                press_enter=step.press_enter,
                clear_first=step.clear_first,
                timeout_seconds=step.timeout_seconds,
                poll_interval_ms=step.poll_interval_ms,
                settings=settings,
            )
            if result.get("ok") is False:
                raise RuntimeError(
                    result.get("error") or f"Browser action {step.browser_cmd!r} did not succeed."
                )
            return result
        if act == "open_path":
            tgt = os.path.expandvars(step.target.strip())
            if not tgt:
                raise ValueError("open_path requires target path.")
            os.startfile(tgt)
            self._cache.invalidate()
            return {"opened": True, "target": tgt}
        if act in ("click", "double_click", "right_click"):
            btn = "right" if act == "right_click" else step.button
            cnt = 2 if act == "double_click" else step.clicks
            return self._click(
                x=step.x,
                y=step.y,
                button=btn,
                clicks=cnt,
                window_title=step.window_title or step.title_contains,
                element_name=step.element_name,
                control_type=step.control_type,
                exact_match=step.exact_match,
                ref=step.ref,
                use_uia_invoke=step.use_uia_invoke,
                settings=settings,
            )
        if act == "type":
            if step.ref or step.element_name:
                self._click(
                    window_title=step.window_title or step.title_contains,
                    element_name=step.element_name,
                    control_type=step.control_type,
                    ref=step.ref,
                    settings=settings,
                )
            return self._type_text(
                text=step.text,
                press_enter=step.press_enter,
                clear_first=step.clear_first,
                use_clipboard=step.use_clipboard,
                interval=step.interval,
                settings=settings,
            )
        if act == "hotkey":
            return self._press_hotkey(step.keys, settings=settings)
        if act == "scroll":
            return self._scroll(
                step.clicks, x=step.x, y=step.y, horizontal=step.horizontal, settings=settings
            )
        if act == "drag":
            return self._drag(
                step.start_x,
                step.start_y,
                step.end_x,
                step.end_y,
                duration=step.duration,
                button=step.button if step.button != "middle" else "left",
                settings=settings,
            )
        if act == "wait":
            time.sleep(step.seconds)
            return {"waited_seconds": step.seconds}
        if act == "wait_for_window":
            res = self._wait_for_window(
                step.title_contains or step.window_title,
                timeout_seconds=step.timeout_seconds,
                poll_interval_ms=step.poll_interval_ms,
            )
            if not res["found"]:
                raise TimeoutError(
                    f"Window matching {step.title_contains or step.window_title!r} did not appear."
                )
            return res
        if act == "wait_for_element":
            res = self._wait_for_element(
                step.element_name,
                window_title=step.window_title or step.title_contains,
                hwnd=step.hwnd,
                control_type=step.control_type,
                exact_match=step.exact_match,
                timeout_seconds=step.timeout_seconds,
                poll_interval_ms=step.poll_interval_ms,
            )
            if not res["found"]:
                raise TimeoutError(f"Element {step.element_name!r} did not appear.")
            return res
        if act == "wait_for_change":
            return self._wait_for_change(
                window_title=step.window_title or step.title_contains,
                region=step.region,
                timeout_seconds=step.timeout_seconds,
                poll_interval_ms=step.poll_interval_ms,
                min_diff_bits=step.min_diff_bits,
            )
        if act == "ui_tree":
            return self._get_ui_tree(
                title_contains=step.title_contains or step.window_title,
                hwnd=step.hwnd,
                max_depth=step.max_depth,
                max_elements=step.max_elements,
                interactive_only=step.interactive_only,
                use_cache=False,
            )
        if act == "snapshot":
            return self._snapshot(
                title_contains=step.title_contains or step.window_title,
                hwnd=step.hwnd,
                max_depth=step.max_depth,
                max_elements=step.max_elements,
                interactive_only=step.interactive_only,
                include_screenshot=step.include_screenshot,
                scale=step.scale,
                quality=step.quality,
                settings=settings,
            )
        if act == "screenshot":
            return self._take_screenshot(
                scale=step.scale,
                quality=step.quality,
                region=step.region,
                window_title=step.window_title or step.title_contains,
                include_base64=step.include_base64,
                settings=settings,
            )
        if act == "verify_window":
            listing = self._list_windows(
                only_visible=True, title_contains=step.title_contains or step.window_title
            )
            if not listing["windows"]:
                raise AssertionError(
                    f"Expected window {step.title_contains or step.window_title!r} not found."
                )
            return {"verified": True, "window": listing["windows"][0]}
        if act == "verify_element":
            target = self._resolve_hwnd(
                title_contains=step.window_title or step.title_contains, hwnd=step.hwnd
            )
            ce, _ = self._find_target_element(
                target,
                step.element_name,
                control_type=step.control_type,
                exact_match=step.exact_match,
            )
            return {"verified": True, "element": ce.to_dict()}
        raise ValueError(f"Unsupported action: {act!r}")

    def _run_sequence(
        self,
        steps: list[SequenceStep],
        timeout_seconds: float = 45.0,
        stop_on_error: bool = True,
        respect_user_input: bool = True,
        show_hud: bool = True,
        final_snapshot: bool = False,
        final_screenshot: bool = False,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        self._cancel_event.clear()
        self._last_auto_tick = 0
        self._last_auto_cursor = None
        t_seq0 = time.perf_counter()
        deadline = time.monotonic() + max(1.0, min(float(timeout_seconds), 180.0))

        if show_hud:
            self._hud.show()

        results: list[dict[str, Any]] = []
        interrupted_by_user = False
        cancelled = False
        ok = True
        error_msg = ""

        try:
            for idx, step in enumerate(steps):
                if self._cancel_event.is_set():
                    cancelled = True
                    ok = False
                    error_msg = "Sequence cancelled."
                    break
                if time.monotonic() >= deadline:
                    ok = False
                    error_msg = f"Sequence exceeded timeout ({timeout_seconds}s) before step {idx}."
                    break
                if respect_user_input and idx > 0 and self._detect_user_interrupt():
                    interrupted_by_user = True
                    ok = False
                    error_msg = "Automation paused: physical user mouse/keyboard input detected."
                    break

                # Evaluate optional step conditions
                if step.if_window_exists:
                    if not self._list_windows(
                        only_visible=True, title_contains=step.if_window_exists
                    )["windows"]:
                        results.append(
                            {
                                "step": idx,
                                "action": step.action,
                                "status": "skipped",
                                "reason": "if_window_exists false",
                                "duration_ms": 0.0,
                            }
                        )
                        continue
                if step.if_window_not_exists:
                    if self._list_windows(
                        only_visible=True, title_contains=step.if_window_not_exists
                    )["windows"]:
                        results.append(
                            {
                                "step": idx,
                                "action": step.action,
                                "status": "skipped",
                                "reason": "if_window_not_exists false",
                                "duration_ms": 0.0,
                            }
                        )
                        continue
                if step.if_element_exists:
                    try:
                        thwnd = self._resolve_hwnd(
                            title_contains=step.window_title or step.title_contains, hwnd=step.hwnd
                        )
                        self._find_target_element(thwnd, step.if_element_exists)
                    except Exception:
                        results.append(
                            {
                                "step": idx,
                                "action": step.action,
                                "status": "skipped",
                                "reason": "if_element_exists false",
                                "duration_ms": 0.0,
                            }
                        )
                        continue

                t_step0 = time.perf_counter()
                attempts = step.retries + 1
                last_exc: Exception | None = None
                step_out: dict[str, Any] | None = None

                for attempt in range(attempts):
                    try:
                        step_out = self._execute_single_step(step, settings)
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        if attempt + 1 < attempts and time.monotonic() < deadline:
                            time.sleep(step.retry_delay_ms / 1000.0)

                dur_ms = round((time.perf_counter() - t_step0) * 1000, 2)
                if last_exc is None:
                    results.append(
                        {
                            "step": idx,
                            "action": step.action,
                            "status": "ok",
                            "duration_ms": dur_ms,
                            "result": step_out,
                        }
                    )
                else:
                    results.append(
                        {
                            "step": idx,
                            "action": step.action,
                            "status": "failed_optional" if step.optional else "failed",
                            "duration_ms": dur_ms,
                            "error": f"{type(last_exc).__name__}: {last_exc}",
                        }
                    )
                    if not step.optional and stop_on_error:
                        ok = False
                        error_msg = f"Step {idx} ({step.action}) failed: {last_exc}"
                        break

            final_snap = None
            final_shot = None
            if final_snapshot and not cancelled:
                try:
                    final_snap = self._snapshot(
                        include_screenshot=final_screenshot, settings=settings
                    )
                except Exception:
                    pass
            elif final_screenshot and not cancelled:
                try:
                    final_shot = self._take_screenshot(
                        scale=0.65, quality=70, include_base64=True, settings=settings
                    )
                except Exception:
                    pass
        finally:
            if show_hud:
                self._hud.hide()

        total_ms = round((time.perf_counter() - t_seq0) * 1000, 2)
        _audit(
            settings,
            "win_run_sequence",
            {"steps": len(steps), "completed": len(results), "ok": ok, "total_ms": total_ms},
        )
        payload: dict[str, Any] = {
            "ok": ok,
            "total_steps": len(steps),
            "steps_executed": len(results),
            "total_duration_ms": total_ms,
            "interrupted_by_user": interrupted_by_user,
            "cancelled": cancelled,
            "error": error_msg,
            "results": results,
        }
        if final_snap is not None:
            payload["final_snapshot"] = final_snap
        if final_shot is not None:
            payload["final_screenshot"] = final_shot
        return payload

    # ------------------------------------------------------------------
    # Async Public API
    # ------------------------------------------------------------------
    async def list_windows(
        self, only_visible: bool = True, title_contains: str = ""
    ) -> dict[str, Any]:
        return await self._call(self._list_windows, only_visible, title_contains)

    async def focus_window(
        self,
        title_contains: str = "",
        hwnd: int = 0,
        restore_if_minimized: bool = True,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._focus_window, title_contains, hwnd, restore_if_minimized, settings
        )

    async def get_ui_tree(
        self,
        title_contains: str = "",
        hwnd: int = 0,
        max_depth: int = 6,
        max_elements: int = 200,
        interactive_only: bool = True,
        timeout_seconds: float = 4.0,
        use_cache: bool = True,
        dom_only: bool = False,
    ) -> dict[str, Any]:
        return await self._call(
            self._get_ui_tree,
            title_contains,
            hwnd,
            max_depth,
            max_elements,
            interactive_only,
            timeout_seconds,
            use_cache,
            dom_only,
        )

    async def snapshot(
        self,
        title_contains: str = "",
        hwnd: int = 0,
        max_depth: int = 6,
        max_elements: int = 150,
        interactive_only: bool = True,
        include_screenshot: bool = True,
        scale: float = 0.6,
        quality: int = 65,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._snapshot,
            title_contains,
            hwnd,
            max_depth,
            max_elements,
            interactive_only,
            include_screenshot,
            scale,
            quality,
            settings,
        )

    async def take_screenshot(
        self,
        scale: float = 0.7,
        quality: int = 75,
        region: str = "",
        window_title: str = "",
        save_path: str = "",
        include_base64: bool = True,
        draw_cursor: bool = True,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._take_screenshot,
            scale,
            quality,
            region,
            window_title,
            save_path,
            include_base64,
            draw_cursor,
            settings,
        )

    async def capture_jpeg_frame(
        self,
        scale: float = 0.6,
        quality: int = 65,
        window_title: str = "",
        region: str = "",
        draw_cursor: bool = True,
    ) -> bytes:
        return await self._call(
            self._capture_jpeg_frame, scale, quality, window_title, region, draw_cursor
        )

    async def click(
        self,
        x: int = -1,
        y: int = -1,
        button: str = "left",
        clicks: int = 1,
        window_title: str = "",
        element_name: str = "",
        control_type: str = "",
        exact_match: bool = False,
        ref: str = "",
        use_uia_invoke: bool = False,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._click,
            x,
            y,
            button,
            clicks,
            window_title,
            element_name,
            control_type,
            exact_match,
            ref,
            use_uia_invoke,
            settings,
        )

    async def type_text(
        self,
        text: str,
        press_enter: bool = False,
        clear_first: bool = False,
        use_clipboard: bool = True,
        interval: float = 0.004,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._type_text, text, press_enter, clear_first, use_clipboard, interval, settings
        )

    async def press_hotkey(
        self, keys: list[str], settings: Settings | None = None
    ) -> dict[str, Any]:
        return await self._call(self._press_hotkey, keys, settings)

    async def scroll(
        self,
        clicks: int,
        x: int = -1,
        y: int = -1,
        horizontal: bool = False,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(self._scroll, clicks, x, y, horizontal, settings)

    async def drag(
        self,
        start_x: int,
        start_y: int,
        end_x: int,
        end_y: int,
        duration: float = 0.25,
        button: str = "left",
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._drag, start_x, start_y, end_x, end_y, duration, button, settings
        )

    async def launch_app(
        self,
        target: str,
        arguments: str = "",
        working_directory: str = "",
        wait_for_window: str = "",
        wait_timeout_seconds: float = 10.0,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._launch_app,
            target,
            arguments,
            working_directory,
            wait_for_window,
            wait_timeout_seconds,
            settings,
        )

    async def open_url(
        self,
        url: str,
        browser: str = "brave",
        new_window: bool = False,
        wait_seconds: float = 1.2,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(self._open_url, url, browser, new_window, wait_seconds, settings)

    async def browser_action(
        self,
        action: str,
        browser: str = "brave",
        url: str = "",
        query: str = "",
        direction: str = "down",
        amount: int = 5,
        tab_index: int = 0,
        max_chars: int = 6000,
        text: str = "",
        role: str = "",
        exact_match: bool = False,
        ref: str = "",
        press_enter: bool = False,
        clear_first: bool = True,
        timeout_seconds: float = 2.0,
        poll_interval_ms: int = 75,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            self._browser_action,
            action,
            browser,
            url,
            query,
            direction,
            amount,
            tab_index,
            max_chars,
            text,
            role,
            exact_match,
            ref,
            press_enter,
            clear_first,
            timeout_seconds,
            poll_interval_ms,
            settings,
        )

    async def run_sequence(
        self,
        raw_steps: list[dict[str, Any]],
        timeout_seconds: float = 45.0,
        stop_on_error: bool = True,
        respect_user_input: bool = True,
        show_hud: bool = True,
        final_snapshot: bool = False,
        final_screenshot: bool = False,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        steps = validate_sequence_steps(raw_steps)
        return await self._call(
            self._run_sequence,
            steps,
            timeout_seconds,
            stop_on_error,
            respect_user_input,
            show_hud,
            final_snapshot,
            final_screenshot,
            settings,
        )


_GLOBAL_WORKER: DesktopWorker | None = None
_WORKER_LOCK = threading.Lock()


def get_desktop_worker() -> DesktopWorker:
    global _GLOBAL_WORKER
    with _WORKER_LOCK:
        if _GLOBAL_WORKER is None:
            _GLOBAL_WORKER = DesktopWorker()
        return _GLOBAL_WORKER


def shutdown_desktop_worker() -> None:
    global _GLOBAL_WORKER
    with _WORKER_LOCK:
        if _GLOBAL_WORKER is not None:
            _GLOBAL_WORKER.shutdown()
            _GLOBAL_WORKER = None


atexit.register(shutdown_desktop_worker)
