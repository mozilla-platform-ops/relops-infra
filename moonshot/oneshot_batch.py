#!/usr/bin/env python3
"""Run a Moonshot oneshot on one host at a time."""

import argparse
import curses
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import time
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp

from moonshot_lib import hostname_to_cart
from oneshot_batch_tui import BatchView, pending_reimage, watch_batch

SCRIPT_DIR = Path(__file__).resolve().parent
MAX_CONCURRENCY = 4
REIMAGE_WARNING = (
    "Drain workers and let Taskcluster tasks finish. Reimaging forces power off."
)
GENERIC = "oneshot_linux.sh"
HARDENED = {"oneshot_hardened_1804_talos.sh", "oneshot_hardened_2404_talos.sh"}
COMPLETED = {"succeeded", "previewed", "bootstrap_started"}
RETRYABLE = {"failed", "interrupted"}
VARIANTS = sorted(
    HARDENED
    | {
        GENERIC,
        "oneshot_1804_x11_talos.sh",
        "oneshot_2404_x11_talos.sh",
        "oneshot_2404_wayland_talos.sh",
        "oneshot_2404_netperf.sh",
    }
)
HOST_PATTERN = re.compile(
    r"(?:t-linux64-ms-)?([0-9]{1,3})(?:\.test\.releng\.(mdc[12])\.mozilla\.com)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HostCommand:
    chassis: str
    argv: list[str]


def host_commands(args: argparse.Namespace) -> dict[str, HostCommand]:
    if args.script not in VARIANTS:
        raise ValueError("select a Moonshot oneshot script or use --resume")
    if args.script == GENERIC:
        if not args.role or args.os_version not in {"1804", "2404"}:
            raise ValueError("oneshot_linux.sh requires --role and --os-version")
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", args.role):
            raise ValueError("invalid Puppet role")
    elif args.role or args.os_version:
        raise ValueError("--role and --os-version apply to oneshot_linux.sh")
    if args.ronin_settings:
        if args.script in HARDENED:
            raise ValueError("hardened wrappers take settings from the environment")
        if not args.ronin_settings.is_file():
            raise ValueError(f"settings file does not exist: {args.ronin_settings}")

    hosts = list(args.hosts)
    if args.hosts_file:
        for line in args.hosts_file.read_text(encoding="utf-8").splitlines():
            hosts.extend(line.partition("#")[0].split())
    if not hosts:
        raise ValueError("supply at least one host")

    commands = {}
    for value in hosts:
        match = HOST_PATTERN.fullmatch(value)
        if not match or int(match[1]) == 0:
            raise ValueError(f"invalid Moonshot host: {value!r}")
        number = f"{int(match[1]):03d}"
        host = f"t-linux64-ms-{number}"
        chassis_fqdn, cartridges = next(iter(hostname_to_cart([number]).items()))
        chassis_name, _, _, datacenter, _, _ = chassis_fqdn.split(".")
        if match[2] and match[2].lower() != datacenter:
            raise ValueError(f"{value!r} maps to {datacenter}, not {match[2].lower()}")
        if host in commands:
            continue

        command = [str(SCRIPT_DIR / args.script)]
        if args.script == GENERIC:
            chassis = chassis_name.removeprefix("moon-chassis-")
            command.extend([chassis, cartridges[0], number, args.role, args.os_version])
        else:
            target = host
            if args.script in HARDENED:
                target = f"{host}.test.releng.{datacenter}.mozilla.com"
            command.append(target)
            if args.confirm:
                command.append("--confirm")
        if args.ronin_settings:
            command.extend(["--ronin-settings", str(args.ronin_settings.resolve())])
        commands[host] = HostCommand(chassis_fqdn, command)
    return commands


def timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def batch_settings(args: argparse.Namespace) -> dict[str, str | bool | None]:
    return {
        "script": args.script,
        "confirm": args.confirm,
        "role": args.role,
        "os_version": args.os_version,
        "ronin_settings": str(args.ronin_settings.resolve())
        if args.ronin_settings
        else None,
    }


def resume_command(directory: Path, confirm: bool) -> str:
    command = ["uv", "run", "oneshot_batch.py", "--resume", str(directory)]
    if confirm:
        command.append("--confirm")
    return shlex.join(command)


def check_previous_batch(
    log_root: Path, args: argparse.Namespace, commands: dict[str, HostCommand]
) -> None:
    settings = batch_settings(args)
    for status_file in sorted(
        log_root.glob("oneshot-batch-*/status.json"), reverse=True
    ):
        try:
            state = json.loads(status_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict) or any(
            state.get(key) != value for key, value in settings.items()
        ):
            continue
        hosts = state.get("hosts")
        if not isinstance(hosts, dict) or hosts.keys() != commands.keys():
            continue
        if not all(
            isinstance(host, dict) and isinstance(host.get("status"), str)
            for host in hosts.values()
        ):
            continue
        counts = Counter(host["status"] for host in hosts.values())
        if counts.keys() == {"queued"}:
            continue
        summary = ", ".join(f"{count} {status}" for status, count in counts.items())
        message = f"Matching batch already has saved progress ({summary}) in {status_file.parent}."
        if counts["queued"]:
            message += f"\nResume it with:\n  {resume_command(status_file.parent, args.confirm)}"
        elif counts.keys() - COMPLETED:
            message += (
                "\nAfter checking the unfinished hosts, retry them with:\n"
                f"  {resume_command(status_file.parent, args.confirm)} --retry-incomplete"
            )
        raise ValueError(
            f"{message}\nTo run every host again, add --new-batch to your command."
        )


def save_state(directory: Path, state: dict) -> None:
    temporary = directory / ".status.json.tmp"
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(directory / "status.json")


class BatchControl:
    def __init__(self, *, paused: bool, concurrency: int) -> None:
        self.interrupts = 0
        self.paused = paused
        self.concurrency = concurrency

    def interrupt(self, _signum, _frame) -> None:
        self.interrupts += 1


def kill_oneshot(process: subprocess.Popen) -> None:
    if process.poll() is None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def start_oneshot(
    command: list[str],
    log,
    lock_fd: int,
    confirm: bool,
    *,
    converge_only: bool = False,
    reimage_sentinel: str | None = None,
) -> subprocess.Popen:
    env = None
    if converge_only:
        env = dict(os.environ, SKIP_REIMAGE="1")
        env.pop("SKIP_CONVERGE", None)
        env.pop("ONESHOT_POST_REIMAGE", None)
        env.pop("ONESHOT_PREIMAGE_SENTINEL", None)
        if reimage_sentinel is not None:
            env.update(
                ONESHOT_POST_REIMAGE="1", ONESHOT_PREIMAGE_SENTINEL=reimage_sentinel
            )
    # The terminal's Ctrl-C reaches the runner while workers keep running.
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=log,
        stderr=subprocess.STDOUT,
        pass_fds=(lock_fd,),
        start_new_session=True,
        env=env,
    )
    try:
        if process.stdin is not None:
            with suppress(BrokenPipeError), process.stdin:
                if confirm:
                    process.stdin.write(b"y")
    except BaseException:
        kill_oneshot(process)
        process.wait()
        raise
    return process


def run_batch(
    commands: dict[str, HostCommand],
    directory: Path,
    args: argparse.Namespace,
    state: dict,
    lock_fd: int,
    control: BatchControl,
    screen=None,
) -> tuple[int, str]:
    hosts = state["hosts"]
    stale = [host for host, entry in hosts.items() if entry["status"] == "running"]
    for host in stale:
        hosts[host]["status"] = "interrupted"
    eligible = {"queued"} | (RETRYABLE if args.retry_incomplete else set())
    queue = [host for host in commands if hosts[host]["status"] in eligible]
    total = len(queue)
    active: dict[str, subprocess.Popen] = {}
    forced: set[str] = set()
    retry_modes = {host: "full" for host in queue if hosts[host]["status"] in RETRYABLE}
    halt_for_failure = False
    view = BatchView(screen, directory) if screen is not None else None
    warning = (
        REIMAGE_WARNING if args.confirm and not os.environ.get("SKIP_REIMAGE") else ""
    )
    notice = (
        "Paused. Press Space to start the queue." if control.paused and queue else ""
    )
    reported_interrupts = 0
    state["concurrency"] = control.concurrency
    save_state(directory, state)
    with (directory / "status.log").open("a", encoding="utf-8") as status:

        def log_event(message: str) -> None:
            line = f"{timestamp()} {message}"
            print(line, file=status, flush=True)
            if view is None:
                print(line, flush=True)

        def tick() -> None:
            nonlocal notice, reported_interrupts
            if view is not None:
                key = view.refresh(
                    state,
                    notice,
                    retry_modes,
                    warning=warning
                    if control.paused
                    and any(retry_modes.get(host) != "converge-only" for host in queue)
                    else "",
                )
                if key == ord(" ") and not control.interrupts:
                    control.paused = not control.paused
                    notice = (
                        "Paused between hosts. Space resumes the queue."
                        if control.paused
                        else ""
                    )
                    log_event("Queue paused" if control.paused else "Queue resumed")
                elif key in (ord("+"), ord("-")) and not control.interrupts:
                    delta = 1 if key == ord("+") else -1
                    limit = max(1, min(MAX_CONCURRENCY, control.concurrency + delta))
                    if limit != control.concurrency:
                        control.concurrency = state["concurrency"] = limit
                        save_state(directory, state)
                        log_event(f"Concurrency set to {limit}")
                elif key == ord("q") and not control.interrupts:
                    control.interrupt(None, None)
                elif key in (ord("R"), ord("C")) and not control.interrupts:
                    change_retry(
                        view.focused_host,
                        "converge-only" if key == ord("C") else "full",
                    )
            if control.interrupts > reported_interrupts:
                if not active:
                    notice = "Exiting with queued hosts saved."
                elif control.interrupts >= 2:
                    notice = "Stopping the active oneshots now."
                elif len(active) == 1:
                    notice = "Exiting when the current oneshot finishes. Press Ctrl-C again to stop now."
                else:
                    notice = "Exiting when active oneshots finish. Press Ctrl-C again to stop now."
                log_event(notice)
                reported_interrupts = control.interrupts

        def change_retry(host: str | None, mode: str) -> None:
            nonlocal notice, total
            if host is None or hosts[host]["status"] not in RETRYABLE:
                notice = "Select a failed or interrupted host to retry."
            elif retry_modes.get(host) == mode:
                del retry_modes[host]
                queue.remove(host)
                total -= 1
                notice = f"Retry canceled for {host}."
                log_event(notice)
            else:
                if host not in retry_modes:
                    queue.insert(0, host)
                    total += 1
                retry_modes[host] = mode
                control.paused = True
                if mode == "converge-only":
                    notice = f"Converge-only retry queued for {host}. Space starts it."
                else:
                    notice = f"Retry queued for {host}. Space reruns the oneshot from the beginning."
                log_event(notice)

        def finish_host(host: str, result: int) -> None:
            nonlocal halt_for_failure, notice
            if host in forced and result == -signal.SIGKILL:
                outcome = "interrupted"
            elif result != 0:
                outcome = "failed"
            elif not args.confirm:
                outcome = "previewed"
            elif args.script == "oneshot_hardened_2404_talos.sh":
                outcome = "bootstrap_started"
            else:
                outcome = "succeeded"
            hosts[host].update(
                status=outcome, finished_at=timestamp(), exit_code=result
            )
            save_state(directory, state)
            log_event(f"{outcome.upper()} {host} (exit {result})")
            if result and not args.keep_going and not control.interrupts:
                if view is None:
                    halt_for_failure = True
                else:
                    control.paused = True
                    notice = f"{host} failed. Select the host to review its log and retry options."
                    log_event(f"Queue paused after failure on {host}")

        def launch_host(host: str) -> None:
            command = commands[host].argv
            entry = hosts[host]
            converge_only = retry_modes.pop(host, "full") == "converge-only"
            log_path = directory / f"{host}.log"
            reimage_sentinel = None
            if converge_only and args.confirm and log_path.is_file():
                reimage_sentinel = pending_reimage(
                    log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                )
            with log_path.open("ab") as log:
                entry.update(
                    status="running",
                    attempts=entry["attempts"] + 1,
                    started_at=timestamp(),
                    finished_at=None,
                    exit_code=None,
                    operation="converge-only"
                    if converge_only or os.environ.get("SKIP_REIMAGE")
                    else "oneshot",
                )
                save_state(directory, state)
                log_event(
                    f"START {total - len(queue)}/{total} {host} ({log_path.name})"
                )
                prefix = "SKIP_REIMAGE=1 " if converge_only else ""
                log.write(
                    f"\n{entry['started_at']} $ {prefix}{shlex.join(command)}\n".encode()
                )
                log.flush()
                # The low-level script has no dry-run mode.
                if not args.confirm and args.script == GENERIC:
                    finish_host(host, 0)
                    return
                try:
                    active[host] = start_oneshot(
                        command,
                        log,
                        lock_fd,
                        args.confirm,
                        converge_only=converge_only,
                        reimage_sentinel=reimage_sentinel,
                    )
                except OSError as error:
                    log.write(f"{error}\n".encode())
                    finish_host(host, 1)

        mode = "execute" if args.confirm else "dry run"
        log_event(f"{args.script} ({mode})")
        for host in stale:
            log_event(
                f"Previous attempt on {host} ended before recording a result; marked interrupted."
            )
        log_event(f"Queue ({total}): {' '.join(queue)}")
        if queue and warning:
            log_event(warning)
        if queue and control.paused:
            log_event("Queue starts paused. Press Space to start.")

        try:
            while (
                queue
                or active
                or (
                    view is not None
                    and any(entry["status"] in RETRYABLE for entry in hosts.values())
                )
            ):
                if not queue and not active and not notice:
                    notice = "Select a failed or interrupted host. C converges, R retries, q exits."
                tick()
                if control.interrupts >= 2:
                    for host, process in active.items():
                        if host not in forced and process.poll() is None:
                            forced.add(host)
                            kill_oneshot(process)
                for host, process in list(active.items()):
                    result = process.poll()
                    if result is not None:
                        del active[host]
                        finish_host(host, result)

                if not active and (halt_for_failure or control.interrupts):
                    break

                while (
                    queue
                    and len(active) < control.concurrency
                    and not (control.paused or halt_for_failure or control.interrupts)
                ):
                    chassis_load = Counter(commands[host].chassis for host in active)
                    # Prefer an idle chassis and break ties in the original queue order.
                    # Each oneshot acquires the chassis lock during reimaging.
                    host = min(
                        queue, key=lambda host: chassis_load[commands[host].chassis]
                    )
                    queue.remove(host)
                    launch_host(host)
                time.sleep(0.1)
        finally:
            for process in active.values():
                kill_oneshot(process)
            for process in active.values():
                process.wait()

        counts = Counter(entry["status"] for entry in hosts.values())
        summary = "Batch status: " + ", ".join(f"{n} {s}" for s, n in counts.items())
        log_event(summary)

    result = 130 if control.interrupts else int(not counts.keys() <= COMPLETED)
    if view is not None and result == 0:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        if len(counts) == 1:
            status, count = next(iter(counts.items()))
            details = f"{count}/{len(hosts)} {status.replace('_', ' ')}"
        else:
            details = ", ".join(f"{n} {s.replace('_', ' ')}" for s, n in counts.items())
        notice = f"Batch complete · {details}"
        while not control.interrupts:
            if view.refresh(state, notice, complete=True) == ord("q"):
                break
            time.sleep(0.15)
    return result, summary


def run_locked(
    directory: Path, args: argparse.Namespace, commands: dict[str, HostCommand]
) -> int:
    with (directory / ".batch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"batch is already running: {directory}") from None
        if args.resume:
            state = json.loads((directory / "status.json").read_text(encoding="utf-8"))
            if state["confirm"] is not args.confirm:
                raise ValueError("resume must use the same mode as the original batch")
            args.script = state["script"]
            args.hosts = list(state["hosts"])
            args.role = state["role"]
            args.os_version = state["os_version"]
            settings = state["ronin_settings"]
            args.ronin_settings = Path(settings) if settings else None
            if any(
                entry["status"] not in COMPLETED for entry in state["hosts"].values()
            ):
                commands = host_commands(args)
                if commands.keys() != state["hosts"].keys():
                    raise ValueError("invalid host keys in status.json")
        else:
            state = {
                **batch_settings(args),
                "created_at": timestamp(),
                "hosts": {
                    host: {
                        "status": "queued",
                        "attempts": 0,
                        "started_at": None,
                        "finished_at": None,
                        "exit_code": None,
                        "log": f"{host}.log",
                    }
                    for host in commands
                },
            }
            save_state(directory, state)
        print(f"Batch logs: {directory}", flush=True)
        action = "Resuming saved batch." if args.resume else "Starting a new batch."
        print(
            f"{action} Resume command:\n  {resume_command(directory, args.confirm)}",
            flush=True,
        )
        control = BatchControl(
            paused=args.tui and not args.start_immediately, concurrency=args.jobs or 1
        )
        previous_handler = signal.signal(signal.SIGINT, control.interrupt)
        try:
            if args.tui:
                result, summary = curses.wrapper(
                    lambda screen: run_batch(
                        commands, directory, args, state, lock.fileno(), control, screen
                    )
                )
                print(summary, flush=True)
            else:
                result, _ = run_batch(
                    commands, directory, args, state, lock.fileno(), control
                )
            return result
        finally:
            signal.signal(signal.SIGINT, previous_handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "script",
        nargs="?",
        choices=VARIANTS,
        type=lambda value: value.removeprefix("./"),
    )
    parser.add_argument(
        "hosts", nargs="*", help="worker numbers, short names, or FQDNs"
    )
    parser.add_argument(
        "--hosts-file",
        type=Path,
        help="whitespace-separated hosts, with optional # comments",
    )
    parser.add_argument(
        "--confirm", action="store_true", help="execute instead of previewing"
    )
    parser.add_argument(
        "--keep-going", action="store_true", help="continue after a host fails"
    )
    parser.add_argument(
        "--log-dir", type=Path, help="batch log parent (default: logs/)"
    )
    parser.add_argument(
        "--ronin-settings", type=Path, help="optional settings file for Puppet"
    )
    parser.add_argument("--role", help="Puppet role for oneshot_linux.sh")
    parser.add_argument(
        "--os-version", choices=["1804", "2404"], help="for oneshot_linux.sh"
    )
    launch_mode = parser.add_mutually_exclusive_group()
    launch_mode.add_argument(
        "--resume", type=Path, help="resume a batch from its log directory"
    )
    launch_mode.add_argument(
        "--new-batch",
        action="store_true",
        help="start fresh even if an identical batch has saved progress",
    )
    parser.add_argument(
        "--retry-incomplete",
        action="store_true",
        help="retry failed or interrupted hosts on resume",
    )
    parser.add_argument(
        "--tui",
        action=argparse.BooleanOptionalAction,
        help="use the dashboard by default in an interactive terminal",
    )
    parser.add_argument(
        "--watch", type=Path, help="view an existing batch without controlling it"
    )
    parser.add_argument(
        "--start-immediately",
        action="store_true",
        help="start the dashboard queue without waiting for Space",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        choices=range(1, MAX_CONCURRENCY + 1),
        metavar="N",
        help="initial concurrency (1–4, default: 1)",
    )
    args = parser.parse_intermixed_args()

    interactive = (
        os.isatty(0) and os.isatty(1) and os.environ.get("TERM", "") not in {"", "dumb"}
    )
    if (args.tui is True or args.watch) and not interactive:
        parser.error("the dashboard requires an interactive terminal")
    if args.watch:
        if (
            args.tui is not None
            or args.resume
            or args.new_batch
            or args.script
            or args.hosts
            or args.hosts_file
            or args.confirm
            or args.start_immediately
            or args.jobs is not None
        ):
            parser.error("--watch takes only a batch directory")
        try:
            return curses.wrapper(watch_batch, args.watch.resolve())
        except (OSError, ValueError, curses.error) as error:
            parser.exit(1, f"{parser.prog}: {error}\n")
        except KeyboardInterrupt:
            return 0

    if args.tui is None:
        args.tui = interactive

    if args.resume and any(
        [
            args.script,
            args.hosts,
            args.hosts_file,
            args.role,
            args.os_version,
            args.ronin_settings,
            args.log_dir,
        ]
    ):
        parser.error("--resume uses the script, hosts, and settings saved in the batch")
    if args.retry_incomplete and not args.resume:
        parser.error("--retry-incomplete requires --resume")

    try:
        if args.resume:
            return run_locked(args.resume.resolve(), args, {})
        commands = host_commands(args)
        log_root = (args.log_dir or SCRIPT_DIR / "logs").resolve()
        if args.confirm and not args.new_batch:
            check_previous_batch(log_root, args, commands)
        log_root.mkdir(parents=True, exist_ok=True)
        started = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        directory = Path(mkdtemp(prefix=f"oneshot-batch-{started}-", dir=log_root))
        return run_locked(directory, args, commands)
    except (OSError, ValueError, KeyError, TypeError, curses.error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
