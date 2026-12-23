from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[1] / "scripts" / "run-hidden.pyw"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects are Windows-only")
def test_launcher_job_object_kills_child_when_handle_closes() -> None:
    spec = importlib.util.spec_from_file_location("windows_mcp_launcher", LAUNCHER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    job = None
    try:
        job = module._attach_kill_on_close_job(child)
        assert job is not None, "launcher did not attach child to a kill-on-close job"
        job.Close()
        job = None
        child.wait(timeout=5)
        assert child.returncode is not None
    finally:
        if job is not None:
            job.Close()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
