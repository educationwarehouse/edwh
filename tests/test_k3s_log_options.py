from __future__ import annotations

import pytest

from edwh.k3s_log_options import (
    K3sLogOptions,
    NANOSECONDS_PER_SECOND,
    parse_k3s_log_options,
    parse_timestamp_ns,
    process_k3s_log_record,
)

NOW = parse_timestamp_ns("2024-05-03T12:00:00.123456789Z")


def fixed_clock():
    return lambda: NOW


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2024-05-03T12:00:00Z", 1_714_737_600 * NANOSECONDS_PER_SECOND),
        ("2024-05-03T12:00:00", 1_714_737_600 * NANOSECONDS_PER_SECOND),
        ("2024-05-03T12:00:00.1Z", 1_714_737_600 * NANOSECONDS_PER_SECOND + 100_000_000),
        ("2024-05-03T14:00:00.000000001+02:00", 1_714_737_600 * NANOSECONDS_PER_SECOND + 1),
        ("2024-05-03T07:00:00-05:00", 1_714_737_600 * NANOSECONDS_PER_SECOND),
    ],
)
def test_absolute_timestamps_are_exact_utc_nanoseconds(value, expected):
    assert parse_timestamp_ns(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "0000-01-01T00:00:00Z",
        "2024-02-30T00:00:00Z",
        "2024-01-01t00:00:00Z",
        "2024-01-01T00:00:00z",
        "2024-01-01T00:00:60Z",
        "2024-01-01T00:00:00.1234567890Z",
        "2024-01-01T00:00:00+24:00",
        "2024-01-01T00:00:00+00:60",
        "2024-01-01T00:00:00 ",
        " 2024-01-01T00:00:00Z",
        "2024-01-01T00:00:00.\u0661Z",
        "0001-01-01T00:00:00+00:01",
        "9999-12-31T23:59:59-00:01",
    ],
)
def test_absolute_timestamp_rejects_invalid_grammar_and_utc_overflow(value):
    with pytest.raises(ValueError):
        parse_timestamp_ns(value)


def test_extreme_supported_utc_boundaries_parse():
    assert parse_timestamp_ns("0001-01-01T00:00:00Z") < parse_timestamp_ns("1970-01-01T00:00:00Z")
    assert parse_timestamp_ns("9999-12-31T23:59:59.999999999Z") > parse_timestamp_ns("2030-01-01T00:00:00Z")
    assert parse_k3s_log_options(since="0001-01-01T00:00:00.1Z").since_time == "0001-01-01T00:00:00Z"
    assert parse_k3s_log_options(since="9999-12-31T23:59:59.999999999Z").since_time == "9999-12-31T23:59:59Z"


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("1s", 1),
        ("00030m", 1_800),
        ("2h", 7_200),
        ("1d", 86_400),
        ("1 second", 1),
        ("2 minutes", 120),
        ("3 hour", 10_800),
        ("4 days", 345_600),
        (("0" * 10_000) + "1s", 1),
    ],
)
def test_relative_time_uses_one_sampled_clock(value, seconds):
    calls = 0

    def clock():
        nonlocal calls
        calls += 1
        return NOW

    options = parse_k3s_log_options(since=value, timestamps=False, clock_ns=clock)
    assert calls == 1
    assert options.cutoff_ns == NOW - seconds * NANOSECONDS_PER_SECOND
    assert options.since_time is not None
    assert options.since_time.endswith("Z")
    assert options.api_timestamps is True
    assert options.display_timestamps is False


@pytest.mark.parametrize(
    "value",
    [
        "NOW",
        "1S",
        "1 s",
        "1  second",
        "1 hour ",
        "1week",
        "\u0661s",
        "9" * 10_000 + "d",
    ],
)
def test_invalid_or_extreme_relative_values_fail(value):
    with pytest.raises(ValueError):
        parse_k3s_log_options(since=value, clock_ns=fixed_clock())


def test_relative_underflow_is_rejected():
    min_ns = parse_timestamp_ns("0001-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="outside the supported range"):
        parse_k3s_log_options(since="1s", clock_ns=lambda: min_ns)


def test_now_and_new_share_the_single_clock_sample():
    calls = 0

    def clock():
        nonlocal calls
        calls += 1
        return NOW

    now_options = parse_k3s_log_options(since="now", clock_ns=clock)
    new_options = parse_k3s_log_options(new=True, clock_ns=clock)
    assert calls == 2
    assert now_options.cutoff_ns == NOW
    assert new_options.cutoff_ns == NOW
    assert new_options.new


def test_since_time_is_floored_to_whole_second():
    options = parse_k3s_log_options(since="2024-05-03T12:00:00.999999999Z", clock_ns=fixed_clock())
    assert options.since_time == "2024-05-03T12:00:00Z"
    assert options.cutoff_ns == 1_714_737_600 * NANOSECONDS_PER_SECOND + 999_999_999
    before_epoch = parse_k3s_log_options(since="1969-12-31T23:59:59.999999999Z", clock_ns=fixed_clock())
    assert before_epoch.cutoff_ns == -1
    assert before_epoch.since_time == "1969-12-31T23:59:59Z"


@pytest.mark.parametrize(("limit", "expected"), [(0, 0), ("0", 0), ("000000", 0), ("5000", 5000)])
def test_tail_limit_accepts_zero_and_bounds(limit, expected):
    options = parse_k3s_log_options(limit=limit, clock_ns=fixed_clock())
    assert options.follow is False
    assert options.tail_lines == expected


@pytest.mark.parametrize("limit", [-1, 5001, True, "\uff15", "+1", "-1", "1.0", "50000"])
def test_tail_limit_rejects_non_ascii_or_out_of_range(limit):
    with pytest.raises(ValueError, match="--limit"):
        parse_k3s_log_options(limit=limit, clock_ns=fixed_clock())


def test_snapshot_and_follow_have_an_explicit_default_tail():
    snapshot = parse_k3s_log_options(follow=False, clock_ns=fixed_clock())
    follow = parse_k3s_log_options(clock_ns=fixed_clock())
    assert snapshot.tail_lines == 500
    assert snapshot.follow is False
    assert follow.tail_lines == 500
    assert follow.follow is True


def test_omitted_options_keep_follow_defaults():
    options = parse_k3s_log_options(clock_ns=fixed_clock())
    assert options.cutoff_ns is None
    assert options.filter_pattern is None
    assert options.follow is True
    assert options.tail_lines == 500


@pytest.mark.parametrize("kwargs", [{"since": ""}, {"limit": ""}, {"stream": ""}])
def test_empty_explicit_values_are_distinct_from_none_defaults(kwargs):
    with pytest.raises(ValueError):
        parse_k3s_log_options(clock_ns=fixed_clock(), **kwargs)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"stream": "stdout"}, "--stream"),
        ({"filter_pattern": "keep", "follow": False}, "--filter"),
        ({"filter_pattern": "keep", "limit": 0}, "--filter"),
        ({"sort": True}, "--sort"),
        ({"sort": True, "limit": 2}, "--sort"),
        ({"new": True, "since": "now"}, "--new"),
    ],
)
def test_invalid_flag_combinations_fail_before_clock(kwargs, message):
    calls = 0

    def clock():
        nonlocal calls
        calls += 1
        return NOW

    with pytest.raises(ValueError, match=message):
        parse_k3s_log_options(clock_ns=clock, **kwargs)
    assert calls == 0


def test_sort_forces_api_timestamp_without_changing_display_flag():
    options = parse_k3s_log_options(sort=True, follow=False, timestamps=False, clock_ns=fixed_clock())
    assert options.sort
    assert options.follow is False
    assert options.api_timestamps is True
    assert options.display_timestamps is False


@pytest.mark.parametrize(
    ("pattern", "line", "included"),
    [
        ("keep", "2024-05-03T12:00:00Z Keep this", False),
        ("/keep/i", "2024-05-03T12:00:00Z KEEP this", True),
        ("/keep/v", "2024-05-03T12:00:00Z unrelated", True),
        ("/keep/v", "2024-05-03T12:00:00Z keep this", False),
        ("foo/bar", "2024-05-03T12:00:00Z foo/bar", True),
        (r"keep\n", "2024-05-03T12:00:00Z keep\n", True),
    ],
)
def test_regex_filter_matches_released_helper_semantics(pattern, line, included):
    options = parse_k3s_log_options(filter_pattern=pattern, clock_ns=fixed_clock())
    assert (process_k3s_log_record(line, options) is not None) is included


def test_invalid_regex_is_rejected_during_option_parsing():
    with pytest.raises(ValueError, match="Invalid --filter pattern"):
        parse_k3s_log_options(filter_pattern="/[/", clock_ns=fixed_clock())


def test_regex_debug_diagnostics_go_to_stderr(capsys):
    parse_k3s_log_options(filter_pattern="/keep/d", clock_ns=fixed_clock())
    streams = capsys.readouterr()
    assert streams.out == ""
    assert "LITERAL" in streams.err


def test_exact_inclusive_cutoff_filters_markers_one_nanosecond_apart():
    cutoff = "2024-05-03T12:00:00.123456789Z"
    options = parse_k3s_log_options(since=cutoff, timestamps=False, clock_ns=fixed_clock())
    before = process_k3s_log_record("2024-05-03T12:00:00.123456788Z before", options)
    exact = process_k3s_log_record("2024-05-03T12:00:00.123456789Z exact", options)
    after = process_k3s_log_record("2024-05-03T12:00:00.123456790Z after", options)
    assert before is None
    assert exact is not None and exact.text == "exact"
    assert after is not None and after.text == "after"
    assert exact.timestamp_ns == NOW


def test_missing_or_invalid_required_timestamp_is_a_record_error():
    options = parse_k3s_log_options(since="now", clock_ns=fixed_clock())
    with pytest.raises(ValueError, match="without a valid timestamp"):
        process_k3s_log_record("no timestamp", options)
    with pytest.raises(ValueError, match="without a valid timestamp"):
        process_k3s_log_record("2024-05-03T12:00:00 no zone", options)
    with pytest.raises(ValueError, match="invalid log timestamp"):
        process_k3s_log_record("2024-02-30T00:00:00Z malformed", options)


def test_sort_key_is_timestamp_then_source_then_sequence():
    options = parse_k3s_log_options(sort=True, follow=False, clock_ns=fixed_clock())
    record = process_k3s_log_record(
        "2024-05-03T12:00:00.000000001Z hello\n",
        options,
        source="api/pod-1/main",
        sequence=4,
    )
    assert record is not None
    assert record.text == "2024-05-03T12:00:00.000000001Z hello"
    assert record.sort_key == (parse_timestamp_ns("2024-05-03T12:00:00.000000001Z"), "api/pod-1/main", 4)


def test_timestamp_is_not_displayed_when_only_filtering_needs_it():
    options = parse_k3s_log_options(since="now", timestamps=False, clock_ns=fixed_clock())
    record = process_k3s_log_record("2024-05-03T12:00:00.123456789Z message", options)
    assert record is not None
    assert record.text == "message"


def test_hidden_api_timestamp_does_not_change_no_timestamp_filter_semantics():
    options = parse_k3s_log_options(
        since="now",
        timestamps=False,
        filter_pattern="2024",
        clock_ns=fixed_clock(),
    )
    assert process_k3s_log_record("2024-05-03T12:00:00.123456789Z message", options) is None


def test_non_timestamp_api_output_is_supported_when_timestamp_is_not_required():
    options = parse_k3s_log_options(timestamps=False, clock_ns=fixed_clock())
    record = process_k3s_log_record("plain message", options)
    assert record is not None
    assert record.timestamp_ns is None
    assert record.text == "plain message"
    with pytest.raises(ValueError, match="required"):
        _ = record.sort_key


def test_options_type_is_immutable():
    options = parse_k3s_log_options(clock_ns=fixed_clock())
    assert isinstance(options, K3sLogOptions)
    with pytest.raises(AttributeError):
        options.follow = False  # type: ignore[misc]
