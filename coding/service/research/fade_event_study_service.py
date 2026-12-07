"""
Builds the event table of the fade study from the downloaded hourly candles (read only, point in time).

Every event is a sharp move (see core.analytics.research.swing_events) whose extreme was CONFIRMED before the cut-off date of the period studied; events,
confirmations and outcomes use only point-in-time candles. The one exception is the benchmark (see baseline_fade), a full-sample average of the train
period. The test period (from 2024-01-01) is never read here: only "train" is accepted until the protocol's one-time test.
"""

import csv
import gzip
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from coding.core.analytics.research.indicators import relative_strength_states, taker_pressure
from coding.core.analytics.research.swing_events import (
    NormalisedSeries, fade_returns, find_impulses, move_threshold, normalise, pause_hours, retrace)

logger = logging.getLogger(__name__)

CANDLE_FOLDER = Path(__file__).parents[3] / "output" / "history" / "candles"
TRAIN_END = datetime(2024, 1, 1, tzinfo=timezone.utc)
"""The protocol's split: events confirmed before this date are TRAIN; later ones are the sealed test period."""
HORIZONS_HOURS = (168, 336, 672, 1344)
"""1, 2, 4 and 8 weeks."""
REGIME_HOURS = 4800
"""200 days of hourly closes."""
RETRACE_WINDOW_HOURS = 336
PAUSE_BANDS = (0.03, 0.05, 0.08)
TAIL_HORIZON_HOURS = 672
TAIL_SIZES = (0.10, 0.15)
"""A reversal of 10 or 15% (against the move) within 4 weeks: the kind of move a far out-of-the-money option needs."""
WEEK_MILLISECONDS = 7 * 24 * 3_600_000


@dataclass(frozen=True)
class Candles:
    """Hourly candles of one coin."""

    currency: str
    time_ms: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    taker_buy_volume: Optional[np.ndarray]
    volume: np.ndarray


def load_candles(currency: str, source: str = "deribit", folder: Path = CANDLE_FOLDER) -> Candles:
    """
    The downloaded candles of one coin and source, with missing hours refused.

    Raises:
        ValueError: when the series has a gap (a missing hour would silently shift every hour-based measure).
    """
    rows = []
    with gzip.open(folder / f"{source}_{currency}_1h.csv.gz", "rt", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            rows.append((int(row["time_ms"]), float(row["high"]), float(row["low"]), float(row["close"]), float(row["volume"]),
                         float(row["taker_buy_volume"]) if row["taker_buy_volume"] else np.nan))
    if not rows:
        raise ValueError(f"{source} {currency}: the candle file has no rows (run scripts.backfill_price_history)")
    data = np.array(rows, dtype=float)
    if len(data) > 1 and (np.diff(data[:, 0]) != 3_600_000).any():
        raise ValueError(f"{source} {currency}: the hourly series has gaps")
    return Candles(currency, data[:, 0], data[:, 1], data[:, 2], data[:, 3], None if np.isnan(data[:, 5]).all() else data[:, 5], data[:, 4])


def baseline_fade(series: NormalisedSeries, time_ms: np.ndarray, end_ms: int, horizon: int) -> Optional[float]:
    """
    Mean fade log return from EVERY hour before ``end_ms`` whose horizon ends before it: the average drift against a move, the benchmark.

    It is a FULL-SAMPLE benchmark of the train period, so an event is compared with drift that includes later years: acceptable for discovery only, a
    rule judged on the test period must use a benchmark known at the time. None when no hour qualifies.
    """
    usable = np.where(time_ms < end_ms)[0]
    usable = usable[usable + horizon < len(series.close)]
    usable = usable[time_ms[usable + horizon] < end_ms]
    return float(np.mean(series.close[usable] - series.close[usable + horizon])) if len(usable) else None


def reversal_threshold(size: float) -> float:
    """A reversal of the given size (0.10 for 10%) in the normalised log space (the price falls by that share, whatever the original direction)."""
    return -float(np.log(1.0 - size))


def baseline_tail(series: NormalisedSeries, time_ms: np.ndarray, end_ms: int) -> Optional[Dict[float, float]]:
    """Share of EVERY hour before end_ms (its 4-week window also ending before it) whose next 4 weeks reversed by each tail size. Full-sample benchmark."""
    cut = int(np.searchsorted(time_ms, end_ms))
    lows = series.low[1:cut]
    if len(lows) < TAIL_HORIZON_HOURS:
        return None
    lowest_after = np.lib.stride_tricks.sliding_window_view(lows, TAIL_HORIZON_HOURS).min(axis=1)
    reversal = series.close[:len(lowest_after)] - lowest_after
    return {size: float(np.mean(reversal >= reversal_threshold(size))) for size in TAIL_SIZES}


def train_tail_benchmark(candles: Candles, direction: int) -> Optional[Dict[float, float]]:
    """baseline_tail of one coin and direction over the train period (depends on neither move size nor confirmation time)."""
    end_ms = int(TRAIN_END.timestamp() * 1000)
    cut = int(np.searchsorted(candles.time_ms, end_ms))
    series = normalise(candles.high[:cut], candles.low[:cut], candles.close[:cut], direction)
    return baseline_tail(series, candles.time_ms[:cut], end_ms)


def build_events(candles: Candles, direction: int, fraction: float, confirm_hours: int, period: str = "train",
                 taker: Optional[Candles] = None, tail_benchmark: Optional[Dict[float, float]] = None) -> List[Dict]:
    """
    The events of one coin, direction, move size and confirmation time, with their outcomes and context.

    Args:
        taker: Binance candles of the same coin (hourly, with taker buy volume) for the pressure feature; None leaves it out.
        tail_benchmark: Result of baseline_tail for this coin and direction; computed here when None (pass it in to avoid repeating the heavy step).
        period: Only "train" is accepted: the test period must not be read before the protocol's one-time test.

    Raises:
        ValueError: for any other period.
    """
    if period != "train":
        raise ValueError("only the train period may be studied before the one-time test")
    end_ms = int(TRAIN_END.timestamp() * 1000)
    series = normalise(candles.high, candles.low, candles.close, direction)
    # the analysis sees only train candles: nothing after the cut-off can leak into an event, a confirmation or an outcome
    cut = int(np.searchsorted(candles.time_ms, end_ms))
    train = NormalisedSeries(series.high[:cut], series.low[:cut], series.close[:cut], direction)
    impulses = find_impulses(train, move_threshold(fraction, direction), confirm_hours=confirm_hours)
    baselines = {horizon: baseline_fade(train, candles.time_ms[:cut], end_ms, horizon) for horizon in HORIZONS_HOURS}
    tails = tail_benchmark if tail_benchmark is not None else baseline_tail(train, candles.time_ms, end_ms)
    if taker is not None and taker.taker_buy_volume is None:
        raise ValueError(f"{taker.currency}: the taker candles have no taker buy volume")
    has_taker = taker is not None
    taker_index = {int(moment): position for position, moment in enumerate(taker.time_ms)} if has_taker else {}
    events = []
    for impulse in impulses:
        confirm = impulse.confirm_index
        # the regime in the ORIGINAL price space (the normalised space is inverted for falls): is the price above its 200-day average at confirmation?
        original_average = np.mean(candles.close[max(0, confirm - REGIME_HOURS):confirm + 1]) if confirm >= REGIME_HOURS else np.nan
        price_above_average = None if np.isnan(original_average) else bool(candles.close[confirm] >= original_average)
        returns = fade_returns(train, impulse, HORIZONS_HOURS)
        path = retrace(train, impulse, RETRACE_WINDOW_HOURS, confirm_hours)
        second_returns = None
        if path is not None and path.second_confirm_index is not None:
            second = type(impulse)(direction, impulse.start_index, path.second_extreme_index, path.second_confirm_index, impulse.size)
            second_returns = fade_returns(train, second, HORIZONS_HOURS)
        window = train.low[confirm + 1:confirm + 1 + TAIL_HORIZON_HOURS]
        reversal = float(train.close[confirm] - window.min()) if len(window) == TAIL_HORIZON_HOURS else None
        position = taker_index.get(int(candles.time_ms[confirm]))
        pressure = taker_pressure(taker.taker_buy_volume, taker.volume, position, direction) if position is not None else None
        events.append({
            "reversal": reversal, "baseline_tail": tails, "relative_strength_stretched": relative_strength_states(candles.close, confirm, direction), "pressure": pressure,
            "currency": candles.currency, "direction": direction, "fraction": fraction, "confirm_hours": confirm_hours,
            "confirm_ms": int(candles.time_ms[confirm]), "extreme_ms": int(candles.time_ms[impulse.extreme_index]), "size": impulse.size,
            "cluster": int(candles.time_ms[confirm]) // WEEK_MILLISECONDS, "returns": returns, "baseline": baselines,
            "price_above_average": price_above_average, "retrace": path, "second_returns": second_returns,
            "pauses": {band: pause_hours(train, confirm, band, RETRACE_WINDOW_HOURS) for band in PAUSE_BANDS}})
    return events
