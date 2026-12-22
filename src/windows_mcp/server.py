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
from .gui_win import (
    gui_click,
    gui_drag,
    gui_focus_window,
    gui_get_ui_tree,
    gui_launch_app,
    gui_list_windows,
    gui_open_url,
    gui_press_hotkey,
    gui_scroll,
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

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("windows-terminal-mcp")

_TOOL_FUNCTIONS: list[Callable[..., Any]] = []


def tool(function: Callable[..., Any]) -> Callable[..., Any]:
    """Register an MCP tool when a server instance is built."""
    _TOOL_FUNCTIONS.append(function)
    return function


def build_server(**server_kwargs: Any) -> MCPServer:
    server = MCPServer(
        "Windows Terminal MCP",
        instructions=(
            "Local Windows PC terminal, filesystem, and desktop GUI automation tools accessed "
            "over an authenticated connection. Use read-only inspection first (win_list_windows, "
            "win_ui_tree, win_screenshot); confirm destructive or security-sensitive changes with "
            "the user before executing them."
        ),
        **server_kwargs,
    )
    for function in _TOOL_FUNCTIONS:
        server.add_tool(function)
    return server


@tool
async def get_pc_info() -> dict[str, Any]:
    """Report the Windows PC hostname, user, admin status, OS version, shells, and disk space."""
    settings = Settings.from_env()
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
    settings = Settings.from_env()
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
    settings = Settings.from_env()
    return await read_local_file(path, max_bytes=max_bytes, settings=settings)


@tool
async def win_write_file(
    path: str,
    content: str,
    create_parents: bool = False,
) -> dict[str, Any]:
    """Write or replace a UTF-8 text file on the Windows PC using an atomic rename."""
    settings = Settings.from_env()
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
    settings = Settings.from_env()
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
    settings = Settings.from_env()
    return await list_local_directory(
        path,
        include_hidden=include_hidden,
        limit=limit,
        settings=settings,
    )


@tool
async def win_get_file_info(path: str) -> dict[str, Any]:
    """Get metadata for a file or directory on the Windows PC (type, size, timestamps)."""
    settings = Settings.from_env()
    return await get_local_file_info(path, settings=settings)


# ---------------------------------------------------------------------------
# Desktop GUI Automation Tools
# ---------------------------------------------------------------------------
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
    settings = Settings.from_env()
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
) -> dict[str, Any]:
    """Inspect interactive UI Automation elements (buttons, inputs, lists, coordinates) of a window.

    Works on WPF apps (like FIFA Mod Manager / FIFA Editor Tool), Win32 apps, dialogs, and browsers.
    Omit title_contains and hwnd to inspect the active foreground window.
    """
    return await gui_get_ui_tree(
        title_contains=title_contains,
        hwnd=hwnd,
        max_depth=max_depth,
        max_elements=max_elements,
        interactive_only=interactive_only,
        timeout_seconds=timeout_seconds,
    )


@tool
async def win_screenshot(
    scale: float = 0.7,
    quality: int = 75,
    region: str = "",
    window_title: str = "",
    save_path: str = "",
    include_base64: bool = True,
    draw_cursor: bool = True,
) -> dict[str, Any]:
    """Capture a compressed JPEG screenshot of the Windows desktop, a window, or a region ('x,y,w,h').

    Returns screen dimensions, cursor position, saved_path, and base64_data (when include_base64=True).
    """
    settings = Settings.from_env()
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
) -> dict[str, Any]:
    """Click the Windows mouse at screen coordinates (x, y) or on a named UI element.

    Use button='left'|'right'|'middle' and clicks=1|2. When element_name is provided, locates the
    control via UI Automation inside window_title (or the foreground window) and clicks its center.
    Move the mouse to top-left corner (0, 0) at any time to trigger the emergency failsafe.
    """
    settings = Settings.from_env()
    return await gui_click(
        x=x,
        y=y,
        button=button,
        clicks=clicks,
        window_title=window_title,
        element_name=element_name,
        control_type=control_type,
        exact_match=exact_match,
        settings=settings,
    )


@tool
async def win_type(
    text: str,
    press_enter: bool = False,
    clear_first: bool = False,
    use_clipboard: bool = True,
    interval: float = 0.01,
) -> dict[str, Any]:
    """Type or paste text into the focused Windows control.

    Defaults to use_clipboard=True (fast, accurate for file paths with backslashes/spaces) while
    preserving the previous clipboard contents. Set clear_first=True to select-all and clear first.
    """
    settings = Settings.from_env()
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
    """Press a keyboard key or shortcut chord on Windows, e.g. ['enter'], ['ctrl', 'c'], ['alt', 'f4']."""
    settings = Settings.from_env()
    return await gui_press_hotkey(keys=keys, settings=settings)


@tool
async def win_scroll(
    clicks: int,
    x: int = -1,
    y: int = -1,
    horizontal: bool = False,
) -> dict[str, Any]:
    """Scroll the mouse wheel up (clicks > 0) or down (clicks < 0), optionally at (x, y)."""
    settings = Settings.from_env()
    return await gui_scroll(clicks=clicks, x=x, y=y, horizontal=horizontal, settings=settings)


@tool
async def win_drag(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    duration: float = 0.3,
    button: str = "left",
) -> dict[str, Any]:
    """Drag the mouse smoothly from (start_x, start_y) to (end_x, end_y) on the Windows desktop."""
    settings = Settings.from_env()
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
    """Launch a Windows desktop app/executable visibly and optionally wait for its window to appear."""
    settings = Settings.from_env()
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
    wait_seconds: float = 1.5,
) -> dict[str, Any]:
    """Open a URL in Brave (default, ad-free), Chrome, Edge, or the system default browser and focus it."""
    settings = Settings.from_env()
    return await gui_open_url(
        url=url,
        browser=browser,
        new_window=new_window,
        wait_seconds=wait_seconds,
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
            try:
                yield state
            finally:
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
    settings = Settings.from_env()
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
