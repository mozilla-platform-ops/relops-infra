"""Keep keyboard controls responsive in the presence of mouse reports."""

import curses
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pexpect
import pytest

from oneshot_batch_tui import (
    LOG_WINDOW,
    ActiveLog,
    convergence_hint,
    pending_reimage,
    read_dashboard_key,
)


def test_mouse_reports_are_discarded_before_keyboard_input(monkeypatch):
    screen = Mock()
    screen.getch.side_effect = [curses.KEY_MOUSE, curses.KEY_MOUSE, ord(" ")]
    getmouse = Mock()
    monkeypatch.setattr(curses, "getmouse", getmouse)
    monkeypatch.setattr("oneshot_batch_tui.time.monotonic", lambda: 0)

    assert read_dashboard_key(screen) == ord(" ")
    assert getmouse.call_count == 2


@pytest.mark.parametrize(
    "latest, recommendation",
    [
        (["Sleep complete.", "syntax error"], "Try C"),
        (["Verified ubuntu 24.04 on ms-056."], "OS verified"),
        (["Sleep complete.", "Error: timed out waiting for port 22"], None),
        (["Sleep complete.", "Error: pre-image sentinel still exists on ms-056"], None),
        (["Sleep complete.", "Error: expected ubuntu 24.04, found ubuntu 18.04"], None),
        (["Verified ubuntu 24.04", "Delivering bootstrap script to host..."], None),
        (["Reimaging chassis 2 cartridge 11..."], None),
    ],
)
def test_convergence_hint_uses_only_latest_attempt(latest, recommendation):
    lines = [
        "Verified ubuntu 24.04 before the latest attempt",
        "2026-12-14T22:34:52+00:00 $ ./oneshot_linux.sh",
        *latest,
    ]
    hint = convergence_hint(lines)
    if recommendation is None:
        assert hint is None
    else:
        assert hint and recommendation in hint


def test_converge_only_hint_explains_a_stale_ssh_host_key():
    lines = [
        "SSH host key verification failed for ms-056; fix known_hosts before continuing."
    ]
    assert (
        convergence_hint(lines, converge_only=True)
        == "Verify the SSH host key, then retry with C."
    )


def test_recorded_reimage_survives_a_converge_only_host_key_failure():
    sentinel = "/var/tmp/moonshot-reimage.abc123ABC456"
    lines = [
        "2026-12-14T22:34:52+00:00 $ ./oneshot_linux.sh",
        f"Pre-image sentinel path: {sentinel}",
        "Reimaging started.",
        "2026-12-14T23:03:41+00:00 $ SKIP_REIMAGE=1 ./oneshot_linux.sh",
        "SSH host key verification failed for ms-056; fix known_hosts before continuing.",
    ]
    assert pending_reimage(lines) == sentinel
    assert "verify the replacement key" in convergence_hint(lines, converge_only=True)
    assert (
        pending_reimage([line for line in lines if "sentinel path" not in line]) == ""
    )
    assert pending_reimage([*lines, "Verified ubuntu 24.04 on ms-056."]) is None
    assert (
        pending_reimage(
            [*lines, "2026-12-14T23:10:01+00:00 $ ./oneshot_linux.sh", "PXE failed"]
        )
        is None
    )


def test_mouse_burst_yields_to_batch_runner(monkeypatch):
    screen = Mock()
    screen.getch.return_value = curses.KEY_MOUSE
    getmouse = Mock(side_effect=curses.error)
    monkeypatch.setattr(curses, "getmouse", getmouse)
    monkeypatch.setattr("oneshot_batch_tui.time.monotonic", lambda: 0)

    assert read_dashboard_key(screen) == -1
    assert getmouse.call_count == 32


def test_active_log_tracks_stage_and_last_output_across_large_logs(tmp_path):
    path = tmp_path / "host.log"
    progress = ActiveLog(path)
    assert progress.read_progress() == ("Preparing", None)

    path.write_bytes(
        b"Sleeping 14 minutes to allow host to finish OS installation...\n"
        b"Checking SSH connectivity to host...\n"
        b"Running bootstrap script on host to converge...\n"
        + b"Puppet output\n"
        * (LOG_WINDOW // 14 + 5)
    )
    modified = path.stat().st_mtime
    assert progress.read_progress() == ("Reading log", modified)
    assert progress.read_progress() == ("Bootstrap", modified)

    # A new watcher can recover the stage even after it scrolls out of the tail.
    reopened = ActiveLog(path)
    reopened.read_progress()
    assert reopened.read_progress() == ("Bootstrap", modified)


def test_active_log_resets_stage_for_retry_and_waits_for_complete_marker(tmp_path):
    path = tmp_path / "host.log"
    path.write_bytes(b"Running bootstrap script on host to converge...\n")
    progress = ActiveLog(path)
    assert progress.read_progress()[0] == "Bootstrap"

    with path.open("ab") as log:
        log.write(b"2026-12-11T09:15:00+00:00 $ ./oneshot_linux.sh\nOS install")
    assert progress.read_progress()[0] == "Preparing"

    with path.open("ab") as log:
        log.write(b" wait: 14m 00s remaining\n")
    assert progress.read_progress()[0] == "OS install wait"


def test_interactive_batch_waits_for_space_before_starting(tmp_path):
    term = "xterm"
    try:
        curses.setupterm(term)
    except curses.error:
        pytest.skip(f"{term} terminfo is unavailable")

    script = Path(__file__).resolve().parents[1] / "oneshot_batch.py"
    arguments = [
        str(script),
        "oneshot_linux.sh",
        "056",
        "--role",
        "gecko_t_linux_talos",
        "--os-version",
        "2404",
        "--log-dir",
        str(tmp_path),
    ]
    with pexpect.spawn(
        sys.executable,
        arguments,
        env=dict(os.environ, TERM=term),
        encoding="utf-8",
        dimensions=(24, 100),
        timeout=5,
    ) as dashboard:
        dashboard.expect_exact("Paused. Press Space to start the queue.")
        (batch,) = tmp_path.iterdir()
        status_file = batch / "status.json"
        host = "t-linux64-ms-056"
        assert json.loads(status_file.read_text())["hosts"][host]["status"] == "queued"
        assert not (batch / f"{host}.log").exists()
        dashboard.send(" ")
        dashboard.expect_exact("Batch complete · 1/1 previewed")
        dashboard.send("q")
        dashboard.expect(pexpect.EOF)

    assert json.loads(status_file.read_text())["hosts"][host]["status"] == "previewed"

    with pexpect.spawn(
        sys.executable,
        [str(script), "--resume", str(batch)],
        env=dict(os.environ, TERM=term),
        encoding="utf-8",
        dimensions=(24, 100),
        timeout=5,
    ) as dashboard:
        dashboard.expect_exact("Batch complete · 1/1 previewed")
        dashboard.expect_exact("q Close")
        dashboard.send("\t")
        dashboard.expect_exact("Batch status: 1 previewed")
        dashboard.send("q")
        dashboard.expect(pexpect.EOF)
        dashboard.close()
        assert dashboard.exitstatus == 0
