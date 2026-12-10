"""Target-side checks for an Ubuntu 24.04 worker stranded in GNOME autostart."""

import configparser
import json
import os
import pwd
import re
import subprocess
import sys
from pathlib import Path

SIGNATURE_KEYS = ("boot_id", "session_start_us", "timeout_us")
DESKTOP_ENTRY = "gnome-terminal.desktop"
WRAPPER = "/usr/local/bin/run-start-worker-wrapper.sh"
TIMEOUT = r"Error calling StartServiceByName for org\.gnome\.Terminal: Timeout was reached$"
TERMINAL_UNIT = "gnome-terminal-server.service"
WORKER_TAGS = ("-t", "generic-worker", "-t", "run-start-worker", "-t", "start-worker", "-t", "worker-lifecycle")
WORKER_READY = r'"eventType"[[:space:]]*:[[:space:]]*"workerReady"'
WORKER_NAMES = {"generic-worker", "start-worker", "run-start-worke", "taskcluster-pro", "livelog"}
REBOOT_MARKER = "/run/moonshot-medic-terminal-autostart-reboot-attempted"


def read_command(*args):
    return subprocess.check_output(args, stderr=subprocess.PIPE, text=True, timeout=4)


def puppet_finished():
    if read_command("systemctl", "show", "run-puppet.service", "-p", "ActiveState", "--value").strip() != "inactive":
        return False
    read_command("/usr/local/bin/puppet-run-marker", "check")
    return True


def gnome_x11_session(uid):
    session_id = read_command("loginctl", "show-user", str(uid), "-p", "Display", "--value").strip()
    if not session_id:
        return 0
    options = [option for key in ("User", "Type", "Active", "Remote", "Service", "TimestampMonotonic")
               for option in ("-p", key)]
    session = dict(line.split("=", 1) for line in read_command("loginctl", "show-session", session_id, *options).splitlines())
    if (session["User"], session["Type"], session["Active"], session["Remote"], session["Service"]) != (
        str(uid), "x11", "yes", "no", "gdm-autologin",
    ):
        return 0
    if not any(re.fullmatch(r"\s*[^ZXx\s]\S*\s+gnome-shell", line)
               for line in read_command("ps", "-u", str(uid), "-o", "stat=,comm=").splitlines()):
        return 0
    return int(session["TimestampMonotonic"])


def launches_in_terminal(home):
    # The per-user desktop entry takes precedence over system-wide autostart entries.
    desktop = configparser.ConfigParser(interpolation=None)
    with (home / ".config" / "autostart" / DESKTOP_ENTRY).open() as entry:
        desktop.read_file(entry)
    app = desktop["Desktop Entry"]
    command = app.get("Exec", "").split()
    return (app.get("Type") == "Application"
            and command in (["gnome-terminal", "--", WRAPPER], ["gnome-terminal", "-x", WRAPPER])
            and not app.getboolean("Hidden", fallback=False)
            and app.getboolean("X-GNOME-Autostart-enabled", fallback=True)
            and not (app.get("OnlyShowIn") or app.get("NotShowIn") or app.get("AutostartCondition")))


def journal_times(boot_id, *filters, pattern=None):
    boot = boot_id.replace("-", "")
    result = subprocess.run(
        ["journalctl", f"--boot={boot}", "--quiet", "--no-pager", "-n", "1", "-o", "json",
         "--output-fields=_BOOT_ID,__MONOTONIC_TIMESTAMP", *([f"--grep={pattern}"] if pattern else []), *filters],
        check=False, capture_output=True, text=True, timeout=4,
    )
    if pattern and result.returncode == 1 and not (result.stdout.strip() or result.stderr.strip()):
        return 0
    result.check_returncode()
    if result.stderr.strip():
        raise ValueError("inconclusive journal read")
    if not result.stdout.strip():
        return 0
    entry = json.loads(result.stdout)
    if entry["_BOOT_ID"] != boot:
        raise ValueError("journal entry belongs to a different boot")
    return int(entry["__MONOTONIC_TIMESTAMP"])


def still_idle(current, home, root=Path("/proc")):
    if (current["processes"] or current["unverified_pids"] or current["operator_hold"]
            or os.path.lexists(home / "operator_hold")):
        return False
    tasks = home / "tasks"
    for proc in root.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if (proc / "comm").read_text().strip() in WORKER_NAMES:
                return False
            # A task can outlive the worker. Check its working directory without reading arguments.
            cwd = Path(os.readlink(proc / "cwd"))
            if cwd.is_relative_to(tasks) or str(cwd) == f"{tasks} (deleted)":
                return False
        except FileNotFoundError:
            continue
    return True


def detect(collect, grace_seconds):
    os_release = configparser.ConfigParser(interpolation=None)
    os_release.read_string("[os]\n" + Path("/etc/os-release").read_text())
    if (os_release["os"]["ID"].strip('"'), os_release["os"]["VERSION_ID"].strip('"')) != ("ubuntu", "24.04"):
        return {}
    current = collect()
    if current["uptime_seconds"] < grace_seconds or not puppet_finished():
        return {}
    user = pwd.getpwnam("cltbld")
    home = Path(user.pw_dir)
    if not launches_in_terminal(home) or not (session_start := gnome_x11_session(user.pw_uid)):
        return {}
    boot = current["boot_id"]
    uid = f"_UID={user.pw_uid}"
    timeout = journal_times(boot, uid, "SYSLOG_IDENTIFIER=" + DESKTOP_ENTRY, pattern=TIMEOUT)
    # Any launch in this boot is inconsistent with the incident, including an earlier worker that left a task behind.
    if timeout < session_start or journal_times(boot, *WORKER_TAGS) or not still_idle(current, home):
        return {}
    started = journal_times(boot, uid, f"USER_UNIT={TERMINAL_UNIT}", pattern=r"^Started gnome-terminal-server\.service")
    return {"boot_id": boot, "session_start_us": session_start, "timeout_us": timeout,
            "terminal_started_us": started if started >= session_start else None}


def verify(collect, prior_boot_id):
    current = collect()
    if (current["boot_id"] == prior_boot_id or current["unverified_pids"]
            or not any(process["state"] not in ("Z", "X", "x") for process in current["processes"])
            or not puppet_finished()):
        return {}
    ready = journal_times(current["boot_id"], "-t", "generic-worker", pattern=WORKER_READY)
    return {"boot_id": current["boot_id"], "worker_ready_us": ready} if ready else {}


def main(collect):
    mode, grace, signature = sys.argv[1:]
    expected = json.loads(signature)
    try:
        evidence = verify(collect, expected["boot_id"]) if mode == "verify" else detect(collect, int(grace))
        if mode == "reboot":
            if not evidence or any(evidence[key] != expected[key] for key in SIGNATURE_KEYS):
                return 3
            current = collect()
            if (current["boot_id"] != expected["boot_id"] or journal_times(current["boot_id"], *WORKER_TAGS)
                    or not still_idle(current, Path(pwd.getpwnam("cltbld").pw_dir))):
                return 3
            os.close(os.open(REBOOT_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except (OSError, ValueError, KeyError, IndexError, configparser.Error, subprocess.SubprocessError):
        if mode == "reboot":
            return 3
        evidence = {}
    if mode != "reboot":
        print(json.dumps(evidence))
        return 0
    read_command("systemctl", "--no-block", "reboot")
    return 0
