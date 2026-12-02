"""The history download: month ranges, paging without loss at a page border, ordering, and the atomic write (no network)."""

import csv
import gzip
from datetime import datetime, timezone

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

    def fake_page(currency, start_ms, end_ms):                       # three trades per page, ascending, inclusive start
        rows = [row for row in everything if start_ms <= row["timestamp"] <= end_ms]
        return {"trades": rows[:3], "has_more": len(rows) > 3}
    monkeypatch.setattr(history, "fetch_page", fake_page)
    monkeypatch.setattr(history, "PAUSE_SECONDS", 0.0)
    result = history.download_month("BTC", datetime.fromtimestamp(0, timezone.utc), datetime.fromtimestamp(10, timezone.utc))
    assert [row["trade_id"] for row in result] == ["a", "b", "c", "d", "e"]


def test_a_page_made_of_one_millisecond_moves_on_and_non_numeric_ids_sort(monkeypatch):
    rows = [trade("ETH-2", 5000, 2), trade("ETH-1", 5000, 1)]

    def fake_page(currency, start_ms, end_ms):
        page = [row for row in rows if start_ms <= row["timestamp"] <= end_ms]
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
    monkeypatch.setattr(history, "fetch_page", lambda currency, start, end: {"trades": [trade(str(i), 5000) for i in range(3)], "has_more": True})
    try:
        history.download_month("BTC", datetime.fromtimestamp(0, timezone.utc), datetime.fromtimestamp(10, timezone.utc))
    except RuntimeError as error:
        assert "one millisecond" in str(error)
    else:
        raise AssertionError("the loss was not refused")


def test_an_error_answer_stops_at_once_with_the_servers_message(monkeypatch):
    import io
    import json
    monkeypatch.setattr(history.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps({"error": {"message": "bad parameter"}}).encode()))
    try:
        history.fetch_page("BTC", 0, 1)
    except RuntimeError as error:
        assert "bad parameter" in str(error)
    else:
        raise AssertionError("an error body was accepted")


def test_the_arguments_are_checked(capsys):
    import pytest
    for arguments in (["--currency", "BTC", "--from", "2026-11", "--to", "2019-01"], ["--currency", "BTC", "--from", "nope", "--to", "2019-01"]):
        with pytest.raises(SystemExit):
            history.main(arguments)
