"""Terminal dashboard for a running or saved Moonshot batch."""

import curses
import json
import os
import re
import time
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
FINISHED = ("succeeded", "previewed", "bootstrap_started")
LOG_WINDOW = 128 * 1024
ATTEMPT_HEADER = re.compile(rb"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00 \$ ")
SENTINEL_RECORD = re.compile(
    r"^Pre-image sentinel path: (/var/tmp/moonshot-reimage\.[A-Za-z0-9]{12})$"
)
STAGE_PREFIXES = {
    b"Acquiring lock for chassis": "Waiting for chassis lock",
    b"Reimaging chassis": "Reimaging",
    b"Sleeping 14 minutes to allow host to finish OS installation": "OS install wait",
    b"Sleeping 18 minutes to allow host to finish OS installation": "OS install wait",
    b"OS install wait:": "OS install wait",
    b"Checking SSH connectivity to host": "SSH readiness",
    b"SKIP_CONVERGE is set; t-linux64-ms-": "SSH ready",
    b"Delivering bootstrap script to host": "Delivering bootstrap",
    b"Installing first-converge prerequisites": "Preparing bootstrap",
    b"Staging Vault, pinned GitHub host keys, and standard bootstrap": "Preparing bootstrap",
    b"Running bootstrap script on host": "Bootstrap",
    b"Running private-branch Puppet bootstrap": "Bootstrap",
    b"Success. Rebooting...": "Rebooting",
}
DASHBOARD_KEYS = {
    curses.KEY_UP,
    curses.KEY_DOWN,
    curses.KEY_PPAGE,
    curses.KEY_NPAGE,
    curses.KEY_END,
    ord("f"),
    ord("\t"),
    ord(" "),
    ord("q"),
    ord("R"),
    ord("C"),
    ord("+"),
    ord("-"),
}


def duration(seconds: float) -> str:
    return str(timedelta(seconds=max(0, int(seconds))))


class ActiveLog:
    def __init__(self, path: Path):
        self.path = path
        self.offset = 0
        self.partial_line = b""
        self.stage = "Preparing"

    def read_progress(self) -> tuple[str, float | None]:
        try:
            with self.path.open("rb") as log:
                info = os.fstat(log.fileno())
                if info.st_size < self.offset:
                    self.offset = 0
                    self.partial_line = b""
                    self.stage = "Preparing"
                log.seek(self.offset)
                data = log.read(LOG_WINDOW)
                self.offset = log.tell()
        except FileNotFoundError:
            return "Preparing", None

        # Only interpret complete lines. Keep a bounded prefix of any partial line.
        *lines, partial = (self.partial_line + data).split(b"\n")
        self.partial_line = partial[:1024]
        for line in lines:
            if ATTEMPT_HEADER.match(line):
                self.stage = "Preparing"
            else:
                for prefix, stage in STAGE_PREFIXES.items():
                    if line.startswith(prefix):
                        self.stage = stage
                        break
        stage = "Reading log" if self.offset < info.st_size else self.stage
        return stage, info.st_mtime if self.offset else None


def log_tail(path: Path) -> list[str]:
    try:
        with path.open("rb") as log:
            size = log.seek(0, 2)
            start = max(0, size - LOG_WINDOW)
            log.seek(start)
            data = log.read(LOG_WINDOW)
    except FileNotFoundError:
        return []
    lines = ANSI.sub("", data.decode(errors="replace")).splitlines()
    if start and lines:
        lines[0] = "[Showing recent output. See the log file for earlier lines.]"
    return [
        "".join(ch for ch in line.expandtabs(4) if ch.isprintable()) for line in lines
    ]


def read_dashboard_key(screen: curses.window) -> int:
    # Limit input work per frame so a burst of wheel events cannot stall the runner.
    deadline = time.monotonic() + 0.02
    for _ in range(32):
        key = screen.getch()
        if key == -1 or key in DASHBOARD_KEYS:
            return key
        if key == curses.KEY_MOUSE:
            with suppress(curses.error):
                curses.getmouse()
        if time.monotonic() >= deadline:
            break
    return -1


def pending_reimage(lines: list[str]) -> str | None:
    """Return the sentinel (or an empty string) for an unverified reimage."""
    headers = [i for i, line in enumerate(lines) if ATTEMPT_HEADER.match(line.encode())]
    for start, end in reversed(list(zip(headers, [*headers[1:], len(lines)]))):
        attempt = lines[start + 1 : end]
        if any(
            line.startswith(
                (
                    "Verified ubuntu ",
                    "SSH command functionality to ",
                    "=== SUCCESS:",
                    "Error: pre-image sentinel",
                    "Error: expected ubuntu",
                )
            )
            for line in attempt
        ):
            return None
        if "Reimaging started." in attempt:
            for line in attempt:
                if match := SENTINEL_RECORD.fullmatch(line):
                    return match[1]
            return ""
        if not (
            lines[start].partition(" $ ")[2].startswith("SKIP_REIMAGE=1 ")
            or "SKIP_REIMAGE is set; skipping reimage step." in attempt
        ):
            return None
    return None


def convergence_hint(lines: list[str], *, converge_only: bool = False) -> str | None:
    start = next(
        (
            i + 1
            for i in range(len(lines) - 1, -1, -1)
            if ATTEMPT_HEADER.match(lines[i].encode())
        ),
        0,
    )
    attempt = lines[start:]
    if any(
        line.startswith(
            (
                "Delivering bootstrap script",
                "Running bootstrap script",
                "Running private-branch Puppet bootstrap",
                "Staging Vault",
                "Error: expected ubuntu",
                "Error: pre-image sentinel",
                "Error: timed out waiting",
            )
        )
        for line in attempt
    ):
        return None
    if converge_only and any(
        line.startswith("SSH host key verification failed") for line in attempt
    ):
        if pending_reimage(lines) is not None:
            return "Recorded reimage. Press C to verify the replacement key."
        return "Verify the SSH host key, then retry with C."
    if any(line.startswith("Verified ubuntu ") for line in attempt):
        return "OS verified. Press C to converge only."
    if "Sleep complete." in attempt:
        return "Install wait finished. Try C to verify the OS and converge."
    return None


class BatchView:
    def __init__(
        self, screen: curses.window, directory: Path, *, read_only: bool = False
    ):
        self.screen = screen
        self.directory = directory
        self.read_only = read_only
        self.selected: str | None = None
        self.focused_host: str | None = None
        self.event_log = False
        self.scroll = 0
        self.active_log: ActiveLog | None = None
        self.colors = {}
        self.screen.nodelay(True)
        # Request mouse reports so the terminal does not turn wheel input into arrows.
        # Consume them without waiting for a click sequence or using them as navigation.
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        curses.mouseinterval(0)
        curses.set_escdelay(25)
        with suppress(curses.error):
            curses.curs_set(0)
        if curses.has_colors():
            background = curses.COLOR_BLACK
            try:
                curses.use_default_colors()
                background = -1
            except curses.error:
                pass
            for index, (name, color) in enumerate(
                [
                    ("accent", curses.COLOR_CYAN),
                    ("running", curses.COLOR_YELLOW),
                    ("succeeded", curses.COLOR_GREEN),
                    ("failed", curses.COLOR_RED),
                ],
                start=1,
            ):
                curses.init_pair(index, color, background)
                self.colors[name] = curses.color_pair(index)

    def refresh(
        self,
        state: dict,
        notice: str = "",
        retry_modes: Mapping[str, str] | None = None,
        *,
        warning: str = "",
        complete: bool = False,
    ) -> int:
        screen = self.screen
        retry_modes = retry_modes or {}
        key = read_dashboard_key(screen)
        height, width = screen.getmaxyx()
        hosts = state["hosts"]
        names = list(hosts)
        running = [
            name for name, entry in hosts.items() if entry["status"] == "running"
        ]
        active = running[0] if running else None
        selected = (
            self.selected
            or active
            or next(
                (name for name in reversed(names) if hosts[name]["attempts"]), names[0]
            )
        )
        selected_index = names.index(selected)
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            offset = -1 if key == curses.KEY_UP else 1
            selected_index = min(len(names) - 1, max(0, selected_index + offset))
            self.selected = selected = names[selected_index]
            self.event_log = False
            self.scroll = 0
        elif key == ord("f"):
            self.selected = None
            self.event_log = False
            self.scroll = 0
            if active:
                selected, selected_index = active, names.index(active)
        elif key == ord("\t"):
            self.event_log = not self.event_log
            self.scroll = 0
        if selected in running:
            active = selected
        self.focused_host = None if self.event_log else selected

        def put(
            row: int, col: int, text: str, style: int = 0, limit: int | None = None
        ) -> None:
            available = width - col - 1
            if limit is not None:
                available = min(available, limit)
            if available > 0 and row < height:
                with suppress(curses.error):
                    screen.addnstr(row, col, text, available, style)

        screen.erase()
        if height < 10 or width < 45:
            put(0, 0, "Resize to at least 45 columns by 10 rows.")
            screen.refresh()
            return key

        accent = self.colors.get("accent", 0) | curses.A_BOLD
        counts = Counter(entry["status"] for entry in hosts.values())
        mode = (
            "WATCH"
            if self.read_only
            else ("EXECUTE" if state["confirm"] else "DRY RUN")
        )
        if complete:
            mode = "COMPLETE"
        put(0, 0, f"Moonshot batch  |  {mode}  |  {state['script']}", accent)
        completed = sum(counts[name] for name in FINISHED)
        attention = sum(counts[name] for name in ("failed", "interrupted")) - len(
            retry_modes
        )
        bar_width = min(18, max(5, width // 8))
        filled = completed * bar_width // len(names)
        bar = "#" * filled + "-" * (bar_width - filled)
        put(
            1,
            0,
            f"{len(running)}/{state.get('concurrency', 1)} active  "
            f"[{bar}] {completed}/{len(names)} complete  {counts['queued'] + len(retry_modes)} queued  {attention} attention",
        )
        if active:
            entry = hosts[active]
            log_path = self.directory / entry["log"]
            if self.active_log is None or self.active_log.path != log_path:
                self.active_log = ActiveLog(log_path)
            stage, modified = self.active_log.read_progress()
            elapsed = datetime.now(UTC) - datetime.fromisoformat(entry["started_at"])
            put(
                2,
                0,
                f"Active  {active}  |  {duration(elapsed.total_seconds())}",
                self.colors.get("running", 0),
            )
            output_age = (
                f"Last output {duration(time.time() - modified)} ago"
                if modified is not None
                else "No output yet"
            )
            put(3, 0, f"{stage}  |  {output_age}")
        else:
            self.active_log = None
            put(2, 0, "No host running", curses.A_DIM)
        put(
            4,
            0,
            notice or self.directory.name,
            curses.A_BOLD if notice else curses.A_DIM,
        )

        heading_row = 5
        if warning:
            put(heading_row, 0, warning, self.colors.get("running", 0) | curses.A_BOLD)
            heading_row += 1
        log_name = "status.log" if self.event_log else hosts[selected]["log"]
        lines = log_tail(self.directory / log_name)
        if (
            not self.read_only
            and not self.event_log
            and selected not in retry_modes
            and hosts[selected]["status"] in {"failed", "interrupted"}
            and (
                hint := convergence_hint(
                    lines,
                    converge_only=hosts[selected].get("operation") == "converge-only",
                )
            )
        ):
            put(heading_row, 0, hint, accent)
            heading_row += 1
        first_body_row = heading_row + 1
        pane_width = min(37, width // 2)
        body_rows = height - first_body_row - 1
        first = max(0, min(selected_index - body_rows // 2, len(names) - body_rows))
        put(heading_row, 0, "Hosts", accent)
        for row, name in enumerate(
            names[first : first + body_rows], start=first_body_row
        ):
            status = hosts[name]["status"]
            shown_status = status.replace("_", " ")
            if pane_width < 31:
                name_label = name.removeprefix("t-linux64-")
                if status == "bootstrap_started":
                    shown_status = "bootstrap"
            else:
                name_label = name
            if name in retry_modes:
                shown_status = (
                    "converge queued"
                    if retry_modes[name] == "converge-only"
                    else "retry queued"
                )
            tone = "failed" if status == "interrupted" else status
            style = self.colors.get(tone, 0)
            if name == selected and not self.event_log:
                style |= curses.A_REVERSE
            put(row, 0, f"{name_label}  {shown_status}", style, pane_width - 2)

        put(
            heading_row,
            pane_width,
            f"{log_name}  [{'history' if self.scroll else 'tail'}]",
            accent,
        )
        if key == curses.KEY_PPAGE:
            self.scroll += body_rows
        elif key == curses.KEY_NPAGE:
            self.scroll -= body_rows
        elif key == curses.KEY_END:
            self.scroll = 0
        self.scroll = max(0, min(self.scroll, len(lines) - body_rows))
        line_end = len(lines) - self.scroll
        for row, line in enumerate(
            lines[max(0, line_end - body_rows) : line_end], start=first_body_row
        ):
            put(row, pane_width, line)
        if not lines:
            put(first_body_row, pane_width, "Waiting for output", curses.A_DIM)

        browse = "↑↓ Host  f Follow  Tab Events  PgUp/PgDn Log"
        controls = (
            "q Close"
            if self.read_only or complete
            else "Space Pause  R Retry  C Converge  +/- Slots  Ctrl-C Stop"
        )
        put(height - 1, 0, f"{controls}  |  {browse}", curses.A_REVERSE)
        screen.refresh()
        return key


def watch_batch(screen: curses.window, directory: Path) -> int:
    view = BatchView(screen, directory, read_only=True)
    while True:
        state = json.loads((directory / "status.json").read_text(encoding="utf-8"))
        if view.refresh(state) == ord("q"):
            return 0
        time.sleep(0.15)
