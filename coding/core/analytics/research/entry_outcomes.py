"""
Contract choice and net return of one long-option trade, from real quotes (pure, pandas/numpy).

A chain is a DataFrame with one row per instrument at one moment: expiry_ms, strike, is_call, bid, ask, mark, underlying, open_interest.
Prices are in coin (Deribit): buy at the ask, sell at the bid, fees in coin. Missing quotes stay NaN, never 0.
"""

from typing import Optional

import numpy as np
import pandas as pd

from coding.core.analytics.research.option_math import delta_of, implied_volatility

DAY_MILLISECONDS = 86_400_000
YEAR_MILLISECONDS = 365.0 * DAY_MILLISECONDS
TRADING_FEE_COIN = 0.0003
"""0.03% of the index, in coin."""
DELIVERY_FEE_COIN = 0.00015
FEE_CAP_SHARE = 0.125
"""A fee never exceeds 12.5% of the option price."""
MINIMUM_DAYS_TO_EXPIRY = 0.3
EXPIRY_TOLERANCE = 0.5
"""A contract is accepted when its days to expiry are within 50% of the target."""


def trading_fee(price: float) -> float:
    """Fee of one buy or sell of an option at ``price`` (coin)."""
    return min(TRADING_FEE_COIN, FEE_CAP_SHARE * price)


def delivery_fee(value: float) -> float:
    """Fee when an option is settled at expiry; zero for a worthless one."""
    return min(DELIVERY_FEE_COIN, FEE_CAP_SHARE * value) if value > 0 else 0.0


def settlement_value(strike: float, index: float, is_call: bool) -> float:
    """Value in coin of an option at expiry."""
    intrinsic = max(index - strike, 0.0) if is_call else max(strike - index, 0.0)
    return intrinsic / index


def net_return(ask: float, exit_value: float, settled: bool) -> float:
    """Net profit divided by the cost (premium plus entry fee), after the fee of the exit."""
    cost = ask + trading_fee(ask)
    proceeds = exit_value - (delivery_fee(exit_value) if settled else trading_fee(exit_value))
    return proceeds / cost - 1.0


def prepare_chain(chain: pd.DataFrame, now_ms: int) -> pd.DataFrame:
    """
    Adds days to expiry, the implied volatility in percent and the Black-76 delta.

    The volatility is inverted from the stored MARK PRICE (forward = the stored underlying price), because the stored mark volatility is empty before
    2026-08-24; the stored marks reproduce Deribit's prices within 0.2%.
    """
    frame = chain.copy()
    frame["days"] = (frame.expiry_ms - now_ms) / DAY_MILLISECONDS
    years = (frame.expiry_ms - now_ms) / YEAR_MILLISECONDS
    usable = (frame.mark > 0) & (frame.days > MINIMUM_DAYS_TO_EXPIRY)
    frame["iv"] = np.nan
    frame["delta"] = np.nan
    arguments = [frame[column][usable].to_numpy(dtype=float) for column in ("mark", "underlying", "strike")] + [years[usable].to_numpy(float), frame.is_call[usable].to_numpy(bool)]
    sigma = implied_volatility(*arguments)
    frame.loc[usable, "iv"] = 100.0 * sigma
    good = usable.copy()
    good[usable] = ~np.isnan(sigma)
    frame.loc[good, "delta"] = delta_of(frame.underlying[good].to_numpy(float), frame.strike[good].to_numpy(float), years[good].to_numpy(float),
                                        frame.iv[good].to_numpy(float) / 100.0, frame.is_call[good].to_numpy(bool))
    return frame


def select_contract(chain: pd.DataFrame, is_call: bool, target_delta: float, target_days: float) -> Optional[int]:
    """
    Row label of the contract whose expiry is nearest to ``target_days`` and whose absolute delta is nearest to ``target_delta``; None when the
    listed expiries or strikes are too far from the target (the cell did not exist, so it is missing, never filled).
    ``chain`` must come from prepare_chain.
    """
    rows = chain[(chain.is_call == is_call) & chain.delta.notna() & (chain.ask > 0)]
    if rows.empty:
        return None
    days = rows.days.groupby(rows.expiry_ms).first()
    nearest = (days - target_days).abs().idxmin()
    if abs(days[nearest] - target_days) > EXPIRY_TOLERANCE * target_days:
        return None
    rows = rows[rows.expiry_ms == nearest]
    gap = (rows.delta.abs() - target_delta).abs()
    best = gap.idxmin()
    return int(best) if gap[best] <= 0.4 * target_delta + 0.01 else None
