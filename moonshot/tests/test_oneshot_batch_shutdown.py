"""Exercise batch shutdown against a stand-in for the imaging script."""

import json
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1]
FIRST = "t-linux64-ms-056"
SECOND = "t-linux64-ms-057"
WRAPPER = "oneshot_2404_wayland_talos.sh"


@pytest.fixture
def batch(tmp_path):
    for name in ("oneshot_batch.py", "oneshot_batch_tui.py", "moonshot_lib.py"):
        shutil.copy2(SOURCE / name, tmp_path)
    wrapper = tmp_path / WRAPPER
    wrapper.write_text(
        """#!/bin/bash
read -rn1 answer && [[ "$answer" == y && "$2" == --confirm ]] || exit 91
if [[ "$1" == t-linux64-ms-056 ]]; then
    touch first-host-started
    while [[ ! -f release-first-host ]]; do sleep .05; done
fi
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    command = [sys.executable, str(tmp_path / "oneshot_batch.py")]
    active = subprocess.Popen(
        [*command, WRAPPER, FIRST, SECOND, "--confirm"],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_log(tmp_path / "first-host-started", "", active)
        (directory,) = (tmp_path / "logs").iterdir()
        yield active, directory, command
    finally:
        (tmp_path / "release-first-host").touch()
        if active.poll() is None:
            active.send_signal(signal.SIGINT)
            active.wait(timeout=5)


def wait_for_log(path, message, process):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if path.is_file() and message in path.read_text(encoding="utf-8"):
            return
        if process.poll() is not None:
            break
        time.sleep(0.02)
    pytest.fail(f"Timed out waiting for {message!r} in {path}")


def hosts(directory):
    return json.loads((directory / "status.json").read_text(encoding="utf-8"))["hosts"]


def test_first_interrupt_finishes_active_host_and_resumes_queue(batch):
    active, directory, command = batch
    active.send_signal(signal.SIGINT)
    wait_for_log(
        directory / "status.log", "Exiting when the current oneshot finishes", active
    )
    assert active.poll() is None
    assert hosts(directory)[FIRST]["status"] == "running"
    (directory.parent.parent / "release-first-host").touch()
    assert active.wait(timeout=5) == 130
    assert hosts(directory)[FIRST]["status"] == "succeeded"
    assert hosts(directory)[SECOND]["status"] == "queued"

    resumed = subprocess.run(
        [*command, "--resume", str(directory), "--confirm"],
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert resumed.returncode == 0, resumed.stderr
    assert hosts(directory)[FIRST]["attempts"] == 1
    assert hosts(directory)[SECOND]["status"] == "succeeded"


def test_second_interrupt_stops_active_host_and_preserves_queue(batch):
    active, directory, _ = batch
    active.send_signal(signal.SIGINT)
    wait_for_log(
        directory / "status.log", "Exiting when the current oneshot finishes", active
    )
    active.send_signal(signal.SIGINT)
    assert active.wait(timeout=5) == 130
    assert hosts(directory)[FIRST]["status"] == "interrupted"
    assert hosts(directory)[FIRST]["exit_code"] == -signal.SIGKILL
    assert hosts(directory)[SECOND]["status"] == "queued"
