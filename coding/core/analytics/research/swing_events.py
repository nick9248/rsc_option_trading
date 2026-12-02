"""
Sharp-move episodes, their legs, retraces and pauses, from hourly candles (pure, numpy). Used by the fade study.

Everything is measured in a DIRECTION-NORMALISED log-price space: for a rise the series are log(high), log(low), log(close); for a fall they are
-log(low), -log(high), -log(close). In that space every episode is a rise, so one code path serves both directions, and a "fade" (trading against the
move) earns the NEGATIVE of the later change in the normalised close.

Point in time: an extreme is only CONFIRMED after ``confirm_hours`` hours without a new extreme; every outcome is measured from that confirmation bar
(its close), never from the extreme itself, so a rule built on these events could have been followed in real time.
"""

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

RISE = 1
FALL = -1


@dataclass(frozen=True)
class NormalisedSeries:
    """High, low and close in direction-normalised log space (every episode is a rise there)."""

    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    direction: int


def normalise(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], direction: int) -> NormalisedSeries:
    """The three series in the space of one direction (RISE or FALL)."""
    if direction not in (RISE, FALL):
        raise ValueError("direction must be RISE (1) or FALL (-1)")
    high, low, close = (np.log(np.asarray(values, dtype=float)) for values in (highs, lows, closes))
    if direction == RISE:
        return NormalisedSeries(high, low, close, direction)
    return NormalisedSeries(-low, -high, -close, direction)


def move_threshold(fraction: float, direction: int) -> float:
    """A move of ``fraction`` (0.15 for 15%) in the normalised log space: a rise is log(1 + f), a fall is -log(1 - f)."""
    if not 0.0 < fraction < 1.0:
        raise ValueError("the move must be between 0 and 1")
    return math.log(1.0 + fraction) if direction == RISE else -math.log(1.0 - fraction)


@dataclass(frozen=True)
class Impulse:
    """One sharp move: the bar of its start (the low before), its extreme, and the bar at which the extreme was confirmed."""

    direction: int
    start_index: int
    extreme_index: int
    confirm_index: int
    size: float
    """High at the extreme minus low at the start, in normalised log units."""


def follow_extreme(high: np.ndarray, first_index: int, confirm_hours: int) -> Optional[Tuple[int, int]]:
    """
    From ``first_index``, follow new highs until ``confirm_hours`` hours pass without one.

    Returns:
        (extreme_index, confirm_index), or None when the data ends before the extreme is confirmed.
    """
    best = first_index
    for index in range(first_index, len(high)):
        if high[index] > high[best]:
            best = index
        if index - best >= confirm_hours:
            return best, best + confirm_hours
    return None


def find_impulses(series: NormalisedSeries, threshold: float, window_hours: int = 72, confirm_hours: int = 24, gap_hours: int = 336) -> List[Impulse]:
    """
    Every sharp move: the normalised close is at least ``threshold`` above the lowest low of the last ``window_hours`` hours.

    The extreme is the highest high that no higher high follows within ``confirm_hours``; the next search starts ``gap_hours`` after that
    confirmation and needs a fresh crossing of the threshold, so episodes are separate. Moves whose extreme is not yet confirmed at the end of the data are left out.
    """
    if window_hours < 1 or confirm_hours < 1 or gap_hours < 0:
        raise ValueError("window, confirmation and gap hours must be positive")
    impulses: List[Impulse] = []
    index = window_hours
    count = len(series.close)
    while index < count:
        lowest = series.low[index - window_hours:index + 1].min()
        previous_lowest = series.low[max(0, index - 1 - window_hours):index].min()
        crossed_now = series.close[index] - lowest >= threshold
        crossed_before = series.close[index - 1] - previous_lowest >= threshold
        if not crossed_now or crossed_before:                # only a FRESH crossing starts an episode (after a gap the move may already be old)
            index += 1
            continue
        peak = index - window_hours + int(np.argmax(series.high[index - window_hours:index + 1]))          # a wick high before the crossing bar counts
        followed = follow_extreme(series.high, peak, confirm_hours)
        if followed is None:
            break
        extreme, confirm = followed
        if confirm >= count:
            break
        first = max(0, extreme - window_hours)
        start = first + int(np.argmin(series.low[first:extreme + 1]))
        impulses.append(Impulse(series.direction, start, extreme, confirm, float(series.high[extreme] - series.low[start])))
        index = confirm + gap_hours
    return impulses


def fade_returns(series: NormalisedSeries, impulse: Impulse, horizons_hours: Sequence[int]) -> Dict[int, Optional[float]]:
    """
    Log return of trading AGAINST the move, from the close of the confirmation bar to each horizon (None when the data ends first).
    Positive means the move reversed.
    """
    entry = series.close[impulse.confirm_index]
    return {hours: (float(entry - series.close[impulse.confirm_index + hours]) if impulse.confirm_index + hours < len(series.close) else None)
            for hours in horizons_hours}


@dataclass(frozen=True)
class Retrace:
    """What happened after the extreme: the deepest pullback, and whether and when a second leg made a new extreme."""

    max_depth: float
    """Deepest pullback within the window as a fraction of the impulse (1.0 = the whole move given back)."""
    second_leg_hours: Optional[int]
    """Hours from the first extreme to the first new high; None when none came within the window."""
    depth_before_second_leg: Optional[float]
    """Deepest pullback between the first extreme and that new high, as a fraction of the impulse."""
    second_extreme_index: Optional[int]
    second_confirm_index: Optional[int]
    """Confirmation of the second extreme (None when there was no second leg or it is not confirmed yet)."""


def retrace(series: NormalisedSeries, impulse: Impulse, window_hours: int = 336, confirm_hours: int = 24) -> Optional[Retrace]:
    """
    Pullback depth and second leg within ``window_hours`` after the first extreme (None when the data does not cover the window).

    Depth is measured against the impulse (extreme high minus start low), so 0.5 means half of the move was given back.
    """
    end = impulse.extreme_index + window_hours
    if end >= len(series.close) or impulse.size <= 0:
        return None
    high_at_extreme = series.high[impulse.extreme_index]
    after = np.arange(impulse.extreme_index + 1, end + 1)
    new_high = after[series.high[after] > high_at_extreme]
    max_depth = float((high_at_extreme - series.low[after].min()) / impulse.size)
    if len(new_high) == 0:
        return Retrace(max_depth, None, None, None, None)
    second_start = int(new_high[0])
    depth_before = float((high_at_extreme - series.low[impulse.extreme_index + 1:second_start + 1].min()) / impulse.size)
    followed = follow_extreme(series.high, second_start, confirm_hours)
    return Retrace(max_depth, second_start - impulse.extreme_index, depth_before,
                   None if followed is None else followed[0], None if followed is None else followed[1])


def pause_hours(series: NormalisedSeries, confirm_index: int, band: float, window_hours: int = 336) -> Optional[Tuple[int, int]]:
    """
    How long the normalised close stays within +-``band`` (a fraction, 0.05 for 5%) of its close at the confirmation bar.

    Returns:
        (hours until it leaves the band, +1 if it left upward i.e. the move continued, -1 if downward i.e. it reversed), (window, 0) when it never
        left within the window, None when the data does not cover the window.
    """
    if confirm_index + window_hours >= len(series.close):
        return None
    reference = series.close[confirm_index]
    limit = math.log(1.0 + band)
    lower = -math.log(1.0 - band)
    for hours in range(1, window_hours + 1):
        change = series.close[confirm_index + hours] - reference
        if change >= limit:
            return hours, 1
        if change <= -lower:
            return hours, -1
    return window_hours, 0
