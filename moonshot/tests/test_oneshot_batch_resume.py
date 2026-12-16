"""Exercise fresh launches with saved progress using local oneshot stand-ins."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1]
X11 = "oneshot_2404_x11_talos.sh"
WAYLAND = "oneshot_2404_wayland_talos.sh"


@pytest.fixture
def batch_cli(tmp_path):
    for name in ("oneshot_batch.py", "oneshot_batch_tui.py", "moonshot_lib.py"):
        shutil.copy2(SOURCE / name, tmp_path)
    for name in (X11, WAYLAND):
        script = tmp_path / name
        script.write_text(
            '#!/bin/bash\nread -rn1 answer && [[ "$answer" == y ]]\n',
            encoding="utf-8",
        )
        script.chmod(0o700)

    def run(*args):
        return subprocess.run(
            [sys.executable, "oneshot_batch.py", "--no-tui", "--confirm", *args],
            cwd=tmp_path,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )

    return run


def saved_batch(directory, first_status):
    directory.mkdir(parents=True)
    hosts = {}
    for number, status in (("056", first_status), ("057", "queued")):
        host = f"t-linux64-ms-{number}"
        hosts[host] = {
            "status": status,
            "attempts": int(status != "queued"),
            "log": f"{host}.log",
        }
    state = {
        "script": X11,
        "confirm": True,
        "role": None,
        "os_version": None,
        "ronin_settings": None,
        "hosts": hosts,
    }
    (directory / "status.json").write_text(json.dumps(state), encoding="utf-8")


def test_matching_launch_points_to_progressed_batch_over_newer_untouched_copy(
    batch_cli, tmp_path
):
    logs = tmp_path / "logs"
    original = logs / "oneshot-batch-20261211T200000Z-original"
    untouched = logs / "oneshot-batch-20261212T020000Z-untouched"
    saved_batch(original, "succeeded")
    saved_batch(untouched, "queued")

    result = batch_cli(X11, "057", "56")
    assert result.returncode == 1
    assert f"--resume {original} --confirm" in result.stderr
    assert "1 succeeded, 1 queued" in result.stderr
    assert untouched.name not in result.stderr
    assert set(logs.iterdir()) == {original, untouched}

    resumed = batch_cli("--resume", str(original))
    assert resumed.returncode == 0, resumed.stderr
    assert "Resuming saved batch." in resumed.stdout
    assert "START 1/1 t-linux64-ms-057" in resumed.stdout
    assert "START 1/1 t-linux64-ms-056" not in resumed.stdout


@pytest.mark.parametrize(
    "script,hosts,options",
    [
        (X11, ["056", "057"], ["--new-batch"]),
        (WAYLAND, ["056", "057"], []),
        (X11, ["056", "058"], []),
    ],
)
def test_deliberate_repeat_or_different_work_can_start(
    batch_cli, tmp_path, script, hosts, options
):
    saved_batch(
        tmp_path / "logs" / "oneshot-batch-20261211T200000Z-original", "succeeded"
    )
    result = batch_cli(script, *hosts, *options)
    assert result.returncode == 0, result.stderr
    assert "Starting a new batch. Resume command:" in result.stdout
    assert "--resume " in result.stdout
    assert "2 succeeded" in result.stdout
