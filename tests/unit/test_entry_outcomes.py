"""Contract choice, fees and net return with hand-calculated numbers."""

import pandas as pd
import pytest

from coding.core.analytics.research.option_math import black76_coin
from coding.core.analytics.research.entry_outcomes import (
    DAY_MILLISECONDS, delivery_fee, net_return, prepare_chain, select_contract, settlement_value, trading_fee)

NOW = 1_700_000_000_000


def chain(rows):
    return pd.DataFrame(rows, columns=["expiry_ms", "strike", "is_call", "bid", "ask", "mark", "underlying", "open_interest"])


def test_fee_is_three_basis_points_of_the_index_but_never_more_than_an_eighth_of_the_price():
    assert trading_fee(0.05) == pytest.approx(0.0003)
    assert trading_fee(0.0008) == pytest.approx(0.0001)                 # 12.5% of 0.0008
    assert delivery_fee(0.0) == 0.0 and delivery_fee(0.01) == pytest.approx(0.00015)


def test_net_return_hand_calculated():
    # buy at ask 0.0180 + fee 0.0003 = 0.0183; sell at bid 0.0125 - fee 0.0003 = 0.0122; 0.0122 / 0.0183 - 1 = -1/3
    assert net_return(0.0180, 0.0125, settled=False) == pytest.approx(-1 / 3, abs=1e-4)
    # settled worthless: lose the whole cost; settled in the money pays the delivery fee instead of the trading fee
    assert net_return(0.0050, 0.0, settled=True) == pytest.approx(-1.0)
    assert net_return(0.0050, 0.0200, settled=True) == pytest.approx((0.0200 - 0.00015) / 0.0053 - 1)


def test_volatility_is_recovered_from_the_mark_price():
    rows = [(NOW + 30 * DAY_MILLISECONDS, 110_000, True, 0.001, 0.002, float(black76_coin(100_000.0, 110_000, 30 / 365.0, 0.55, True)), 100_000.0, 1.0)]
    frame = prepare_chain(chain(rows), NOW)
    assert frame.iv.iloc[0] == pytest.approx(55.0, abs=0.01)


def test_settlement_value_in_coin():
    assert settlement_value(80_000, 100_000, True) == pytest.approx(0.2)           # 20,000 / 100,000
    assert settlement_value(80_000, 100_000, False) == 0.0
    assert settlement_value(120_000, 100_000, False) == pytest.approx(0.2)


def test_selection_takes_the_nearest_expiry_and_delta_and_refuses_when_nothing_is_near():
    week, month = NOW + 7 * DAY_MILLISECONDS, NOW + 30 * DAY_MILLISECONDS
    rows = [(week, 100_000 + 5_000 * step, True, 0.001, 0.002, float(black76_coin(100_000.0, 100_000 + 5_000 * step, 7 / 365.0, 0.6, True)), 100_000.0, 1.0) for step in range(0, 6)]
    rows += [(month, 100_000 + 5_000 * step, True, 0.003, 0.004, float(black76_coin(100_000.0, 100_000 + 5_000 * step, 30 / 365.0, 0.6, True)), 100_000.0, 1.0) for step in range(0, 6)]
    frame = prepare_chain(chain(rows), NOW)
    picked = select_contract(frame, True, 0.25, 7.0)
    assert frame.loc[picked, "expiry_ms"] == week
    deltas = frame.loc[frame.expiry_ms == week, "delta"]
    assert abs(frame.loc[picked, "delta"] - 0.25) == pytest.approx((deltas - 0.25).abs().min())
    assert select_contract(frame, True, 0.25, 90.0) is None                      # nothing within 50% of 90 days
    assert select_contract(frame, False, 0.25, 7.0) is None                      # no puts listed
    assert select_contract(frame, True, 0.05, 7.0) is None or abs(frame.loc[select_contract(frame, True, 0.05, 7.0), "delta"] - 0.05) <= 0.03
