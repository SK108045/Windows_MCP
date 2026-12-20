"""OAuth-protected MCP tools for controlling a local Windows PC terminal and files."""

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
            "Local Windows PC terminal and filesystem tools accessed over an authenticated "
            "connection. Use read-only inspection first; confirm destructive or security-sensitive "
            "changes with the user before executing them."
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
