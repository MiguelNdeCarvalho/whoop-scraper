"""Secure, testable Supercronic startup for the explicit scheduler mode."""

import os
import re
import signal
import stat
import subprocess
import tempfile
import unicodedata
from contextlib import suppress
from pathlib import Path
from types import FrameType
from typing import Any

SUPERCRONIC = "/usr/local/bin/supercronic"
SCRAPE_COMMAND = "/app/.venv/bin/whoop-scraper scrape"
_SHUTDOWN_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGQUIT)
_CRON_FIELD = re.compile(r"[A-Za-z0-9*?,/-]+", re.ASCII)


def validate_cron_schedule(schedule: str) -> str:
    """Validate and normalize a command-free, five-field cron schedule."""
    if any(unicodedata.category(character) == "Cc" for character in schedule):
        raise ValueError("WHOOP_CRON_SCHEDULE contains a control character")
    fields = schedule.split()
    if len(fields) != 5:
        raise ValueError("WHOOP_CRON_SCHEDULE must contain exactly five cron fields")
    if any(_CRON_FIELD.fullmatch(field) is None for field in fields):
        raise ValueError("WHOOP_CRON_SCHEDULE contains invalid cron field characters")
    return " ".join(fields)


def create_crontab(schedule: str, *, directory: str | None = None) -> Path:
    """Create a private crontab containing exactly the fixed scrape command."""
    validated = validate_cron_schedule(schedule)
    descriptor, filename = tempfile.mkstemp(prefix="whoop-scraper-", suffix=".cron", dir=directory)
    try:
        os.fchmod(descriptor, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as crontab:
            crontab.write(f"{validated} {SCRAPE_COMMAND}\n")
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        Path(filename).unlink(missing_ok=True)
        raise
    return Path(filename)


def _descendant_pids(pid: int, *, proc_root: Path = Path("/proc")) -> list[int]:
    """Snapshot descendants recursively from Linux procfs, tolerating process races."""
    descendants: list[int] = []
    pending = [pid]
    seen = {pid}
    while pending:
        parent = pending.pop()
        task_root = proc_root / str(parent) / "task"
        task_ids = [str(parent)]
        with suppress(OSError, ValueError):
            task_ids.extend(
                path.name
                for path in sorted(task_root.iterdir(), key=lambda path: int(path.name))
                if path.name != str(parent)
            )
        for task_id in task_ids:
            try:
                child_pids = [
                    int(value) for value in (task_root / task_id / "children").read_text().split()
                ]
            except (OSError, ValueError):
                continue
            for child_pid in child_pids:
                if child_pid in seen:
                    continue
                seen.add(child_pid)
                descendants.append(child_pid)
                pending.append(child_pid)
    return descendants


def _forward_signal(pid: int, signum: int, *, proc_root: Path = Path("/proc")) -> None:
    """Stop Supercronic first, then forward the signal to its current descendants."""
    with suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signum)
    for descendant in _descendant_pids(pid, proc_root=proc_root):
        with suppress(ProcessLookupError, PermissionError):
            os.kill(descendant, signum)


def _supervise_process(process: subprocess.Popen[bytes], *, proc_root: Path = Path("/proc")) -> int:
    """Wait for Supercronic while forwarding container termination to active jobs."""
    previous_handlers: dict[signal.Signals, Any] = {}
    shutdown_signal: int | None = None

    def handle_shutdown(signum: int, _frame: FrameType | None) -> None:
        nonlocal shutdown_signal
        if shutdown_signal is not None:
            return
        shutdown_signal = signum
        _forward_signal(process.pid, signum, proc_root=proc_root)

    try:
        for shutdown in _SHUTDOWN_SIGNALS:
            previous_handlers[shutdown] = signal.signal(shutdown, handle_shutdown)
        return process.wait()
    finally:
        for shutdown, previous in previous_handlers.items():
            signal.signal(shutdown, previous)


def supervise_crontab(
    crontab: str | os.PathLike[str],
    timezone: str,
    *,
    supercronic: str = SUPERCRONIC,
) -> int:
    """Run and supervise a validated crontab (also an internal image-test seam)."""
    environment = os.environ.copy()
    environment["TZ"] = timezone
    process = subprocess.Popen(
        [supercronic, "-split-logs", os.fspath(crontab)],
        env=environment,
    )
    return _supervise_process(process)


def run_scheduler(
    schedule: str,
    timezone: str,
    *,
    check: bool = False,
    supercronic: str = SUPERCRONIC,
    directory: str | None = None,
) -> int:
    """Validate a generated crontab, then supervise Supercronic."""
    crontab = create_crontab(schedule, directory=directory)
    try:
        environment = os.environ.copy()
        environment["TZ"] = timezone
        subprocess.run(
            [supercronic, "-test", os.fspath(crontab)],
            check=True,
            env=environment,
        )
        if check:
            return 0
        return supervise_crontab(crontab, timezone, supercronic=supercronic)
    finally:
        crontab.unlink(missing_ok=True)
