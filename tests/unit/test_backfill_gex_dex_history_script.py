"""The command line of the recalculation script: it must not reach rows the collector computed correctly."""
from datetime import datetime, timezone

import pytest

from scripts.backfill_gex_dex_history import FIRST_CORRECT_HOUR, parse_args


def test_the_default_end_is_the_first_correct_hour_and_nothing_is_written():
    arguments = parse_args([])

    assert arguments.before == FIRST_CORRECT_HOUR
    assert arguments.apply is False


def test_an_end_given_with_an_offset_is_converted_to_utc():
    arguments = parse_args(["--before", "2026-07-13T19:00+02:00"])

    assert arguments.before == datetime(2026, 7, 13, 17, 0, tzinfo=timezone.utc)


def test_an_end_that_would_overwrite_correct_rows_is_refused():
    with pytest.raises(SystemExit):
        parse_args(["--before", "2026-12-01T00:00"])
