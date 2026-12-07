# Moonshot Medic

Moonshot Medic (`bin/moonshot_medic.py`) is an automated triage tool for hung
`t-linux64-ms-*` Moonshot cartridges in Mozilla's Firefox CI fleet. It sits
at the intersection of detection, remediation, and evidence collection: when
a cartridge stops accepting work, the tool resets it via iLO, collects a
hang diagnostic report while the system is freshly rebooted, and records the
outcome in persistent state so repeat offenders can be identified and escalated.

## Role in the Flakiness Investigation

The Moonshot fleet suffers from a class of intermittent hangs where cartridges
become unresponsive to Taskcluster — jobs queue up, workers go silent, and
human operators have to intervene manually. Moonshot Medic exists to remove
that toil and, more importantly, to build a body of evidence about *which*
machines hang, *how often*, and *what state they were in when they did*.

The loop is:

1. **Detect** — [fleetroll](https://github.com/mozilla-relops/fleetroll_mvp)
   identifies hosts that haven't reported a successful task recently. Medic
   polls fleetroll on a configurable interval (default 15 min) and fetches
   the current candidates using `fleetroll host monitor` with `--once --json`
   and `--filter-file configs/filters/moonshots-hung.yaml` (worker evidence schema v3).
   A Fleetroll note excludes a host from automatic recovery. Medic reapplies
   the unnoted filter on the evidence refresh and on the pre-reset recheck.

2. **Gate** — Before acting, Medic checks Fleetroll's versioned JSON freshness
   report and requires both host observations and Taskcluster observations to
   be fresh (≥65% coverage within the loop interval). It also requires the
   expected schema and a clean failure list. Stale, malformed, or incomplete
   data means Fleetroll itself may be broken, so the run is skipped rather than
   resetting hosts that might be fine.

   Each automatic batch also requires a complete historical identity from a
   successful host configuration audit, including its actual override pool.
   The identity must be between four hours and seven days old, with no known
   contradictions or uncertainty. A failed latest SSH audit is allowed: a hung
   host cannot refresh its audit. `--max-identity-age-hours` changes the seven-day
   maximum; Fleetroll itself retains baselines without expiry.

   Medic runs `fleetroll gather tc --use-historical-identity` for the eligible hosts, then
   reads a new JSON snapshot. Both the successful TC observation and latest
   lookup are checked per host even if gather exits 2. Fleetroll uses that
   status for incomplete collection and other command errors. Medic logs a
   host shortfall with zero pool API and task status errors as informational.
   API errors and evidence that fails per-host validation still produce
   warnings. Other nonzero gather exits skip the batch. Both the observation
   and latest lookup must match all four identity fields and the exact historical provenance.
   The lookup must have started during this check, remain younger than the
   configured freshness requirement (and under one hour), and link to the retained
   successful observation. Activity must be known and more than four hours old
   at query start, with no running or pending task. For a fresh `worker_missing`
   result tied to that same historical identity, Medic uses the retained activity
   time and checks the last known task run directly in Queue. The run must have
   finished on that exact worker, and Queue must show no active retry on it.
   Failed lookups, unverified task status, unverified override changes, and
   malformed evidence defer recovery.

   Check 1 also requires the connection to the SSH port to time out. A response,
   including a connection refusal, or another connection error skips the host.
   Medic rechecks eligibility after clock triage, immediately before iLO reset.
   Preview mode uses the same evidence rules and refreshes TC observations
   without changing hosts. Named-host runs retain their explicit operator selection.

3. **Repair clock or reset** — Before resetting a selected bad host, Medic checks
   its OS and UTC clock over authenticated SSH. Only confirmed Ubuntu 18.04 hosts
   with clock skew greater than 5 minutes are remediated using
   `install_clock_fix.py`. The tool installs/enables the boot-time NTP sync service
   and syncs immediately, including when the service already exists. Medic verifies
   the clock afterward; a successful repair avoids the iLO reset and proceeds to
   diagnostics. Other OS versions and unknown OS responses never invoke the clock
   fix. Probe or repair failures fall back to normal reset triage.

   Each remaining bad host is cold-reset via iLO (`reset_moonshot.py`). Medic
   then waits for SSH port 22 to come back up to confirm the cartridge actually
   recovered. Hosts that don't come back are flagged as reset failures.
   The clock check also runs before collection, including after reboot and with
   `--no-reset`. Failed clock repairs mark the host's run as failed while still
   collecting diagnostics. The latest repair outcome and successful repair count
   are saved in `state.json` as `last_clock_fix` and `total_clock_fixes`, separately
   from reset counts. Existing freshness, inventory, circuit-breaker, and recency
   gates still apply; this does not add a separate fleet-wide scan.

4. **Collect** — Once a host is back online, `moonshot_hang_report.py` is
   uploaded and executed remotely via SSH. It captures kernel logs, process
   state, memory pressure, and other hang indicators into a timestamped
   Markdown report saved under `moonshot_debugging_results/YYYYMMDD/`.
   A `fleetroll gather host` audit is appended to the same file.

5. **Track** — Outcomes are persisted to `moonshot_debugging_results/state.json`.
   After 3 consecutive reset failures on the same host, Medic stops touching
   it for 6 hours and flags it in the overview as needing human attention.
   This prevents the tool from spinning on a truly broken cartridge.

   Reset, clock-fix, and diagnostics outcomes have separate `action_counts`
   (success/failure), `last_actions`, and a 30-day `action_history` per host.
   Each completed attempt also emits a JSON `medic_action` event into the daily
   run log with its host, action, timestamp, and outcome. Clock events include
   the original skew, verified skew when available, and duration; diagnostics
   events include duration and the report path on success. Run summaries count
   each action separately. Clock correction does not claim the worker has
   registered with Taskcluster: startup may still wait for Puppet's next
   10-minute retry, or require starting a failed Puppet service.

   The Markdown and HTML overviews show clock and diagnostics attempts,
   successes, failures, and latest outcomes separately from reset history.
   Reset columns explicitly describe resets; daily file counts describe
   diagnostics collected. New action counters cover outcomes recorded since
   this tracking was introduced. Existing reset counts retain their meaning,
   and older state remains readable without backfilling unknown attempts.

6. **Report** — After each run, `OVERVIEW.md` and `OVERVIEW.html` are
   regenerated. The HTML report shows daily collection counts, hosts that need
   human attention, and full per-host reset history with sortable columns and
   a UTC/local time toggle.

## Usage

### One-shot (named hosts)

```
./bin/moonshot_medic.py ms025 ms107
```

Resets and collects from the named hosts. Short labels (`ms025`) or FQDNs both work.

### Automated loop

```
./bin/moonshot_medic.py --auto --loop-interval 30 --confirm
```

Polls fleetroll every 30 minutes and processes whatever bad hosts it finds.
`--confirm` is required as a safeguard against accidental automation.

Automatic selection is also protected by a fleet-wide circuit breaker. If the
raw, deduplicated candidate list exceeds 20% of configured Moonshot inventory,
Medic resets nothing and exits so an operator can investigate. Recency filtering
happens after this check, preventing a systemic bad classification from slowly
resetting the fleet across multiple loops.

For an exceptional, attended recovery, raise the limit in a single-iteration run:

```
./bin/moonshot_medic.py --auto --once --confirm --max-fleet-reset-pct 25
```

Limits above the 20% default require `--once`, so an elevated blast radius
cannot remain active in the long-running daemon.

### Skip reset (host already rebooted)

```
./bin/moonshot_medic.py --no-reset ms025
```

Skips the iLO reset and goes straight to collection. Useful when a host was
manually rebooted or just came back from maintenance.

### Terminal dashboard

Medic opens the dashboard by default for `--auto` runs when stdin and stdout are
both terminals. Use `--legacy` to force plain output. Redirected runs use plain
output by default. `--tui` explicitly requests the dashboard and requires a
terminal.

```sh
./moonshot_medic.py --auto
./moonshot_medic.py --auto --confirm
./moonshot_medic.py --auto --legacy
```

The dashboard shows Medic's phase and recovery mode, followed by hosts that
need attention, recovery outcomes, and scan details. Each check shows when it
ran and the exact Fleetroll filter. Check 2 lists each host with its worker
diagnosis and any recovery outcome.
Between scans, the header counts down to the next scan. Each entry in the
Logs pane starts with the local date and time and occupies one row. Long
entries end with an ellipsis. The full scan transcript, including filters
and report paths, is in `moonshot_debugging_results/YYYYMMDD/run.log`.

Press `Tab` to switch panes, use arrows or Page Up and Page Down to scroll,
and press `End` to resume following the bottom pane. `q` or the first `Ctrl-C` asks
Medic to exit when its current work finishes. Press `Ctrl-C` again to exit
immediately. The bottom key line shows `r` for recheck during recurring
runs. Press it during the countdown to start the next scan early.
A completed preview or one-shot run stays visible until
you press `q`. Recovery still requires `--confirm`.

### Diagnose and recover reachable workers

```
uv run moonshot_medic.py --auto --diagnose-workers --no-voice
```

Normal `--auto` previews and confirmed loops show **Check 1** for unreachable
hosts and **Check 2** for Fleetroll health and reachable-worker recovery. Each
check prints its result and Fleetroll filter. The worker diagnosis section
includes diagnosed, confirmed zombie, and deferred counts with reasons.
Confirmed loops scan after recovery work, even when there are no reset candidates.
When the scan finds candidates, Medic saves the full evidence in a worker
diagnosis JSON report.

Use `--diagnose-workers` to run only the read-only scan. Add `--legacy` to emit
its JSON events to an interactive terminal.
Do not combine this flag with `--confirm` or named hosts. Worker diagnosis has
no effect on automatic recovery eligibility.

Normal `--auto` also shows **Check 2**, a read-only list of Moonshots with
no Fleetroll note, a recorded `HEALTHY=N` value, and recorded Taskcluster
activity older than one hour. Check 2 uses
`host~t-linux64-ms healthy=n tc_act>1h note= sort:host:asc`
and uses the same Fleetroll freshness gate as Check 1. When fleet host or
Taskcluster observations fail that gate, Medic skips Check 2 for the cycle.
In normal auto mode, worker diagnosis starts with that same filter. The
standalone `--diagnose-workers` scan starts with unnoted workers with `TC_ACT>4h`.

Diagnosis candidates have no Fleetroll note. Medic requires configured inventory
membership, a successful host audit within the freshness requirement, a trusted
worker identity, and a new exact-identity TC lookup. The lookup checks for more
than one hour of inactivity before Check 2 diagnosis and again before recovery.
Standalone `--diagnose-workers` requires more than four hours of inactivity on
its fresh lookup. An explicit worker-missing result also qualifies for diagnosis,
GDM recovery, and Xsession recovery. Running/pending tasks, unknown state for an
identified task, identity contradictions, other lookup failures,
lookups, recent processing, and failure backoff defer diagnosis. The normal
four-hour minimum identity age is bypassed only in this diagnosis path; fleet
freshness gates and the maximum identity age still apply.

`--diagnosis-limit` bounds candidates submitted for fresh TC checks and live probes
(default 10). Confirmed recovery candidates also count toward the fleet
circuit breaker. Deferred hosts and their reasons appear in the
report; rerun after reviewing them or adjust the limit for an attended scan.

Medic first runs `fleetroll host diagnose HOST --json`, with a 45-second timeout
and a 256 KiB report limit. It accepts completed Linux diagnoses for the requested
host in Fleetroll envelope version 1, with collection and gwhc timestamps within
the live check window (60 seconds of clock tolerance). A recognized normalized
`zombie.status` takes precedence over the fallback probe: `confirmed` produces
`worker_state: zombie`; `absent` produces `worker_state: not_zombie`, which does
not establish worker presence or task health. These are Medic's expected status
values for rollout; Fleetroll currently only documents `unknown`. Verify those
names against the agreed upstream contract before relying on rollout activation.
Medic does not classify zombies from legacy nested check data or aggregate health.

Unavailable, failed, unsupported, stale, or inconclusive Fleetroll diagnoses use
the existing SSH probe automatically, without a configuration switch. Structured
Fleetroll checks (including nested data) and selected envelope fields are retained
under `report` for a definitive diagnosis, or `fleetroll.report` alongside the
fallback result. Raw upstream reports, stderr, and exception text are omitted.

The fallback SSH probe uses `sudo -n python3` to read `/proc` process names and
states, PID/parent PID, boot ID, uptime, the operator hold, and the worker-status
file modification timestamp. It does not read process arguments, worker
configuration, or status-file contents. Each SSH command has a 45-second timeout
and accepts at most 32 matching processes. Remote errors are reported as
unverified without copying remote stderr into the report.

Results distinguish `zombie`, `live`, `startup`, `absent`, `held`, and `unverified`.
A `Z` process confirms a zombie, even beneath a live parent. A live process does
not establish task health. An absent process is `startup` below
`--startup-grace-minutes` (default 15); after that it remains `absent`, since this
probe does not establish whether Puppet is still provisioning. Holds and
incomplete process inspections take precedence.

Check 2 can recover a confirmed zombie in `--auto --confirm` mode. Medic
requires a live SSH inspection showing a zombie and no live generic-worker,
with no operator hold and startup grace elapsed. It saves a hang report for the
current boot, then verifies fleet freshness, the host's current Check 2 selection
and audit, and Taskcluster inactivity for the exact worker identity again. A
final SSH-side check verifies the boot ID, process state, and hold before
requesting a reboot. The fleet circuit breaker counts both paths in the same
cycle. `--no-reset` keeps Check 2 read-only.

#### Ubuntu 24.04 GDM autologin stall

Medic checks for this stall when the worker is absent or Fleetroll reports no
zombie. The SSH probe requires Ubuntu 24.04, completed same-boot Puppet,
`cltbld` autologin, and a current GDM PAM login and session worker stalled
for at least five minutes in `futex_wait_queue`. A running desktop, worker,
other graphical session, or operator hold blocks detection. The diagnosis
report saves the matching journal timestamp and bounded GDM process tree.

In confirmed auto mode Medic rechecks selection, the host audit, and the exact
Taskcluster identity. The remote command rechecks the same boot, GDM
invocation, and stalled process immediately before restarting `gdm.service`.
Medic attempts this at most once per boot. Recovery is verified when the
same boot has a new GDM invocation, a live worker that logged `workerReady`,
and fresh Taskcluster contact for the original identity. This path restarts
only GDM.

#### Ubuntu 18.04 Xsession Sharing timeout

On Ubuntu 18.04 Talos workers, Medic checks for failed `Xsession.service` with
exit status 1 while `x11.service` is still active. The GNOME journal must show
both the Sharing registration timeout and the unrecoverable Sharing failure
from the same process during that Xsession invocation. Puppet must have
completed on the current boot, with no operator hold, worker process,
launcher, or worker journal entries.

Confirmed auto mode saves the Xsession and GNOME journals, refreshes Fleetroll
and Taskcluster evidence, and rechecks the failure over SSH before requesting
a normal reboot. Medic attempts this at most once per boot. Recovery requires
a new boot, completed Puppet, active Xsession, a live worker that logged
`workerReady`, and fresh Taskcluster contact for the original identity.

#### Ubuntu 24.04 GNOME Terminal autostart timeout

Medic checks for the worker desktop entry's GNOME Terminal D-Bus activation
timeout in the current `cltbld` GNOME/X11 session. It requires same-boot Puppet
completion, an enabled worker autostart entry that uses GNOME Terminal, and
no worker launch, running worker or task, or operator hold. The report records
the timeout and any terminal server activation. The server can start after the
desktop entry has already failed.

Check 2 preview reports the evidence. Confirmed auto mode saves diagnostics,
rechecks Fleetroll and the Taskcluster identity, and confirms the same failure
over SSH immediately before requesting one normal reboot per boot. Recovery
requires a new boot, completed Puppet, a live worker with `workerReady`, and
fresh Taskcluster contact for the original identity. A timeout on the new boot
is reported as unverified and the existing 60-minute recency filter suppresses
an immediate follow-up reboot. `--no-reset` keeps the check read-only.

#### Ubuntu 24.04 worker OOM

Medic checks an absent worker for a current-boot kernel `global_oom` and a
`gnome-terminal-server.service` failure with result `oom-kill` within ten
seconds. Systemd records the service in the journal's `USER_UNIT` field.
The probe accepts any kernel victim and requires no later `workerReady`, no
worker process, and no operator hold.

Confirmed auto mode saves current-boot diagnostics and refreshes the audit
and Taskcluster evidence. An SSH reboot requires an idle, exact worker
identity and the same OOM signature immediately before the request. Medic
attempts this at most once per boot. It verifies a changed boot ID, a live
worker that logged `workerReady`, and new Taskcluster contact for the same
identity. Preview, diagnosis-only mode, and `--no-reset` leave the host alone.

#### Ubuntu 24.04 task resolution stall

Medic checks a live but inactive worker for the journal sequence
`Reclaiming task`, `Resolving task`, and `Successfully reclaimed task` for
one task ID. The worker must still be sleeping without task child processes,
and the worker journal must have stayed quiet for at least five minutes.
Medic checks the Queue's original run, including its pool and worker identity,
and requires `exception/claim-expired`. The worker's latest Taskcluster
observation must still point to that run and show no newer contact.

Confirmed auto mode saves the evidence and current-boot diagnostics, refreshes
the worker's Taskcluster record and expired claim, and rechecks the same boot,
process, stall signature, and operator hold before requesting one SSH reboot
per boot. Medic verifies a new boot, a live worker with a `workerReady` event,
and fresh Taskcluster contact for the original identity. Preview,
diagnosis-only mode, and `--no-reset` keep this check read-only.

The one-shot command emits `medic_worker_diagnosis` JSON events. Diagnosis reports
are saved under `moonshot_debugging_results/YYYYMMDD/*-worker-diagnosis.json`.
Selection reasons, refreshed TC evidence for queried hosts, and live diagnosis
are separate fields. A successful exit means the report was produced, including
any deferred or unverified hosts; it does not mean every worker is healthy.
Fleet freshness or top-level collection/report failures exit nonzero.

The report records the reboot request and whether SSH returned with a new boot
ID. When boot is confirmed, it also records the observed worker state. The boot
result and worker state describe separate outcomes. Task completion requires
subsequent Taskcluster activity.

### Key flags

| Flag | Default | Purpose |
|---|---|---|
| `--auto` | off | Pull bad-host list from fleetroll |
| `--loop-interval N` | 15 min | Sleep between auto runs |
| `--once` | off | Run one auto-mode iteration and exit |
| `--max-fleet-reset-pct N` | 20 | Maximum percentage of configured fleet selected for automatic reset; values above 20 require `--once` |
| `--freshness-requirement N` | same as loop-interval | Max acceptable fleetroll data age |
| `--freshness-min-pct N` | 65 | Minimum host and Taskcluster freshness coverage |
| `--max-identity-age-hours N` | 168 | Maximum historical worker identity age for automatic recovery |
| `--no-reset` / `-n` | off | Skip iLO reset and SSH reboot |
| `--ignore-recency` | off | Re-process hosts collected in the last 60 min |
| `--no-voice` / `-q` | off | Suppress macOS `say` announcements |
| `--voice-all-hours` | off | Speak outside 10:00–18:00 local time |

## Output

Start with `YYYYMMDD/run.log` to review a scan. It opens before the freshness
check and records Medic's messages from both checks, including scans with no
recovery candidates. Intervention lines give a UTC timestamp, check, host,
action, outcome, reason, and an evidence path when available. They include
deferred recoveries. Follow the evidence path for the per-host report,
worker diagnosis JSON, or action details in `state.json`.

```
moonshot_debugging_results/
  state.json                    # Persistent per-host reset/failure history
  OVERVIEW.md                   # Human-readable summary table
  OVERVIEW.html                 # Sortable, interactive HTML report
  YYYYMMDD/
    run.log                     # One daily transcript and intervention history
    YYYYMMDDTHHMMSSz-ms025.md   # Per-host hang report + fleetroll audit
    *-worker-diagnosis.json     # Check 2 diagnosis and recovery evidence
    ...
```

The original `OVERVIEW.html` shows fleet reset history and links to
`OVERVIEW2.html`. Expand the clock and diagnostics, daily counts, or lifetime
distribution sections to browse older records.

Generate the experimental browser report with `uv run moonshot_medic_overview2.py`.
Open `moonshot_debugging_results/OVERVIEW2.html` to search hosts, expand a
30-day activity timeline, or select a day in the reset and remediation chart.
The report shows iLO resets and Check 2 SSH reboots and GDM restarts
separately. Host rows show the last remediation. The expanded timeline
shows recovery actions and their outcomes, with diagnostic reports and
other findings under **Diagnostics and other activity**. The report shows
the source check when saved records identify it. Counts include failed
and unverified attempts. The generator reads saved Medic state and scan
records and writes a fresh snapshot.

## Dependencies

Medic calls into two sibling repositories that must be checked out locally:

- `~/git/fleetroll_mvp` — provides `fleetroll data freshness`, `fleetroll gather host`,
  schema v3 `fleetroll host monitor --json`, and `fleetroll gather tc --use-historical-identity`
- `~/git/relops-infra/moonshot` — provides `reset_moonshot.py` (iLO reboot logic)

SSH access to the cartridges is required, as is network access to the iLO
management interfaces.

## Agent Analysis Prompt

Paste the following into a Claude conversation after pointing it at the
`moonshot_debugging_results/` directory:

---

```
You are helping investigate intermittent hangs in Mozilla's Moonshot CI fleet —
a rack of HP Moonshot cartridges running t-linux64-ms-* Linux workers for
Firefox CI. The fleet has ~280 hosts across two datacenters (mdc1, mdc2).
Cartridges are physically grouped into chassis of 45 slots each; mdc1 holds
chassis 1–7, mdc2 holds chassis 8+. Host numbering encodes the chassis slot
(e.g. ms001–ms045 are chassis 1, ms046–ms090 are chassis 2, etc., with some
DC layout exceptions around ms300 and ms615–ms630).

When a cartridge hangs, it is cold-reset via iLO and a hang diagnostic report
is collected immediately after reboot. Reports are stored as Markdown files in
moonshot_debugging_results/YYYYMMDD/. Each file contains kernel logs, process
state, memory pressure metrics, and a fleetroll host audit. Persistent outcome
data (total resets, consecutive failures, skip status) lives in
moonshot_debugging_results/state.json.

Please read state.json and as many of the per-host report files as you need,
then produce a structured analysis covering:

1. **Repeat offenders** — Which hosts hang most frequently? Are any in a
   skip/escalation state? Is the failure rate accelerating or stable?

2. **Chassis and DC clustering** — Do failures cluster within specific chassis
   (groups of 45 adjacent host numbers)? Do mdc1 and mdc2 differ in failure
   rate? Clustering suggests shared hardware (power, cooling, fabric) as a
   cause.

3. **Reset failure vs hang pattern** — Distinguish hosts that hang but recover
   cleanly after a reset from hosts that fail to come back after reset at all.
   The latter likely have a hardware fault rather than a software hang.

4. **Diagnostic signal in the reports** — Scan the hang reports for common
   patterns: OOM/memory pressure events, kernel panics or BUG traces, hung
   task warnings, specific processes or services that are stuck, filesystem or
   storage errors, time-of-day or uptime correlations.

5. **Hypotheses** — Based on the above, propose ranked hypotheses for the root
   cause(s). Be specific: e.g. "chassis 3 may have a power or cooling issue",
   "hosts with >X GB memory pressure are more likely to hang", "the hang
   appears correlated with a specific kernel version or package".

6. **Recommended next steps** — What additional data would confirm or rule out
   the top hypothesis? Are there hosts that should be taken out of rotation for
   physical inspection? Are there Puppet/config changes worth trying fleet-wide?

Be concrete and data-driven. Cite specific host labels (e.g. ms025), chassis
numbers, dates, and report excerpts where relevant. If the data is insufficient
to support a conclusion, say so rather than speculating.
```
