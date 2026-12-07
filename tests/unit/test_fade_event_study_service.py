"""The fade study service: the sealed test period never leaks, the candle loader refuses bad files, the benchmark ends before the cut-off."""

import csv
import gzip

import numpy as np
import pytest

from coding.core.analytics.research.swing_events import RISE, normalise
from coding.service.research import fade_event_study_service as service

HOUR = 3_600_000
CUT = int(service.TRAIN_END.timestamp() * 1000)


def candles_with_tail(tail_closes, seed=1):
    """About 100 days before the cut-off with a sharp rise and a fall inside it, then the given closes after the cut-off."""
    rng = np.random.default_rng(seed)
    before = 100 * 24
    path = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, before)))
    path[2000:2040] = np.linspace(path[1999], path[1999] * 1.3, 40)                     # a +30% rise inside the train period
    closes = np.concatenate([path, np.asarray(tail_closes, dtype=float)])
    times = CUT - before * HOUR + np.arange(len(closes)) * HOUR
    return service.Candles("BTC", times.astype(float), closes * 1.001, closes * 0.999, closes, None, np.ones(len(closes)))


def test_only_the_train_period_may_be_studied():
    with pytest.raises(ValueError, match="train"):
        service.build_events(candles_with_tail([100.0] * 500), RISE, 0.15, 24, period="test")


def test_nothing_at_or_after_the_cut_off_changes_an_event_a_confirmation_or_an_outcome():
    quiet = service.build_events(candles_with_tail(np.full(2000, 100.0)), RISE, 0.15, 24)
    wild = service.build_events(candles_with_tail(100 * np.exp(np.cumsum(np.full(2000, 0.01)))), RISE, 0.15, 24)          # +1% an hour after the cut
    assert quiet and [(e["confirm_ms"], e["size"], e["returns"], e["baseline"]) for e in quiet] == [(e["confirm_ms"], e["size"], e["returns"], e["baseline"]) for e in wild]
    assert all(event["confirm_ms"] < CUT for event in wild)


def test_the_benchmark_uses_only_hours_whose_horizon_ends_before_the_cut_off():
    candles = candles_with_tail(np.full(2000, 100.0))
    series = normalise(candles.high, candles.low, candles.close, RISE)
    horizon = 168
    value = service.baseline_fade(series, candles.time_ms, CUT, horizon)
    last_usable = int(np.searchsorted(candles.time_ms, CUT)) - horizon - 1
    expected = float(np.mean(series.close[:last_usable + 1] - series.close[horizon:last_usable + 1 + horizon]))
    assert value == pytest.approx(expected)
    assert service.baseline_fade(series, candles.time_ms, int(candles.time_ms[0]), horizon) is None            # no hour qualifies


def write_candles(folder, rows):
    folder.mkdir(parents=True, exist_ok=True)
    with gzip.open(folder / "deribit_BTC_1h.csv.gz", "wt", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("time_ms", "open", "high", "low", "close", "volume", "taker_buy_volume"))
        writer.writerows(rows)


def test_the_loader_reads_complete_files_and_refuses_gaps_and_empty_files(tmp_path):
    good = [(1000 * HOUR + index * HOUR, 1, 2, 0.5, 1.5, 10, "") for index in range(5)]
    write_candles(tmp_path, good)
    loaded = service.load_candles("BTC", folder=tmp_path)
    assert len(loaded.close) == 5 and loaded.taker_buy_volume is None
    write_candles(tmp_path, good[:2] + good[3:])                                       # one hour missing
    with pytest.raises(ValueError, match="gaps"):
        service.load_candles("BTC", folder=tmp_path)
    write_candles(tmp_path, [])
    with pytest.raises(ValueError, match="no rows"):
        service.load_candles("BTC", folder=tmp_path)


def test_the_tail_benchmark_counts_hours_whose_next_four_weeks_fell_by_the_size_hand_checked():
    closes = np.concatenate([np.full(1000, 100.0), np.full(2000, 85.0)])                  # one 15% fall at hour 1000
    times = np.arange(len(closes), dtype=float) * HOUR
    series = normalise(closes, closes, closes, RISE)
    shares = service.baseline_tail(series, times, int(times[-1]) + HOUR)
    window = service.TAIL_HORIZON_HOURS
    usable = range(len(closes) - 1 - window + 1)
    for size in (0.10, 0.15):
        hits = sum(1 for hour in usable if closes[hour + 1:hour + 1 + window].min() <= closes[hour] * (1 - size) + 1e-9)
        assert shares[size] == pytest.approx(hits / len(usable))
    assert 0.2 < shares[0.10] < 0.4 and shares[0.10] == shares[0.15]          # hours 328..999 see the fall: 672 of 2329
    assert service.baseline_tail(series, times, int(times[100])) is None
