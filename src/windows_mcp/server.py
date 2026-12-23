"""OAuth-protected MCP tools for controlling a local Windows PC terminal, files, and desktop GUI."""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from mcp.server import MCPServer
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route, request_response

from .config import Settings
from .desktop_worker import get_desktop_worker, shutdown_desktop_worker
from .gui_win import (
    gui_browser_action,
    gui_click,
    gui_drag,
    gui_focus_window,
    gui_get_ui_tree,
    gui_launch_app,
    gui_list_windows,
    gui_open_url,
    gui_press_hotkey,
    gui_run_sequence,
    gui_scroll,
    gui_snapshot,
    gui_take_screenshot,
    gui_type_text,
)
from .local_win import (
    execute_windows_command,
    get_local_file_info,
    get_local_pc_info,
    list_local_directory,
    prewarm_default_shell,
    read_local_file,
    shutdown_warm_shells,
    write_local_file,
    write_local_files,
)
from .oauth import OwnerOAuthProvider, register_owner_routes
from .preview import get_preview_manager, register_preview_routes

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("windows-terminal-mcp")

_TOOL_FUNCTIONS: list[Callable[..., Any]] = []

_SETTINGS_ENV_KEYS = (
    "MCP_TRANSPORT",
    "MCP_HOST",
    "MCP_PORT",
    "MCP_PUBLIC_URL",
    "MCP_ALLOWED_HOSTS",
    "OAUTH_OWNER_PASSWORD",
    "OAUTH_ALLOWED_REDIRECT_HOSTS",
    "OAUTH_DB_PATH",
    "OAUTH_ACCESS_TOKEN_TTL",
    "OAUTH_REFRESH_TOKEN_TTL",
    "DEFAULT_SHELL",
    "DEFAULT_WORKING_DIRECTORY",
    "ALLOWED_ROOTS",
    "COMMAND_TIMEOUT_SECONDS",
    "COMMAND_MAX_TIMEOUT_SECONDS",
    "MAX_COMMAND_LENGTH",
    "MAX_OUTPUT_BYTES",
    "MAX_FILE_BYTES",
    "COMMAND_AUDIT_LOG",
    "LOG_LEVEL",
    "ENABLE_LIVE_PREVIEW",
    "PREVIEW_DEFAULT_FPS",
    "PREVIEW_MAX_FPS",
    "PREVIEW_DEFAULT_SCALE",
    "PREVIEW_DEFAULT_QUALITY",
    "PREVIEW_IDLE_TIMEOUT_SECONDS",
    "LOCALAPPDATA",
)
_SETTINGS_CACHE: tuple[tuple[str | None, ...], Settings] | None = None


def _get_settings() -> Settings:
    """Return cached Settings, rebuilding only when relevant env vars change."""
    global _SETTINGS_CACHE
    fingerprint = tuple(os.environ.get(key) for key in _SETTINGS_ENV_KEYS)
    cached = _SETTINGS_CACHE
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    settings = Settings.from_env()
    _SETTINGS_CACHE = (fingerprint, settings)
    return settings


def tool(function: Callable[..., Any]) -> Callable[..., Any]:
    """Register an MCP tool when a server instance is built."""
    _TOOL_FUNCTIONS.append(function)
    return function


def build_server(**server_kwargs: Any) -> MCPServer:
    server = MCPServer(
        "Windows Terminal MCP",
        instructions=(
            "Local Windows PC terminal, filesystem, and high-speed desktop GUI automation tools "
            "accessed over an authenticated connection. Latency tips: "
            "(1) ALWAYS batch 2+ known GUI steps into a single `win_run_sequence` call instead of "
            "separate tool calls — each extra call adds a full remote RTT + LLM turn. "
            "(2) Prefer `win_snapshot(include_screenshot=False)` or `win_ui_tree(dom_only=True)` "
            "and `win_browser_action(action='read_page_text')` over screenshots whenever text/UIA "
            "refs suffice; inline base64 images increase upload time and vision token latency. "
            "(3) Click cached refs (`ref='eN'`) before `element_name` or coordinates. "
            "(4) Use read-only inspection first; confirm destructive or security-sensitive changes "
            "with the user before executing them."
        ),
        **server_kwargs,
    )
    for function in _TOOL_FUNCTIONS:
        server.add_tool(function)
    return server


@tool
async def get_pc_info() -> dict[str, Any]:
    """Report the Windows PC hostname, user, admin status, OS version, shells, and disk space."""
    settings = _get_settings()
    return await get_local_pc_info(settings=settings)


@tool
async def win_exec(
    command: str,
    working_directory: str = "",
    shell: str = "",
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Execute a terminal command on the Windows PC using PowerShell, pwsh, or cmd.

    Use working_directory to set the cwd (defaults to DEFAULT_WORKING_DIRECTORY).
    Use shell="powershell" (default), "pwsh" (PowerShell 7+), or "cmd".
    PowerShell commands are sent via UTF-16LE -EncodedCommand with UTF-8 output enabled.
    Returns stdout, stderr, exit_code, timed_out, duration_seconds, and audit metadata.
    """
    settings = _get_settings()
    return await execute_windows_command(
        command,
        working_directory=working_directory,
        shell=shell or settings.default_shell,
        timeout_seconds=timeout_seconds,
        settings=settings,
    )


@tool
async def win_read_file(
    path: str,
    max_bytes: int = 262144,
) -> dict[str, Any]:
    """Read a UTF-8 text file on the Windows PC (up to MAX_FILE_BYTES)."""
    settings = _get_settings()
    return await read_local_file(path, max_bytes=max_bytes, settings=settings)


@tool
async def win_write_file(
    path: str,
    content: str,
    create_parents: bool = False,
) -> dict[str, Any]:
    """Write or replace a UTF-8 text file on the Windows PC using an atomic rename."""
    settings = _get_settings()
    return await write_local_file(
        path,
        content,
        create_parents=create_parents,
        settings=settings,
    )


@tool
async def win_write_files(
    files: list[dict[str, Any]],
    create_parents: bool = False,
) -> dict[str, Any]:
    """Write multiple UTF-8 text files on the Windows PC in one tool call.

    Each item in files must contain path and content. Supports up to 50 files,
    MAX_FILE_BYTES per file, and 20 MiB total. All files are staged before atomic replacement.
    """
    settings = _get_settings()
    return await write_local_files(
        files,
        create_parents=create_parents,
        settings=settings,
    )


@tool
async def win_list_directory(
    path: str,
    include_hidden: bool = True,
    limit: int = 200,
) -> dict[str, Any]:
    """List directory entries on the Windows PC with type, size, and modified timestamp."""
    settings = _get_settings()
    return await list_local_directory(
        path,
        include_hidden=include_hidden,
        limit=limit,
        settings=settings,
    )


@tool
async def win_get_file_info(path: str) -> dict[str, Any]:
    """Get metadata for a file or directory on the Windows PC (type, size, timestamps)."""
    settings = _get_settings()
    return await get_local_file_info(path, settings=settings)


# ---------------------------------------------------------------------------
# High-Speed Desktop GUI Automation Tools (Persistent STA Worker)
# ---------------------------------------------------------------------------
@tool
async def win_run_sequence(
    steps: list[dict[str, Any]],
    timeout_seconds: float = 45.0,
    stop_on_error: bool = True,
    respect_user_input: bool = True,
    show_hud: bool = True,
    final_snapshot: bool = False,
    final_screenshot: bool = False,
) -> dict[str, Any]:
    """PREFERRED for multi-step GUI workflows: run up to 40 actions in ONE MCP round trip.

    Supported actions: focus_window, launch_app, open_url, open_path, click, double_click,
    right_click, type, hotkey, scroll, drag, wait, wait_for_window, wait_for_element,
    wait_for_change, ui_tree, snapshot, screenshot, verify_window, verify_element.
    Supports per-step retries, optional steps, and conditionals (if_window_exists,
    if_window_not_exists, if_element_exists). Leave final_screenshot=False unless you
    visually need the ending frame. Automatically yields on user input or cursor at (0, 0).
    """
    settings = _get_settings()
    return await gui_run_sequence(
        steps=steps,
        timeout_seconds=timeout_seconds,
        stop_on_error=stop_on_error,
        respect_user_input=respect_user_input,
        show_hud=show_hud,
        final_snapshot=final_snapshot,
        final_screenshot=final_screenshot,
        settings=settings,
    )


@tool
async def win_snapshot(
    title_contains: str = "",
    hwnd: int = 0,
    max_depth: int = 6,
    max_elements: int = 150,
    interactive_only: bool = True,
    include_screenshot: bool = True,
    scale: float = 0.6,
    quality: int = 65,
) -> dict[str, Any]:
    """Capture window metadata, cached UIA refs (e1..eN), and optional mss screenshot in one call.

    Set include_screenshot=False when UIA element refs alone are sufficient to skip JPEG
    encoding, tunnel transfer, and vision token latency.
    """
    settings = _get_settings()
    return await gui_snapshot(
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


@tool
async def win_preview_control(
    action: str = "status",
    fps: int | None = None,
    scale: float | None = None,
    quality: int | None = None,
) -> dict[str, Any]:
    """Start, stop, or inspect the optional on-demand OAuth-protected MJPEG /preview viewer.

    action must be 'status', 'start', or 'stop'. Ephemeral (never recorded) and off by default.
    """
    settings = _get_settings()
    mgr = get_preview_manager(
        owner_password=settings.oauth_owner_password,
        enabled_by_default=settings.preview_enabled_by_default,
        default_fps=settings.preview_default_fps,
        max_fps=settings.preview_max_fps,
        default_scale=settings.preview_default_scale,
        default_quality=settings.preview_default_quality,
        idle_timeout_seconds=settings.preview_idle_timeout_seconds,
    )
    act = action.strip().lower()
    if act == "start":
        mgr.start(fps=fps, scale=scale, quality=quality)
    elif act == "stop":
        mgr.stop()
    elif act != "status":
        raise ValueError("action must be 'status', 'start', or 'stop'.")
    return mgr.status(public_url=settings.public_url)


@tool
async def win_list_windows(
    only_visible: bool = True,
    title_contains: str = "",
) -> dict[str, Any]:
    """List open Windows desktop windows with hwnd, title, process name, rect, and active state."""
    return await gui_list_windows(only_visible=only_visible, title_contains=title_contains)


@tool
async def win_focus_window(
    title_contains: str = "",
    hwnd: int = 0,
    restore_if_minimized: bool = True,
) -> dict[str, Any]:
    """Bring a Windows desktop window to the foreground by partial title or hwnd."""
    settings = _get_settings()
    return await gui_focus_window(
        title_contains=title_contains,
        hwnd=hwnd,
        restore_if_minimized=restore_if_minimized,
        settings=settings,
    )


@tool
async def win_ui_tree(
    title_contains: str = "",
    hwnd: int = 0,
    max_depth: int = 6,
    max_elements: int = 200,
    interactive_only: bool = True,
    timeout_seconds: float = 4.0,
    use_cache: bool = True,
    dom_only: bool = False,
) -> dict[str, Any]:
    """Inspect interactive UI Automation elements (with short cached refs e1..eN) of a window.

    Uses a persistent STA IUIAutomation worker with CacheRequest and short-TTL caching.
    Set dom_only=True on browsers to skip toolbar/chrome nodes and return page elements faster.
    """
    return await gui_get_ui_tree(
        title_contains=title_contains,
        hwnd=hwnd,
        max_depth=max_depth,
        max_elements=max_elements,
        interactive_only=interactive_only,
        timeout_seconds=timeout_seconds,
        use_cache=use_cache,
        dom_only=dom_only,
    )


@tool
async def win_screenshot(
    scale: float = 0.6,
    quality: int = 65,
    region: str = "",
    window_title: str = "",
    save_path: str = "",
    include_base64: bool = True,
    draw_cursor: bool = True,
) -> dict[str, Any]:
    """Capture a fast mss JPEG screenshot of the desktop, a window, or a region ('x,y,w,h').

    Defaults to scale=0.6, quality=65 to keep tunnel transfer and vision token latency low.
    Pass window_title or region when inspecting a single app instead of the full screen.
    """
    settings = _get_settings()
    return await gui_take_screenshot(
        scale=scale,
        quality=quality,
        region=region,
        window_title=window_title,
        save_path=save_path,
        include_base64=include_base64,
        draw_cursor=draw_cursor,
        settings=settings,
    )


@tool
async def win_click(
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
) -> dict[str, Any]:
    """Click the mouse by cached ref ('e1' — fastest), targeted element_name, or screen (x, y)."""
    settings = _get_settings()
    return await gui_click(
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


@tool
async def win_type(
    text: str,
    press_enter: bool = False,
    clear_first: bool = False,
    use_clipboard: bool = True,
    interval: float = 0.004,
) -> dict[str, Any]:
    """Type or paste text into the focused Windows control (batched SendInput or clipboard)."""
    settings = _get_settings()
    return await gui_type_text(
        text=text,
        press_enter=press_enter,
        clear_first=clear_first,
        use_clipboard=use_clipboard,
        interval=interval,
        settings=settings,
    )


@tool
async def win_hotkey(keys: list[str]) -> dict[str, Any]:
    """Press a keyboard key or chord on Windows, e.g. ['enter'], ['ctrl', 'c']."""
    settings = _get_settings()
    return await gui_press_hotkey(keys=keys, settings=settings)


@tool
async def win_scroll(
    clicks: int,
    x: int = -1,
    y: int = -1,
    horizontal: bool = False,
) -> dict[str, Any]:
    """Scroll the mouse wheel up (clicks > 0) or down (clicks < 0), optionally at (x, y)."""
    settings = _get_settings()
    return await gui_scroll(clicks=clicks, x=x, y=y, horizontal=horizontal, settings=settings)


@tool
async def win_drag(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    duration: float = 0.25,
    button: str = "left",
) -> dict[str, Any]:
    """Drag the mouse smoothly from (start_x, start_y) to (end_x, end_y) on the Windows desktop."""
    settings = _get_settings()
    return await gui_drag(
        start_x=start_x,
        start_y=start_y,
        end_x=end_x,
        end_y=end_y,
        duration=duration,
        button=button,
        settings=settings,
    )


@tool
async def win_launch_app(
    target: str,
    arguments: str = "",
    working_directory: str = "",
    wait_for_window: str = "",
    wait_timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Launch a Windows desktop app visibly and optionally wait for its window to appear."""
    settings = _get_settings()
    return await gui_launch_app(
        target=target,
        arguments=arguments,
        working_directory=working_directory,
        wait_for_window=wait_for_window,
        wait_timeout_seconds=wait_timeout_seconds,
        settings=settings,
    )


@tool
async def win_open_url(
    url: str,
    browser: str = "brave",
    new_window: bool = False,
    wait_seconds: float = 0.9,
) -> dict[str, Any]:
    """Open a URL in Brave (default, ad-free), Chrome, Edge, or the default browser."""
    settings = _get_settings()
    return await gui_open_url(
        url=url,
        browser=browser,
        new_window=new_window,
        wait_seconds=wait_seconds,
        settings=settings,
    )


@tool
async def win_browser_action(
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
) -> dict[str, Any]:
    """Navigate browsers and interact with the page accessibility DOM.

    Actions include goto/new_tab/back/reload/read_page_text plus find_element,
    wait_for_element, click_element and fill_element. For multi-step work, batch
    browser_action steps inside win_run_sequence. Element refs are short-lived and
    re-resolved before use, so stale references do not click replaced page controls.
    """
    settings = _get_settings()
    return await gui_browser_action(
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


def build_oauth_app(settings: Settings, security: TransportSecuritySettings) -> Any:
    resource_url = f"{settings.public_url}/mcp"
    provider = OwnerOAuthProvider(
        db_path=settings.oauth_db_path,
        public_url=settings.public_url,
        resource_url=resource_url,
        owner_password=settings.oauth_owner_password,
        allowed_redirect_hosts=settings.oauth_allowed_redirect_hosts,
        access_token_ttl=settings.oauth_access_token_ttl,
        refresh_token_ttl=settings.oauth_refresh_token_ttl,
    )
    preview_manager = get_preview_manager(
        owner_password=settings.oauth_owner_password,
        enabled_by_default=settings.preview_enabled_by_default,
        default_fps=settings.preview_default_fps,
        max_fps=settings.preview_max_fps,
        default_scale=settings.preview_default_scale,
        default_quality=settings.preview_default_quality,
        idle_timeout_seconds=settings.preview_idle_timeout_seconds,
    )
    server = build_server(
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=settings.public_url,
            resource_server_url=resource_url,
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )
    register_owner_routes(server, provider)
    register_preview_routes(server, provider, preview_manager)

    # Stateless Streamable HTTP avoids session credential mismatch when Gemini
    # reconnects or rotates dynamic clients.
    app = server.streamable_http_app(
        transport_security=security,
        stateless_http=True,
    )

    # RFC 9207 issuer identification discovery flag for Gemini Connected Apps.
    metadata = build_metadata(
        issuer_url=AnyHttpUrl(settings.public_url),
        service_documentation_url=None,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    ).model_copy(update={"authorization_response_iss_parameter_supported": True})

    async def oauth_metadata(request: Any) -> JSONResponse:
        return JSONResponse(
            metadata.model_dump(mode="json", exclude_none=True),
            headers={"Cache-Control": "no-store"},
        )

    for index, route in enumerate(app.routes):
        if getattr(route, "path", None) == "/.well-known/oauth-authorization-server":
            app.routes[index] = Route(
                "/.well-known/oauth-authorization-server",
                endpoint=CORSMiddleware(
                    app=request_response(oauth_metadata),
                    allow_origins="*",
                    allow_methods=["GET", "OPTIONS"],
                    allow_headers=["mcp-protocol-version"],
                ),
                methods=["GET", "OPTIONS"],
            )
            break

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _lifespan(starlette_app: Any) -> AsyncIterator[Any]:
        async with original_lifespan(starlette_app) as state:
            prewarm_default_shell(settings)
            get_desktop_worker().start()
            try:
                yield state
            finally:
                preview_manager.stop()
                shutdown_desktop_worker()
                await shutdown_warm_shells()

    app.router.lifespan_context = _lifespan
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Windows Terminal MCP server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=None,
        help="Override MCP_TRANSPORT",
    )
    args = parser.parse_args()
    settings = _get_settings()
    transport = args.transport or settings.mcp_transport

    if transport == "stdio":
        settings.validate_common()
        logger.info("Starting local Windows Terminal MCP over stdio.")
        build_server().run(transport="stdio")
        return
    if transport != "streamable-http":
        raise SystemExit("MCP_TRANSPORT must be 'stdio' or 'streamable-http'.")

    settings.validate_http()
    security = TransportSecuritySettings(allowed_hosts=list(settings.allowed_hosts))
    app = build_oauth_app(settings, security)
    logger.info(
        "Starting OAuth-protected Windows Terminal MCP on %s:%s (public %s, default shell=%s)",
        settings.mcp_host,
        settings.mcp_port,
        settings.public_url,
        settings.default_shell,
    )
    uvicorn.run(
        app,
        host=settings.mcp_host,
        port=settings.mcp_port,
        log_level=settings.log_level.lower(),
        timeout_keep_alive=75,
    )


if __name__ == "__main__":
    main()
