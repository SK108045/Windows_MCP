"""Local Windows terminal execution and filesystem operations."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import functools
import getpass
import hashlib
import json
import logging
import os
import platform
import shutil
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import VALID_SHELLS, Settings

logger = logging.getLogger(__name__)

MAX_BATCH_FILES = 50
MAX_BATCH_TOTAL_BYTES = 20 * 1024 * 1024
FILE_ATTRIBUTE_HIDDEN = 0x2
_WARM_READY_MARKER = b"__WINMCP_WARM_READY__"
_WARM_POOL_SIZE = 2
_SUBPROCESS_KWARGS: dict[str, Any] = (
    {"creationflags": subprocess.CREATE_NO_WINDOW}
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW")
    else {}
)


def _is_admin() -> bool:
    if sys.platform == "win32":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (AttributeError, OSError):
            return False
    return hasattr(os, "geteuid") and os.geteuid() == 0


@functools.lru_cache(maxsize=1)
def _static_host_info() -> dict[str, Any]:
    """Cache immutable host metadata to avoid repeated WMI/PATH lookups."""
    return {
        "hostname": platform.node(),
        "user": getpass.getuser(),
        "is_admin": _is_admin(),
        "platform": sys.platform,
        "os": platform.platform(),
        "release": platform.release(),
        "version": platform.version(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "available_shells": {
            "powershell": shutil.which("powershell.exe") or shutil.which("powershell"),
            "pwsh": shutil.which("pwsh") or shutil.which("pwsh.exe"),
            "cmd": shutil.which("cmd.exe") or shutil.which("cmd"),
        },
    }


@functools.lru_cache(maxsize=8)
def _resolve_shell_executable(chosen: str) -> str:
    if chosen == "cmd":
        return shutil.which("cmd.exe") or shutil.which("cmd") or "cmd.exe"
    if chosen == "pwsh":
        pwsh = shutil.which("pwsh") or shutil.which("pwsh.exe")
        if pwsh:
            return pwsh
    return (
        shutil.which("powershell.exe")
        or shutil.which("powershell")
        or shutil.which("pwsh")
        or "powershell.exe"
    )


def _resolve_path(raw_path: str, settings: Settings) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("path is required.")
    if "\0" in raw_path:
        raise ValueError("path cannot contain a null byte.")
    resolved = Path(os.path.expandvars(raw_path.strip())).expanduser().resolve()
    if settings.allowed_roots:
        if not any(resolved.is_relative_to(root) for root in settings.allowed_roots):
            allowed = ", ".join(str(root) for root in settings.allowed_roots)
            raise PermissionError(
                f"Path {resolved} is outside ALLOWED_ROOTS ({allowed})."
            )
    return resolved


def _is_hidden_entry(entry: os.DirEntry[str], st: os.stat_result) -> bool:
    if entry.name.startswith("."):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(file_attrs & FILE_ATTRIBUTE_HIDDEN)


def _kind_from_mode(mode: int) -> str:
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISREG(mode):
        return "file"
    return "other"


def encode_powershell_command(command: str) -> str:
    """Wrap command with UTF-8 console encoding and encode as UTF-16LE base64."""
    wrapped = (
        "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$ProgressPreference = 'SilentlyContinue'; "
        + command
    )
    return base64.b64encode(wrapped.encode("utf-16-le")).decode("ascii")


def build_shell_argv(command: str, shell: str) -> list[str]:
    """Return argv for PowerShell (5.1), pwsh (7+), or cmd.exe."""
    chosen = shell.lower().strip()
    if chosen not in VALID_SHELLS:
        raise ValueError(f"shell must be one of: {', '.join(VALID_SHELLS)}.")

    exe = _resolve_shell_executable(chosen)
    if chosen == "cmd":
        return [exe, "/d", "/s", "/c", command]

    encoded = encode_powershell_command(command)
    return [exe, "-NoProfile", "-NoLogo", "-NonInteractive", "-EncodedCommand", encoded]


def _append_audit(path: Path, event: dict[str, Any]) -> bool:
    """Append command metadata only. Never persist raw command text or output."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, separators=(",", ":")) + "\n")
        return True
    except OSError:
        logger.exception("Could not write command audit event.")
        return False


async def _capture_stream(
    stream: asyncio.StreamReader, budget: dict[str, Any]
) -> tuple[bytes, int]:
    retained: list[bytes] = []
    total_bytes = 0
    while chunk := await stream.read(65536):
        total_bytes += len(chunk)
        keep = min(len(chunk), budget["remaining"])
        budget["remaining"] -= keep
        if keep < len(chunk):
            budget["truncated"] = True
        if keep:
            retained.append(chunk[:keep])
    return b"".join(retained), total_bytes


def _reconcile_process_exit(process: asyncio.subprocess.Process) -> bool:
    """Recover a native process exit when Windows misses asyncio's exit callback.

    Popen.poll() is a non-blocking check of the native process handle on Windows.
    This fallback is called only after the regular asyncio wait has timed out, so
    the successful command path keeps its existing latency and warm-shell reuse.
    """
    if process.returncode is not None:
        return True

    transport = getattr(process, "_transport", None)
    if transport is None:
        return False

    try:
        popen = transport.get_extra_info("subprocess")
        returncode = popen.poll() if popen is not None else None
    except (AttributeError, OSError, ValueError):
        logger.debug("Could not reconcile native subprocess exit.", exc_info=True)
        return False

    if returncode is None:
        return False

    process_exited = getattr(transport, "_process_exited", None)
    if not callable(process_exited):
        return False

    # asyncio's subprocess transport owns Process.returncode and its waiters.
    # Notify it of the status already confirmed by the native Windows handle.
    process_exited(returncode)
    return process.returncode is not None


async def _wait_for_process_exit(
    process: asyncio.subprocess.Process, timeout_seconds: float
) -> int | None:
    """Wait for exit, polling the native Windows handle without blocking the loop.

    The Proactor subprocess callback can be delayed in long-lived server loops.
    Polling Popen.poll() every 25 ms detects an already-finished process promptly,
    while the normal asyncio wait remains the primary completion signal. Non-Windows
    platforms retain the original asyncio wait behavior.
    """
    if sys.platform != "win32":
        return await asyncio.wait_for(process.wait(), timeout=timeout_seconds)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    wait_task = asyncio.create_task(process.wait())
    try:
        while not wait_task.done():
            if _reconcile_process_exit(process):
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            await asyncio.wait(
                {wait_task},
                timeout=min(0.025, remaining),
            )
        return await wait_task
    finally:
        if not wait_task.done():
            wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """Terminate the shell and all descendant processes (critical on Windows)."""
    if process.returncode is not None:
        return
    if sys.platform == "win32" and process.pid:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(process.pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                **_SUBPROCESS_KWARGS,
            )
            await asyncio.wait_for(killer.wait(), timeout=10)
            # taskkill can finish before asyncio's Proactor callback is delivered.
            if _reconcile_process_exit(process):
                return
        except (OSError, TimeoutError):
            pass
    try:
        process.kill()
    except ProcessLookupError:
        pass


async def _drain_subprocess_stream(stream: asyncio.StreamReader | None) -> None:
    if stream is None:
        return
    try:
        while await stream.read(65536):
            pass
    except (ConnectionError, OSError):
        pass


async def _terminate_and_close(process: asyncio.subprocess.Process) -> None:
    if process.stdin is not None:
        try:
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
    await _kill_process_tree(process)
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
    except (TimeoutError, OSError):
        if not _reconcile_process_exit(process):
            try:
                process.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except (TimeoutError, OSError):
                _reconcile_process_exit(process)

    # Let the Proactor finish every redirected pipe before the event loop closes.
    drains = [
        asyncio.create_task(_drain_subprocess_stream(stream))
        for stream in (process.stdout, process.stderr)
        if stream is not None
    ]
    if drains:
        try:
            await asyncio.wait_for(asyncio.gather(*drains), timeout=2)
        except TimeoutError:
            for task in drains:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*drains, return_exceptions=True)

    if process.stdin is not None:
        try:
            await asyncio.wait_for(process.stdin.wait_closed(), timeout=1)
        except (BrokenPipeError, ConnectionError, OSError, TimeoutError):
            pass
    # Give queued pipe-closure callbacks a chance to release native handles.
    await asyncio.sleep(0)


class _WarmPowerShellPool:
    """Maintains up to ``max_size`` pre-booted standby PowerShell processes per flavor.

    Each command still runs in a dedicated one-shot process (full isolation,
    clean stdout/stderr EOF, exact exit code, safe tree-kill on timeout), while
    shifting the ~500 ms CLR/.NET PowerShell startup off the request path even
    for back-to-back commands.
    """

    def __init__(self, max_size: int = _WARM_POOL_SIZE) -> None:
        self._max_size = max(1, max_size)
        self._standby: dict[
            str, list[tuple[asyncio.AbstractEventLoop, asyncio.subprocess.Process, str]]
        ] = {}
        self._refilling: dict[str, asyncio.Task[None]] = {}

    async def _boot_standby(self, chosen: str, exe: str) -> asyncio.subprocess.Process | None:
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "-NoProfile",
                "-NoLogo",
                "-NonInteractive",
                "-Command",
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **_SUBPROCESS_KWARGS,
            )
            assert proc.stdin is not None
            assert proc.stdout is not None
            init_line = (
                "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "$ProgressPreference = 'SilentlyContinue'; "
                "Write-Output '__WINMCP_WARM_READY__'\n"
            ).encode("ascii")
            proc.stdin.write(init_line)
            await proc.stdin.drain()

            async def _wait_ready() -> bool:
                assert proc.stdout is not None
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        return False
                    if _WARM_READY_MARKER in line:
                        return True

            ready = await asyncio.wait_for(_wait_ready(), timeout=15)
            if not ready or proc.returncode is not None:
                await _terminate_and_close(proc)
                return None
            return proc
        except asyncio.CancelledError:
            if proc is not None:
                await _terminate_and_close(proc)
            raise
        except Exception:
            if proc is not None:
                await _terminate_and_close(proc)
            logger.debug("Could not pre-warm %s standby shell.", chosen, exc_info=True)
            return None

    def _live_count(self, chosen: str, loop: asyncio.AbstractEventLoop) -> int:
        bucket = self._standby.get(chosen)
        if not bucket:
            return 0
        kept: list[tuple[asyncio.AbstractEventLoop, asyncio.subprocess.Process, str]] = []
        for entry in bucket:
            if entry[0] is loop and entry[1].returncode is None:
                kept.append(entry)
            elif entry[1].returncode is None:
                try:
                    entry[1].kill()
                except ProcessLookupError:
                    pass
        self._standby[chosen] = kept
        return len(kept)

    async def _refill(self, chosen: str, exe: str, target_size: int) -> None:
        loop = asyncio.get_running_loop()
        while self._live_count(chosen, loop) < target_size:
            proc = await self._boot_standby(chosen, exe)
            if proc is None:
                return
            if self._live_count(chosen, loop) >= target_size:
                await _terminate_and_close(proc)
                return
            self._standby.setdefault(chosen, []).append((loop, proc, exe))

    def schedule_refill(
        self, chosen: str, exe: str, *, target_size: int | None = None
    ) -> None:
        if sys.platform != "win32" or chosen not in ("powershell", "pwsh"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        goal = self._max_size if target_size is None else max(1, min(target_size, self._max_size))
        if self._live_count(chosen, loop) >= goal:
            return
        task = self._refilling.get(chosen)
        if task is not None and not task.done():
            return
        self._refilling[chosen] = loop.create_task(self._refill(chosen, exe, goal))

    def acquire(self, chosen: str, exe: str) -> asyncio.subprocess.Process | None:
        if sys.platform != "win32" or chosen not in ("powershell", "pwsh"):
            return None
        loop = asyncio.get_running_loop()
        bucket = self._standby.get(chosen)
        chosen_proc: asyncio.subprocess.Process | None = None
        while bucket:
            entry_loop, proc, entry_exe = bucket.pop(0)
            if entry_loop is loop and entry_exe == exe and proc.returncode is None:
                chosen_proc = proc
                break
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        self.schedule_refill(chosen, exe)
        return chosen_proc

    async def shutdown(self) -> None:
        tasks = list(self._refilling.values())
        self._refilling.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        entries: list[tuple[asyncio.AbstractEventLoop, asyncio.subprocess.Process, str]] = []
        for bucket in self._standby.values():
            entries.extend(bucket)
        self._standby.clear()
        for _, proc, _ in entries:
            await _terminate_and_close(proc)


_WARM_POOL = _WarmPowerShellPool()


def prewarm_default_shell(settings: Settings) -> None:
    """Kick off background warmup for one standby process of the default PowerShell flavor."""
    if sys.platform == "win32" and settings.default_shell in ("powershell", "pwsh"):
        exe = _resolve_shell_executable(settings.default_shell)
        _WARM_POOL.schedule_refill(settings.default_shell, exe, target_size=1)


async def shutdown_warm_shells() -> None:
    """Terminate any idle pre-warmed standby shell processes."""
    await _WARM_POOL.shutdown()


def _build_warm_powershell_dispatch(command: str, cwd: Path) -> bytes:
    """Encode cwd + command safely as a single ASCII dispatch line for a warm shell."""
    cwd_b64 = base64.b64encode(str(cwd).encode("utf-8")).decode("ascii")
    cmd_b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
    script = (
        f"Set-Location -LiteralPath ([System.Text.Encoding]::UTF8.GetString("
        f"[System.Convert]::FromBase64String('{cwd_b64}'))); "
        f"$global:LASTEXITCODE = 0; $Error.Clear(); "
        f"& ([ScriptBlock]::Create([System.Text.Encoding]::UTF8.GetString("
        f"[System.Convert]::FromBase64String('{cmd_b64}')))); "
        f"if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }} "
        f"elseif (-not $?) {{ exit 1 }} "
        f"else {{ exit 0 }}\n"
    )
    return script.encode("ascii")


def _get_local_pc_info_sync(settings: Settings) -> dict[str, Any]:
    static = _static_host_info()
    cwd = settings.default_working_directory.resolve()
    disk_target = cwd if cwd.exists() else Path.home()
    usage = shutil.disk_usage(disk_target)
    return {
        **static,
        "default_shell": settings.default_shell,
        "default_working_directory": str(cwd),
        "allowed_roots": [str(root) for root in settings.allowed_roots],
        "disk": {
            "path": str(disk_target),
            "total_gb": round(usage.total / (1024**3), 2),
            "used_gb": round(usage.used / (1024**3), 2),
            "free_gb": round(usage.free / (1024**3), 2),
        },
    }


async def get_local_pc_info(*, settings: Settings) -> dict[str, Any]:
    """Return host, Windows OS, user, elevation status, available shells, and disk info."""
    return await asyncio.to_thread(_get_local_pc_info_sync, settings)


async def execute_windows_command(
    command: str,
    *,
    working_directory: str,
    shell: str,
    timeout_seconds: int,
    settings: Settings,
) -> dict[str, Any]:
    """Run a local Windows terminal command and return bounded output + audit metadata."""
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string.")
    if len(command) > settings.max_command_length:
        raise ValueError(
            f"command exceeds MAX_COMMAND_LENGTH ({settings.max_command_length})."
        )
    if not 1 <= timeout_seconds <= settings.command_max_timeout_seconds:
        raise ValueError(
            f"timeout_seconds must be between 1 and {settings.command_max_timeout_seconds}."
        )

    cwd_input = working_directory.strip() or str(settings.default_working_directory)
    cwd = _resolve_path(cwd_input, settings)
    if not cwd.is_dir():
        raise ValueError(f"working_directory does not exist or is not a directory: {cwd}")

    chosen_shell = (shell or settings.default_shell).strip().lower()
    if chosen_shell not in VALID_SHELLS:
        raise ValueError(f"shell must be one of: {', '.join(VALID_SHELLS)}.")

    command_hash = hashlib.sha256(command.encode("utf-8")).hexdigest()
    started = time.monotonic()
    budget: dict[str, Any] = {
        "remaining": settings.max_output_bytes,
        "truncated": False,
    }

    exe = _resolve_shell_executable(chosen_shell)
    process = _WARM_POOL.acquire(chosen_shell, exe)
    if process is not None:
        assert process.stdin is not None
        process.stdin.write(_build_warm_powershell_dispatch(command, cwd))
        await process.stdin.drain()
        # Closing stdin delivers EOF to the one-shot shell; do not wait_closed()
        # on the request path because that can add avoidable latency on Windows.
        process.stdin.close()
        shell_basename = os.path.basename(exe)
    else:
        argv = build_shell_argv(command, chosen_shell)
        shell_basename = os.path.basename(argv[0])
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_SUBPROCESS_KWARGS,
        )

    assert process.stdout is not None
    assert process.stderr is not None

    stdout_task = asyncio.create_task(_capture_stream(process.stdout, budget))
    stderr_task = asyncio.create_task(_capture_stream(process.stderr, budget))
    timed_out = False

    try:
        await _wait_for_process_exit(process, timeout_seconds)
    except TimeoutError:
        # Windows can occasionally miss the Proactor exit notification even
        # when the native process handle is already signaled. Recover that
        # exit code before terminating a command that has actually completed.
        if not _reconcile_process_exit(process):
            timed_out = True
            await _kill_process_tree(process)
            try:
                await _wait_for_process_exit(process, 5)
            except TimeoutError:
                _reconcile_process_exit(process)
    except asyncio.CancelledError:
        await _kill_process_tree(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise

    stdout_bytes, stdout_total = await stdout_task
    stderr_bytes, stderr_total = await stderr_task
    duration = round(time.monotonic() - started, 3)

    static = _static_host_info()
    audit_logged = await asyncio.to_thread(
        _append_audit,
        settings.command_audit_log,
        {
            "timestamp": datetime.now(UTC).isoformat(),
            "host": static["hostname"],
            "user": static["user"],
            "shell": chosen_shell,
            "working_directory": str(cwd),
            "command_sha256": command_hash,
            "exit_code": process.returncode,
            "timed_out": timed_out,
            "duration_seconds": duration,
            "stdout_bytes": stdout_total,
            "stderr_bytes": stderr_total,
            "output_truncated": budget["truncated"],
        },
    )

    return {
        "host": static["hostname"],
        "shell": shell_basename,
        "working_directory": str(cwd),
        "exit_code": process.returncode,
        "stdout": stdout_bytes.decode("utf-8", errors="replace"),
        "stderr": stderr_bytes.decode("utf-8", errors="replace"),
        "timed_out": timed_out,
        "duration_seconds": duration,
        "output_truncated": budget["truncated"],
        "audit_logged": audit_logged,
        "command_sha256": command_hash,
    }


def _read_local_file_sync(path: str, max_bytes: int, settings: Settings) -> dict[str, Any]:
    if not 1 <= max_bytes <= settings.max_file_bytes:
        raise ValueError(f"max_bytes must be between 1 and {settings.max_file_bytes}.")
    target = _resolve_path(path, settings)
    size = target.stat().st_size
    with target.open("rb") as handle:
        data = handle.read(max_bytes + 1)

    truncated = len(data) > max_bytes or size > max_bytes
    data = data[:max_bytes]
    return {
        "path": str(target),
        "content": data.decode("utf-8", errors="replace"),
        "bytes_read": len(data),
        "file_size": size,
        "truncated": truncated,
    }


async def read_local_file(
    path: str, *, max_bytes: int, settings: Settings
) -> dict[str, Any]:
    return await asyncio.to_thread(_read_local_file_sync, path, max_bytes, settings)


def _atomic_write_bytes(target: Path, data: bytes, *, create_parents: bool) -> None:
    if create_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.win-mcp-{os.urandom(8).hex()}.tmp"
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_local_file_sync(
    path: str,
    content: str,
    create_parents: bool,
    settings: Settings,
) -> dict[str, Any]:
    target = _resolve_path(path, settings)
    data = content.encode("utf-8")
    if len(data) > settings.max_file_bytes:
        raise ValueError(f"content exceeds MAX_FILE_BYTES ({settings.max_file_bytes}).")
    _atomic_write_bytes(target, data, create_parents=create_parents)
    return {
        "path": str(target),
        "bytes_written": len(data),
        "created_parent_directories": create_parents,
    }


async def write_local_file(
    path: str,
    content: str,
    *,
    create_parents: bool,
    settings: Settings,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _write_local_file_sync, path, content, create_parents, settings
    )


def _write_local_files_sync(
    files: list[dict[str, Any]],
    create_parents: bool,
    settings: Settings,
) -> dict[str, Any]:
    """Stage multiple UTF-8 files, then atomically replace each target."""
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list.")
    if len(files) > MAX_BATCH_FILES:
        raise ValueError(f"A batch can contain at most {MAX_BATCH_FILES} files.")

    prepared: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    total_bytes = 0

    for index, item in enumerate(files):
        if not isinstance(item, dict):
            raise ValueError(f"files[{index}] must be an object.")
        if set(item) - {"path", "content"}:
            raise ValueError(f"files[{index}] contains unsupported fields.")
        raw_path = item.get("path")
        content = item.get("content")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"files[{index}].path must be a non-empty path.")
        if not isinstance(content, str):
            raise ValueError(f"files[{index}].content must be a UTF-8 text string.")

        target = _resolve_path(raw_path, settings)
        key = os.path.normcase(str(target))
        if key in seen_paths:
            raise ValueError(f"Duplicate target path in batch: {raw_path}")
        seen_paths.add(key)

        data = content.encode("utf-8")
        if len(data) > settings.max_file_bytes:
            raise ValueError(f"{raw_path} exceeds MAX_FILE_BYTES ({settings.max_file_bytes}).")
        total_bytes += len(data)
        if total_bytes > MAX_BATCH_TOTAL_BYTES:
            raise ValueError("A batch cannot exceed 20 MiB in total.")

        tmp = target.parent / f".{target.name}.win-mcp-{os.urandom(8).hex()}.tmp"
        prepared.append({"target": target, "data": data, "tmp": tmp})

    if create_parents:
        for item in prepared:
            item["target"].parent.mkdir(parents=True, exist_ok=True)

    staged: list[dict[str, Any]] = []
    try:
        for item in prepared:
            with item["tmp"].open("wb") as handle:
                handle.write(item["data"])
                handle.flush()
                os.fsync(handle.fileno())
            staged.append(item)
    except Exception:
        for staged_item in [*staged, item]:
            try:
                staged_item["tmp"].unlink(missing_ok=True)
            except OSError:
                pass
        raise

    committed: list[dict[str, Any]] = []
    for index, item in enumerate(prepared):
        try:
            os.replace(item["tmp"], item["target"])
        except Exception as exc:
            remaining = prepared[index:]
            for pending in remaining:
                try:
                    pending["tmp"].unlink(missing_ok=True)
                except OSError:
                    pass
            return {
                "status": "partial_failure" if committed else "failed",
                "files_written": len(committed),
                "total_files": len(prepared),
                "committed_files": committed,
                "failed_path": str(item["target"]),
                "not_committed": [str(p["target"]) for p in remaining],
                "error": f"{type(exc).__name__}: {exc}",
            }
        committed.append(
            {"path": str(item["target"]), "bytes_written": len(item["data"])}
        )

    return {
        "status": "success",
        "files_written": len(committed),
        "total_files": len(prepared),
        "total_bytes_written": sum(item["bytes_written"] for item in committed),
        "files": committed,
    }


async def write_local_files(
    files: list[dict[str, Any]],
    *,
    create_parents: bool,
    settings: Settings,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _write_local_files_sync, files, create_parents, settings
    )


def _list_local_directory_sync(
    path: str,
    include_hidden: bool,
    limit: int,
    settings: Settings,
) -> dict[str, Any]:
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000.")
    target = _resolve_path(path, settings)
    if not target.is_dir():
        raise ValueError(f"Not a directory: {target}")

    items: list[tuple[str, dict[str, Any]]] = []
    with os.scandir(target) as it:
        for entry in it:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not include_hidden and _is_hidden_entry(entry, st):
                continue
            items.append(
                (
                    entry.name.lower(),
                    {
                        "name": entry.name,
                        "type": _kind_from_mode(st.st_mode),
                        "size": st.st_size,
                        "modified_at": int(st.st_mtime),
                    },
                )
            )

    items.sort(key=lambda pair: pair[0])
    selected = [record for _, record in items[:limit]]
    return {
        "path": str(target),
        "entries": selected,
        "entry_count": len(selected),
        "total_visible": len(items),
        "truncated": len(items) > limit,
    }


async def list_local_directory(
    path: str,
    *,
    include_hidden: bool,
    limit: int,
    settings: Settings,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _list_local_directory_sync, path, include_hidden, limit, settings
    )


def _get_local_file_info_sync(path: str, settings: Settings) -> dict[str, Any]:
    target = _resolve_path(path, settings)
    st = target.lstat()
    return {
        "path": str(target),
        "type": _kind_from_mode(st.st_mode),
        "size": st.st_size,
        "readonly": not bool(st.st_mode & stat.S_IWRITE),
        "created_at": int(st.st_ctime),
        "modified_at": int(st.st_mtime),
    }


async def get_local_file_info(path: str, *, settings: Settings) -> dict[str, Any]:
    return await asyncio.to_thread(_get_local_file_info_sync, path, settings)
