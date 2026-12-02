import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import moonshot_medic as medic
import moonshot_terminal_autostart_probe as probe
import pytest

HOST = medic.worker_fqdn("ms069")
BOOT = "19e58bdf-b2e1-4629-9a8d-dfed8551154d"
NEW_BOOT = "13eaf17b-2a88-45b8-83c4-4201ddc4dfee"
SESSION_START = 19_516_660
TIMEOUT_AT = 47_295_389
TERMINAL_START = 47_728_441
SIGNATURE = {"boot_id": BOOT, "session_start_us": SESSION_START, "timeout_us": TIMEOUT_AT}
EVIDENCE = {**SIGNATURE, "terminal_started_us": TERMINAL_START}
TIMEOUT_MESSAGE = (
    "# Error constructing proxy for org.gnome.Terminal:/org/gnome/Terminal/Factory0: "
    "Error calling StartServiceByName for org.gnome.Terminal: Timeout was reached"
)
IDENTITY = {"provisioner": "releng-hardware", "worker_type": "gecko-t-linux-talos-2404",
            "worker_group": "mdc1", "worker_id": "t-linux64-ms-069"}


def idle(boot=BOOT):
    return {"boot_id": boot, "uptime_seconds": 1500, "operator_hold": False, "processes": [], "unverified_pids": []}


@pytest.mark.parametrize("condition", [
    "late_terminal", "terminal_missing", "old_boot", "earlier_session", "unrelated_error", "young_boot",
    "launch_logged", "worker_ready", "worker_live", "launcher", "task", "hold", "puppet", "direct", "wayland",
])
def test_detector_matches_ms069_and_defers_when_evidence_changes(monkeypatch, tmp_path, capsys, condition):
    home = tmp_path / "cltbld"
    autostart = home / ".config" / "autostart"
    autostart.mkdir(parents=True)
    command = probe.WRAPPER if condition == "direct" else f"gnome-terminal -- {probe.WRAPPER}"
    (autostart / probe.DESKTOP_ENTRY).write_text(f"[Desktop Entry]\nType=Application\nExec={command}\nHidden=false\n")
    os_release = tmp_path / "os-release"
    os_release.write_text('NAME="Ubuntu"\nVERSION_ID="24.04"\nID=ubuntu\n')
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    if condition in ("task", "launcher"):
        proc = proc_root / "222"
        proc.mkdir()
        (proc / "comm").write_text("firefox" if condition == "task" else "run-start-worke")
        (proc / "cwd").symlink_to(home / "tasks" / "orphan")
    current = idle()
    if condition == "hold":
        (home / "operator_hold").touch()
    if condition == "worker_live":
        current["processes"].append({"state": "S"})
    if condition == "young_boot":
        current["uptime_seconds"] = 60
    monkeypatch.setattr(probe, "Path", lambda path: os_release if path == "/etc/os-release" else Path(path))
    monkeypatch.setattr(probe.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=1005, pw_dir=str(home)))
    still_idle = probe.still_idle
    monkeypatch.setattr(probe, "still_idle", lambda current, home: still_idle(current, home, proc_root))

    def command_output(*args):
        match args[0]:
            case "systemctl":
                return "inactive\n"
            case "/usr/local/bin/puppet-run-marker":
                if condition == "puppet":
                    raise subprocess.CalledProcessError(1, args)
                return ""
            case "loginctl":
                if args[1] == "show-user":
                    return "2\n"
                session_type = "wayland" if condition == "wayland" else "x11"
                return f"User=1005\nType={session_type}\nActive=yes\nRemote=no\nService=gdm-autologin\nTimestampMonotonic={SESSION_START}\n"
            case "ps":
                return "Ssl gnome-shell\n"
        pytest.fail(f"Unexpected command {args}")

    def journal(args, **kwargs):
        assert args[0] == "journalctl" and args[1] == "--boot=" + BOOT.replace("-", "")
        if "SYSLOG_IDENTIFIER=gnome-terminal.desktop" in args:
            assert "_UID=1005" in args
            pattern, = (arg.removeprefix("--grep=") for arg in args if arg.startswith("--grep="))
            message = TIMEOUT_MESSAGE if condition != "unrelated_error" else "GNOME Terminal exited"
            if not re.search(pattern, message):
                return subprocess.CompletedProcess(args, 1, "", "")
            timestamp = 19_000_000 if condition == "earlier_session" else TIMEOUT_AT
        elif "USER_UNIT=gnome-terminal-server.service" in args:
            assert "_UID=1005" in args
            if condition == "terminal_missing":
                return subprocess.CompletedProcess(args, 1, "", "")
            timestamp = TERMINAL_START
        else:
            assert args[-len(probe.WORKER_TAGS):] == list(probe.WORKER_TAGS)
            if condition not in ("launch_logged", "worker_ready"):
                return subprocess.CompletedProcess(args, 0, "", "")
            timestamp = TERMINAL_START + 1_000_000
        return subprocess.CompletedProcess(args, 0, json.dumps({
            "_BOOT_ID": (NEW_BOOT if condition == "old_boot" else BOOT).replace("-", ""),
            "__MONOTONIC_TIMESTAMP": str(timestamp),
        }), "")

    monkeypatch.setattr(probe, "read_command", command_output)
    monkeypatch.setattr(probe.subprocess, "run", journal)
    monkeypatch.setattr(sys, "argv", ["probe", "detect", "900", "{}"])
    assert probe.main(lambda: current) == 0
    expected = EVIDENCE if condition == "late_terminal" else {}
    if condition == "terminal_missing":
        expected = {**SIGNATURE, "terminal_started_us": None}
    assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.parametrize("condition", [
    "match", "boot_changed", "worker_appeared", "hold_appeared", "signature_changed", "launch_logged",
])
def test_reboot_revalidates_and_reserves_one_attempt(monkeypatch, tmp_path, condition):
    monkeypatch.setattr(probe, "REBOOT_MARKER", tmp_path / "attempted")
    evidence = {**EVIDENCE, "timeout_us": TIMEOUT_AT + (condition == "signature_changed")}
    monkeypatch.setattr(probe, "detect", lambda *args: evidence)
    monkeypatch.setattr(probe.pwd, "getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    monkeypatch.setattr(probe, "journal_times", lambda *args: TIMEOUT_AT + 1 if condition == "launch_logged" else 0)
    still_idle = probe.still_idle
    monkeypatch.setattr(probe, "still_idle", lambda current, home: still_idle(current, home, tmp_path))
    commands = []
    monkeypatch.setattr(probe, "read_command", lambda *args: commands.append(args))
    monkeypatch.setattr(sys, "argv", ["probe", "reboot", "900", json.dumps(SIGNATURE)])
    current = idle(NEW_BOOT if condition == "boot_changed" else BOOT)
    if condition == "worker_appeared":
        current["processes"].append({"state": "S"})
    if condition == "hold_appeared":
        (tmp_path / "operator_hold").touch()
    assert probe.main(lambda: current) == (0 if condition == "match" else 3)
    assert probe.main(lambda: current) == 3
    assert commands == ([("systemctl", "--no-block", "reboot")] if condition == "match" else [])


@pytest.mark.parametrize("condition", ["ready", "old_boot", "no_puppet", "zombie", "no_ready_event"])
def test_verify_checks_new_boot_puppet_live_worker_and_ready_event(monkeypatch, condition):
    current = idle(BOOT if condition == "old_boot" else NEW_BOOT)
    current["processes"] = [{"state": "Z" if condition == "zombie" else "S"}]
    monkeypatch.setattr(probe, "puppet_finished", lambda: condition != "no_puppet")

    def journal(boot_id, *tags, pattern):
        assert (boot_id, tags, pattern) == (NEW_BOOT, ("-t", "generic-worker"), probe.WORKER_READY)
        return 0 if condition == "no_ready_event" else 105_000_000

    monkeypatch.setattr(probe, "journal_times", journal)
    expected = {"boot_id": NEW_BOOT, "worker_ready_us": 105_000_000} if condition == "ready" else {}
    assert probe.verify(lambda: current, BOOT) == expected


@pytest.mark.parametrize("mode", ["preview", "no_reset", "confirmed", "recurs"])
def test_check_2_includes_evidence_and_respects_recovery_controls(monkeypatch, tmp_path, mode):
    args = argparse.Namespace(confirm=mode != "preview", no_reset=mode == "no_reset", diagnose_workers=False,
                              startup_grace_minutes=15, diagnosis_limit=10, max_identity_age_hours=168,
                              freshness_min_pct=65, max_fleet_reset_pct=20)
    state = {"hosts": {}}
    audit = {"host": HOST, "ok": True, "ts": datetime.datetime.now(datetime.UTC).isoformat()}
    requests = []
    contacted = []
    recurrent = {**EVIDENCE, "boot_id": NEW_BOOT}

    def eligible(hosts, *, decisions, activity_since=None, **kwargs):
        if not hosts:
            assert mode == "recurs" and requests
            return []
        assert hosts == [HOST]
        assert kwargs.get("allow_missing_worker", False) == (activity_since is None)
        if activity_since is not None:
            contacted.append(activity_since)
        status = "worker_missing" if activity_since is None else "success"
        decisions[HOST] = {"taskcluster": {"identity": IDENTITY, "latest_lookup_status": status}}
        return hosts

    def remote(host, program, mode_arg, grace, signature):
        assert host == HOST
        compile(program, "<remote-probe>", "exec")
        if mode_arg == "reboot":
            assert signature == SIGNATURE and grace == 900
            assert state["hosts"][HOST]["terminal_autostart_reboot_boot_id"] == BOOT
            requests.append(signature)
            return subprocess.CompletedProcess([], 0)
        if mode_arg == "verify":
            assert signature == SIGNATURE
            report = {} if mode == "recurs" else {"boot_id": NEW_BOOT, "worker_ready_us": 105_000_000}
        else:
            assert mode_arg == "detect" and signature is None
            report = recurrent if mode == "recurs" and requests else EVIDENCE
        return subprocess.CompletedProcess([], 0, json.dumps(report))

    monkeypatch.setattr(medic, "RESULTS_BASE", tmp_path)
    monkeypatch.setattr(medic, "load_state", lambda: state)
    monkeypatch.setattr(medic, "save_state", lambda *_: None)
    monkeypatch.setattr(medic, "_fleetroll_command", lambda *a: json.dumps({HOST: audit}))
    monkeypatch.setattr(medic, "_configured_linux_moonshot_hosts", lambda: {HOST})
    monkeypatch.setattr(medic, "historical_identity_problem", lambda *a, **kw: None)
    monkeypatch.setattr(medic, "eligible_auto_hosts", eligible)
    monkeypatch.setattr(medic, "diagnose_worker", lambda *a, **kw: {"worker_state": "absent"})
    monkeypatch.setattr(medic, "gdm_probe_evidence", lambda *a: {})
    monkeypatch.setattr(medic, "check_fleet_reset_circuit_breaker", lambda *a: (True, [HOST], ""))
    monkeypatch.setattr(medic, "check_fleetroll_data_freshness", lambda *a: True)
    monkeypatch.setattr(medic, "fleetroll_worker_snapshot", lambda *a, **kw: {HOST: audit})
    monkeypatch.setattr(medic, "run_worker_recovery_probe", remote)
    monkeypatch.setattr(medic, "SSH_REBOOT_WAIT_SECONDS", 0 if mode == "recurs" else 180)

    def collect_diagnostics(host, label, path, state_arg, *, boot):
        assert (host, label, boot) == (HOST, "ms069", 0)
        path.touch()
        return True

    monkeypatch.setattr(medic, "collect_diagnostics", collect_diagnostics)
    assert medic.report_worker_diagnoses(args, 900) == (mode != "recurs")
    path, = tmp_path.glob("*/*-worker-diagnosis.json")
    entry, = json.loads(path.read_text())["results"]
    assert entry["diagnosis"]["worker_state"] == "terminal_autostart_timeout"
    assert entry["diagnosis"]["terminal_autostart"] == EVIDENCE
    assert requests == ([SIGNATURE] if mode in ("confirmed", "recurs") else [])
    if mode == "confirmed":
        assert entry["recovery"]["outcome"] == "recovered" and len(contacted) == 1
    elif mode == "recurs":
        assert entry["recovery"]["post_reboot_timeout"] == recurrent
        assert "timed out again" in entry["recovery"]["reason"]
        assert medic.report_worker_diagnoses(args, 900)
        assert requests == [SIGNATURE]
    else:
        assert "recovery" not in entry
