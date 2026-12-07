"""Impulses, legs, retraces and pauses on synthetic hourly series with known answers."""

import math

import numpy as np
import pytest

from coding.core.analytics.research.swing_events import (
    FALL, RISE, fade_returns, find_impulses, move_threshold, normalise, pause_hours, retrace)


def series_from_closes(closes, wick=0.0):
    closes = np.asarray(closes, dtype=float)
    return closes * (1 + wick), closes * (1 - wick), closes


def flat_then(path, lead=100, tail=400):
    """100 flat hours, the given path, then a long flat tail at the last value."""
    return np.concatenate([np.full(lead, path[0]), np.asarray(path, dtype=float), np.full(tail, path[-1])])


def test_a_rise_is_found_with_its_start_extreme_and_confirmation_and_size_hand_checked():
    path = np.concatenate([np.linspace(100, 130, 40)])                      # +30% over 40 hours, then flat
    closes = flat_then(path)
    highs, lows, closes = series_from_closes(closes)
    series = normalise(highs, lows, closes, RISE)
    impulses = find_impulses(series, move_threshold(0.15, RISE), confirm_hours=24)
    assert len(impulses) == 1
    impulse = impulses[0]
    assert closes[impulse.start_index] == 100.0 and impulse.start_index < 100          # the flat lead before the rise
    assert closes[impulse.extreme_index] == 130.0 and impulse.extreme_index == 100 + 39
    assert impulse.confirm_index == impulse.extreme_index + 24
    assert impulse.size == pytest.approx(math.log(1.30))


def test_a_fall_is_the_same_code_path_in_the_inverted_space():
    closes = flat_then(np.linspace(100, 70, 40))                              # -30%
    highs, lows, closes = series_from_closes(closes)
    series = normalise(highs, lows, closes, FALL)
    impulses = find_impulses(series, move_threshold(0.20, FALL), confirm_hours=24)
    assert len(impulses) == 1 and closes[impulses[0].extreme_index] == 70.0
    assert impulses[0].size == pytest.approx(-math.log(0.70))
    assert find_impulses(normalise(highs, lows, closes, RISE), move_threshold(0.15, RISE)) == []        # no rise in a fall


def test_a_move_below_the_threshold_or_whose_extreme_is_not_confirmed_yet_is_not_an_event():
    highs, lows, closes = series_from_closes(flat_then(np.linspace(100, 110, 40)))
    assert find_impulses(normalise(highs, lows, closes, RISE), move_threshold(0.15, RISE)) == []
    still_rising = np.concatenate([np.full(100, 100.0), np.linspace(100, 140, 40)])        # data ends at the top: no confirmation possible
    highs, lows, closes = series_from_closes(still_rising)
    assert find_impulses(normalise(highs, lows, closes, RISE), move_threshold(0.15, RISE), confirm_hours=24) == []


def test_fade_returns_are_the_negative_of_the_later_change_and_none_beyond_the_data():
    path = np.concatenate([np.linspace(100, 130, 40), np.linspace(130, 104, 200)])            # a rise, then it gives back most
    highs, lows, closes = series_from_closes(np.concatenate([np.full(100, 100.0), path, np.full(300, 104.0)]))
    series = normalise(highs, lows, closes, RISE)
    impulse = find_impulses(series, move_threshold(0.15, RISE), confirm_hours=24)[0]
    returns = fade_returns(series, impulse, (24, 100, 10_000))
    entry = closes[impulse.confirm_index]
    assert returns[100] == pytest.approx(math.log(entry / closes[impulse.confirm_index + 100])) and returns[100] > 0
    assert returns[10_000] is None


def build_two_legs():
    """Rise 100 to 130, pull back to 118 (depth 0.4 of the 30 point move), second leg to 140, then flat."""
    leg_one = np.linspace(100, 130, 30)
    pullback = np.linspace(130, 118, 30)
    leg_two = np.linspace(118, 140, 30)
    return flat_then(np.concatenate([leg_one, pullback, leg_two]), tail=700)


def test_retrace_depth_and_the_second_leg_are_measured_against_the_impulse():
    highs, lows, closes = series_from_closes(build_two_legs())
    series = normalise(highs, lows, closes, RISE)
    # confirm after 12 hours so that the pullback (which starts right after the first extreme) is inside the window
    impulse = find_impulses(series, move_threshold(0.15, RISE), confirm_hours=12)[0]
    result = retrace(series, impulse, window_hours=200, confirm_hours=12)
    expected_depth = (math.log(130) - math.log(118)) / impulse.size
    assert result.depth_before_second_leg == pytest.approx(expected_depth, rel=1e-6)
    assert result.max_depth == pytest.approx(expected_depth, rel=1e-6)
    assert result.second_leg_hours is not None and 40 <= result.second_leg_hours <= 60
    assert result.second_confirm_index == result.second_extreme_index + 12


def test_no_second_leg_gives_none_and_a_window_past_the_data_gives_none():
    highs, lows, closes = series_from_closes(flat_then(np.concatenate([np.linspace(100, 130, 30), np.linspace(130, 112, 80)]), tail=300))
    series = normalise(highs, lows, closes, RISE)
    impulse = find_impulses(series, move_threshold(0.15, RISE), confirm_hours=12)[0]
    result = retrace(series, impulse, window_hours=200, confirm_hours=12)
    assert result.second_leg_hours is None and result.depth_before_second_leg is None and 0.5 < result.max_depth < 0.8
    assert retrace(series, impulse, window_hours=10_000) is None


def test_a_pause_ends_when_the_close_leaves_the_band_and_says_which_way():
    base = np.concatenate([np.full(100, 100.0), np.linspace(100, 130, 30), np.full(50, 130.0), np.linspace(130, 110, 40), np.full(300, 110.0)])
    highs, lows, closes = series_from_closes(base)
    series = normalise(highs, lows, closes, RISE)
    impulse = find_impulses(series, move_threshold(0.15, RISE), confirm_hours=12)[0]
    hours, outcome = pause_hours(series, impulse.confirm_index, band=0.05, window_hours=200)
    assert outcome == -1 and 10 <= hours <= 60                                  # it left downward: the move reversed
    assert pause_hours(series, impulse.confirm_index, band=0.5, window_hours=200) == (200, 0)        # never left a very wide band
    assert pause_hours(series, impulse.confirm_index, band=0.05, window_hours=10_000) is None


def test_bad_input_is_refused():
    with pytest.raises(ValueError):
        normalise([1.0], [1.0], [1.0], 0)
    with pytest.raises(ValueError):
        move_threshold(1.2, RISE)
    series = normalise(*series_from_closes([100.0] * 10), RISE)
    with pytest.raises(ValueError):
        find_impulses(series, 0.1, window_hours=0)


def test_after_the_gap_an_old_move_is_not_a_new_episode_but_a_fresh_crossing_is():
    first = np.linspace(100, 130, 40)
    second = np.linspace(130, 175, 40)                                       # a new 15% leg, well after the first (default 14 day gap)
    highs, lows, closes = series_from_closes(np.concatenate([np.full(100, 100.0), first, np.full(600, 130.0), second, np.full(500, 175.0)]))
    assert len(find_impulses(normalise(highs, lows, closes, RISE), move_threshold(0.15, RISE), confirm_hours=12)) == 2
    highs, lows, closes = series_from_closes(np.concatenate([np.full(100, 100.0), first, np.full(1200, 130.0)]))
    assert len(find_impulses(normalise(highs, lows, closes, RISE), move_threshold(0.15, RISE), confirm_hours=12)) == 1          # the old move is not counted again


def test_a_wick_high_before_the_closing_crossing_is_the_extreme():
    closes = np.concatenate([np.full(100, 100.0), np.linspace(100, 116, 20), np.full(400, 116.0)])
    highs, lows, closes = series_from_closes(closes)
    highs = highs.copy()
    highs[112] = 140.0                                                       # a wick far above every close, made before the close crosses 15%
    series = normalise(highs, lows, closes, RISE)
    impulse = find_impulses(series, move_threshold(0.15, RISE), confirm_hours=24)[0]
    assert impulse.extreme_index == 112
    assert impulse.size == pytest.approx(math.log(1.40))


def test_an_event_is_confirmed_only_after_its_extreme_and_never_before_the_information_existed():
    # a peak, then 30 hours later a new low, then a recovery close to the peak: the peak (+30%) was confirmed 12 hours after it, before the dip
    path = np.concatenate([np.full(100, 100.0), np.linspace(100, 130, 30), np.linspace(130, 104, 30), np.linspace(104, 128, 30), np.full(400, 128.0)])
    highs, lows, closes = series_from_closes(path)
    series = normalise(highs, lows, closes, RISE)
    impulses = find_impulses(series, move_threshold(0.15, RISE), confirm_hours=12)
    assert impulses and impulses[0].extreme_index == 129 and impulses[0].confirm_index == 141
    assert all(impulse.size >= move_threshold(0.15, RISE) for impulse in impulses)


def test_the_pause_band_is_symmetric_in_original_price_for_a_fall_too():
    base = np.concatenate([np.full(100, 100.0), np.linspace(100, 70, 30), np.full(40, 70.0), np.linspace(70, 73.6, 6), np.full(400, 73.6)])
    highs, lows, closes = series_from_closes(base)
    series = normalise(highs, lows, closes, FALL)
    impulse = find_impulses(series, move_threshold(0.20, FALL), confirm_hours=12)[0]
    entry = closes[impulse.confirm_index]
    up_five = entry * 1.05                                       # +5% in original price is AGAINST a fall
    hours, outcome = pause_hours(series, impulse.confirm_index, band=0.05, window_hours=200)
    first_above = next(offset for offset in range(1, 200) if closes[impulse.confirm_index + offset] >= up_five - 1e-9)
    assert outcome == -1 and hours == first_above
    down_five = entry * 0.95                                     # a fall of exactly 5% further counts as WITH the move
    flat = np.concatenate([np.full(100, 100.0), np.linspace(100, 70, 30), np.full(30, 70.0), np.full(10, down_five), np.full(400, down_five)])
    highs, lows, closes = series_from_closes(flat)
    series = normalise(highs, lows, closes, FALL)
    impulse = find_impulses(series, move_threshold(0.20, FALL), confirm_hours=12)[0]
    assert pause_hours(series, impulse.confirm_index, band=0.05, window_hours=200)[1] == 1
