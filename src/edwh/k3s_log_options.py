"""Validation and timestamp handling for the read-only K3s logs route."""

from __future__ import annotations

import re
import sys
import time
import typing as t
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .helpers import FilterFn, parse_regex

NANOSECONDS_PER_SECOND = 1_000_000_000
_EPOCH = date(1970, 1, 1)
_MIN_DATE = date.min
_MAX_DATE = date.max
_MIN_UTC_NS = (_MIN_DATE - _EPOCH).days * 86_400 * NANOSECONDS_PER_SECOND
_MAX_UTC_NS = ((_MAX_DATE - _EPOCH).days * 86_400 + 86_399) * NANOSECONDS_PER_SECOND + NANOSECONDS_PER_SECOND - 1

_RELATIVE_COMPACT = re.compile(r"([0-9]+)(s|m|h|d)", re.ASCII)
_RELATIVE_WORD = re.compile(r"([0-9]+) (second|seconds|minute|minutes|hour|hours|day|days)", re.ASCII)
_ABSOLUTE_TIME = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T"
    r"([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,9}))?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})?",
    re.ASCII,
)
_API_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})) (.*)",
    re.ASCII,
)

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3_600,
    "d": 86_400,
    "second": 1,
    "seconds": 1,
    "minute": 60,
    "minutes": 60,
    "hour": 3_600,
    "hours": 3_600,
    "day": 86_400,
    "days": 86_400,
}


@dataclass(frozen=True, slots=True)
class K3sLogOptions:
    """Validated options shared by log selection, transport, and record handling."""

    follow: bool
    display_timestamps: bool
    api_timestamps: bool
    tail_lines: int
    since_time: str | None
    cutoff_ns: int | None
    captured_now_ns: int
    sort: bool
    new: bool
    verbose: bool
    filter_pattern: str | None
    filter_fn: FilterFn


@dataclass(frozen=True, slots=True)
class K3sLogRecord:
    """One decoded log line, normalized for display and stable local sorting."""

    timestamp_ns: int | None
    source: str
    sequence: int
    text: str

    @property
    def sort_key(self) -> tuple[int, str, int]:
        if self.timestamp_ns is None:
            raise ValueError("A timestamp is required to sort this log record.")
        return (self.timestamp_ns, self.source, self.sequence)


def parse_timestamp_ns(value: str) -> int:
    """Parse the documented absolute timestamp grammar into exact UTC nanoseconds."""
    match = _ABSOLUTE_TIME.fullmatch(value)
    if match is None:
        raise ValueError(f"Invalid timestamp: {value!r}")

    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    fraction = match.group(7) or ""
    zone = match.group(8)
    if second > 59:
        raise ValueError(f"Invalid timestamp: {value!r}")

    try:
        local_date = date(year, month, day)
    except ValueError as error:
        raise ValueError(f"Invalid timestamp: {value!r}") from error
    if hour > 23 or minute > 59:
        raise ValueError(f"Invalid timestamp: {value!r}")

    offset_seconds = 0
    if zone and zone != "Z":
        offset_hour, offset_minute = (int(part) for part in zone[1:].split(":"))
        if offset_hour > 23 or offset_minute > 59:
            raise ValueError(f"Invalid timestamp offset: {zone!r}")
        offset_seconds = (offset_hour * 60 + offset_minute) * 60
        if zone[0] == "-":
            offset_seconds = -offset_seconds

    days_from_epoch = (local_date - _EPOCH).days
    local_seconds = days_from_epoch * 86_400 + hour * 3_600 + minute * 60 + second
    utc_seconds = local_seconds - offset_seconds
    fraction_ns = int(fraction.ljust(9, "0")) if fraction else 0
    result = utc_seconds * NANOSECONDS_PER_SECOND + fraction_ns
    if not _MIN_UTC_NS <= result <= _MAX_UTC_NS:
        raise ValueError(f"Timestamp is outside the UTC datetime range: {value!r}")
    return result


def _format_since_time(seconds: int) -> str:
    """Format an epoch second without using float-based timestamp conversion."""
    try:
        value = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    except OverflowError as error:
        raise ValueError("Timestamp is outside the UTC datetime range.") from error
    return f"{value.year:04d}-{value.month:02d}-{value.day:02d}T{value.hour:02d}:{value.minute:02d}:{value.second:02d}Z"


def _parse_cutoff(value: str, now_ns: int) -> int:
    if value == "now":
        return now_ns

    compact = _RELATIVE_COMPACT.fullmatch(value)
    word = _RELATIVE_WORD.fullmatch(value)
    if compact or word:
        match = compact or word
        assert match is not None
        digits, unit = match.groups()

        # Bound the significant digits before int() while still accepting
        # arbitrarily many leading zeroes from the documented grammar.
        max_seconds = (_MAX_UTC_NS - _MIN_UTC_NS) // NANOSECONDS_PER_SECOND
        significant = digits.lstrip("0") or "0"
        if len(significant) > 12:
            raise ValueError(f"Relative time is outside the supported range: {value!r}")
        amount = int(significant)
        delta_seconds = amount * _UNIT_SECONDS[unit]
        if delta_seconds > max_seconds:
            raise ValueError(f"Relative time is outside the supported range: {value!r}")
        cutoff = now_ns - delta_seconds * NANOSECONDS_PER_SECOND
        if not _MIN_UTC_NS <= cutoff <= _MAX_UTC_NS:
            raise ValueError(f"Relative time is outside the supported range: {value!r}")
        return cutoff

    return parse_timestamp_ns(value)


def _parse_limit(limit: int | str | None) -> int | None:
    if limit is None:
        return None
    if isinstance(limit, bool):
        raise ValueError("--limit must be an ASCII decimal integer from 0 to 5000.")
    if isinstance(limit, int):
        parsed = limit
    elif isinstance(limit, str) and re.fullmatch(r"[0-9]+", limit, re.ASCII):
        significant = limit.lstrip("0") or "0"
        if len(significant) > 4:
            raise ValueError("--limit must be an ASCII decimal integer from 0 to 5000.")
        parsed = int(significant)
    else:
        raise ValueError("--limit must be an ASCII decimal integer from 0 to 5000.")
    if not 0 <= parsed <= 5000:
        raise ValueError("--limit must be an ASCII decimal integer from 0 to 5000.")
    return parsed


def parse_k3s_log_options(
    *,
    follow: bool | None = True,
    limit: int | str | None = None,
    sort: bool = False,
    since: str | None = None,
    new: bool = False,
    timestamps: bool = True,
    verbose: bool = False,
    stream: str | None = None,
    filter_pattern: str | None = "",
    clock_ns: t.Callable[[], int] = time.time_ns,
) -> K3sLogOptions:
    """Validate CLI options and freeze the wall clock exactly once."""
    normalized_filter = filter_pattern if filter_pattern not in (None, "") else None
    parsed_limit = _parse_limit(limit)

    if stream is not None:
        raise ValueError("--stream is not supported for K3s logs.")
    requested_follow = True if follow is None else bool(follow)
    effective_follow = requested_follow and parsed_limit is None
    if normalized_filter is not None and not effective_follow:
        raise ValueError("--filter is only supported while following logs.")
    if new and since is not None:
        raise ValueError("Cannot use --new and --since together.")
    if sort and requested_follow:
        raise ValueError("--sort requires --no-follow.")

    filter_fn = None
    if normalized_filter is not None:
        try:
            # The legacy helper's debug flag prints compiler diagnostics.
            with redirect_stdout(sys.stderr):
                filter_fn = parse_regex(normalized_filter)
        except (ValueError, re.error, OverflowError, RecursionError) as error:
            raise ValueError(f"Invalid --filter pattern: {error}") from None

    # Sample even when no relative option is present so the immutable options
    # object records the single invocation-wide clock value for integration.
    captured_now_ns = clock_ns()
    if not isinstance(captured_now_ns, int) or isinstance(captured_now_ns, bool):
        raise ValueError("The wall clock must return integer epoch nanoseconds.")
    if not _MIN_UTC_NS <= captured_now_ns <= _MAX_UTC_NS:
        raise ValueError("The wall clock returned a timestamp outside the UTC datetime range.")

    cutoff_ns: int | None = None
    if new:
        cutoff_ns = captured_now_ns
    elif since is not None:
        cutoff_ns = _parse_cutoff(since, captured_now_ns)

    needs_timestamp = cutoff_ns is not None or sort
    api_timestamps = bool(timestamps) or needs_timestamp
    since_time = None
    if cutoff_ns is not None:
        since_time = _format_since_time(cutoff_ns // NANOSECONDS_PER_SECOND)

    return K3sLogOptions(
        follow=effective_follow,
        display_timestamps=bool(timestamps),
        api_timestamps=api_timestamps,
        tail_lines=500 if parsed_limit is None else parsed_limit,
        since_time=since_time,
        cutoff_ns=cutoff_ns,
        captured_now_ns=captured_now_ns,
        sort=bool(sort),
        new=bool(new),
        verbose=bool(verbose),
        filter_pattern=normalized_filter,
        filter_fn=filter_fn,
    )


def process_k3s_log_record(
    line: str,
    options: K3sLogOptions,
    *,
    source: str = "",
    sequence: int = 0,
) -> K3sLogRecord | None:
    """Apply timestamp extraction, exact cutoff, and legacy regex semantics to one line."""
    complete_line = line.removesuffix("\n")
    if complete_line != line:
        complete_line = complete_line.removesuffix("\r")
    line_ending = line[len(complete_line) :]
    timestamp_ns: int | None = None
    message = complete_line

    timestamped = _API_TIMESTAMP.fullmatch(complete_line) if options.api_timestamps else None
    if timestamped is not None:
        try:
            timestamp_ns = parse_timestamp_ns(timestamped.group(1))
        except ValueError:
            if options.cutoff_ns is not None or options.sort:
                raise ValueError("K3s returned an invalid log timestamp.") from None
        else:
            message = timestamped.group(2)
    elif options.cutoff_ns is not None or options.sort:
        raise ValueError("K3s returned a log line without a valid timestamp.")

    if options.cutoff_ns is not None:
        assert timestamp_ns is not None
        if timestamp_ns < options.cutoff_ns:
            return None

    display_text = complete_line if options.display_timestamps else message
    if options.filter_fn is not None and not options.filter_fn(display_text + line_ending):
        return None

    return K3sLogRecord(
        timestamp_ns=timestamp_ns,
        source=source,
        sequence=sequence,
        text=display_text,
    )
