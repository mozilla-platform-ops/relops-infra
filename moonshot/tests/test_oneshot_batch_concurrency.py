"""Exercise concurrency controls with local stand-ins for the oneshots."""

import curses
import json
import os
import shutil
import sys
import time
from contextlib import suppress
from pathlib import Path

import pexpect
import pytest

SOURCE = Path(__file__).resolve().parents[1]
WRAPPER = "oneshot_2404_wayland_talos.sh"
HOSTS = ["056", "057", "091", "136", "181", "226"]


@pytest.fixture
def batch_runner(tmp_path):
    for name in ("oneshot_batch.py", "oneshot_batch_tui.py", "moonshot_lib.py"):
        shutil.copy2(SOURCE / name, tmp_path)
    wrapper = tmp_path / WRAPPER
    wrapper.write_text(
        """#!/bin/bash
read -rn1 answer && [[ "$answer" == y && "$2" == --confirm ]] || exit 91
printf 'skip_reimage=%s skip_converge=%s\n' "${SKIP_REIMAGE:-unset}" "${SKIP_CONVERGE:-unset}"
printf 'post_reimage=%s sentinel=%s\n' "${ONESHOT_POST_REIMAGE:-unset}" "${ONESHOT_PREIMAGE_SENTINEL:-unset}"
while [[ ! -f "release-$1" ]]; do sleep .05; done
[[ ! -f "fail-$1" ]]
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)

    yield tmp_path
    release(tmp_path, *HOSTS)


def test_dashboard_caps_parallelism_and_drains_slots_when_lowered(batch_runner):
    term = "xterm"
    try:
        curses.setupterm(term)
    except curses.error:
        pytest.skip(f"{term} terminfo is unavailable")

    tmp_path = batch_runner
    with pexpect.spawn(
        sys.executable,
        ["oneshot_batch.py", WRAPPER, *HOSTS, "--confirm"],
        cwd=str(tmp_path),
        env=dict(os.environ, TERM=term),
        encoding="utf-8",
        dimensions=(24, 110),
        timeout=5,
    ) as dashboard:
        try:
            dashboard.expect_exact("Paused. Press Space to start the queue.")
            dashboard.expect_exact("Drain workers and let Taskcluster tasks finish.")
            (batch,) = (tmp_path / "logs").iterdir()
            wait_for(batch, 1, queued=HOSTS)
            dashboard.send("+++++")
            wait_for(batch, 4, queued=HOSTS)
            dashboard.send(" ")
            initial = ["056", "091", "136", "181"]
            wait_for(batch, 4, running=initial, queued=["057", "226"])

            dashboard.send("---")
            wait_for(batch, 1, running=initial, queued=["057", "226"])
            release(tmp_path, "056")
            wait_for(
                batch, 1, running=initial[1:], queued=["057", "226"], succeeded=["056"]
            )
            release(tmp_path, *initial[1:])
            wait_for(batch, 1, running=["057"], queued=["226"], succeeded=initial)

            dashboard.send("+")
            wait_for(
                batch, 2, dashboard=dashboard, running=["057", "226"], succeeded=initial
            )
            dashboard.sendcontrol("c")
            dashboard.expect_exact("Exiting when active oneshots finish.")
            wait_for(batch, 2, running=["057", "226"])
            dashboard.sendcontrol("c")
            dashboard.expect(pexpect.EOF)
            dashboard.close()
            assert dashboard.exitstatus == 130
            wait_for(batch, 2, interrupted=["057", "226"], succeeded=initial)
        finally:
            release(tmp_path, *HOSTS)


def test_failure_stops_launches_and_lets_other_hosts_finish(batch_runner):
    tmp_path = batch_runner
    with pexpect.spawn(
        sys.executable,
        ["oneshot_batch.py", WRAPPER, *HOSTS, "--confirm", "--no-tui", "--jobs", "2"],
        cwd=str(tmp_path),
        encoding="utf-8",
        timeout=5,
    ) as dashboard:
        dashboard.expect_exact("Batch logs: ")
        dashboard.expect_exact("Drain workers and let Taskcluster tasks finish.")
        (batch,) = (tmp_path / "logs").iterdir()
        wait_for(batch, 2, running=["056", "091"], queued=["057", "136", "181", "226"])

        (tmp_path / "fail-t-linux64-ms-056").touch()
        release(tmp_path, "056")
        wait_for(
            batch,
            2,
            failed=["056"],
            running=["091"],
            queued=["057", "136", "181", "226"],
        )

        release(tmp_path, "091")
        dashboard.expect(pexpect.EOF)
        dashboard.close()
        assert dashboard.exitstatus == 1
        wait_for(
            batch,
            2,
            failed=["056"],
            succeeded=["091"],
            queued=["057", "136", "181", "226"],
        )


def test_four_slots_fill_from_three_chassis_with_idle_chassis_first(batch_runner):
    hosts = ["056", "057", "091", "136"]
    with pexpect.spawn(
        sys.executable,
        ["oneshot_batch.py", WRAPPER, *hosts, "--confirm", "--no-tui", "--jobs", "4"],
        cwd=str(batch_runner),
        encoding="utf-8",
        timeout=5,
    ) as dashboard:
        dashboard.expect_exact("Batch logs: ")
        (batch,) = (batch_runner / "logs").iterdir()
        wait_for(batch, 4, running=hosts)
        for index, host in enumerate(["056", "091", "136", "057"], start=1):
            dashboard.expect_exact(f"START {index}/4 t-linux64-ms-{host} ")

        release(batch_runner, *hosts)
        dashboard.expect(pexpect.EOF)
        dashboard.close()
        assert dashboard.exitstatus == 0
        wait_for(batch, 4, succeeded=hosts)


def test_dashboard_queues_and_cancels_individual_retry_after_failure(batch_runner):
    term = "xterm"
    try:
        curses.setupterm(term)
    except curses.error:
        pytest.skip(f"{term} terminfo is unavailable")

    with pexpect.spawn(
        sys.executable,
        ["oneshot_batch.py", WRAPPER, "056", "057", "--confirm"],
        cwd=str(batch_runner),
        env=dict(os.environ, TERM=term),
        encoding="utf-8",
        dimensions=(24, 120),
        timeout=5,
    ) as dashboard:
        dashboard.expect_exact("Paused. Press Space to start the queue.")
        (batch,) = (batch_runner / "logs").iterdir()
        dashboard.send(" ")
        wait_for(batch, 1, running=["056"], queued=["057"])

        fail_file = batch_runner / "fail-t-linux64-ms-056"
        fail_file.touch()
        release(batch_runner, "056")
        dashboard.expect_exact("t-linux64-ms-056 failed.")
        dashboard.send("R")
        dashboard.expect_exact("Retry queued for t-linux64-ms-056.")
        dashboard.send("R")
        dashboard.expect_exact("canceled for t-linux64-ms-056.")
        wait_for(batch, 1, failed=["056"], queued=["057"])

        dashboard.send("R")
        dashboard.expect_exact("queued for t-linux64-ms-056.")
        fail_file.unlink()
        dashboard.send(" ")
        wait_for(batch, 1, succeeded=["056"], running=["057"])
        release(batch_runner, "057")
        dashboard.expect_exact("Batch complete · 2/2 succeeded")
        dashboard.send("q")
        dashboard.expect(pexpect.EOF)
        dashboard.close()
        assert dashboard.exitstatus == 0
        status = json.loads((batch / "status.json").read_text())
        assert status["hosts"]["t-linux64-ms-056"]["attempts"] == 2
        assert status["hosts"]["t-linux64-ms-057"]["attempts"] == 1


def test_dashboard_retries_only_selected_interrupted_host(batch_runner):
    term = "xterm"
    try:
        curses.setupterm(term)
    except curses.error:
        pytest.skip(f"{term} terminfo is unavailable")

    batch = batch_runner / "logs" / "oneshot-batch-test"
    batch.mkdir(parents=True)
    hosts = {
        f"t-linux64-ms-{number}": {
            "status": "interrupted",
            "attempts": 1,
            "log": f"t-linux64-ms-{number}.log",
        }
        for number in ("056", "057")
    }
    state = {
        "script": WRAPPER,
        "confirm": True,
        "role": None,
        "os_version": None,
        "ronin_settings": None,
        "hosts": hosts,
    }
    status_file = batch / "status.json"
    status_file.write_text(json.dumps(state), encoding="utf-8")
    with pexpect.spawn(
        sys.executable,
        ["oneshot_batch.py", "--resume", str(batch), "--confirm"],
        cwd=str(batch_runner),
        env=dict(os.environ, TERM=term),
        encoding="utf-8",
        dimensions=(24, 120),
        timeout=5,
    ) as dashboard:
        dashboard.expect_exact("Select a failed or interrupted host.")
        dashboard.send("\x1bOAR")  # Up selects 056 from the default host, 057.
        dashboard.expect_exact("Retry queued for t-linux64-ms-056.")
        wait_for(batch, 1, interrupted=["056", "057"])
        release(batch_runner, "056")
        dashboard.send(" ")
        wait_for(batch, 1, succeeded=["056"], interrupted=["057"])
        dashboard.send("q")
        dashboard.expect(pexpect.EOF)
        dashboard.close()
        assert dashboard.exitstatus == 130
        saved = json.loads(status_file.read_text(encoding="utf-8"))
        assert saved["hosts"]["t-linux64-ms-056"]["attempts"] == 2
        assert saved["hosts"]["t-linux64-ms-057"]["attempts"] == 1


def test_dashboard_suggests_and_runs_converge_only_for_one_failed_host(batch_runner):
    term = "xterm"
    try:
        curses.setupterm(term)
    except curses.error:
        pytest.skip(f"{term} terminfo is unavailable")

    batch = batch_runner / "logs" / "oneshot-batch-test"
    batch.mkdir(parents=True)
    failed, queued = "t-linux64-ms-056", "t-linux64-ms-057"
    status_file = batch / "status.json"
    status_file.write_text(
        json.dumps(
            {
                "script": WRAPPER,
                "role": None,
                "os_version": None,
                "ronin_settings": None,
                "confirm": True,
                "hosts": {
                    failed: {"status": "failed", "attempts": 1, "log": f"{failed}.log"},
                    queued: {"status": "queued", "attempts": 0, "log": f"{queued}.log"},
                },
            }
        ),
        encoding="utf-8",
    )
    (batch / f"{failed}.log").write_text(
        "2026-12-14T22:34:52+00:00 $ ./oneshot_linux.sh\n"
        "Pre-image sentinel path: /var/tmp/moonshot-reimage.abc123ABC456\n"
        "Reimaging started.\nSleep complete.\n"
        "oneshot_linux.sh: line 407: syntax error near unexpected token\n",
        encoding="utf-8",
    )
    release(batch_runner, "056", "057")

    with pexpect.spawn(
        sys.executable,
        ["oneshot_batch.py", "--resume", str(batch), "--confirm"],
        cwd=str(batch_runner),
        env=dict(os.environ, TERM=term, SKIP_REIMAGE="", SKIP_CONVERGE="1"),
        encoding="utf-8",
        dimensions=(24, 120),
        timeout=5,
    ) as dashboard:
        dashboard.expect_exact(
            "Install wait finished. Try C to verify the OS and converge."
        )
        dashboard.send("C")
        dashboard.expect_exact(f"Converge-only retry queued for {failed}.")
        wait_for(batch, 1, failed=["056"], queued=["057"])
        dashboard.send(" ")
        dashboard.expect_exact("Batch complete · 2/2 succeeded")
        dashboard.send("q")
        dashboard.expect(pexpect.EOF)
        dashboard.close()
        assert dashboard.exitstatus == 0

    saved = json.loads(status_file.read_text(encoding="utf-8"))["hosts"]
    assert saved[failed]["operation"] == "converge-only"
    assert saved[failed]["attempts"] == 2
    assert saved[queued]["operation"] == "oneshot"
    assert "skip_reimage=1 skip_converge=unset" in (batch / f"{failed}.log").read_text()
    assert (
        "post_reimage=1 sentinel=/var/tmp/moonshot-reimage.abc123ABC456"
        in (batch / f"{failed}.log").read_text()
    )
    assert "skip_reimage=unset skip_converge=1" in (batch / f"{queued}.log").read_text()
    assert "post_reimage=unset" in (batch / f"{queued}.log").read_text()


def release(directory, *worker_numbers):
    for worker in worker_numbers:
        (directory / f"release-t-linux64-ms-{worker}").touch()


def wait_for(batch, concurrency, *, dashboard=None, **expected):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = json.loads((batch / "status.json").read_text(encoding="utf-8"))
        groups = {
            status: [
                host.removeprefix("t-linux64-ms-")
                for host, entry in state["hosts"].items()
                if entry["status"] == status
            ]
            for status in expected
        }
        if state.get("concurrency") == concurrency and groups == expected:
            return
        if dashboard is not None:
            with suppress(pexpect.TIMEOUT):
                dashboard.read_nonblocking(size=65536, timeout=0)
        time.sleep(0.02)
    pytest.fail(f"Expected {concurrency} slots and {expected}, got {state}")
