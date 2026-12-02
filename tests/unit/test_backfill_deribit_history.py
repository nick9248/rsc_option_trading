"""The history download: month ranges, paging without loss at a page border, ordering, and the atomic write (no network)."""

import csv
import gzip
import http.client
import io
import json
import ssl
import urllib.error
from datetime import datetime, timezone

import pytest

from scripts import backfill_deribit_history as history


def trade(identifier, timestamp, seq=0):
    return {"trade_id": identifier, "timestamp": timestamp, "trade_seq": seq, "instrument_name": "BTC-1JAN27-100000-C", "direction": "buy", "price": 0.01,
            "amount": 1.0, "contracts": 1.0, "iv": 60.0, "mark_price": 0.01, "index_price": 90000.0, "tick_direction": 1}


def test_months_run_from_the_first_to_the_last_inclusive_across_a_new_year():
    months = list(history.months_between(history.month_start("2025-11"), history.month_start("2026-02")))
    assert [(start.strftime("%Y-%m"), end.strftime("%Y-%m")) for start, end in months] == [
        ("2025-11", "2025-12"), ("2025-12", "2026-01"), ("2026-01", "2026-02"), ("2026-02", "2026-03")]


def test_paging_keeps_trades_that_share_the_millisecond_of_a_page_border_and_each_trade_once(monkeypatch):
    everything = [trade("a", 1000), trade("b", 2000), trade("c", 2000), trade("d", 2000), trade("e", 3000)]     # three share 2000, the page border

    def fake_page(currency, start_milliseconds, end_milliseconds):               # three trades per page, ascending, inclusive start
        rows = [row for row in everything if start_milliseconds <= row["timestamp"] <= end_milliseconds]
        return {"trades": rows[:3], "has_more": len(rows) > 3}
    monkeypatch.setattr(history, "fetch_page", fake_page)
    monkeypatch.setattr(history, "PAUSE_SECONDS", 0.0)
    result = history.download_month("BTC", datetime.fromtimestamp(0, timezone.utc), datetime.fromtimestamp(10, timezone.utc))
    assert [row["trade_id"] for row in result] == ["a", "b", "c", "d", "e"]


def test_a_page_made_of_one_millisecond_moves_on_and_non_numeric_ids_sort(monkeypatch):
    rows = [trade("ETH-2", 5000, 2), trade("ETH-1", 5000, 1)]

    def fake_page(currency, start_milliseconds, end_milliseconds):
        page = [row for row in rows if start_milliseconds <= row["timestamp"] <= end_milliseconds]
        return {"trades": page, "has_more": bool(page)}
    monkeypatch.setattr(history, "fetch_page", fake_page)
    monkeypatch.setattr(history, "PAUSE_SECONDS", 0.0)
    result = history.download_month("ETH", datetime.fromtimestamp(0, timezone.utc), datetime.fromtimestamp(10, timezone.utc))
    assert [row["trade_id"] for row in result] == ["ETH-1", "ETH-2"]


def test_a_month_is_written_whole_or_not_at_all(tmp_path):
    path = tmp_path / "BTC" / "2026-10.csv.gz"
    history.write_month(path, [trade("a", 1000)])
    assert path.exists() and not list(path.parent.glob("*.part"))
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["trade_id"] == "a" and rows[0]["iv"] == "60.0" and rows[0]["block_trade_id"] == "" and tuple(rows[0]) == history.COLUMNS


def test_a_full_page_inside_one_millisecond_is_refused_instead_of_losing_trades(monkeypatch):
    monkeypatch.setattr(history, "PAGE_SIZE", 3)
    monkeypatch.setattr(history, "fetch_page", lambda currency, start, end: {"trades": [trade(str(index), 5000) for index in range(3)], "has_more": True})
    with pytest.raises(RuntimeError, match="one millisecond"):
        history.download_month("BTC", datetime.fromtimestamp(0, timezone.utc), datetime.fromtimestamp(10, timezone.utc))


def answers(monkeypatch, *bodies):
    """Make urlopen return the bodies in turn (an exception instance is raised instead)."""
    queue = list(bodies)

    def fake(request, timeout):
        body = queue.pop(0)
        if isinstance(body, Exception):
            raise body
        return io.BytesIO(json.dumps(body).encode())
    monkeypatch.setattr(history.urllib.request, "urlopen", fake)
    monkeypatch.setattr(history.time, "sleep", lambda seconds: None)
    return queue


def test_a_permanent_error_reply_stops_at_once_with_the_servers_message(monkeypatch):
    queue = answers(monkeypatch, {"error": {"message": "bad parameter"}}, {"result": {"trades": []}})
    with pytest.raises(RuntimeError, match="bad parameter"):
        history.fetch_page("BTC", 0, 1)
    assert len(queue) == 1                                                       # not retried


def test_temporary_failures_are_retried_and_then_succeed(monkeypatch):
    good = {"result": {"trades": [], "has_more": False}}
    answers(monkeypatch, {"error": {"message": "Too many requests"}}, ssl.SSLError("reset"), http.client.IncompleteRead(b"x"), urllib.error.URLError("down"), good)
    assert history.fetch_page("BTC", 0, 1) == good["result"]


def test_a_server_that_keeps_failing_raises_after_the_last_attempt(monkeypatch):
    answers(monkeypatch, *[urllib.error.URLError("down")] * history.RETRIES)
    with pytest.raises(RuntimeError, match="kept failing"):
        history.fetch_page("BTC", 0, 1)


def test_the_arguments_are_checked():
    for arguments in (["--currency", "BTC", "--from", "2026-11", "--to", "2019-01"], ["--currency", "BTC", "--from", "nope", "--to", "2026-11"]):
        with pytest.raises(SystemExit):
            history.main(arguments)


def test_an_empty_month_is_not_written_so_it_is_asked_again(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "OUTPUT_FOLDER", tmp_path)
    monkeypatch.setattr(history, "download_month", lambda currency, start, end: [])
    history.main(["--currency", "ETH", "--from", "2019-01", "--to", "2019-01"])
    assert not list(tmp_path.rglob("*.csv.gz"))
