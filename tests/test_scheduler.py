import argparse
import os
import signal
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import whoop_scraper
from whoop_scraper.config import Settings
from whoop_scraper.scheduler import (
    SCRAPE_COMMAND,
    _descendant_pids,
    _forward_signal,
    _supervise_process,
    create_crontab,
    run_scheduler,
)


def test_scheduler_settings_defaults_and_iana_timezone() -> None:
    defaults = Settings(_env_file=None)
    assert defaults.cron_schedule == ""
    assert defaults.timezone == "UTC"
    assert Settings(timezone="Europe/Lisbon", _env_file=None).timezone == "Europe/Lisbon"


def test_scheduler_settings_load_whoop_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHOOP_CRON_SCHEDULE", "0 6 * * *")
    monkeypatch.setenv("WHOOP_TIMEZONE", "Europe/Lisbon")
    settings = Settings(_env_file=None)
    assert settings.cron_schedule == "0 6 * * *"
    assert settings.timezone == "Europe/Lisbon"


def test_scheduler_settings_reject_invalid_timezone() -> None:
    with pytest.raises(ValueError, match="IANA timezone"):
        Settings(timezone="Europe/Not-A-Place", _env_file=None)


@pytest.mark.parametrize(
    "schedule",
    [
        "* * * * *\nwhoami",
        "* * * * *\rwhoami",
        "* * * * *\x00whoami",
        "* * * * *\twhoami",
        "* * * * *\u0085whoami",
        "* * * *",
        "* * * * * extra",
        "@daily sh -c whoami #",
        "FOO=bar x x x x",
        "# * * * *",
        "* * * * *;whoami",
        "* * * * $(whoami)",
        "",
    ],
)
def test_create_crontab_rejects_injection_and_wrong_field_count(
    schedule: str, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        create_crontab(schedule, directory=os.fspath(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_create_crontab_has_one_literal_private_line(tmp_path: Path) -> None:
    crontab = create_crontab("15  4 * * 1", directory=os.fspath(tmp_path))
    assert crontab.read_text() == f"15 4 * * 1 {SCRAPE_COMMAND}\n"
    assert len(crontab.read_text().splitlines()) == 1
    assert stat.S_IMODE(crontab.stat().st_mode) == 0o600


def test_run_scheduler_tests_then_supervises_expected_argv_and_timezone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tested: list[tuple[list[str], dict[str, str]]] = []
    execution: dict[str, Any] = {}

    def fake_run(argv: list[str], *, check: bool, env: dict[str, str]) -> None:
        assert check is True
        tested.append((argv, env))

    class FakeProcess:
        pid = 12345

        def wait(self) -> int:
            return 7

    def fake_popen(argv: list[str], *, env: dict[str, str]) -> FakeProcess:
        execution.update(
            argv=argv,
            timezone=env["TZ"],
            crontab=Path(argv[-1]).read_text(),
        )
        return FakeProcess()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    assert (
        run_scheduler(
            "0 6 * * *",
            "Europe/Lisbon",
            supercronic="/test/supercronic",
            directory=os.fspath(tmp_path),
        )
        == 7
    )

    crontab_path = tested[0][0][-1]
    assert tested[0][0] == ["/test/supercronic", "-test", crontab_path]
    assert tested[0][1]["TZ"] == "Europe/Lisbon"
    assert execution == {
        "argv": ["/test/supercronic", "-split-logs", crontab_path],
        "timezone": "Europe/Lisbon",
        "crontab": f"0 6 * * * {SCRAPE_COMMAND}\n",
    }
    assert "-overlapping" not in execution["argv"]
    assert not Path(crontab_path).exists()


def test_check_validates_without_starting_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tested: list[list[str]] = []

    def fake_run(argv: list[str], *, check: bool, env: dict[str, str]) -> None:
        assert check
        assert env["TZ"] == "UTC"
        tested.append(argv)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("check mode must not start Supercronic"),
    )

    assert (
        run_scheduler(
            "0 6 * * *",
            "UTC",
            check=True,
            supercronic="/test/supercronic",
            directory=os.fspath(tmp_path),
        )
        == 0
    )
    assert tested[0][1] == "-test"
    assert list(tmp_path.iterdir()) == []


def test_failed_supercronic_test_cleans_up(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail(argv: list[str], *, check: bool, env: dict[str, str]) -> None:
        assert check and env["TZ"] == "UTC"
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        run_scheduler(
            "0 6 * * *",
            "UTC",
            supercronic="/test/supercronic",
            directory=os.fspath(tmp_path),
        )
    assert list(tmp_path.iterdir()) == []


def _write_children(proc_root: Path, pid: int, children: str) -> None:
    path = proc_root / str(pid) / "task" / str(pid)
    path.mkdir(parents=True)
    (path / "children").write_text(children)


def test_descendants_are_recursive_and_signal_scheduler_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_children(tmp_path, 10, "11 12")
    _write_children(tmp_path, 11, "13")
    _write_children(tmp_path, 13, "")
    # A Go runtime thread can own a child even when the thread-group leader does not.
    threaded_children = tmp_path / "10" / "task" / "14"
    threaded_children.mkdir()
    (threaded_children / "children").write_text("15")
    # PIDs 12 and 15 intentionally disappear before they can be inspected.
    assert _descendant_pids(10, proc_root=tmp_path) == [11, 12, 15, 13]

    signalled: list[tuple[int, int]] = []

    def fake_kill(pid: int, signum: int) -> None:
        signalled.append((pid, signum))
        if pid == 12:
            raise ProcessLookupError
        if pid == 15:
            raise PermissionError

    monkeypatch.setattr(os, "kill", fake_kill)
    _forward_signal(10, signal.SIGTERM, proc_root=tmp_path)
    assert signalled == [
        (10, signal.SIGTERM),
        (11, signal.SIGTERM),
        (12, signal.SIGTERM),
        (15, signal.SIGTERM),
        (13, signal.SIGTERM),
    ]


def test_supervisor_handler_forwards_once_and_restores_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    installed: dict[signal.Signals, Any] = {}
    restored: list[signal.Signals] = []
    forwarded: list[tuple[int, int, Path]] = []

    def fake_signal(signum: signal.Signals, handler: Any) -> Any:
        if signum not in installed:
            installed[signum] = handler
            return f"previous-{signum}"
        restored.append(signum)
        return None

    class FakeProcess:
        pid = 44

        def wait(self) -> int:
            installed[signal.SIGTERM](signal.SIGTERM, None)
            installed[signal.SIGTERM](signal.SIGTERM, None)
            return 0

    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(
        "whoop_scraper.scheduler._forward_signal",
        lambda pid, signum, *, proc_root: forwarded.append((pid, signum, proc_root)),
    )

    assert _supervise_process(FakeProcess(), proc_root=tmp_path) == 0  # type: ignore[arg-type]
    assert forwarded == [(44, signal.SIGTERM, tmp_path)]
    assert restored == [signal.SIGTERM, signal.SIGINT, signal.SIGQUIT]


def test_schedule_command_requires_schedule_and_supports_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        whoop_scraper,
        "get_settings",
        lambda: SimpleNamespace(cron_schedule="", timezone="UTC"),
    )
    assert whoop_scraper.cmd_schedule(argparse.Namespace(check=True)) == 1

    observed: dict[str, Any] = {}
    monkeypatch.setattr(
        whoop_scraper,
        "get_settings",
        lambda: SimpleNamespace(cron_schedule="0 6 * * *", timezone="Europe/Lisbon"),
    )
    monkeypatch.setattr(
        "whoop_scraper.scheduler.run_scheduler",
        lambda schedule, timezone, *, check: observed.update(
            schedule=schedule, timezone=timezone, check=check
        )
        or 0,
    )
    assert whoop_scraper.cmd_schedule(argparse.Namespace(check=True)) == 0
    assert observed == {
        "schedule": "0 6 * * *",
        "timezone": "Europe/Lisbon",
        "check": True,
    }


def test_one_shot_parser_stays_default_when_schedule_environment_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_scrape(args: argparse.Namespace) -> int:
        seen.update(vars(args))
        return 0

    monkeypatch.setenv("WHOOP_CRON_SCHEDULE", "0 6 * * *")
    monkeypatch.setattr(whoop_scraper, "cmd_scrape", fake_scrape)
    monkeypatch.setattr("sys.argv", ["whoop-scraper", "scrape", "--days", "3"])
    with pytest.raises(SystemExit, match="0"):
        whoop_scraper.main()
    assert seen["command"] == "scrape"
    assert seen["days"] == 3
