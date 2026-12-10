"""Automatic resets require exact override-pool evidence, even after SSH fails."""

import contextlib
import datetime
import io
import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import moonshot_medic as mm

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 11, 5, 12, tzinfo=UTC)
STARTED = NOW - datetime.timedelta(seconds=5)
HOST = mm.worker_fqdn("ms017")
IDENTITY = {
    "provisioner": "releng-hardware",
    "worker_type": "gecko-t-linux-talos-2404-tc-v115",
    "worker_group": "mdc1",
    "worker_id": "t-linux64-ms-017",
}


def stamp(*, hours=0, seconds=0):
    return (NOW - datetime.timedelta(hours=hours, seconds=seconds)).isoformat()


@pytest.fixture
def evidence():
    provenance = {
        "identity": dict(IDENTITY), "observation_ts": stamp(hours=8),
        "source": "host_configuration", "override_present": True,
        "configured_worker_type": {
            "provisioner": IDENTITY["provisioner"], "worker_type": IDENTITY["worker_type"],
            "status": "resolved", "source": "override", "application_status": "applied",
            "override_sha256": "test_override_sha",
        },
    }
    return {
        "host": HOST, "ok": False, "ts": stamp(seconds=30),
        "worker_evidence_schema_version": 3,
        "configured_worker_type": {"status": "unresolved", "reason": "host_audit_failed"},
        "observed_worker_identity": {"status": "unresolved"},
        "historical_worker_identity": {
            **IDENTITY, "status": "present", "observation_ts": stamp(hours=8),
            "freshness": "stale", "collection_status": "ok", "source": "host_configuration",
            "contradiction_status": "none_known", "reasons": [], "provenance": provenance,
        },
        "taskcluster": {
            "identity": dict(IDENTITY), "observation_ts": stamp(seconds=4),
            "last_date_active": stamp(hours=5), "record_status": "stored_success",
            "latest_lookup_status": "success", "freshness": "fresh",
            "historical_identity_match": "match", "historical_baseline_match": "match",
            "historical_baseline": deepcopy(provenance),
            "record": {**IDENTITY, "task_state": "completed"},
            "latest_lookup": {
                "identity": dict(IDENTITY), "status": "success",
                "started_ts": STARTED.isoformat(), "ts": stamp(seconds=1),
                "resolution_source": "historical_worker_identity",
                "successful_observation_ts": stamp(seconds=4), "freshness": "fresh",
                "historical_identity_match": "match", "historical_baseline_match": "match",
                "historical_baseline": deepcopy(provenance),
            },
        },
    }


def problem(record, **kwargs):
    return mm.automatic_recovery_problem(
        record, now=NOW, lookup_started=STARTED,
        freshness_seconds=900, max_identity_age_hours=168, **kwargs,
    )


def test_unreachable_override_worker_with_confirmed_inactivity_is_eligible(evidence):
    assert problem(evidence) is None


@pytest.mark.parametrize("activity,reason", [
    (stamp(seconds=10), "last Taskcluster activity was 0:00:05 before lookup start "
                        "(requires >4:00:00 of inactivity)"),
    (stamp(hours=4, seconds=5), "last Taskcluster activity was 4:00:00 before lookup start "
                               "(requires >4:00:00 of inactivity)"),
    (stamp(seconds=4), "Taskcluster activity timestamp is 0:00:01 after lookup start"),
    (stamp(hours=-1), "Taskcluster activity timestamp is 1:00:05 after lookup start"),
    (None, "invalid or missing Taskcluster timestamp"),
    ("invalid", "invalid or missing Taskcluster timestamp"),
    ("2026-11-05T01:00:00", "invalid or missing Taskcluster timestamp"),
])
def test_active_or_unknown_override_worker_is_never_eligible(evidence, activity, reason):
    evidence["taskcluster"]["last_date_active"] = activity
    assert problem(evidence) == reason


@pytest.mark.parametrize("state", ["running", "pending"])
def test_active_task_blocks_reset_even_with_old_last_active(evidence, state):
    evidence["taskcluster"]["record"]["task_state"] = state
    assert "active Taskcluster task" in problem(evidence)


@pytest.mark.parametrize("record_status", ["stored_success", "missing"])
def test_check_1_reports_fresh_missing_worker_as_deferred(evidence, record_status):
    tc = evidence["taskcluster"]
    tc["record_status"] = record_status
    if record_status == "missing":
        tc["record"] = None
    tc["latest_lookup_status"] = "worker_missing"
    attempt = tc["latest_lookup"]
    attempt.update(status="worker_missing", successful_observation_ts=None)
    reason = "worker missing from last known Taskcluster pool"
    assert problem(evidence) == reason
    assert problem(
        evidence, allow_missing_worker=True, activity_since=STARTED,
    ) == reason
    attempt["started_ts"] = stamp(seconds=60)
    assert "stale" in problem(evidence)
    attempt["started_ts"] = STARTED.isoformat()
    attempt["identity"]["worker_type"] = "wrong-pool"
    assert "does not match" in problem(evidence)


def test_gdm_path_accepts_only_a_fresh_exact_missing_worker_lookup(evidence):
    tc = evidence["taskcluster"]
    tc["latest_lookup_status"] = "worker_missing"
    attempt = tc["latest_lookup"]
    attempt.update(status="worker_missing", successful_observation_ts=None)
    options = {"allow_recent_identity": True, "allow_missing_worker": True}
    assert problem(evidence, allow_recent_identity=True)
    assert problem(evidence, **options) is None
    tc["record"]["task_state"] = "running"
    assert "not known to be finished" in problem(evidence, **options)
    tc["record"]["task_state"] = "completed"
    attempt["started_ts"] = (STARTED - datetime.timedelta(minutes=1)).isoformat()
    assert "stale" in problem(evidence, **options)
    attempt["started_ts"] = STARTED.isoformat()
    attempt["identity"]["worker_type"] = "wrong-pool"
    assert "does not match" in problem(evidence, **options)


def set_missing_worker(evidence, monkeypatch):
    task_id = "eXm-s-jlQ42Eg9mQ2iG-mQ"
    tc = evidence["taskcluster"]
    tc["observation_ts"] = stamp(hours=5)
    tc["latest_lookup_status"] = "worker_missing"
    tc["latest_lookup"].update(status="worker_missing", successful_observation_ts=None)
    tc["record"].update(task_id=task_id, task_run_id=0, task_state="running")
    run = {
        "runId": 0, "state": "completed", "started": stamp(hours=6), "resolved": stamp(hours=4, seconds=1),
        "workerGroup": IDENTITY["worker_group"], "workerId": IDENTITY["worker_id"],
    }
    status = {"taskId": task_id, "taskQueueId": f"{IDENTITY['provisioner']}/{IDENTITY['worker_type']}", "runs": [run]}
    monkeypatch.setattr(mm, "urlopen", lambda url, timeout: io.BytesIO(json.dumps({"status": status}).encode()))
    return run


@pytest.mark.parametrize("change", ["none", "wrong_worker", "still_running", "recent_activity", "queue_error"])
def test_check_1_confirms_missing_workers_last_run(evidence, monkeypatch, change):
    run = set_missing_worker(evidence, monkeypatch)
    if change == "wrong_worker":
        run["workerId"] = "another-worker"
    elif change == "still_running":
        run["state"] = "running"
    elif change == "recent_activity":
        evidence["taskcluster"].update(observation_ts=stamp(hours=3), last_date_active=stamp(hours=3))
    elif change == "queue_error":
        def unavailable(*args, **kwargs):
            raise TimeoutError
        monkeypatch.setattr(mm, "urlopen", unavailable)
    assert (problem(evidence, check_1=True) is None) == (change == "none")


def test_check_1_rechecks_note_after_gather(evidence, fleetroll, monkeypatch):
    command = mm._fleetroll_command

    def noted_after_gather(*args, **kwargs):
        if args[-2:] == ("--filter", "note=") and any(call[:2] == ("gather", "tc") for call in fleetroll):
            return "{}"
        return command(*args, **kwargs)

    monkeypatch.setattr(mm, "_fleetroll_command", noted_after_gather)
    decisions = {}
    assert mm.eligible_auto_hosts(
        [HOST], freshness_seconds=900, max_identity_age_hours=168, check_1=True, decisions=decisions,
    ) == []
    assert decisions[HOST]["reason"] == "host no longer matches the Fleetroll unnoted filter"


def test_gdm_verification_requires_new_activity_on_the_pinned_identity(evidence):
    options = {"allow_recent_identity": True, "activity_since": NOW - datetime.timedelta(seconds=30)}
    assert "no fresh Taskcluster activity" in problem(evidence, **options)
    evidence["taskcluster"]["last_date_active"] = stamp(seconds=5)
    assert problem(evidence, **options) is None
    evidence["taskcluster"]["identity"]["worker_type"] = "wrong-pool"
    assert "different identity" in problem(evidence, **options)


@pytest.mark.parametrize("status", ["identity_unresolved", "pool_query_failed", "worker_missing",
                                   "worker_ambiguous", "task_lookup_failed", "unknown"])
def test_failed_lookup_cannot_reuse_retained_success(evidence, status):
    evidence["taskcluster"]["latest_lookup"]["status"] = status
    assert problem(evidence)


@pytest.mark.parametrize("target", ["taskcluster", "latest_lookup"])
@pytest.mark.parametrize("field", list(IDENTITY))
def test_every_identity_component_must_match(evidence, target, field):
    obj = evidence["taskcluster"]
    if target == "latest_lookup":
        obj = obj[target]
    obj["identity"][field] = "old-default-pool-or-other-worker"
    assert "different identity" in problem(evidence)


@pytest.mark.parametrize("path,value", [
    (("worker_evidence_schema_version",), 2),
    (("historical_worker_identity",), None),
    (("historical_worker_identity", "contradiction_status"), "uncertain"),
    (("historical_worker_identity", "contradiction_status"), "contradicted"),
    (("historical_worker_identity", "worker_group"), None),
    (("historical_worker_identity", "collection_status"), "invalid"),
    (("historical_worker_identity", "provenance"), None),
    (("historical_worker_identity", "reasons"), [{"code": "override_change_unverified"}]),
    (("taskcluster",), []),
    (("taskcluster", "record_status"), "missing"),
    (("taskcluster", "latest_lookup"), None),
    (("taskcluster", "historical_baseline_match"), "mismatch"),
    (("taskcluster", "historical_baseline", "observation_ts"), stamp(hours=9)),
    (("taskcluster", "latest_lookup", "historical_baseline_match"), "unknown"),
    (("taskcluster", "latest_lookup", "historical_baseline", "observation_ts"), stamp(hours=9)),
    (("taskcluster", "latest_lookup", "resolution_source"), "legacy_role"),
    (("taskcluster", "latest_lookup", "successful_observation_ts"), stamp(hours=1)),
    (("taskcluster", "latest_lookup", "started_ts"), stamp(hours=1)),
    (("taskcluster", "latest_lookup", "ts"), stamp(hours=-1)),
    (("taskcluster", "record"), None),
])
def test_incomplete_or_mismatched_evidence_fails_closed(evidence, path, value):
    obj = evidence
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value
    assert problem(evidence)


@pytest.mark.parametrize("reasons,expected", [
    ([{"code": "override_application_unconfirmed"}, {"code": "override_change_unverified"}],
     "Puppet has not confirmed the worker configuration · override change remains unverified"),
    ([{"code": "unrecognized_reason"}], "could not verify historical worker identity"),
])
def test_historical_worker_identity_deferral_explains_fleetroll_evidence(evidence, reasons, expected):
    evidence["historical_worker_identity"].update(contradiction_status="contradicted", reasons=reasons)
    assert problem(evidence) == expected


@pytest.mark.parametrize("age,eligible", [(3, False), (8, True), (168, True), (169, False), (-1, False)])
def test_baseline_age_policy_does_not_require_fresh_ssh(evidence, age, eligible):
    baseline = evidence["historical_worker_identity"]
    baseline["observation_ts"] = stamp(hours=age)
    baseline["provenance"]["observation_ts"] = stamp(hours=age)
    for obj in (evidence["taskcluster"], evidence["taskcluster"]["latest_lookup"]):
        obj["historical_baseline"] = deepcopy(baseline["provenance"])
    assert (problem(evidence) is None) is eligible


def test_diagnosis_accepts_fresh_identity_without_relaxing_recovery(evidence):
    baseline = evidence["historical_worker_identity"]
    baseline["observation_ts"] = stamp(seconds=30)
    baseline["provenance"]["observation_ts"] = stamp(seconds=30)
    for obj in (evidence["taskcluster"], evidence["taskcluster"]["latest_lookup"]):
        obj["historical_baseline"] = deepcopy(baseline["provenance"])
    assert "within the last four hours" in problem(evidence)
    assert problem(evidence, allow_recent_identity=True) is None
    evidence["taskcluster"]["record"]["task_state"] = "running"
    assert "active Taskcluster task" in problem(evidence, allow_recent_identity=True)


def test_slow_query_does_not_make_recent_activity_look_old(evidence):
    # The lookup is fresh at the 15-minute default, but has crossed four hours
    # since last activity only while the query was in flight.
    tc = evidence["taskcluster"]
    tc["latest_lookup"]["started_ts"] = stamp(seconds=600)
    tc["observation_ts"] = stamp(seconds=600)
    tc["latest_lookup"]["successful_observation_ts"] = tc["observation_ts"]
    tc["last_date_active"] = stamp(hours=4, seconds=300)
    assert mm.automatic_recovery_problem(
        evidence, now=NOW, lookup_started=NOW - datetime.timedelta(seconds=600),
        freshness_seconds=900, max_identity_age_hours=168,
    )


@pytest.fixture
def fleetroll(monkeypatch, evidence):
    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(mm.datetime, "datetime", Clock)
    # A real command's source timestamps are at or after the requested start.
    tc = evidence["taskcluster"]
    tc["observation_ts"] = NOW.isoformat()
    tc["latest_lookup"].update(started_ts=NOW.isoformat(), ts=NOW.isoformat(),
                               successful_observation_ts=NOW.isoformat())
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("gather", "tc"):
            assert args[3] == "--use-historical-identity"
            assert Path(args[2]).read_text().splitlines() == [HOST]
            return "gathered"
        assert args[:2] == ("host", "monitor")
        if "--hostname-only" in args:
            return "\n".join(mm.worker_fqdn(f"ms{n:03d}") for n in range(31, 43))
        assert "--json" in args
        if "--filter" in args and args[-1] != "note=":
            return "{}"  # No reachable workers qualify for the read-only diagnosis scan.
        return json.dumps({HOST: evidence})

    monkeypatch.setattr(mm, "_fleetroll_command", command)
    return calls


@pytest.mark.parametrize("active", [False, True])
def test_batch_queries_exact_identity_then_checks_activity(evidence, fleetroll, active):
    if active:
        evidence["taskcluster"]["last_date_active"] = stamp(seconds=10)
    assert mm.eligible_auto_hosts(
        [HOST], freshness_seconds=900, max_identity_age_hours=168,
    ) == ([] if active else [HOST])
    assert [cmd[:2] for cmd in fleetroll] == [("host", "monitor"), ("gather", "tc"), ("host", "monitor")]


def test_check_2_activity_threshold_keeps_check_1_at_four_hours(evidence, fleetroll):
    tc = evidence["taskcluster"]
    tc["last_date_active"] = stamp(hours=2)
    options = {"freshness_seconds": 900, "max_identity_age_hours": 168}
    check_2 = {**options, "min_inactivity_seconds": mm.CHECK_2_INACTIVITY_SECONDS, "allow_recent_identity": True}
    decisions = {}

    assert mm.eligible_auto_hosts([HOST], **options, decisions=decisions) == []
    assert "requires >4:00:00" in decisions[HOST]["reason"]
    assert mm.eligible_auto_hosts([HOST], **check_2) == [HOST]

    tc["last_date_active"] = stamp(hours=1)
    assert mm.eligible_auto_hosts([HOST], **check_2, decisions=decisions) == []
    assert "requires >1:00:00" in decisions[HOST]["reason"]

    tc["last_date_active"] = stamp(hours=2)
    tc["record"]["task_state"] = "running"
    assert mm.eligible_auto_hosts([HOST], **check_2, decisions=decisions) == []
    assert decisions[HOST]["reason"] == "worker has an active Taskcluster task"


def test_check_1_keeps_only_ssh_connection_timeouts(monkeypatch):
    responding, timed_out, refused, unknown = [mm.worker_fqdn(f"ms{n:03d}") for n in range(25, 29)]
    errors = {timed_out: TimeoutError(), refused: ConnectionRefusedError(), unknown: OSError()}

    def connect(address, *, timeout):
        host, port = address
        assert port == 22 and timeout == 5
        if host in errors:
            raise errors[host]
        return contextlib.nullcontext()

    monkeypatch.setattr(mm.socket, "create_connection", connect)
    assert mm.unreachable_recovery_hosts([responding, timed_out, refused, unknown]) == [timed_out]


@pytest.mark.parametrize("task_state,allowed", [("completed", True), (None, False), ("other", False)])
def test_diagnosis_records_refreshed_tc_evidence_and_unknown_tasks(evidence, fleetroll, task_state, allowed):
    evidence["taskcluster"]["record"].update(task_id="test-task", task_state=task_state)
    decisions = {}
    result = mm.eligible_auto_hosts(
        [HOST], freshness_seconds=900, max_identity_age_hours=168,
        allow_recent_identity=True, decisions=decisions,
    )
    assert result == ([HOST] if allowed else [])
    assert decisions[HOST]["taskcluster"]["identity"] == IDENTITY
    if not allowed:
        assert "unknown" in decisions[HOST]["reason"]


def test_diagnosis_reports_malformed_tc_instead_of_crashing(evidence, fleetroll):
    evidence["taskcluster"] = None
    decisions = {}
    assert mm.eligible_auto_hosts(
        [HOST], freshness_seconds=900, max_identity_age_hours=168,
        allow_recent_identity=True, decisions=decisions,
    ) == []
    assert decisions[HOST]["reason"] == "no successful Taskcluster observation"


def test_contradicted_baseline_is_not_queried(evidence, fleetroll):
    evidence["historical_worker_identity"]["contradiction_status"] = "contradicted"
    assert mm.eligible_auto_hosts([HOST], freshness_seconds=900, max_identity_age_hours=168) == []
    assert len(fleetroll) == 1


@pytest.mark.parametrize("error", [OSError("unavailable"), ValueError("invalid JSON"),
                                   mm.subprocess.CalledProcessError(1, "fleetroll"),
                                   mm.subprocess.TimeoutExpired("fleetroll", 300)])
def test_cli_errors_never_authorize_recovery(monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(mm, "_fleetroll_command", fail)
    assert mm.eligible_auto_hosts([HOST], freshness_seconds=900, max_identity_age_hours=168) == []


def test_override_changes_during_lookup_block_recovery(evidence, fleetroll, monkeypatch):
    original = mm._fleetroll_command

    def command(*args, **kwargs):
        output = original(*args, **kwargs)
        if args[:2] == ("gather", "tc"):
            evidence["historical_worker_identity"]["contradiction_status"] = "contradicted"
        return output

    monkeypatch.setattr(mm, "_fleetroll_command", command)
    assert mm.eligible_auto_hosts([HOST], freshness_seconds=900, max_identity_age_hours=168) == []


@pytest.mark.parametrize("failed_status", ["worker_missing", "pool_query_failed", "task_lookup_failed"])
def test_incomplete_gather_keeps_only_successful_hosts(evidence, fleetroll, monkeypatch, failed_status):
    other_host = mm.worker_fqdn("ms018")
    failed = deepcopy(evidence)
    failed["host"] = other_host
    other_identity = {**IDENTITY, "worker_id": "t-linux64-ms-018"}
    baseline = failed["historical_worker_identity"]
    baseline.update(other_identity)
    baseline["provenance"]["identity"] = other_identity
    for obj in (failed["taskcluster"], failed["taskcluster"]["latest_lookup"]):
        obj["identity"] = other_identity
        obj["historical_baseline"] = deepcopy(baseline["provenance"])
    failed["taskcluster"]["latest_lookup"].update(status=failed_status, successful_observation_ts=None)
    failed["taskcluster"]["latest_lookup_status"] = failed_status
    calls = []

    def command(*args, **kwargs):
        calls.append(args[:2])
        if args[:2] == ("gather", "tc"):
            assert Path(args[2]).read_text().splitlines() == [HOST, other_host]
            raise mm.subprocess.CalledProcessError(2, "fleetroll", stderr="collection incomplete")
        return json.dumps({HOST: evidence, other_host: failed})

    monkeypatch.setattr(mm, "_fleetroll_command", command)
    decisions = {}
    assert mm.eligible_auto_hosts(
        [HOST, other_host], freshness_seconds=900, max_identity_age_hours=168,
        decisions=decisions,
    ) == [HOST]
    expected = (
        "worker missing from last known Taskcluster pool" if failed_status == "worker_missing"
        else "latest Taskcluster lookup did not succeed for the historical identity"
    )
    assert decisions[other_host]["reason"] == expected
    assert calls == [("host", "monitor"), ("gather", "tc"), ("host", "monitor")]


@pytest.mark.parametrize("returncode,stale,allowed", [(2, False, True), (2, True, False), (1, False, False)])
def test_gather_exit_alone_never_authorizes_recovery(
    evidence, fleetroll, monkeypatch, returncode, stale, allowed,
):
    original = mm._fleetroll_command
    if stale:
        evidence["taskcluster"]["latest_lookup"]["started_ts"] = stamp(hours=1)

    def command(*args, **kwargs):
        if args[:2] == ("gather", "tc"):
            raise mm.subprocess.CalledProcessError(returncode, "fleetroll")
        return original(*args, **kwargs)

    monkeypatch.setattr(mm, "_fleetroll_command", command)
    assert mm.eligible_auto_hosts(
        [HOST], freshness_seconds=900, max_identity_age_hours=168,
    ) == ([HOST] if allowed else [])


@pytest.mark.parametrize("returncode,stderr,warning,message", [
    (2, "", True, "no error summary"),
    (2, "Usage: invalid gather option", True, "invalid gather option"),
    (1, "Taskcluster collection incomplete", True, "Taskcluster collection incomplete"),
    (2, "ERROR: Taskcluster collection incomplete: 1 host(s) not collected, "
        "0 pool API error(s), 0 task status error(s); gather-tc -v for details", False,
        "Taskcluster collection incomplete for 1 host. Checking fresh per-host evidence."),
    (2, "ERROR: Taskcluster collection incomplete: 1 host(s) not collected, "
        "1 pool API error(s), 0 task status error(s); gather-tc -v for details", True, "1 pool API error"),
    (2, "ERROR: Taskcluster collection incomplete: 1 host(s) not collected, "
        "0 pool API error(s), 1 task status error(s); gather-tc -v for details", True, "1 task status error"),
])
def test_fleetroll_gather_logs_collection_shortfall_once_at_the_right_severity(
    monkeypatch, capsys, returncode, stderr, warning, message,
):
    def fail(*args, **kwargs):
        raise mm.subprocess.CalledProcessError(returncode, "fleetroll", stderr=stderr)

    monkeypatch.setattr(mm.subprocess, "run", fail)
    with pytest.raises(mm.subprocess.CalledProcessError):
        mm._fleetroll_command("gather", "tc", "hosts.list")
    output = capsys.readouterr()
    line, = (output.out + output.err).splitlines()
    assert message in line
    assert ("[WARN]" in line) == warning


@pytest.mark.parametrize("payload", ["null", "[]", "bad", json.dumps({HOST: None}),
                                     json.dumps({HOST: {"host": HOST, "worker_evidence_schema_version": 2}}),
                                     json.dumps({"ms017": {}})])
def test_snapshot_rejects_invalid_contract(monkeypatch, payload):
    monkeypatch.setattr(mm, "_fleetroll_command", lambda *a, **kw: payload)
    with pytest.raises(ValueError):
        mm.fleetroll_worker_snapshot("hosts.list")


@pytest.mark.parametrize("preview,active,missing_identity,no_reset", [
    (True, True, False, False), (False, True, False, False),
    (False, False, False, False), (False, False, True, False),
    (True, False, False, False), (True, False, False, True),
])
@pytest.mark.parametrize("missing_worker", [False, True])
def test_auto_main_gates_actions_with_override_evidence(
    monkeypatch, tmp_path, evidence, fleetroll, capsys, preview, active, missing_identity, no_reset, missing_worker,
):
    args = ["moonshot_medic.py", "--auto", "--once", "--no-voice", "--max-fleet-reset-pct", "100"]
    if not preview:
        args.append("--confirm")
    if no_reset:
        args.append("--no-reset")
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(mm, "RESULTS_BASE", tmp_path)
    monkeypatch.setattr(mm, "FLEETROLL_DIR", tmp_path)
    recovery_filter = "host~t-linux64-ms tc_act>5h data>4h note= sort:host:asc"
    monkeypatch.setattr(mm, "recovery_candidate_filter", lambda: recovery_filter)
    monkeypatch.setattr(mm, "load_state", lambda: {"hosts": {}})
    monkeypatch.setattr(mm, "_configured_linux_moonshot_hosts", lambda: {HOST})
    monkeypatch.setattr(mm, "check_fleetroll_data_freshness", lambda *a: True)
    monkeypatch.setattr(mm, "unreachable_recovery_hosts", lambda hosts: hosts)
    monkeypatch.setattr(mm, "recently_processed", lambda *a: False)
    monkeypatch.setattr(mm.time, "sleep", lambda *a: None)
    announcements = []
    monkeypatch.setattr(mm, "say", announcements.append)
    for name in ("update_overview_html", "update_overview_md", "save_state"):
        monkeypatch.setattr(mm, name, lambda *a: None)
    actions = []
    def reset(batch, state, *, authorize_reset=None):
        assert authorize_reset is not None
        batch = authorize_reset(batch)
        actions.extend(batch)
        return batch, []

    monkeypatch.setattr(mm, "reset_batch", reset)
    monkeypatch.setattr(mm, "remediate_clock_skew", lambda *a: None)
    monkeypatch.setattr(mm, "collect_diagnostics", lambda *a: True)
    if missing_worker:
        set_missing_worker(evidence, monkeypatch)
    if active:
        evidence["taskcluster"]["last_date_active"] = stamp(seconds=10)
    if missing_identity:
        evidence.pop("historical_worker_identity")
    with pytest.raises(SystemExit) as exc:
        mm.main()
    assert exc.value.code == (1 if preview else 0)
    eligible = not active and not missing_identity
    assert actions == ([HOST] if not preview and eligible else [])
    output = capsys.readouterr().out
    check_1 = f"Unreachable host recovery: {'1 host' if eligible else '0 hosts'} eligible"
    check_2 = ("Worker health & diagnosis: 12 unnoted Moonshots with HEALTHY=N "
               "and Taskcluster activity older than 1h")
    assert output.index(check_1) < output.index(check_2) < output.index("Worker diagnosis:")
    log_path, = tmp_path.rglob("run.log")
    transcript = log_path.read_text()
    assert transcript.index("Scan started at") < transcript.index(check_1) < transcript.index(check_2)
    assert transcript.index(check_2) < transcript.index("Worker diagnosis:") < transcript.index("Scan ended at")
    if not eligible:
        assert f"Unreachable host recovery | {mm.short_label(HOST)} | Recovery | deferred |" in transcript
    assert f"Fleetroll candidate filter: {recovery_filter}" in output
    assert "Fleetroll filter: host~t-linux64-ms healthy=n tc_act>1h note= sort:host:asc" in output
    assert all(f"ms{n:03d}" in output for n in range(31, 43))
    if preview and eligible:
        if no_reset:
            assert "Action: Would check clocks, repair skew if needed, and collect diagnostics." in output
            assert "reset via iLO" not in output
        else:
            assert "Action: Would reset via iLO, then check clocks and collect diagnostics once SSH returns." in output
    else:
        assert "Action:" not in output
    if not preview:
        if eligible:
            assert "Hosts to process: 1 host(s)" in output
            assert "Starting run. 1 host detected." in announcements
        else:
            assert "Unreachable host recovery: 0 hosts eligible" in output
            assert "Hosts to process:" not in output
            assert "Unreachable host recovery recovery started at" not in output
            assert "Unreachable host recovery recovery complete:" not in output
            assert not any(message.startswith("Starting run.") for message in announcements)
            assert not any(message.startswith("All 0 hosts succeeded.") for message in announcements)
    check = [("host", "monitor"), ("gather", "tc"), ("host", "monitor")]
    expected = [("host", "monitor")]
    expected += [("host", "monitor")] if missing_identity else check
    health_check_index = len(expected)
    expected.append(("host", "monitor"))
    if not preview and eligible:
        expected += check * 2  # Per-batch and immediately before reset.
    assert fleetroll[health_check_index] == (
        "host", "monitor", "configs/host-lists/linux/all.list", "--once", "--hostname-only",
        "--filter", "host~t-linux64-ms healthy=n tc_act>1h note= sort:host:asc",
    )
    assert [cmd[:2] for cmd in fleetroll[:-1]] == expected
    assert fleetroll[-1][-2:] == ("--filter", mm.UNHEALTHY_MOONSHOTS_FILTER)


@pytest.mark.parametrize("active", [True, False])
def test_auto_reset_rechecks_eligibility_without_ssh_clock_probe(evidence, fleetroll, monkeypatch, active):
    if active:
        evidence["taskcluster"]["last_date_active"] = stamp(seconds=10)
    monkeypatch.setattr(mm, "remediate_clock_skew", lambda *a: pytest.fail("unexpected clock probe"))
    resets = []

    def recover(hosts, state, authorize_reset):
        resets.extend(hosts)
        return set(hosts), []

    monkeypatch.setattr(mm, "recover_ilo_batch", recover)
    state = {"hosts": {}}
    assert mm.reset_batch(
        [HOST], state, authorize_reset=lambda hosts: mm.eligible_auto_hosts(
            hosts, freshness_seconds=900, max_identity_age_hours=168,
        ),
    ) == (([] if active else [HOST]), [])
    assert resets == ([] if active else [HOST])
    assert state == {"hosts": {}}

