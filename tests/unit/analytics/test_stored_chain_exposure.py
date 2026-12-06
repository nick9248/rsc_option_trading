"""
Tests for rebuilding the stored GEX/DEX columns from a full stored option chain.

Expected values are computed here from the Black-Scholes formulas (r = 0), not with the production code.
"""
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from coding.core.analytics.greek_exposure.stored_chain_exposure import exposure_from_chain

CAPTURED_AT = datetime(2026, 3, 17, 8, 0, tzinfo=timezone.utc)
EXPIRATION = "27MAR26"
YEARS = (datetime(2026, 3, 27, 8, 0, tzinfo=timezone.utc) - CAPTURED_AT).total_seconds() / (365 * 86400)
INDEX = 100_000.0
VOLATILITY = 0.5


def _normal_cdf(value):
    return 0.5 * (1 + math.erf(value / math.sqrt(2)))


def _d1(spot, strike):
    root = VOLATILITY * math.sqrt(YEARS)
    return (math.log(spot / strike) + 0.5 * root * root) / root


def _gamma(spot, strike):
    d1 = _d1(spot, strike)
    return math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (spot * VOLATILITY * math.sqrt(YEARS))


def _delta(spot, strike, option_type):
    return _normal_cdf(_d1(spot, strike)) - (0 if option_type == "C" else 1)


def _row(strike, option_type, open_interest, forward=INDEX, mark_iv: Optional[float] = 50.0, mark_price=None):
    return {"instrument_name": f"BTC-{EXPIRATION}-{int(strike)}-{option_type}", "expiration": EXPIRATION, "strike": strike,
            "option_type": option_type, "open_interest": open_interest, "mark_iv": mark_iv, "mark_price": mark_price,
            "underlying_price": forward}


BOOK = [(95_000.0, "C", 10.0), (95_000.0, "P", 300.0), (105_000.0, "C", 500.0), (105_000.0, "P", 20.0)]


def _expected_gex(strike):
    net_open_interest = sum(size if kind == "C" else -size for level, kind, size in BOOK if level == strike)
    return net_open_interest * _gamma(INDEX, strike) * INDEX ** 2 * 0.01


def test_levels_and_totals_follow_the_full_chain():
    result = exposure_from_chain([_row(*leg) for leg in BOOK], INDEX, CAPTURED_AT)

    assert result.call_resistance_strike == 105_000.0
    assert result.put_support_strike == 95_000.0
    assert result.total_net_gex == pytest.approx(_expected_gex(95_000.0) + _expected_gex(105_000.0), rel=1e-6)
    assert result.total_net_dex == pytest.approx(sum(_delta(INDEX, strike, option_type) * size for strike, option_type, size in BOOK), rel=1e-6)
    assert result.open_interest_without_greeks == 0


def test_gamma_is_priced_at_the_index_and_delta_at_the_forward():
    forward = 101_000.0

    result = exposure_from_chain([_row(*leg, forward=forward) for leg in BOOK], INDEX, CAPTURED_AT)

    assert result.total_net_gex == pytest.approx(_expected_gex(95_000.0) + _expected_gex(105_000.0), rel=1e-6)
    assert result.total_net_dex == pytest.approx(sum(_delta(forward, strike, option_type) * size for strike, option_type, size in BOOK), rel=1e-6)


def test_a_missing_mark_iv_is_rebuilt_from_the_mark_price():
    rows = []
    for strike, option_type, size in BOOK:
        d1 = _d1(INDEX, strike)
        call = INDEX * _normal_cdf(d1) - strike * _normal_cdf(d1 - VOLATILITY * math.sqrt(YEARS))
        price = call if option_type == "C" else call - INDEX + strike
        rows.append(_row(strike, option_type, size, mark_iv=None, mark_price=price / INDEX))

    result = exposure_from_chain(rows, INDEX, CAPTURED_AT)

    assert result.total_net_gex == pytest.approx(_expected_gex(95_000.0) + _expected_gex(105_000.0), rel=1e-3)


def test_open_interest_without_a_volatility_is_reported_not_zeroed_silently():
    rows = [_row(*leg) for leg in BOOK] + [_row(110_000.0, "C", 7.0, mark_iv=None)]

    result = exposure_from_chain(rows, INDEX, CAPTURED_AT)

    assert result.open_interest_without_greeks == 7.0


def test_a_chain_with_nothing_to_price_gives_none_not_zero():
    after_expiry = datetime(2026, 3, 27, 8, 0, tzinfo=timezone.utc) + timedelta(minutes=1)

    result = exposure_from_chain([_row(*leg) for leg in BOOK], INDEX, after_expiry)

    assert (result.total_net_gex, result.total_net_dex, result.call_resistance_strike,
            result.put_support_strike, result.hvl_level) == (None, None, None, None, None)


def test_an_option_at_intrinsic_value_counts_with_its_intrinsic_delta():
    deep_call = _row(50_000.0, "C", 40.0, mark_iv=None, mark_price=(INDEX - 50_000.0) / INDEX)
    deep_put = _row(150_000.0, "P", 15.0, mark_iv=None, mark_price=(150_000.0 - INDEX) / INDEX)
    without = exposure_from_chain([_row(*leg) for leg in BOOK], INDEX, CAPTURED_AT)

    result = exposure_from_chain([_row(*leg) for leg in BOOK] + [deep_call, deep_put], INDEX, CAPTURED_AT)

    assert result.total_net_dex is not None and without.total_net_dex is not None
    assert result.total_net_dex == pytest.approx(without.total_net_dex + 40.0 - 15.0)
    assert result.total_net_gex == pytest.approx(without.total_net_gex)
    assert result.open_interest_without_greeks == 0


def test_an_option_without_a_price_stays_unpriced_even_when_nothing_else_can_be():
    result = exposure_from_chain([_row(105_000.0, "C", 500.0, mark_iv=None)], INDEX, CAPTURED_AT)

    assert result.total_net_dex is None
    assert result.open_interest_without_greeks == 500.0


def test_too_much_unpriced_open_interest_means_not_computed():
    rows = [_row(*leg) for leg in BOOK] + [_row(110_000.0, "C", 20.0, mark_iv=None)]  # 20 of 850 contracts, above 1%

    result = exposure_from_chain(rows, INDEX, CAPTURED_AT)

    assert (result.total_net_gex, result.total_net_dex, result.call_resistance_strike,
            result.put_support_strike, result.hvl_level) == (None, None, None, None, None)
    assert result.open_interest_without_greeks == 20.0


def test_an_expiry_without_open_interest_has_zero_exposure_and_no_walls():
    result = exposure_from_chain([_row(strike, option_type, 0.0) for strike, option_type, _ in BOOK], INDEX, CAPTURED_AT)

    assert (result.total_net_gex, result.total_net_dex) == (0.0, 0.0)
    assert (result.call_resistance_strike, result.put_support_strike) == (None, None)
