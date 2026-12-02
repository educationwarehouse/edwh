"""
Run a command whose output goes to a log file and alert when it goes silent.

`ew watch-progress "edwh migrate"` streams stdout+stderr into a log, prints one
short warning when the word count has not moved for `--stall` seconds, and
passes the child's exit code back to the caller. The warning is deliberately
text-only: an agent that wants the details reads the log file itself.

The tracking helpers are separate from the I/O so they can be tested without
spawning processes.
"""

import os
import subprocess
import tempfile
import threading
import time
import typing as t
from collections import deque
from pathlib import Path

from ewok import Context, task

Event = tuple[float, int]
"""A (monotonic timestamp, words added) pair from one line of output."""


def word_velocity(events: deque[Event], now: float, window: float) -> float:
    """Return words/second over the trailing *window*, dropping expired events in place."""
    if window <= 0:
        return 0.0

    cutoff = now - window
    while events and events[0][0] < cutoff:
        events.popleft()

    return sum(delta for _, delta in events) / window


def is_stalled(last_change: float, now: float, stall_seconds: float) -> bool:
    """Return True once no output has arrived for at least *stall_seconds*."""
    return now - last_change >= stall_seconds


def watch(
    command: str,
    stall_seconds: float,
    log_path: Path,
    *,
    show: bool = False,
    append: bool = False,
) -> int:
    """Run *command*, log every line, warn once per silent episode, return its exit code."""
    started = time.monotonic()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    with log_path.open("a" if append else "w", encoding="utf-8", buffering=1) as log_handle:
        word_events: deque[Event] = deque()
        counters = {"words": 0, "lines": 0}
        state = {"last_change": started, "alerted": False}
        stdout_lock = threading.Lock()

        def emit(text: str) -> None:
            with stdout_lock:
                print(text, end="", flush=True)

        def read_output(pipe: t.IO[bytes]) -> None:
            try:
                for raw in iter(pipe.readline, b""):
                    line = raw.decode("utf-8", errors="replace")
                    word_delta = len(line.split())
                    counters["words"] += word_delta
                    counters["lines"] += 1

                    now = time.monotonic()
                    word_events.append((now, word_delta))
                    state["last_change"] = now
                    state["alerted"] = False

                    log_handle.write(line)
                    if show:
                        emit(line)
            finally:
                pipe.close()

        emit(f"[watch-progress] command : {command}\n")
        emit(f"[watch-progress] log     : {log_path}\n")
        emit(f"[watch-progress] stall   : {stall_seconds:g}s\n")

        proc = subprocess.Popen(
            command,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            cwd=Path.cwd(),
        )
        if proc.stdout is None:  # pragma: no cover - PIPE guarantees a pipe
            raise RuntimeError("watch-progress could not open a stdout pipe")

        reader = threading.Thread(target=read_output, args=(proc.stdout,), daemon=True)
        reader.start()

        try:
            while proc.poll() is None or reader.is_alive():
                now = time.monotonic()
                velocity = word_velocity(word_events, now, stall_seconds)

                if is_stalled(state["last_change"], now, stall_seconds) and not state["alerted"]:
                    state["alerted"] = True
                    emit("\n" + "=" * 72 + "\n")
                    emit(
                        f"⚠ [watch-progress] GEEN DOORVOER sinds {now - state['last_change']:.0f}s "
                        f"— velocity={velocity:.2f} words/s, "
                        f"totaal {counters['words']} woorden / {counters['lines']} regels\n"
                    )
                    emit(f"   log: {log_path}\n")
                    emit("=" * 72 + "\n" + "-" * 72 + "\n")

                time.sleep(min(1.0, stall_seconds / 5))
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            emit("[watch-progress] afgebroken (SIGTERM naar kindproces)\n")
        finally:
            reader.join(timeout=5)

    duration = time.monotonic() - started
    emit(f"[watch-progress] klaar: exit={proc.returncode}, duur={duration:.1f}s, log={log_path}\n")
    return proc.returncode


@task(
    positional=["command"],
    help={
        "command": "Command as one quoted string, e.g. 'edwh migrate'",
        "stall": "Seconds of silence before the alert (default 15, minimum 1)",
        "log": "Log file path (default: fresh /tmp/watch-progress-*.log)",
        "show": "Also echo output live to stdout (default: log only)",
    },
)
def watch_progress(
    _: Context,
    command: str,
    stall: int = 15,
    log: str | None = None,
    show: bool = False,
) -> None:
    """Run a command in the background and warn when its output velocity stalls."""
    stall_seconds = max(1.0, float(stall))

    if log:
        log_path = Path(log).expanduser()
    else:
        descriptor, name = tempfile.mkstemp(prefix="watch-progress-", suffix=".log")
        os.close(descriptor)
        log_path = Path(name)

    exit_code = watch(command, stall_seconds, log_path, show=show, append=bool(log))
    raise SystemExit(exit_code)


__all__ = ["Event", "is_stalled", "watch", "watch_progress", "word_velocity"]
