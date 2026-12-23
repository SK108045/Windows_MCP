"""Unit tests for local Windows filesystem operations, path guards, and PowerShell encoding."""

import asyncio
import base64
import sys
import time

import pytest

from windows_mcp.config import Settings
from windows_mcp.local_win import (
    _WARM_POOL,
    _reconcile_process_exit,
    _wait_for_process_exit,
    build_shell_argv,
    encode_powershell_command,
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


def _make_settings(monkeypatch, tmp_path, *, allowed_roots=""):
    monkeypatch.setenv("DEFAULT_WORKING_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("ALLOWED_ROOTS", allowed_roots)
    monkeypatch.setenv("COMMAND_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    return Settings.from_env()


def test_powershell_encoded_command_roundtrips_utf16le():
    encoded = encode_powershell_command('Write-Output "Hello $env:USERNAME"')
    decoded = base64.b64decode(encoded).decode("utf-16-le")
    assert "UTF8Encoding" in decoded
    assert 'Write-Output "Hello $env:USERNAME"' in decoded


def test_build_shell_argv_cmd_and_powershell():
    cmd_argv = build_shell_argv("dir", "cmd")
    assert cmd_argv[1:4] == ["/d", "/s", "/c"]
    assert cmd_argv[4] == "dir"

    ps_argv = build_shell_argv("Get-Date", "powershell")
    assert "-EncodedCommand" in ps_argv


def test_read_write_list_and_info_roundtrip(monkeypatch, tmp_path):
    settings = _make_settings(monkeypatch, tmp_path)
    target = tmp_path / "sub" / "hello.txt"

    written = asyncio.run(
        write_local_file(str(target), "hello windows\n", create_parents=True, settings=settings)
    )
    assert written["bytes_written"] == len(b"hello windows\n")

    read = asyncio.run(read_local_file(str(target), max_bytes=1024, settings=settings))
    assert read["content"] == "hello windows\n"
    assert read["truncated"] is False

    info = asyncio.run(get_local_file_info(str(target), settings=settings))
    assert info["type"] == "file"
    assert info["size"] == len(b"hello windows\n")

    listing = asyncio.run(
        list_local_directory(
            str(tmp_path / "sub"), include_hidden=True, limit=50, settings=settings
        )
    )
    assert [e["name"] for e in listing["entries"]] == ["hello.txt"]


def test_batch_write_files(monkeypatch, tmp_path):
    settings = _make_settings(monkeypatch, tmp_path)
    result = asyncio.run(
        write_local_files(
            [
                {"path": str(tmp_path / "a.txt"), "content": "alpha"},
                {"path": str(tmp_path / "nested" / "b.txt"), "content": "beta"},
            ],
            create_parents=True,
            settings=settings,
        )
    )
    assert result["status"] == "success"
    assert result["files_written"] == 2
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (tmp_path / "nested" / "b.txt").read_text(encoding="utf-8") == "beta"


def test_allowed_roots_blocks_escape(monkeypatch, tmp_path):
    sandbox = tmp_path / "sandbox"
    outside = tmp_path / "secret.txt"
    sandbox.mkdir()
    outside.write_text("nope", encoding="utf-8")

    settings = _make_settings(monkeypatch, sandbox, allowed_roots=str(sandbox))
    with pytest.raises(PermissionError, match="ALLOWED_ROOTS"):
        asyncio.run(read_local_file(str(outside), max_bytes=1024, settings=settings))


def test_get_pc_info_returns_expected_fields(monkeypatch, tmp_path):
    settings = _make_settings(monkeypatch, tmp_path)
    info = asyncio.run(get_local_pc_info(settings=settings))
    assert info["hostname"]
    assert info["user"]
    assert info["default_shell"] == "powershell"
    assert info["disk"]["total_gb"] > 0

class _FakePopen:
    def __init__(self, returncode, *, exit_after_polls=None):
        self._returncode = returncode
        self._exit_after_polls = exit_after_polls
        self.calls = 0

    def poll(self):
        self.calls += 1
        if self._returncode is not None:
            return self._returncode
        if self._exit_after_polls is not None and self.calls >= self._exit_after_polls:
            self._returncode = 0
        return self._returncode


class _FakeTransport:
    def __init__(self, popen):
        self.popen = popen
        self.returncode = None

    def get_extra_info(self, name):
        assert name == "subprocess"
        return self.popen

    def _process_exited(self, returncode):
        self.returncode = returncode


class _FakeProcess:
    def __init__(self, returncode):
        self._transport = _FakeTransport(_FakePopen(returncode))

    @property
    def returncode(self):
        return self._transport.returncode


def test_reconcile_process_exit_recovers_native_exit_code():
    process = _FakeProcess(7)

    assert _reconcile_process_exit(process) is True
    assert process.returncode == 7


def test_reconcile_process_exit_does_not_mark_running_process_complete():
    process = _FakeProcess(None)

    assert _reconcile_process_exit(process) is False
    assert process.returncode is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows subprocess integration test")
@pytest.mark.parametrize(
    ("shell", "command", "expected"),
    [
        ("cmd", "echo WINMCP_EXECUTION_OK", "WINMCP_EXECUTION_OK"),
        ("powershell", "Write-Output 'WINMCP_EXECUTION_OK'", "WINMCP_EXECUTION_OK"),
    ],
)
def test_execute_windows_command_returns_exit_code_without_timeout(
    monkeypatch, tmp_path, shell, command, expected
):
    settings = _make_settings(monkeypatch, tmp_path)
    result = asyncio.run(
        execute_windows_command(
            command,
            working_directory=str(tmp_path),
            shell=shell,
            timeout_seconds=10,
            settings=settings,
        )
    )

    assert result["timed_out"] is False
    assert result["exit_code"] == 0
    assert expected in result["stdout"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows warm PowerShell integration test")
def test_execute_windows_command_warm_powershell_returns_exit_code(
    monkeypatch, tmp_path
):
    settings = _make_settings(monkeypatch, tmp_path)

    async def run():
        prewarm_default_shell(settings)
        task = _WARM_POOL._refilling.get(settings.default_shell)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=20)
        try:
            return await execute_windows_command(
                "Write-Output 'WINMCP_WARM_EXECUTION_OK'",
                working_directory=str(tmp_path),
                shell="powershell",
                timeout_seconds=10,
                settings=settings,
            )
        finally:
            await shutdown_warm_shells()

    result = asyncio.run(run())
    assert result["timed_out"] is False
    assert result["exit_code"] == 0
    assert "WINMCP_WARM_EXECUTION_OK" in result["stdout"]

class _FakeWaitProcess(_FakeProcess):
    def __init__(self, exit_after_polls):
        self._wait_future = asyncio.get_running_loop().create_future()
        self._transport = _FakeWaitTransport(
            _FakePopen(None, exit_after_polls=exit_after_polls), self
        )

    async def wait(self):
        return await self._wait_future


class _FakeWaitTransport(_FakeTransport):
    def __init__(self, popen, process):
        super().__init__(popen)
        self.process = process

    def _process_exited(self, returncode):
        self.returncode = returncode
        if not self.process._wait_future.done():
            self.process._wait_future.set_result(returncode)


def test_wait_for_process_exit_polls_native_handle_promptly(monkeypatch):
    monkeypatch.setattr("windows_mcp.local_win.sys.platform", "win32")

    async def run():
        process = _FakeWaitProcess(exit_after_polls=3)
        started = time.monotonic()
        code = await _wait_for_process_exit(process, timeout_seconds=5)
        return code, time.monotonic() - started, process._transport.popen.calls

    code, elapsed, polls = asyncio.run(run())
    assert code == 0
    assert elapsed < 0.20
    assert polls >= 3


def test_wait_for_process_exit_preserves_real_timeout(monkeypatch):
    monkeypatch.setattr("windows_mcp.local_win.sys.platform", "win32")

    async def run():
        process = _FakeWaitProcess(exit_after_polls=None)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await _wait_for_process_exit(process, timeout_seconds=0.06)
        return time.monotonic() - started, process.returncode

    elapsed, returncode = asyncio.run(run())
    assert 0.05 <= elapsed < 0.30
    assert returncode is None

