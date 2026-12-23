"""Backward-compatible desktop GUI facade backed by the persistent STA DesktopWorker."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from .config import Settings
from .desktop_worker import get_desktop_worker


async def gui_list_windows(only_visible: bool = True, title_contains: str = "") -> dict[str, Any]:
    return await get_desktop_worker().list_windows(
        only_visible=only_visible, title_contains=title_contains
    )


async def gui_focus_window(
    title_contains: str = "",
    hwnd: int = 0,
    restore_if_minimized: bool = True,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().focus_window(
        title_contains=title_contains,
        hwnd=hwnd,
        restore_if_minimized=restore_if_minimized,
        settings=settings,
    )


async def gui_get_ui_tree(
    title_contains: str = "",
    hwnd: int = 0,
    max_depth: int = 6,
    max_elements: int = 200,
    interactive_only: bool = True,
    timeout_seconds: float = 4.0,
    use_cache: bool = True,
    dom_only: bool = False,
) -> dict[str, Any]:
    return await get_desktop_worker().get_ui_tree(
        title_contains=title_contains,
        hwnd=hwnd,
        max_depth=max_depth,
        max_elements=max_elements,
        interactive_only=interactive_only,
        timeout_seconds=timeout_seconds,
        use_cache=use_cache,
        dom_only=dom_only,
    )


async def gui_snapshot(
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
    return await get_desktop_worker().snapshot(
        title_contains=title_contains,
        hwnd=hwnd,
        max_depth=max_depth,
        max_elements=max_elements,
        interactive_only=interactive_only,
        include_screenshot=include_screenshot,
        scale=scale,
        quality=quality,
        settings=settings,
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
    return await get_desktop_worker().take_screenshot(
        scale=scale,
        quality=quality,
        region=region,
        window_title=window_title,
        save_path=save_path,
        include_base64=include_base64,
        draw_cursor=draw_cursor,
        settings=settings,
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
    ref: str = "",
    use_uia_invoke: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().click(
        x=x,
        y=y,
        button=button,
        clicks=clicks,
        window_title=window_title,
        element_name=element_name,
        control_type=control_type,
        exact_match=exact_match,
        ref=ref,
        use_uia_invoke=use_uia_invoke,
        settings=settings,
    )


async def gui_type_text(
    text: str,
    press_enter: bool = False,
    clear_first: bool = False,
    use_clipboard: bool = True,
    interval: float = 0.004,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().type_text(
        text=text,
        press_enter=press_enter,
        clear_first=clear_first,
        use_clipboard=use_clipboard,
        interval=interval,
        settings=settings,
    )


async def gui_press_hotkey(keys: list[str], settings: Settings | None = None) -> dict[str, Any]:
    return await get_desktop_worker().press_hotkey(keys=keys, settings=settings)


async def gui_scroll(
    clicks: int,
    x: int = -1,
    y: int = -1,
    horizontal: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().scroll(
        clicks=clicks, x=x, y=y, horizontal=horizontal, settings=settings
    )


async def gui_drag(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    duration: float = 0.25,
    button: str = "left",
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().drag(
        start_x=start_x,
        start_y=start_y,
        end_x=end_x,
        end_y=end_y,
        duration=duration,
        button=button,
        settings=settings,
    )


async def gui_launch_app(
    target: str,
    arguments: str = "",
    working_directory: str = "",
    wait_for_window: str = "",
    wait_timeout_seconds: float = 10.0,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().launch_app(
        target=target,
        arguments=arguments,
        working_directory=working_directory,
        wait_for_window=wait_for_window,
        wait_timeout_seconds=wait_timeout_seconds,
        settings=settings,
    )


async def gui_open_url(
    url: str,
    browser: str = "brave",
    new_window: bool = False,
    wait_seconds: float = 1.2,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().open_url(
        url=url,
        browser=browser,
        new_window=new_window,
        wait_seconds=wait_seconds,
        settings=settings,
    )


async def gui_browser_action(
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
    return await get_desktop_worker().browser_action(
        action=action,
        browser=browser,
        url=url,
        query=query,
        direction=direction,
        amount=amount,
        tab_index=tab_index,
        max_chars=max_chars,
        text=text,
        role=role,
        exact_match=exact_match,
        ref=ref,
        press_enter=press_enter,
        clear_first=clear_first,
        timeout_seconds=timeout_seconds,
        poll_interval_ms=poll_interval_ms,
        settings=settings,
    )


async def gui_run_sequence(
    steps: list[dict[str, Any]],
    timeout_seconds: float = 45.0,
    stop_on_error: bool = True,
    respect_user_input: bool = True,
    show_hud: bool = True,
    final_snapshot: bool = False,
    final_screenshot: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    return await get_desktop_worker().run_sequence(
        raw_steps=steps,
        timeout_seconds=timeout_seconds,
        stop_on_error=stop_on_error,
        respect_user_input=respect_user_input,
        show_hud=show_hud,
        final_snapshot=final_snapshot,
        final_screenshot=final_screenshot,
        settings=settings,
    )


if __name__ == "__main__":
    _ACTIONS = {
        "list_windows": gui_list_windows,
        "focus_window": gui_focus_window,
        "ui_tree": gui_get_ui_tree,
        "snapshot": gui_snapshot,
        "screenshot": gui_take_screenshot,
        "click": gui_click,
        "type": gui_type_text,
        "hotkey": gui_press_hotkey,
        "scroll": gui_scroll,
        "drag": gui_drag,
        "launch_app": gui_launch_app,
        "open_url": gui_open_url,
        "browser_action": gui_browser_action,
        "run_sequence": gui_run_sequence,
    }
    if len(sys.argv) < 2 or sys.argv[1] not in _ACTIONS:
        print(json.dumps({"error": f"Usage: gui_win <{'|'.join(_ACTIONS)}> [json_args]"}))
        sys.exit(2)
    action = sys.argv[1]
    kwargs = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    res = asyncio.run(_ACTIONS[action](**kwargs))
    print(json.dumps(res, ensure_ascii=False))
