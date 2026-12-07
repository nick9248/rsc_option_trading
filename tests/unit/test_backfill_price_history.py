"""The candle download: an empty window moves on, pages are unique and sorted, error bodies are refused (no network)."""

import pytest

from scripts import backfill_price_history as history

HOUR = history.HOUR_MILLISECONDS


def test_an_empty_window_moves_on_to_the_next_one_instead_of_ending_the_download():
    window = 10 * HOUR

    def fetch(cursor):                                              # no candles before hour 25, then ten per request
        if cursor < 25 * HOUR:
            return []
        return [[cursor + index * HOUR, 1, 2, 0.5, 1.5, 3, ""] for index in range(10)]
    rows = history.collect(fetch, 0, 60 * HOUR, window_milliseconds=window)
    times = [row[0] for row in rows]
    assert times == sorted(set(times)) and times[0] == 30 * HOUR and times[-1] < 60 * HOUR


def test_pages_that_overlap_are_deduplicated_and_the_end_is_respected():
    def fetch(cursor):
        return [[cursor, 1, 2, 0.5, 1.5, 3, ""], [cursor + HOUR, 1, 2, 0.5, 1.5, 3, ""]]
    rows = history.collect(fetch, 0, 5 * HOUR)
    assert [row[0] for row in rows] == [0, HOUR, 2 * HOUR, 3 * HOUR, 4 * HOUR]


def test_a_deribit_error_body_is_refused_and_an_empty_result_gives_no_candles(monkeypatch):
    monkeypatch.setattr(history, "get_json", lambda url: {"error": {"message": "bad"}})
    with pytest.raises(RuntimeError, match="error"):
        history.deribit_page("BTC", 0, HOUR)
    monkeypatch.setattr(history, "get_json", lambda url: {"result": {"ticks": [], "open": [], "high": [], "low": [], "close": [], "volume": []}})
    assert history.deribit_page("BTC", 0, HOUR) == []


def test_missing_hours_counts_the_holes_between_first_and_last_candle():
    rows = [[0], [HOUR], [3 * HOUR], [4 * HOUR]]
    assert history.missing_hours(rows) == 1 and history.missing_hours(rows[:1]) == 0 and history.missing_hours([[0], [HOUR]]) == 0
