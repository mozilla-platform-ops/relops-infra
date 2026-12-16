"""Check that install progress lines are spaced without extending the wait."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "oneshot_linux.sh"


@pytest.mark.parametrize("seconds", (65, 840, 1080))
def test_install_countdown_emits_progress_before_each_sleep(seconds):
    source = SCRIPT.read_text(encoding="utf-8")
    body = source.split("\ncountdown() {\n", 1)[1].split("\nrun_remote_script()", 1)[0]
    command = (
        "sleep() { printf 'sleep %s\\n' \"$1\"; }\n"
        f"countdown() {{\n{body}\ncountdown {seconds} 'OS install wait'"
    )
    result = subprocess.run(
        ["bash", "-e", "-c", command], capture_output=True, text=True, check=True
    )
    expected = []
    for remaining in range(seconds, 0, -30):
        minutes, remainder = divmod(remaining, 60)
        expected.extend(
            [
                f"OS install wait: {minutes}m {remainder:02d}s remaining",
                f"sleep {min(remaining, 30)}",
            ]
        )
    assert result.stdout.splitlines() == expected
