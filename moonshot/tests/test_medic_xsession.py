import argparse
import datetime
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

import moonshot_medic as medic
import moonshot_medic_tui as tui
import moonshot_xsession_probe as probe

HOST = medic.worker_fqdn("ms093")
BOOT = "0435fa5b-a1f4-4ce2-8ad6-468f5ca5675d"
NEW_BOOT = "13eaf17b-2a88-45b8-83c4-4201ddc4dfee"
SIGNATURE = {"boot_id": BOOT, "session_start_us": 23435504, "session_exit_us": 116118802,
             "sharing_timeout_us": 116113077, "sharing_failure_us": 116113277}
IDENTITY = {"provisioner": "releng-hardware", "worker_type": "gecko-t-linux-talos-1804",
            "worker_group": "mdc1", "worker_id": "t-linux64-ms-093"}


@pytest.mark.parametrize("condition", ["match", "stale", "different_pid", "worker_journal", "launcher", "hold", "puppet"])
def test_detector_correlates_sharing_messages_with_the_failed_session(monkeypatch, condition):
    current = {"boot_id": BOOT, "uptime_seconds": 2000, "processes": [], "unverified_pids": [],
               "operator_hold": condition == "hold"}
    monkeypatch.setattr(probe, "Path", lambda _: SimpleNamespace(read_text=lambda: 'ID=ubuntu\nVERSION_ID="18.04"'))
    monkeypatch.setattr(probe.os.path, "lexists", lambda _: False)
    monkeypatch.setattr(probe.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=1000))
    monkeypatch.setattr(probe, "worker_launcher_present", lambda: condition == "launcher")
    monkeypatch.setattr(probe, "puppet_finished", lambda: condition != "puppet")
    monkeypatch.setattr(probe, "failed_session", lambda: (SIGNATURE["session_start_us"], SIGNATURE["session_exit_us"]))
    monkeypatch.setattr(probe, "service_properties", lambda *a: {"ActiveState": "active"})

    def journal(*filters, limit=128):
        if filters == probe.WORKER_TAGS:
            assert limit == 1
            return [{}] if condition == "worker_journal" else []
        assert filters == ("_COMM=gnome-session-b", "_UID=1000")
        return [
            {"_PID": "884", "__MONOTONIC_TIMESTAMP": 1 if condition == "stale" else SIGNATURE["sharing_timeout_us"],
             "MESSAGE": f"WARNING: Application '{probe.SHARING_COMPONENT}' failed to register before timeout"},
            {"_PID": "885" if condition == "different_pid" else "884",
             "__MONOTONIC_TIMESTAMP": SIGNATURE["sharing_failure_us"],
             "MESSAGE": f"Unrecoverable failure in required component {probe.SHARING_COMPONENT}"},
        ]

    monkeypatch.setattr(probe, "journal_entries", journal)
    assert probe.detect(lambda: current, 900) == (SIGNATURE if condition == "match" else {})


@pytest.mark.parametrize("worker_appeared", [False, True])
def test_reboot_rechecks_worker_absence_and_reserves_one_attempt(monkeypatch, tmp_path, worker_appeared):
    monkeypatch.setattr(sys, "argv", ["probe", "reboot", "900", json.dumps(SIGNATURE)])
    monkeypatch.setattr(probe, "detect", lambda *a: SIGNATURE)
    monkeypatch.setattr(probe, "still_idle", lambda _: not worker_appeared)
    monkeypatch.setattr(probe, "puppet_finished", lambda: True)
    monkeypatch.setattr(probe, "failed_session", lambda: (SIGNATURE["session_start_us"], SIGNATURE["session_exit_us"]))
    monkeypatch.setattr(probe, "REBOOT_MARKER", tmp_path / "attempted")
    commands = []
    monkeypatch.setattr(probe, "read_command", lambda *args: commands.append(args))

    def collect():
        return {"boot_id": BOOT}

    assert probe.main(collect) == (3 if worker_appeared else 0)
    assert probe.main(collect) == 3
    assert commands == ([] if worker_appeared else [("systemctl", "--no-block", "reboot")])


@pytest.mark.parametrize("condition", ["ready", "old_boot", "failed_session", "puppet", "zombie", "no_ready_event"])
def test_verify_requires_ready_worker_and_desktop_on_a_new_boot(monkeypatch, condition):
    current = {"boot_id": BOOT if condition == "old_boot" else NEW_BOOT,
               "unverified_pids": [], "processes": [{"state": "Z" if condition == "zombie" else "S"}]}
    monkeypatch.setattr(probe, "service_properties",
                        lambda *a: {"ActiveState": "failed" if condition == "failed_session" else "active"})
    monkeypatch.setattr(probe, "puppet_finished", lambda: condition != "puppet")
    monkeypatch.setattr(probe, "journal_entries", lambda *a: [] if condition == "no_ready_event" else [
        {"MESSAGE": 'worker event: {"eventType": "workerReady"}', "__MONOTONIC_TIMESTAMP": "120000000"},
    ])
    expected = {"boot_id": NEW_BOOT, "worker_ready_us": 120000000} if condition == "ready" else {}
    assert probe.verify(lambda: current, BOOT) == expected


@pytest.mark.parametrize("confirm,no_reset,acts", [(False, False, False), (True, True, False), (True, False, True)])
def test_check_2_handles_missing_worker_and_requires_fresh_contact(monkeypatch, tmp_path, confirm, no_reset, acts):
    args = argparse.Namespace(confirm=confirm, no_reset=no_reset, diagnose_workers=False, startup_grace_minutes=15,
                              diagnosis_limit=10, max_identity_age_hours=168, freshness_min_pct=65,
                              max_fleet_reset_pct=20)
    audit = {"host": HOST, "ok": True, "ts": datetime.datetime.now(datetime.UTC).isoformat()}
    tc = {"identity": IDENTITY, "latest_lookup_status": "worker_missing"}
    events = []
    state = {"hosts": {}}
    status_path = tmp_path / "status.json"

    def check_host_row(expected):
        status = json.loads(status_path.read_text())
        assert any(row.startswith(f"    ms093  {expected} · Xsession Sharing timeout")
                   for row, _ in tui.dashboard_lines(status))

    def eligible(hosts, *, decisions, allow_missing_worker=False, activity_since=None, **kwargs):
        assert allow_missing_worker == (activity_since is None)
        if events:
            phase = ("Rechecking Taskcluster before reboot" if activity_since is None
                     else "Verifying Taskcluster contact after reboot")
            check_host_row(f"In progress · {phase}")
        events.append("tc-before" if activity_since is None else "tc-after")
        decisions[HOST] = {"taskcluster": tc if activity_since is None else {"identity": IDENTITY}}
        return hosts

    def reboot(host, mode, grace, signature):
        check_host_row("In progress · Requesting SSH reboot")
        assert (host, mode, grace, signature) == (HOST, "reboot", 900, SIGNATURE)
        assert state["hosts"][HOST]["xsession_reboot_boot_id"] == BOOT
        events.append("reboot")
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(medic, "RESULTS_BASE", tmp_path)
    monkeypatch.setattr(medic, "_tui_status_path", status_path)
    monkeypatch.setattr(medic, "_tui_status", {})
    monkeypatch.setattr(medic, "load_state", lambda: state)
    monkeypatch.setattr(medic, "save_state", lambda *_: None)
    monkeypatch.setattr(medic, "_fleetroll_command", lambda *a: json.dumps({HOST: audit}))
    monkeypatch.setattr(medic, "_configured_linux_moonshot_hosts", lambda: {HOST})
    monkeypatch.setattr(medic, "historical_identity_problem", lambda *a, **kw: None)
    monkeypatch.setattr(medic, "eligible_auto_hosts", eligible)
    monkeypatch.setattr(medic, "diagnose_worker", lambda *a, **kw: {"worker_state": "absent"})
    monkeypatch.setattr(medic, "gdm_probe_evidence", lambda *a: {})
    monkeypatch.setattr(medic, "xsession_probe_evidence", lambda _, mode, *a: SIGNATURE if mode == "detect" else {
        "boot_id": NEW_BOOT, "worker_ready_us": 120000000,
    })
    monkeypatch.setattr(medic, "check_fleet_reset_circuit_breaker", lambda *a: (True, [HOST], ""))
    def check_freshness(*_):
        check_host_row("In progress · Diagnostics saved. Rechecking Fleetroll before reboot")
        return True

    monkeypatch.setattr(medic, "check_fleetroll_data_freshness", check_freshness)
    monkeypatch.setattr(medic, "fleetroll_worker_snapshot", lambda *a, **kw: {HOST: audit})
    monkeypatch.setattr(medic, "collect_diagnostics", lambda *a, **kw: True)
    monkeypatch.setattr(medic, "run_xsession_probe", reboot)

    assert medic.report_worker_diagnoses(args, 900)
    path, = tmp_path.glob("*/*-worker-diagnosis.json")
    entry, = json.loads(path.read_text())["results"]
    assert entry["diagnosis"]["worker_state"] == "xsession_sharing_timeout"
    assert events == (["tc-before", "tc-before", "reboot", "tc-after"] if acts else ["tc-before"])
    if acts:
        assert entry["recovery"]["outcome"] == "recovered"
        check_host_row("Recovered · " + entry["recovery"]["reason"])
    else:
        assert "recovery" not in entry
        if no_reset:
            check_host_row("Deferred · --no-reset requested")
        else:
            check_host_row("Preview · collect diagnostics, then reboot over SSH and verify Xsession and worker registration")
