# moonshot scripts

Scripts for managing HP Moonshot chassis and cartridges.

## Setup

**SSH Key for HP iLO Access:**

Add the HP ILO SSH key (search `Relops Common Keys 2020-05-07` in Relops 1P) to ssh-agent to avoid password prompts during reimage operations:
```bash
ssh-add ~/.ssh/id_rsa_relops_2020-05-07
```

The oneshot tools check `ssh-add -l` for this key's fingerprint before imaging
and stop with instructions if the key is missing or the agent is unavailable.
Dry runs and `SKIP_REIMAGE=1` runs do not require the iLO key.

## Console Access

### ms_javaws_runner
Launches Java Web Start (javaws) with JNLP files for HP iLO remote console access.
> Python script that checks for existing Java processes, launches javaws, displays a progress spinner,
and cleans up the JNLP file on completion. Requires Python 3 and `uv`.

```bash
uv run ./ms_javaws_runner <jnlp_file>
```

## Name / Address Resolution

### hostname_to_cart.sh
Named oddly... really more like `cart_to_chassis.sh`.

Converts a cart number (e.g. `023`) or hostname to its physical location: chassis number, cartridge slot, and ILO address. Handles the non-linear numbering quirks across mdc1/mdc2.

```bash
./hostname_to_cart.sh hostname[s]/host_number[s]
```

### translate_ms_name.sh
Given a hostname or cart number, resolves the FQDN, the chassis web UI URL, and the `--hostname`/`--addr` flags needed by Expect scripts. Supports both Linux (`t-linux64-ms-`) and Windows (`t-w1064-ms-`) workers.

```bash
./translate_ms_name.sh <hostname_or_cart_number>
```

## Status & Monitoring

### check_taskcluster_state.sh
Queries Taskcluster for the last task run on each Linux cartridge across all 14 chassis, prints state/timing, and logs to a timestamped file.

```bash
./check_taskcluster_state.sh
```

### check_power.sh

Checks the power status of moonshot cartridges by sending an ILO command (`show cartridge power all`) to one or more chassis hosts to report cartridge power states.

```bash
./check_power.sh
```

### check_power_supplies.py

Checks every reported power supply in each of the seven mdc1 Moonshot chassis over iLO SSH. It uses the `relops` iLO SSH key already loaded in `ssh-agent` and the legacy algorithms required by the chassis. Use `--host` to check only one chassis.

```bash
./check_power_supplies.py
./check_power_supplies.py --host 6
```

### moon_command.sh

Executes generic commands on the Moonshot chassis iLO.

SSHes into all Linux moonshot workers and runs an arbitrary command (default: check Puppet last-run summary). Supports a parallelism argument.

```bash
./moon_command.sh <chassis> <command>
```

### keep_moonshot_carts_up.sh
Long-running daemon (loops every 30 min by default). Finds all known cartridges, pings them, checks their last Taskcluster task, and power-cycles any that are unresponsive or stuck (no ping + task idle >30 min or in exception state). Reports metrics to InfluxDB via Telegraf.

```bash
./keep_moonshot_carts_up.sh [hostname_prefix] [repeat_seconds] [ilo_user]
```

## Reboot / Remediation

### reboot_hung.sh

One-shot older version of `keep_moonshot_carts_up.sh`. Scans all 630 cart numbers across mdc1/mdc2, finds those not responding to ping, checks their last Taskcluster task, and power-cycles hung ones via `reboot_if_on.exp`.

Reboots hung moonshot cartridges.
> The moonshot cartridges hang sometimes when rebooting. This script checks
if a cartridge is powered on but not responding to a ping. It then reboots those
cartridges.

``` bash
./reboot_hung.sh
# enter Administrator password
```

### reboot_loop.sh
One-liner script: iterates over 7 chassis × 15 carts in mdc1, checks Taskcluster for each, and reboots any not found in the queue via `reboot.exp`.
```bash
./reboot_loop.sh
# enter Administrator password
```

## Reimage Scripts

### reimage_1804.sh / reimage_2404.sh
Reimages a moonshot cartridge with Ubuntu 18.04 or 24.04.
> These scripts use expect automation to connect to the Moonshot chassis iLO (HP Lights-Out),
configure PXE boot, power cycle the cartridge, and initiate OS installation via netboot.xyz.
Each script calls its corresponding `.exp` expect script to handle the interactive iLO session.
Reimage logs are saved in the `logs/` subfolder, which is ignored by Git.

```bash
# Reimage with Ubuntu 18.04
./reimage_1804.sh <chassis> <cartridge>
# Example: ./reimage_1804.sh 1 3

# Reimage with Ubuntu 24.04
./reimage_2404.sh <chassis> <cartridge>
# Example: ./reimage_2404.sh 1 3
```

### reimage_loop.sh
Interactive wrapper: prompts for ILO and kickstart passwords, then calls `reimage_watch.exp` for each cart number passed as arguments.

```bash
./reimage_loop.sh <cart_number> [cart_number ...]
# enter ILO and kickstart passwords when prompted
```

---

## Oneshot Scripts

**Prerequisites for oneshot/reimage scripts:**
- `expect` - Automated iLO interaction
- `flock` - Serializing reimage operations
- `ssh` / `nc` - Remote host access and connectivity checks

### Oneshot batches

Use `oneshot_batch.py` to run the same oneshot on a list of hosts.
Supply worker numbers, short names, or FQDNs on the command line or in a
`--hosts-file` with whitespace-separated entries and optional `#` comments.
Repeated hosts run once, at their first position in the list.

```bash
# Preview the Wayland Talos batch
uv run oneshot_batch.py oneshot_2404_wayland_talos.sh 056 057 058

# Execute the batch with a host list
uv run oneshot_batch.py oneshot_2404_wayland_talos.sh --hosts-file hosts.txt --confirm

# Use the low-level oneshot with an explicit role and OS
uv run oneshot_batch.py oneshot_linux.sh 056 057 --role gecko_t_linux_2404_talos_wayland --os-version 2404
```

Interactive terminals open the dashboard with live queue counts, the active
host's stage and elapsed time, time since its last log output, and host logs.
New and resumed dashboard queues open paused. Press Space to start, or pass
`--start-immediately` to start when the dashboard opens. Plain output
(`--no-tui`, also the default when redirected) starts immediately.
Before starting a reimage, drain the workers and wait for their Taskcluster
tasks to finish. Reimaging forcibly powers off each cartridge.
Use ↑/↓ to select a host, `f` to follow the active host, Tab for batch events,
and Page Up/Down to browse recent output. The dashboard ignores mouse-wheel
input. Once started, Space pauses new launches while active hosts finish.
Press Space again to resume the queue.

On completion, the dashboard displays the final result and keeps the logs
available until you press `q`. Resuming a completed batch opens the same
screen. Plain mode returns the exit status immediately.

Batches start with one slot by default. Press `+` or `-` to adjust the
limit live, or pass `--jobs N` to set the initial limit in either interface.
The range is one to four. Lowering the limit lets active hosts finish.
The dashboard's status line shows active oneshots over the configured limit.
With multiple slots, the runner prefers hosts on chassis with fewer active
oneshots. Multiple hosts can share a chassis, and the oneshot's chassis lock
serializes their reimage steps.

During the OS install wait, the oneshot writes a countdown line every 30
seconds to the host log.

Before reimaging, the oneshot tries to write a sentinel to the existing
filesystem using your SSH-configured login or the deployment account. If both
fail, imaging continues. After the install wait, it tries the same accounts
to check for the sentinel. TCP and authenticated SSH share a ten-minute
deadline. A surviving sentinel or an unexpected Ubuntu version stops the
oneshot before Puppet. The probes use `python3` for wall-clock timeouts.

In either interface, press Ctrl-C once to finish the active oneshots and
exit before starting another host. Press Ctrl-C again to terminate the active
local process groups immediately. An imaging or bootstrap step already launched
on the host can continue, so inspect that host before retrying it. In the TUI,
`q` also requests a graceful exit.

Each batch has its own timestamped directory under `logs/`. Its `status.json`
tracks each host's state, attempt count, timestamps, and exit code. The
`status.log` records events, and each host log captures the command and output
from every attempt. The batch stops starting hosts at the first failure by
default and lets active oneshots finish. The dashboard stays open for review.
Select a failed or interrupted host and press `C` to queue a converge-only
retry or `R` to rerun the original oneshot. The dashboard suggests `C` when
the last attempt got past the install wait and stopped before Puppet delivery.
A converge-only retry uses the existing SSH host-key and Ubuntu version
checks. If the batch recorded a reimage that has yet to pass those checks,
`C` can verify and save its replacement SSH key. Press Space to start the
queue, or press the selected retry key
again before starting to cancel it. Use `--keep-going` to process the
remaining hosts automatically and return a nonzero status if any host fails.

Each launch prints a copyable resume command. If a confirmed launch matches
the script, role, OS, settings-file path, and host set of an earlier batch
with saved progress, it stops and prints the existing batch's path.
Add `--new-batch` when you intend to run every host again.

Set `batch_dir` to the directory printed at startup and use the same environment:

```bash
uv run oneshot_batch.py --resume "$batch_dir" --confirm
uv run oneshot_batch.py --watch "$batch_dir"
```

Watch mode is read-only and works with existing batch directories.

Resume skips completed hosts and processes queued ones. After checking the
logs and the state of any failed or interrupted host, add `--retry-incomplete`
if it is safe to rerun its oneshot from the beginning. Use `--confirm` again
when resuming an execution batch. Resume returns a nonzero status as long as
hosts still need attention.

The runner passes through the environment used by the selected script and
accepts `--ronin-settings` for the standard wrappers and `oneshot_linux.sh`.
For hardened Talos, set the environment variables required by the wrapper.
The 18.04 hardened wrapper leaves the final reboot for the operator during a
batch. The 24.04 hardened wrapper returns once it launches the remote bootstrap,
so the next host can start while that bootstrap is still running.

### oneshot_linux.sh

Generic orchestration script for complete reimage and Puppet convergence workflow.
> Handles the full lifecycle: reimage → wait for OS installation → verify SSH connectivity →
run Puppet bootstrap → converge host. Uses file locking to serialize reimage operations per chassis.

Given a chassis, cartridge, host number, Puppet role, and OS version, it: (1) acquires a per-chassis lock, (2) reimages via the appropriate `reimage_*.sh`, (3) waits for install to complete (14–18 min), (4) waits for SSH to come up, (5) delivers and runs the Ronin Puppet bootstrap script to converge the host.

```bash
./oneshot_linux.sh <chassis> <cartridge> <host_number> <role> <os_version> [--ronin-settings <path>]
# Example: ./oneshot_linux.sh 1 3 023 gecko_t_linux_2404_talos 2404
```

### oneshot_1804_x11_talos.sh / oneshot_2404_x11_talos.sh
Wrapper scripts for reimaging and converging Talos test hosts.
> Convenience wrappers that call `oneshot_linux.sh` with pre-configured Puppet roles
for the specific OS version. Requires `--confirm` flag to execute; without it, shows a dry run
of what would happen.

```bash
# Dry run (shows what would happen)
./oneshot_1804_x11_talos.sh <chassis> <cartridge> <host_number>

# Ubuntu 18.04 X11 Talos (actual execution)
# The wrapper derives chassis and cartridge from the worker number or hostname.
./oneshot_1804_x11_talos.sh <host_number_or_hostname> --confirm
# Example: ./oneshot_1804_x11_talos.sh 229 --confirm
# The original explicit form remains supported:
./oneshot_1804_x11_talos.sh <chassis> <cartridge> <host_number> --confirm

# Ubuntu 24.04 X11 Talos (actual execution)
# The wrapper derives chassis and cartridge from the worker number or hostname.
./oneshot_2404_x11_talos.sh <host_number_or_hostname> --confirm
# Example: ./oneshot_2404_x11_talos.sh 229 --confirm
# Full hostnames work too:
./oneshot_2404_x11_talos.sh t-linux64-ms-229.test.releng.mdc1.mozilla.com --confirm
# The original explicit form remains supported:
./oneshot_2404_x11_talos.sh <chassis> <cartridge> <host_number> --confirm
# Supply a settings file from outside the Ronin Puppet checkout:
./oneshot_2404_x11_talos.sh 229 --ronin-settings ~/overrides/ronin_settings --confirm
```

### oneshot_2404_wayland_talos.sh

Reimages and converges Ubuntu 24.04 Wayland Talos hosts using the
`gecko_t_linux_2404_talos_wayland` Puppet role. Accepts the same arguments,
`--ronin-settings`, and `SKIP_REIMAGE` / `SKIP_CONVERGE` options as the X11 wrapper.

```bash
# Dry run for ms-001 (chassis 1, cartridge 1)
./oneshot_2404_wayland_talos.sh 001

# Reimage and converge
./oneshot_2404_wayland_talos.sh 001 --confirm

# Explicit chassis/cartridge/worker number
./oneshot_2404_wayland_talos.sh 1 1 001 --confirm
```

### oneshot_2404_netperf.sh

Reimages and converges Ubuntu 24.04 Netperf hosts using the
`gecko_t_linux_2404_netperf` Puppet role. Accepts a worker number, hostname,
or explicit chassis/cartridge/worker number, like the Talos wrappers above.

```bash
# Dry run
./oneshot_2404_netperf.sh <host_number_or_hostname>

# Reimage and converge
./oneshot_2404_netperf.sh <host_number_or_hostname> --confirm
# Explicit form:
./oneshot_2404_netperf.sh <chassis> <cartridge> <host_number> --confirm
# Optional settings file:
./oneshot_2404_netperf.sh 229 --ronin-settings ~/overrides/ronin_settings --confirm
```

### Configuration for Oneshot Scripts

**Local Ronin Puppet checkout**

Oneshot uses `$HOME/git/ronin_puppet`, as set by `RONIN_PUPPET_REPO_PATH` near the top of `oneshot_linux.sh`. It reads two files from that checkout:

- `provisioners/linux/deliver_linux.sh` runs locally to prepare the host.
- `provisioners/linux/bootstrap_linux.sh` is copied to the host as `/tmp/bootstrap.sh` and run there.

The delivery script also reads `$HOME/vault.yaml`, which is outside the checkout. The bootstrap script fetches the Puppet code on the host from the configured repository and branch (by default, `mozilla-platform-ops/ronin_puppet` on `master`). Local changes to Puppet manifests or modules in the checkout are not used for convergence; local changes to the two scripts above are.

**Pause between imaging and convergence**

Set `SKIP_CONVERGE=1` to reimage a host, wait for SSH access, then stop before delivering the Puppet role, vault file, settings file, or bootstrap script. After your manual work, use `SKIP_REIMAGE=1` to skip the reimage step while still delivering and running bootstrap. The delivery script requires a host without an existing Puppet role:

```bash
SKIP_CONVERGE=1 ./oneshot_2404_x11_talos.sh 229 --confirm
# Perform manual work on the host.
SKIP_REIMAGE=1 ./oneshot_2404_x11_talos.sh 229 --confirm
```

The second command prompts for confirmation again and checks SSH before delivery. `SKIP_CONVERGE` also works with `--ronin-settings`, but the settings file is only sent during the convergence run.

**Optional Override File**

Pass `--ronin-settings <path>` to any oneshot wrapper (or to `oneshot_linux.sh`) to deploy that file to the host before bootstrap. The file can live outside the Ronin Puppet checkout. Without this option, oneshot does not deploy a settings file, even if one exists in the checkout.

Deploying the file alone does not select the Puppet repository or branch for the initial converge. Bootstrap does not source `/etc/puppet/ronin_settings`; it selects its code from `PUPPET_REPO` and `PUPPET_BRANCH`, which oneshot supplies through the variables below. The deployed settings file controls subsequent Puppet runs.

**Optional Bootstrap Environment Variables**

To use a custom Puppet repository or branch during the initial converge, set **both** variables:

- `ONESHOT_PUPPET_REPO` - Override default Puppet repository for bootstrap script
- `ONESHOT_PUPPET_BRANCH` - Override default Puppet branch for bootstrap script

Oneshot only forwards these bootstrap overrides when both are nonempty. Otherwise, bootstrap uses its defaults (`mozilla-platform-ops/ronin_puppet`, branch `master`). Keep these values consistent with the settings file when the initial converge and subsequent runs should use the same code.

For example, converge an already imaged ms-001 using the Wayland errata branch for the initial converge and deploy its override file for subsequent runs:

```bash
SKIP_REIMAGE=1 \
ONESHOT_PUPPET_REPO=https://github.com/mozilla-platform-ops/ronin_puppet.git \
ONESHOT_PUPPET_BRANCH=20261030-2404_wayland_errata \
./oneshot_2404_wayland_talos.sh 001 \
  --ronin-settings /Users/aerickson/git/fleetroll_mvp/configs/overrides/20261030-2404_wayland_errata.override \
  --confirm
```

Omit `SKIP_REIMAGE=1` to reimage first. Omitting `--confirm` previews the wrapper's target and settings path; it does not run bootstrap or verify the branch or the settings file's contents.

**Bootstrap completion and reboot disconnects**

Oneshot saves bootstrap output to a local temporary file and prints its path. A successful bootstrap exit shows a success banner. SSH exit status 255 also shows the banner when the captured output contains bootstrap's `Success. Rebooting...` message; this is treated as an expected reboot disconnect. The banner confirms bootstrap completion, not that the host has finished rebooting.

If SSH disconnects before that message, oneshot exits with an error and reports that convergence success is unconfirmed. Check the host and the saved output before retrying. Other bootstrap failures remain errors, even if the success message appeared.


## On-Host Maintenance

### moonshot_cltbld_and_apt_systemd_unit/cltbld-and-apt-cleaner.sh
Runs on the worker itself (as root via systemd). If disk usage exceeds 70%, cleans up the `cltbld` user's build caches and runs `apt autoremove`/`apt clean`.

## How It Works

**Reimage Workflow:**
1. `reimage_*.sh` wrapper scripts call their corresponding `reimage_*.exp` expect scripts
2. Expect scripts connect to Moonshot chassis iLO via SSH
3. Configure cartridge to PXE boot and power cycle
4. OS installation proceeds via netboot.xyz

**Oneshot Workflow:**
1. Wrapper scripts (`oneshot_*_x11_talos.sh` and `oneshot_2404_netperf.sh`) call `oneshot_linux.sh` with pre-configured parameters
2. `oneshot_linux.sh` orchestrates the full workflow:
   - Reimage the host (calls appropriate `reimage_*.sh`)
   - Wait for OS installation to complete (14–18 minutes)
   - Poll for SSH connectivity
   - Upload and execute Puppet bootstrap script
   - Converge host with specified Puppet role
3. File locking ensures only one reimage per chassis runs at a time
