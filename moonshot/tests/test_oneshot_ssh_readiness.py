"""Exercise Moonshot SSH readiness with local stand-ins."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE = Path(
    os.environ.get(
        "SSH_READINESS_SCRIPT",
        str(Path(__file__).resolve().parents[1] / "oneshot_linux.sh"),
    )
)
source = SOURCE.read_text(encoding="utf-8")
helpers = source[source.index("run_probe()") : source.index("run_remote_script()")]
setup = (
    source[
        source.index("SSH_PROBE_OPTIONS=") : source.index(
            "  # Use flock to serialize reimage"
        )
    ]
    + "fi\n"
)
readiness = source[
    source.index("# Allow TCP and authenticated SSH") : source.index(
        'echo "SSH command functionality'
    )
]


@pytest.fixture
def check(tmp_path):
    known = tmp_path / ".ssh" / "known_hosts"
    known.parent.mkdir()
    known.write_text("existing-fixture-key\n", encoding="utf-8")
    binary = tmp_path / "bin"
    binary.mkdir()
    ssh = binary / "ssh"
    ssh.write_text(
        "#!"
        + sys.executable
        + "\n"
        + r"""
import os, sys
from pathlib import Path

mode = os.environ["TEST_MODE"]
command = sys.argv[-1]
login = sys.argv[-2]
if command.startswith("mktemp "):
    assert "StrictHostKeyChecking=yes" in sys.argv
    if mode == "sentinel_alternate" and login == "worker.test":
        sys.exit(255)
    if mode.startswith("sentinel_"):
        print("/var/tmp/moonshot-reimage.abc123ABC456")
        sys.exit(0)
    sys.exit(255)
if command.startswith("test -f "):
    assert "StrictHostKeyChecking=yes" in sys.argv
    assert "UserKnownHostsFile" not in " ".join(sys.argv)
    if mode == "sentinel_alternate":
        sys.exit(0 if login == "worker.test" else 255)
    sys.exit(0 if mode == "sentinel_survives" else 255)

counter = Path(os.environ["HOME"]) / "attempts"
attempt = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(attempt))
known = Path(os.environ["HOME"]) / ".ssh" / "known_hosts"
assert known.read_text() == "existing-fixture-key\n"
assert "/etc/os-release" in command
if os.environ.get("SKIP_REIMAGE") and not os.environ.get("ONESHOT_POST_REIMAGE"):
    assert not any(a.startswith("UserKnownHostsFile=") for a in sys.argv)
else:
    candidate = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("UserKnownHostsFile="))
    Path(candidate).write_text(("installer-key" if mode == "fresh" and attempt == 1 else "installed-os-key") + "\n")
if mode == "key_mismatch":
    print("Host key verification failed.", file=sys.stderr)
    sys.exit(255)
if mode == "shared_deadline" or (mode == "fresh" and attempt == 1):
    print("Permission denied (publickey,password).", file=sys.stderr)
    sys.exit(255)
print("MOONSHOT_OS=" + ("ubuntu 18.04" if mode == "wrong_os" else "ubuntu 24.04"))
if mode == "sentinel_final_login":
    print("MOONSHOT_SENTINEL=present")
""",
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    nc = binary / "nc"
    nc.write_text(
        """#!/bin/bash
if [[ "$TEST_MODE" == tcp_timeout ]]; then exit 1; fi
if [[ "$TEST_MODE" == shared_deadline && ! -e "$HOME/port-checked" ]]; then
    touch "$HOME/port-checked"
    exit 1
fi
exit 0
""",
        encoding="utf-8",
    )
    nc.chmod(0o755)

    def run(mode, *, skip_reimage=False, post_reimage=False, sentinel=""):
        env = {
            **os.environ,
            "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "TEST_MODE": mode,
        }
        env.pop("SKIP_REIMAGE", None)
        env.pop("ONESHOT_POST_REIMAGE", None)
        env.pop("ONESHOT_PREIMAGE_SENTINEL", None)
        if skip_reimage:
            env["SKIP_REIMAGE"] = "1"
        if post_reimage:
            env.update(ONESHOT_POST_REIMAGE="1", ONESHOT_PREIMAGE_SENTINEL=sentinel)
        prefix = r"""
set -eu
SSH_USER=relops
OS_VERSION=2404
HOSTNAME=worker.test
countdown() {
    if [[ "$TEST_MODE" == shared_deadline && ! -e "$HOME/attempts" ]]; then
        SECONDS=$((SSH_DEADLINE - 10))
    elif [[ "$TEST_MODE" == tcp_timeout || "$TEST_MODE" == shared_deadline ]]; then
        SECONDS=$((SSH_DEADLINE))
    fi
}
ssh-keygen() { : > "$HOME/.ssh/known_hosts"; }
"""
        result = subprocess.run(
            ["bash"],
            input=helpers + prefix + setup + readiness,
            env=env,
            text=True,
            capture_output=True,
            timeout=8,
            check=False,
        )
        assert not list(tmp_path.glob("moonshot-host-key.*"))
        return result, known.read_text(encoding="utf-8")

    return run


def test_failed_installer_auth_does_not_pin_installer_key(check):
    result, keys = check("fresh")
    assert result.returncode == 0, result.stderr
    assert "could not write a pre-image sentinel" in result.stderr
    assert "fresh installation is unverified" in result.stdout
    assert "installed-os-key" in keys
    assert "installer-key" not in keys


@pytest.mark.parametrize(
    "mode,message",
    [
        ("sentinel_survives", "pre-image sentinel still exists"),
        ("sentinel_alternate", "checked as worker.test"),
        ("sentinel_final_login", "pre-image sentinel still exists"),
        ("wrong_os", "expected ubuntu 24.04 on worker.test, found ubuntu 18.04"),
        ("tcp_timeout", "timed out waiting for port 22"),
        ("shared_deadline", "timed out waiting for authenticated SSH"),
    ],
)
def test_wrong_image_and_readiness_failures_do_not_pin_candidate_key(
    check, mode, message
):
    result, keys = check(mode)
    assert result.returncode != 0
    assert message in result.stderr
    assert keys == "existing-fixture-key\n"
    if mode == "shared_deadline":
        retry = re.search(
            r"SSH authentication and OS check for worker.test failed, retrying in (\d+) seconds",
            result.stdout,
        )
        assert retry and 0 < int(retry[1]) <= 10


def test_verified_os_and_missing_sentinel_allow_the_oneshot(check):
    result, _ = check("sentinel_removed")
    assert result.returncode == 0, result.stderr
    assert "the pre-image sentinel is absent" in result.stdout


def test_retry_mode_preserves_host_key_mismatch_failure(check):
    result, keys = check("key_mismatch", skip_reimage=True)
    assert result.returncode != 0
    assert "fix known_hosts" in result.stderr
    assert keys == "existing-fixture-key\n"


def test_post_reimage_convergence_saves_the_replacement_key(check):
    result, keys = check("recovery", skip_reimage=True, post_reimage=True)
    assert result.returncode == 0, result.stderr
    assert (
        "Checking the replacement SSH host key after the recorded reimage"
        in result.stdout
    )
    assert keys == "installed-os-key\n"


@pytest.mark.parametrize("mode", ["wrong_os", "sentinel_survives", "shared_deadline"])
def test_post_reimage_convergence_retains_old_key_if_verification_fails(check, mode):
    result, keys = check(
        mode,
        skip_reimage=True,
        post_reimage=True,
        sentinel="/var/tmp/moonshot-reimage.abc123ABC456",
    )
    assert result.returncode != 0
    assert keys == "existing-fixture-key\n"


def test_probe_has_a_wall_clock_timeout():
    result = subprocess.run(
        ["bash"],
        input=helpers + '\nrun_probe "$((SECONDS + 1))" sleep 30\n',
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 124
