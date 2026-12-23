"""Shape tool results for the model: small text, real images, no duplicates.

The desktop worker keeps returning plain, detailed dicts (tests, benchmarks and the
CLI use them). Only the MCP boundary uses this module.
"""

from __future__ import annotations

import base64
import functools
import inspect
import json
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import Image

MAX_IMAGES = 3
ELEMENT_FORMAT = 'ref type "name" (x,y) [value="..."] [disabled]'

# Sequence steps whose success needs no detail beyond "ok".
_QUIET_STEPS = {
    "click",
    "double_click",
    "right_click",
    "type",
    "hotkey",
    "scroll",
    "drag",
    "wait",
    "open_path",
}


def format_element(element: dict[str, Any]) -> str:
    """Turn one UIA element dict into a single short line."""
    kind = element.get("control_type") or element.get("type") or "?"
    name = element.get("name") or ""
    if not name and element.get("automation_id"):
        name = f"#{element['automation_id']}"
    line = (
        f"{element.get('ref', '?')} {kind} {json.dumps(name, ensure_ascii=False)} "
        f"({element.get('center_x')},{element.get('center_y')})"
    )
    if element.get("value"):
        line += f" value={json.dumps(element['value'], ensure_ascii=False)}"
    if element.get("enabled") is False:
        line += " disabled"
    return line


def _is_element(value: Any) -> bool:
    return isinstance(value, dict) and "ref" in value and "center_x" in value


def _compact(value: Any, images: list[bytes]) -> Any:
    if isinstance(value, list):
        if value and all(_is_element(item) for item in value):
            return [format_element(item) for item in value]
        return [_compact(item, images) for item in value]
    if not isinstance(value, dict):
        return value
    if _is_element(value):
        return format_element(value)

    out: dict[str, Any] = {}
    quiet = value.get("status") == "ok" and value.get("action") in _QUIET_STEPS
    for key, item in value.items():
        if key == "result" and quiet:
            continue
        if key == "base64_data":
            if len(images) < MAX_IMAGES:
                images.append(base64.b64decode(item))
                out["image"] = f"attached #{len(images)}"
                out["image_to_screen"] = (
                    "screen_x = capture_origin_x + image_x / scale; "
                    "screen_y = capture_origin_y + image_y / scale"
                )
            else:
                out["image"] = "omitted (image limit reached)"
            continue
        out[key] = _compact(item, images)
    return out


def shape_result(result: Any) -> Any:
    """Return compact JSON text, followed by any screenshots as MCP image content."""
    images: list[bytes] = []
    compacted = _compact(result, images)
    text = json.dumps(compacted, ensure_ascii=False, separators=(",", ":"), default=str)
    if not images:
        return text
    return [text, *(Image(data=data, format="jpeg") for data in images)]


def shaped(function: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an async tool so its result is shaped. The input schema is unchanged."""

    @functools.wraps(function)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        return shape_result(await function(*args, **kwargs))

    signature = inspect.signature(function)
    wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
        return_annotation=inspect.Signature.empty
    )
    return wrapper
