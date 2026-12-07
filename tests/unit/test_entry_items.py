"""Entry items: point in time (changing the future leaves earlier values unchanged) and expanding terciles with hand-checked values."""

import numpy as np
import pandas as pd
import pytest

from coding.core.analytics.research.entry_items import candle_items, tercile_states

HOUR = 3_600_000


def make_candles(hours, seed=0, shock_after=None):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, hours)))
    if shock_after is not None:
        close[shock_after:] *= 3.0
    index = np.arange(hours) * HOUR + 1_600_000_000_000 // HOUR * HOUR
    frame = pd.DataFrame({"open": close, "high": close * 1.002, "low": close * 0.998, "close": close, "volume": 10.0, "taker_buy_volume": 5.0}, index=index)
    return frame


def test_values_at_an_entry_time_do_not_change_when_the_future_changes():
    base = make_candles(24 * 260)
    cut = 24 * 230
    shocked = make_candles(24 * 260, shock_after=cut)
    taker = base[["taker_buy_volume", "volume"]]
    a = candle_items(base, None, taker)
    b = candle_items(shocked, None, shocked[["taker_buy_volume", "volume"]])
    earlier = a.index[a.index < base.index[cut]]
    pd.testing.assert_frame_equal(a.loc[earlier], b.loc[earlier], check_exact=False, rtol=1e-9)
    assert len(earlier) > 200


def test_entry_rows_are_at_nine_utc_and_use_the_candle_that_closed_at_nine():
    candles = make_candles(24 * 40)
    items = candle_items(candles, None, None)
    stamps = pd.to_datetime(items.index, unit="ms", utc=True)
    assert set(stamps.hour) == {9}
    row = items.index[10]
    previous = candles.close.loc[row - HOUR]                 # candle that started at 08:00 and closed at 09:00
    assert items.loc[row, "return_1h"] == pytest.approx(previous / candles.close.loc[row - 2 * HOUR] - 1.0)


def test_terciles_use_only_earlier_days_and_flags_give_one_state():
    values = pd.Series(np.arange(100, dtype=float))                      # rising: every new value is the highest so far
    items = pd.DataFrame({"x": values, "flag_y": (values % 2).astype(float)})
    states = tercile_states(items)
    assert not states["x|low"].iloc[:30].any() and not states["x|high"].iloc[:30].any()        # burn-in: no state
    assert states["x|high"].iloc[60] and not states["x|low"].iloc[60]
    assert list(states.columns) == ["x|low", "x|high", "flag_y|yes"]
    assert states["flag_y|yes"].sum() == 50
    items.loc[50, "x"] = np.nan
    assert not tercile_states(items)["x|high"].iloc[50]                  # a missing value gives no state
