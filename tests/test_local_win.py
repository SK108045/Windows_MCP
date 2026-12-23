"""Unit tests for local Windows filesystem operations, path guards, and PowerShell encoding."""

import asyncio
import base64

import pytest

from windows_mcp.config import Settings
from windows_mcp.local_win import (
    build_shell_argv,
    encode_powershell_command,
    get_local_file_info,
    get_local_pc_info,
    list_local_directory,
    read_local_file,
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
