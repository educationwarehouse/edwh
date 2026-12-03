"""
Run a command, write its output to a log file, and warn when output stalls.

`ew watch-progress "edwh migrate"` writes stdout and stderr to a log file, prints a
short warning when no output arrives for `--stall` seconds, and returns the child's
exit code.
"""

import os
import subprocess
import tempfile
import threading
import time
import typing as t
from pathlib import Path

from ewok import Context, task


def is_stalled(last_change: float, now: float, stall_seconds: float) -> bool:
    """Return True if at least `stall_seconds` have passed since `last_change`."""
    return now - last_change >= stall_seconds


def watch(
    command: str,
    stall_seconds: float,
    log_path: Path,
    *,
    show: bool = False,
    append: bool = False,
) -> int:
    """Run `command`, log its output, warn once per stall, and return its exit code."""
    started = time.monotonic()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    with log_path.open("a" if append else "w", encoding="utf-8", buffering=1) as log_handle:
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
                    counters["words"] += len(line.split())
                    counters["lines"] += 1
                    state["last_change"] = time.monotonic()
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

                if is_stalled(state["last_change"], now, stall_seconds) and not state["alerted"]:
                    state["alerted"] = True
                    emit("\n" + "=" * 72 + "\n")
                    emit(
                        f"⚠ [watch-progress] NO OUTPUT for {now - state['last_change']:.0f}s: "
                        f"total {counters['words']} words / {counters['lines']} lines\n"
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
            emit("[watch-progress] aborted (sent SIGTERM to child process)\n")
        finally:
            reader.join(timeout=5)

    duration = time.monotonic() - started
    emit(f"[watch-progress] done: exit={proc.returncode}, duration={duration:.1f}s, log={log_path}\n")
    return proc.returncode


@task(
    positional=["command"],
    help={
        "command": "Command as one quoted string, e.g. 'edwh migrate'.",
        "stall": "Seconds without output before warning (default 15, minimum 1).",
        "log": "Log file path (default: new /tmp/watch-progress-*.log).",
        "show": "Also echo command output to stdout (default: log file only).",
    },
)
def watch_progress(
    _: Context,
    command: str,
    stall: int = 15,
    log: str | None = None,
    show: bool = False,
) -> None:
    """Run a command in the foreground, log its output, and warn when output stalls."""
    stall_seconds = max(1.0, float(stall))

    if log:
        log_path = Path(log).expanduser()
    else:
        descriptor, name = tempfile.mkstemp(prefix="watch-progress-", suffix=".log")
        os.close(descriptor)
        log_path = Path(name)

    exit_code = watch(command, stall_seconds, log_path, show=show, append=bool(log))
    raise SystemExit(exit_code)


__all__ = ["is_stalled", "watch", "watch_progress"]
