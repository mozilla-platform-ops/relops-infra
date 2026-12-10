"""Target-side checks for the Ubuntu 18.04 GNOME Sharing startup failure."""

import json
import os
import pwd
import re
import subprocess
import sys
from pathlib import Path

SERVICE = "Xsession.service"
SIGNATURE_KEYS = ("boot_id", "session_start_us", "session_exit_us", "sharing_timeout_us", "sharing_failure_us")
REBOOT_MARKER = "/run/moonshot-medic-xsession-reboot-attempted"
OPERATOR_HOLD = "/home/cltbld/operator_hold"
WORKER_TAGS = ("-t", "generic-worker", "-t", "run-start-worker", "-t", "start-worker")
SHARING_COMPONENT = "org.gnome.SettingsDaemon.Sharing.desktop"


def read_command(*args):
    # Keep compatibility with Python 3.6 and systemd 237 on Ubuntu 18.04.
    return subprocess.check_output(args, stderr=subprocess.PIPE, universal_newlines=True, timeout=5)


def service_properties(unit, *keys):
    options = [option for key in keys for option in ("-p", key)]
    return dict(line.split("=", 1) for line in read_command("systemctl", "show", unit, *options).splitlines())


def journal_entries(*filters, limit=128):
    return [json.loads(line) for line in read_command(
        "journalctl", "-b", "--quiet", "--no-pager", "-n", str(limit), "-o", "json", *filters,
    ).splitlines()]


def worker_launcher_present():
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            name = (entry / "comm").read_text().strip()
        except FileNotFoundError:
            continue
        if name in ("start-worker", "run-start-worke"):
            return True
    return False


def puppet_finished():
    if service_properties("run-puppet.service", "ActiveState")["ActiveState"] != "inactive":
        return False
    read_command("/usr/local/bin/puppet-run-marker", "check")
    return True


def failed_session():
    unit = service_properties(SERVICE, "ActiveState", "Result", "ExecMainStatus",
                              "ExecMainStartTimestampMonotonic", "ExecMainExitTimestampMonotonic")
    if (unit["ActiveState"], unit["Result"], unit["ExecMainStatus"]) != ("failed", "exit-code", "1"):
        return None
    start = int(unit["ExecMainStartTimestampMonotonic"])
    exit_us = int(unit["ExecMainExitTimestampMonotonic"])
    return (start, exit_us) if 0 < start < exit_us else None


def still_idle(current):
    return not (current["processes"] or current["unverified_pids"] or current["operator_hold"]
                or worker_launcher_present() or journal_entries(*WORKER_TAGS, limit=1)
                or os.path.lexists(OPERATOR_HOLD))


def detect(collect, grace_seconds):
    os_release = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines()
                      if "=" in line and not line.startswith("#"))
    if (os_release.get("ID", "").strip('"'), os_release.get("VERSION_ID", "").strip('"')) != ("ubuntu", "18.04"):
        return {}
    current = collect()
    session = failed_session()
    if (current["uptime_seconds"] < grace_seconds or not session or not puppet_finished()
            or service_properties("x11.service", "ActiveState")["ActiveState"] != "active"
            or not still_idle(current)):
        return {}
    start, exit_us = session
    timeouts = {}
    for entry in journal_entries("_COMM=gnome-session-b", "_UID={}".format(pwd.getpwnam("cltbld").pw_uid)):
        stamp = int(entry["__MONOTONIC_TIMESTAMP"])
        message = entry.get("MESSAGE")
        if not start <= stamp <= exit_us or not isinstance(message, str):
            continue
        pid = entry["_PID"]
        if f"Application '{SHARING_COMPONENT}' failed to register before timeout" in message:
            timeouts[pid] = stamp
        timeout = timeouts.get(pid)
        if timeout and stamp >= timeout and "Unrecoverable failure in required component " + SHARING_COMPONENT in message:
            return {"boot_id": current["boot_id"], "session_start_us": start, "session_exit_us": exit_us,
                    "sharing_timeout_us": timeout, "sharing_failure_us": stamp}
    return {}


def verify(collect, prior_boot_id):
    current = collect()
    if (current["boot_id"] == prior_boot_id or current["unverified_pids"]
            or not any(p["state"] not in ("Z", "X", "x") for p in current["processes"])
            or service_properties(SERVICE, "ActiveState")["ActiveState"] != "active"
            or not puppet_finished()):
        return {}
    for event in reversed(journal_entries("-t", "generic-worker")):
        message = event.get("MESSAGE")
        if isinstance(message, str) and re.search(r'"eventType"\s*:\s*"workerReady"', message):
            return {"boot_id": current["boot_id"], "worker_ready_us": int(event["__MONOTONIC_TIMESTAMP"])}
    return {}


def main(collect):
    mode, grace, signature = sys.argv[1:]
    expected = json.loads(signature)
    try:
        evidence = verify(collect, expected["boot_id"]) if mode == "verify" else detect(collect, int(grace))
        if mode == "reboot":
            if not evidence or evidence != expected:
                return 3
            current = collect()
            if (current["boot_id"] != expected["boot_id"] or not puppet_finished()
                    or failed_session() != (expected["session_start_us"], expected["session_exit_us"])
                    or not still_idle(current)):
                return 3
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        if mode == "reboot":
            return 3
        evidence = {}
    if mode != "reboot":
        print(json.dumps(evidence))
        return 0
    try:
        os.close(os.open(REBOOT_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return 3
    read_command("systemctl", "--no-block", "reboot")
    return 0
