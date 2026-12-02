"""RSI and taker pressure with hand-calculated values."""

import numpy as np
import pytest

from coding.core.analytics.research.indicators import daily_relative_strength, moved_to_extreme, taker_pressure


def hourly_from_daily(daily):
    return np.repeat(np.asarray(daily, dtype=float), 24)


def test_rsi_is_the_share_of_gains_in_the_daily_moves_hand_calculated():
    daily = [100, 102, 101, 104, 103, 107]                       # moves +2 -1 +3 -1 +4: gains 9, losses 2
    close = hourly_from_daily(daily)
    index = 24 * 5                                               # first hour of the last day = 107 (step from 103)
    assert daily_relative_strength(close, index, 5) == pytest.approx(100 * 9 / 11)
    assert daily_relative_strength(close, index, 6) is None                    # not enough history
    assert daily_relative_strength(hourly_from_daily([5, 5, 5, 5]), 24 * 3, 3) is None   # no movement at all
    assert daily_relative_strength(hourly_from_daily([1, 2, 3, 4]), 24 * 3, 3) == 100.0


def test_stretched_means_in_the_direction_of_the_move():
    assert moved_to_extreme(75.0, 1) is True and moved_to_extreme(60.0, 1) is False
    assert moved_to_extreme(25.0, -1) is True and moved_to_extreme(40.0, -1) is False
    assert moved_to_extreme(None, 1) is None


def test_taker_pressure_is_the_buy_share_for_a_rise_and_the_sell_share_for_a_fall():
    volume = np.full(96, 10.0)
    buy = np.concatenate([np.full(72, 6.0), np.full(24, 3.0)])  # 60% buying before, 30% in the last 24 hours
    rise = taker_pressure(buy, volume, 95, 1)
    assert rise == {"recent": pytest.approx(0.3), "prior": pytest.approx(0.6)}
    fall = taker_pressure(buy, volume, 95, -1)
    assert fall == {"recent": pytest.approx(0.7), "prior": pytest.approx(0.4)}
    assert taker_pressure(buy, volume, 50, 1) is None                      # too short
    assert taker_pressure(np.full(96, np.nan), volume, 95, 1) is None      # no taker data


def test_missing_volume_in_the_window_gives_none_not_nan():
    buy = np.full(96, 5.0)
    volume = np.full(96, 10.0)
    volume[40] = np.nan
    assert taker_pressure(buy, volume, 95, 1) is None
