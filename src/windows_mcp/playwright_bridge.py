"""In-process bridge to Microsoft's official Playwright MCP server.

The Playwright MCP child runs over stdio. Only an explicit safe tool allowlist is
forwarded through the authenticated Windows MCP endpoint; arbitrary code execution
and file-upload tools remain unavailable to remote callers.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

logger = logging.getLogger("windows-terminal-mcp.playwright")

PLAYWRIGHT_MCP_VERSION = "0.0.88"
PLAYWRIGHT_MCP_PACKAGE = f"@playwright/mcp@{PLAYWRIGHT_MCP_VERSION}"
WORKFLOW_MAX_STEPS = 20
WORKFLOW_MAX_OUTPUT_CHARS = 24000
TOOL_TIMEOUT_SECONDS = 90

# Deliberately excludes browser_run_code_unsafe, browser_evaluate, browser_file_upload,
# browser_drop and WebMCP page-provided tools. Page content is untrusted input.
PLAYWRIGHT_TOOL_ALLOWLIST = frozenset(
    {
        "browser_navigate",
        "browser_navigate_back",
        "browser_snapshot",
        "browser_find",
        "browser_click",
        "browser_hover",
        "browser_drag",
        "browser_select_option",
        "browser_type",
        "browser_press_key",
        "browser_fill_form",
        "browser_wait_for",
        "browser_handle_dialog",
        "browser_tabs",
        "browser_close",
        "browser_resize",
        "browser_console_messages",
        "browser_network_requests",
        "browser_network_request",
    }
)


def _default_data_dir() -> Path:
    base = os.getenv("LOCALAPPDATA", "").strip()
    return Path(base) / "windows-mcp" if base else Path.home() / ".windows-mcp"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _resolve_cached_playwright_cli(package: str) -> Path | None:
    """Return a cached @playwright/mcp cli.js matching package to bypass npx startup."""
    if not package.startswith("@playwright/mcp@"):
        return None
    wanted_version = package.split("@", 2)[-1].strip()
    if not wanted_version:
        return None
    local_appdata = os.getenv("LOCALAPPDATA", "").strip()
    if not local_appdata:
        return None
    npx_root = Path(local_appdata) / "npm-cache" / "_npx"
    if not npx_root.is_dir():
        return None
    import json

    candidates: list[tuple[float, Path]] = []
    for pkg_json in npx_root.glob("*/node_modules/@playwright/mcp/package.json"):
        cli_js = pkg_json.with_name("cli.js")
        if not cli_js.is_file():
            continue
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("name") == "@playwright/mcp" and data.get("version") == wanted_version:
            candidates.append((cli_js.stat().st_mtime, cli_js))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _playwright_subprocess_env() -> dict[str, str]:
    """Prefer IPv4 loopback for the extension relay used by the local browser."""
    env = os.environ.copy()
    options = env.get("NODE_OPTIONS", "").strip()
    required_option = "--dns-result-order=ipv4first"
    if required_option not in options.split():
        env["NODE_OPTIONS"] = f"{options} {required_option}".strip()
    return env


def _text_from_result(result: Any, *, limit: int) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
        elif getattr(item, "type", "") == "image":
            parts.append(
                "[Image output omitted; use the desktop screenshot tool when visual "
                "inspection is required.]"
            )
    joined = "\n".join(parts)
    if len(joined) > limit:
        return joined[:limit] + "\n[output truncated]"
    return joined


class PlaywrightMCPBridge:
    """Owns one persistent Playwright MCP subprocess and serializes browser access."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        package: str = PLAYWRIGHT_MCP_PACKAGE,
        browser_executable: Path | None = None,
        cdp_endpoint: str = "",
        user_data_dir: Path | None = None,
        output_dir: Path | None = None,
        data_dir: Path | None = None,
        timeout_seconds: int = TOOL_TIMEOUT_SECONDS,
    ) -> None:
        self.enabled = enabled
        self.package = package
        self.browser_executable = browser_executable
        self.cdp_endpoint = cdp_endpoint.strip()
        self.data_dir = data_dir or _default_data_dir()
        self.user_data_dir = user_data_dir or self.data_dir / "playwright-brave-profile"
        self.output_dir = output_dir or self.data_dir / "playwright-output"
        self.timeout_seconds = max(10, min(int(timeout_seconds), 300))
        self._session: ClientSession | None = None
        self._stack: AsyncExitStack | None = None
        self._lock = asyncio.Lock()
        self._available_tools: set[str] = set()
        self._started_at: float | None = None
        self._stderr_handle: Any = None
        # The MCP stdio client's AnyIO task group must be entered and exited by
        # the same long-lived ASGI lifespan task. Starting it in a tool request
        # would outlive that request's cancel scope and tear down the relay.
        self._startup_managed = False
        self._startup_error: str | None = None

    @classmethod
    def from_env(cls) -> PlaywrightMCPBridge:
        data_dir = _default_data_dir()
        program_files = os.getenv("ProgramFiles", r"C:\Program Files")
        default_brave = (
            Path(program_files)
            / "BraveSoftware"
            / "Brave-Browser"
            / "Application"
            / "brave.exe"
        )
        executable_raw = os.getenv("PLAYWRIGHT_BROWSER_EXECUTABLE", "").strip()
        executable = Path(os.path.expandvars(executable_raw)) if executable_raw else default_brave
        cdp_endpoint = os.getenv("PLAYWRIGHT_CDP_ENDPOINT", "").strip()
        user_data_raw = os.getenv("PLAYWRIGHT_USER_DATA_DIR", "").strip()
        output_raw = os.getenv("PLAYWRIGHT_OUTPUT_DIR", "").strip()
        user_data_dir = (
            Path(os.path.expandvars(user_data_raw)).expanduser()
            if user_data_raw
            else data_dir / "playwright-brave-profile"
        )
        output_dir = (
            Path(os.path.expandvars(output_raw)).expanduser()
            if output_raw
            else data_dir / "playwright-output"
        )
        package = os.getenv("PLAYWRIGHT_MCP_PACKAGE", PLAYWRIGHT_MCP_PACKAGE).strip()
        return cls(
            enabled=_env_bool("PLAYWRIGHT_MCP_ENABLED", True),
            package=package,
            browser_executable=executable,
            cdp_endpoint=cdp_endpoint,
            user_data_dir=user_data_dir,
            output_dir=output_dir,
            data_dir=data_dir,
        )

    def status(self) -> dict[str, Any]:
        mode = (
            "brave-extension"
            if self.cdp_endpoint.startswith("extension://")
            else "cdp"
            if self.cdp_endpoint
            else "dedicated-brave-profile"
        )
        return {
            "enabled": self.enabled,
            "running": self._session is not None,
            "package": self.package,
            "browser_mode": mode,
            "browser_executable": (
                str(self.browser_executable) if self.browser_executable else None
            ),
            "profile_directory": str(self.user_data_dir) if not self.cdp_endpoint else None,
            "available_tools": sorted(self._available_tools),
        }

    def _server_parameters(self) -> StdioServerParameters:
        node = shutil.which("node") or shutil.which("node.exe")
        if not node:
            raise RuntimeError(
                "Node.js 20+ is required for Playwright MCP but was not found on PATH."
            )

        node_path = Path(node)
        cached_cli = _resolve_cached_playwright_cli(self.package)
        if cached_cli is not None:
            launch_args = [str(cached_cli)]
        else:
            npx_cli = node_path.parent / "node_modules" / "npm" / "bin" / "npx-cli.js"
            if not npx_cli.is_file():
                appdata = Path(os.getenv("APPDATA", str(Path.home() / "AppData" / "Roaming")))
                candidates = [
                    appdata / "npm" / "node_modules" / "npm" / "bin" / "npx-cli.js",
                    appdata / "node_modules" / "npm" / "bin" / "npx-cli.js",
                ]
                npx_cli = next((path for path in candidates if path.is_file()), npx_cli)
            if not npx_cli.is_file():
                raise RuntimeError(
                    "Could not locate npm's npx-cli.js beside Node.js. "
                    "Repair the Node.js/npm installation."
                )
            launch_args = [str(npx_cli), "--yes", self.package]

        self.output_dir.mkdir(parents=True, exist_ok=True)
        args = [
            *launch_args,
            "--no-webmcp",
            "--timeout-action=6000",
            "--timeout-navigation=45000",
            "--timeout-settle=150",
            "--snapshot-mode=full",
            f"--output-dir={self.output_dir}",
        ]
        if self.cdp_endpoint:
            args.extend([
                f"--cdp-endpoint={self.cdp_endpoint}",
                "--cdp-timeout=90000",
            ])
            if self.cdp_endpoint.startswith("extension://"):
                args.extend(["--session-name", "Windows MCP", "--session-color", "blue"])
        else:
            if not self.browser_executable or not self.browser_executable.is_file():
                raise RuntimeError(
                    "Brave was not found. Set PLAYWRIGHT_BROWSER_EXECUTABLE or "
                    "PLAYWRIGHT_CDP_ENDPOINT in the Windows MCP .env file."
                )
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
            args.extend(
                [
                    "--browser=chrome",
                    f"--executable-path={self.browser_executable}",
                    f"--user-data-dir={self.user_data_dir}",
                ]
            )
        return StdioServerParameters(
            command=str(node_path),
            args=args,
            env=_playwright_subprocess_env(),
            cwd=str(Path(__file__).resolve().parents[2]),
            encoding="utf-8",
            encoding_error_handler="replace",
        )

    async def _start_locked(self) -> None:
        if self._session is not None:
            return
        if not self.enabled:
            raise RuntimeError(
                "Playwright browser tools are disabled (PLAYWRIGHT_MCP_ENABLED=false)."
            )

        params = self._server_parameters()
        log_dir = self.data_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "playwright-mcp.log"
        self._stderr_handle = log_path.open("a", encoding="utf-8", buffering=1)
        stack = AsyncExitStack()
        try:
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(params, errlog=self._stderr_handle)
            )
            session = ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=float(self.timeout_seconds),
            )
            await stack.enter_async_context(session)
            await asyncio.wait_for(session.initialize(), timeout=45)
            listed = await asyncio.wait_for(session.list_tools(), timeout=20)
            available = {item.name for item in listed.tools}
            missing = {"browser_navigate", "browser_snapshot"} - available
            if missing:
                raise RuntimeError(
                    "Playwright MCP did not expose required tools: " + ", ".join(sorted(missing))
                )
            self._stack = stack
            self._session = session
            self._available_tools = available & PLAYWRIGHT_TOOL_ALLOWLIST
            self._started_at = time.monotonic()
            self._startup_error = None
            logger.info(
                "Playwright MCP %s ready; %d safe browser tools available (Brave mode=%s).",
                self.package,
                len(self._available_tools),
                "CDP" if self.cdp_endpoint else "dedicated profile",
            )
        except Exception:
            try:
                await asyncio.wait_for(stack.aclose(), timeout=10)
            except Exception:
                logger.warning(
                    "Could not fully close failed Playwright MCP startup.",
                    exc_info=True,
                )
            if self._stderr_handle:
                self._stderr_handle.close()
                self._stderr_handle = None
            raise

    async def start(self) -> None:
        """Start the persistent stdio client from the owning ASGI lifespan."""
        async with self._lock:
            self._startup_managed = True
            try:
                await self._start_locked()
            except Exception as exc:
                self._startup_error = f"{type(exc).__name__}: {exc}"
                raise

    async def _call_locked(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if tool_name not in PLAYWRIGHT_TOOL_ALLOWLIST:
            raise ValueError(
                f"Playwright tool {tool_name!r} is not enabled by the Windows MCP bridge."
            )
        if self._session is None:
            if self._startup_managed:
                detail = f" ({self._startup_error})" if self._startup_error else ""
                raise RuntimeError(
                    "Playwright MCP did not start under the Windows MCP service lifespan"
                    f"{detail}. Restart the Windows MCP service to retry startup."
                )
            await self._start_locked()
        if tool_name not in self._available_tools:
            raise RuntimeError(f"Installed Playwright MCP does not provide {tool_name!r}.")
        assert self._session is not None
        result = await asyncio.wait_for(
            self._session.call_tool(
                tool_name,
                arguments or {},
                read_timeout_seconds=float(self.timeout_seconds),
            ),
            timeout=self.timeout_seconds + 5,
        )
        return {
            "ok": not bool(getattr(result, "is_error", False)),
            "tool": tool_name,
            "content": _text_from_result(result, limit=WORKFLOW_MAX_OUTPUT_CHARS),
        }

    async def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._lock:
            return await self._call_locked(tool_name, arguments)

    async def workflow(
        self,
        steps: list[dict[str, Any]],
        *,
        stop_on_error: bool = True,
    ) -> dict[str, Any]:
        if not steps:
            raise ValueError("steps must contain at least one browser action.")
        if len(steps) > WORKFLOW_MAX_STEPS:
            raise ValueError(f"browser_workflow accepts at most {WORKFLOW_MAX_STEPS} steps.")

        async with self._lock:
            results: list[dict[str, Any]] = []
            remaining = WORKFLOW_MAX_OUTPUT_CHARS
            all_ok = True
            for index, step in enumerate(steps, start=1):
                if not isinstance(step, dict):
                    raise ValueError(f"Step {index} must be an object.")
                tool_name = str(step.get("tool", "")).strip()
                arguments = step.get("arguments", {})
                if tool_name not in PLAYWRIGHT_TOOL_ALLOWLIST:
                    raise ValueError(
                        f"Step {index} uses a disabled Playwright tool: {tool_name!r}."
                    )
                if not isinstance(arguments, dict):
                    raise ValueError(f"Step {index} arguments must be an object.")
                result = await self._call_locked(tool_name, arguments)
                content = result["content"]
                if len(content) > remaining:
                    content = content[: max(0, remaining)] + "\n[workflow output truncated]"
                remaining = max(0, remaining - len(content))
                results.append(
                    {
                        "step": index,
                        "tool": tool_name,
                        "ok": result["ok"],
                        "content": content,
                    }
                )
                if not result["ok"]:
                    all_ok = False
                    if stop_on_error:
                        break
            return {
                "ok": all_ok,
                "completed_steps": len(results),
                "results": results,
            }

    async def shutdown(self) -> None:
        async with self._lock:
            session = self._session
            stack = self._stack
            self._session = None
            self._stack = None
            self._available_tools.clear()
            self._startup_managed = False
            self._startup_error = None
            self._started_at = None
            if session is not None:
                try:
                    await asyncio.wait_for(session.call_tool("browser_close", {}), timeout=8)
                except Exception:
                    logger.debug("Playwright browser close skipped during shutdown.", exc_info=True)
            if stack is not None:
                try:
                    await asyncio.wait_for(stack.aclose(), timeout=12)
                except Exception:
                    logger.warning("Playwright MCP did not shut down within the grace period.")
            if self._stderr_handle:
                try:
                    self._stderr_handle.close()
                except OSError:
                    pass
                self._stderr_handle = None
            logger.info("Playwright MCP bridge stopped.")
