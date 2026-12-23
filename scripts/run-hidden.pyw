"""Windowless background launcher for Windows Terminal MCP server and ngrok tunnel.

Run with pythonw.exe so Windows creates no console window or taskbar button.
A Windows Job Object ties the child lifetime to this launcher, preventing
orphan server/ngrok processes when Task Scheduler stops or restarts a task.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "windows-mcp" / "logs"
MAX_LOG_BYTES = 5 * 1024 * 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _record_launcher_event(message: str) -> None:
    """Write lifecycle diagnostics separately from the child process log."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / "launcher.log"
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
            path.write_text("", encoding="utf-8")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}\n")
    except OSError:
        pass


def _load_dotenv() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = REPO_ROOT / ".env"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, val = line.split("=", 1)
                values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def _build_target(target: str) -> tuple[list[str], str]:
    if target == "server":
        return (
            [
                str(REPO_ROOT / ".venv" / "Scripts" / "windows-mcp.exe"),
                "--transport",
                "streamable-http",
            ],
            "server.log",
        )
    if target == "ngrok":
        env = _load_dotenv()
        host = env.get("MCP_HOST", "localhost")
        port = env.get("MCP_PORT", "5002")
        public_url = env.get("MCP_PUBLIC_URL", "")
        allowed_host = env.get("MCP_ALLOWED_HOSTS", "").split(",")[0].strip()
        domain = urlparse(public_url).hostname or allowed_host
        ngrok_exe = str(
            Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
            / "Microsoft"
            / "WindowsApps"
            / "ngrok.exe"
        )
        cmd = [ngrok_exe, "http"]
        if domain:
            cmd.append(f"--url={domain}")
        cmd.extend([f"{host}:{port}", "--log=stdout", "--log-format=logfmt"])
        return cmd, "ngrok.log"
    raise ValueError(f"Unknown target: {target}")


def _kill_tree(pid: int) -> None:
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
            timeout=10,
            check=False,
        )
    except Exception:
        pass


def _attach_kill_on_close_job(proc: subprocess.Popen[bytes]):
    """Kill the full child process tree if this launcher exits unexpectedly."""
    if os.name != "nt":
        return None

    job = None
    try:
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation
        )
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        win32job.SetInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation, info
        )
        # Nested job assignment is supported on current Windows; validated on
        # this PC while running inside the existing Task Scheduler job.
        win32job.AssignProcessToJobObject(job, int(proc._handle))  # type: ignore[attr-defined]
        _record_launcher_event(
            f"job_guard=enabled child_pid={proc.pid}"
        )
        return job
    except Exception as exc:
        if job is not None:
            try:
                job.Close()
            except Exception:
                pass
        _record_launcher_event(
            f"WARNING job_guard=unavailable child_pid={proc.pid} error={type(exc).__name__}: {exc}"
        )
        return None


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("server", "ngrok"):
        return 2

    target = sys.argv[1]
    cmd, log_name = _build_target(target)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / log_name
    mode = "wb" if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES else "ab"

    with log_path.open(mode) as log_file:
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW,
        )
        job_handle = _attach_kill_on_close_job(proc)

        def _handle_stop(_signum: int, _frame: object) -> None:
            if proc.poll() is None:
                _kill_tree(proc.pid)

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle_stop)
            except (ValueError, OSError):
                pass

        _record_launcher_event(
            f"started target={target} child_pid={proc.pid} job_guard={'enabled' if job_handle is not None else 'fallback'}"
        )
        try:
            return proc.wait()
        finally:
            if proc.poll() is None:
                _kill_tree(proc.pid)
            if job_handle is not None:
                try:
                    job_handle.Close()
                except Exception:
                    pass
            _record_launcher_event(
                f"stopped target={target} child_pid={proc.pid} returncode={proc.returncode}"
            )


if __name__ == "__main__":
    raise SystemExit(main())
