"""Tests for the watch-progress stall detector."""

import shlex
import sys
from collections import deque
from pathlib import Path

from src.edwh.watch_progress import is_stalled, watch, word_velocity


def python_command(code: str) -> str:
    """Return a shell command that runs *code* with the current interpreter."""
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def test_word_velocity_prunes_expired_events():
    events = deque([(0.0, 10), (4.0, 5)])

    assert word_velocity(events, now=5.0, window=2.0) == 2.5
    assert list(events) == [(4.0, 5)]


def test_word_velocity_with_zero_window():
    assert word_velocity(deque(), now=5.0, window=0.0) == 0.0


def test_is_stalled_boundary_is_inclusive():
    assert is_stalled(10.0, 25.0, 15.0)
    assert not is_stalled(10.0, 24.9, 15.0)


def test_watch_logs_output_and_alerts_once_on_stall(tmp_path: Path, capsys):
    log = tmp_path / "run.log"
    code = "print('first', flush=True); import time; time.sleep(1.2); print('done', flush=True)"

    assert watch(python_command(code), 1.0, log) == 0

    output = capsys.readouterr().out
    assert output.count("GEEN DOORVOER") == 1
    assert str(log) in output
    assert log.read_text().splitlines() == ["first", "done"]


def test_watch_does_not_alert_when_output_keeps_coming(tmp_path: Path, capsys):
    log = tmp_path / "steady.log"
    code = "import time\nfor i in range(5):\n    print(i, flush=True)\n    time.sleep(0.3)\n"

    assert watch(python_command(code), 1.0, log) == 0

    assert "GEEN DOORVOER" not in capsys.readouterr().out
    assert len(log.read_text().splitlines()) == 5


def test_watch_propagates_exit_code(tmp_path: Path):
    assert watch("exit 7", 5.0, tmp_path / "fail.log") == 7
