"""
Items known at the entry time (09:00 UTC each day) and their yes/no states (pure, pandas/numpy).

Every value uses only candles that CLOSED at or before the entry time (the last one starts one hour earlier). A continuous item gives two states, "low" (at or
below the 33rd percentile of all earlier days) and "high" (at or above the 67th); the percentiles use only days BEFORE the entry (expanding window), so no
threshold knows the future. A flag item (name starts with "flag_") gives one state, "yes". Missing values give no state (False), never a default.
"""

from typing import List, Optional, Tuple

import numpy as np
import pandas as pd

from coding.core.analytics.research.indicators import RELATIVE_STRENGTH_PERIODS, daily_relative_strength
from coding.core.analytics.research.swing_events import FALL, RISE, find_impulses, move_threshold, normalise

ENTRY_HOUR_UTC = 9
HOURS_PER_YEAR = 8760
SHARP_MOVE = 0.15
EVENT_WINDOW_HOURS = 168
MINIMUM_HISTORY_DAYS = 30
PAUSE_BAND = 0.05


def event_confirmations(candles: pd.DataFrame, direction: int) -> np.ndarray:
    """Positions (row numbers) at which a confirmed sharp move of 15% or more became known, for one direction."""
    series = normalise(candles.high.to_numpy(float), candles.low.to_numpy(float), candles.close.to_numpy(float), direction)
    return np.array([impulse.confirm_index for impulse in find_impulses(series, move_threshold(SHARP_MOVE, direction))], dtype=int)


def candle_items(candles: pd.DataFrame, other_close: Optional[pd.Series], taker: Optional[pd.DataFrame]) -> pd.DataFrame:
    """
    Items of one coin for every entry time, from hourly candles (index = candle start in ms, columns open, high, low, close, volume).

    Args:
        other_close: hourly closes of the other coin on the same index (None leaves the item out).
        taker: Binance candles with taker_buy_volume and volume on a time index (None leaves the taker items out).
    """
    close, high, low = candles.close, candles.high, candles.low
    frame = pd.DataFrame(index=candles.index)
    for label, hours in (("1h", 1), ("4h", 4), ("24h", 24), ("72h", 72), ("7d", 168), ("30d", 720)):
        frame[f"return_{label}"] = close / close.shift(hours) - 1.0
    log_return = np.log(close).diff()
    for label, hours in (("1d", 24), ("7d", 168), ("30d", 720)):
        frame[f"realised_volatility_{label}"] = log_return.rolling(hours).std() * np.sqrt(HOURS_PER_YEAR)
    frame["volatility_ratio_1d_30d"] = frame.realised_volatility_1d / frame.realised_volatility_30d
    day_range = (high.rolling(24).max() - low.rolling(24).min()) / close
    frame["range_expansion"] = day_range / day_range.rolling(480).mean()
    for hours in (1200, 2400, 4800):
        frame[f"distance_average_{hours // 24}d"] = close / close.rolling(hours).mean() - 1.0
    average_200 = close.rolling(4800).mean()
    frame["slope_average_200d"] = average_200 / average_200.shift(720) - 1.0
    for hours in (720, 2160):
        frame[f"distance_high_{hours // 24}d"] = close / high.rolling(hours).max() - 1.0
        frame[f"distance_low_{hours // 24}d"] = close / low.rolling(hours).min() - 1.0
    positions = np.arange(len(candles))
    values = close.to_numpy(float)
    for period in RELATIVE_STRENGTH_PERIODS:
        frame[f"relative_strength_{period}d"] = [np.nan if (rsi := daily_relative_strength(values, int(i), period)) is None else rsi for i in positions]
    frame["flag_rise_15_in_72h"] = (close / low.rolling(73).min() - 1.0 >= SHARP_MOVE).astype(float)
    frame["flag_fall_15_in_72h"] = (1.0 - close / high.rolling(73).max() >= SHARP_MOVE).astype(float)
    pause_range = (high.rolling(48).max() - low.rolling(48).min()) / close
    for direction, name in ((RISE, "rise"), (FALL, "fall")):
        marker = np.zeros(len(candles))
        marker[event_confirmations(candles, direction)] = 1.0
        recent = pd.Series(marker, index=candles.index).rolling(EVENT_WINDOW_HOURS).max() > 0
        frame[f"flag_confirmed_{name}_event_7d"] = recent.astype(float)
        frame[f"flag_pause_after_{name}_event"] = (recent & (pause_range <= PAUSE_BAND)).astype(float)
    if taker is not None:
        share = (taker.taker_buy_volume.rolling(24).sum() / taker.volume.rolling(24).sum()).reindex(candles.index)
        share_72 = (taker.taker_buy_volume.rolling(72).sum() / taker.volume.rolling(72).sum()).reindex(candles.index)
        frame["taker_buy_share_24h"], frame["taker_buy_share_72h"] = share, share_72
        frame["taker_buy_share_change"] = share - share_72
    if other_close is not None:
        frame["other_coin_return_24h"] = other_close / other_close.shift(24) - 1.0
    stamp = pd.to_datetime(frame.index, unit="ms", utc=True)
    frame["flag_weekend"] = (stamp.dayofweek >= 5).astype(float)
    entry_rows = frame[stamp.hour == ENTRY_HOUR_UTC - 1].copy()
    entry_rows.index = entry_rows.index + 3_600_000
    return entry_rows


def tercile_states(items: pd.DataFrame) -> pd.DataFrame:
    """
    Boolean states for every entry: "<item>|low" and "<item>|high" for continuous items, "<item>|yes" for flags.
    Percentiles come from the days before each entry only.
    """
    states = {}
    for column in items.columns:
        series = items[column]
        if column.startswith("flag_"):
            states[f"{column}|yes"] = (series == 1.0).to_numpy()
            continue
        low = series.expanding(min_periods=MINIMUM_HISTORY_DAYS).quantile(1 / 3).shift(1)
        high = series.expanding(min_periods=MINIMUM_HISTORY_DAYS).quantile(2 / 3).shift(1)
        states[f"{column}|low"] = (series <= low).to_numpy()
        states[f"{column}|high"] = (series >= high).to_numpy()
    return pd.DataFrame(states, index=items.index)
