"""
Indicators for the fade study, computed at one hourly bar from data up to and including that bar (pure, numpy): a daily RSI and taker buy pressure.
"""

from typing import Dict, Optional

import numpy as np

HOURS_PER_DAY = 24
RELATIVE_STRENGTH_PERIODS = (7, 14, 21, 50, 100, 200)
"""RSI lengths in days."""
OVERBOUGHT = 70.0
OVERSOLD = 30.0


def daily_relative_strength(close: np.ndarray, index: int, period_days: int) -> Optional[float]:
    """
    RSI with a simple average of gains and losses over ``period_days`` daily steps, the daily closes being the hourly closes 24 hours apart ending at
    ``index`` (so the last close is the bar itself). None when there is not enough history, or when price did not move at all.
    """
    first = index - HOURS_PER_DAY * period_days
    if first < 0:
        return None
    changes = np.diff(close[first:index + 1:HOURS_PER_DAY])
    gains = changes[changes > 0].sum()
    losses = -changes[changes < 0].sum()
    if gains + losses == 0:
        return None
    return float(100.0 * gains / (gains + losses))


def moved_to_extreme(rsi: Optional[float], direction: int) -> Optional[bool]:
    """True when the RSI is stretched in the direction of the move (70 or more after a rise, 30 or less after a fall)."""
    if rsi is None:
        return None
    return rsi >= OVERBOUGHT if direction > 0 else rsi <= OVERSOLD


def relative_strength_states(close: np.ndarray, index: int, direction: int) -> Dict[int, Optional[bool]]:
    """For every RSI length: is the RSI stretched in the direction of the move at this bar?"""
    return {period: moved_to_extreme(daily_relative_strength(close, index, period), direction) for period in RELATIVE_STRENGTH_PERIODS}


def taker_pressure(taker_buy_volume: np.ndarray, volume: np.ndarray, index: int, direction: int, recent_hours: int = 24, prior_hours: int = 72
                   ) -> Optional[Dict[str, float]]:
    """
    Share of volume bought by takers in the move's direction (buying for a rise, selling for a fall) over the last ``recent_hours`` and over the
    ``prior_hours`` before that. None when the data is missing or too short.
    """
    first = index - recent_hours - prior_hours + 1
    if first < 0:
        return None
    window_buy = taker_buy_volume[first:index + 1]
    window_volume = volume[first:index + 1]
    if np.isnan(window_buy).any() or np.isnan(window_volume).any() or window_volume[:prior_hours].sum() <= 0 or window_volume[prior_hours:].sum() <= 0:
        return None
    prior = window_buy[:prior_hours].sum() / window_volume[:prior_hours].sum()
    recent = window_buy[prior_hours:].sum() / window_volume[prior_hours:].sum()
    if direction < 0:
        prior, recent = 1.0 - prior, 1.0 - recent
    return {"recent": float(recent), "prior": float(prior)}
