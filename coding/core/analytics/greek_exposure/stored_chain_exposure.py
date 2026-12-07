"""
The GEX/DEX columns of one expiry, rebuilt from its full stored option chain (pure).

Same conventions as the live collector: gamma is priced at the index (the GEX scaling uses the index), delta at the expiry's own
forward. A row without a mark IV (stored chains before 2026-08-25) gets the volatility rebuilt from its mark price;
one marked at its intrinsic value counts with delta +-1 or 0 and no gamma.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional, Sequence

from coding.core.analytics.gex_dex_calculator import GexDexCalculator
from coding.core.analytics.menthorq_replication_calculator import (
    GAMMA_UNDERLYING_FORWARD,
    GAMMA_UNDERLYING_INDEX,
    build_priced_instruments,
    fill_missing_implied_volatility,
    parse_expiry_settlement,
)

INTRINSIC_TOLERANCE = 0.0001
"""A mark price (in the underlying) no more than one price step above the intrinsic value has no time value left."""

MAXIMUM_UNPRICED_SHARE = 0.01
"""Above this share of an expiry's open interest without Greeks, its sums and levels are not computed."""


@dataclass(frozen=True)
class StoredExposure:
    """The values `onchain_analysis_snapshots` keeps for one expiry; None means not computed."""

    total_net_gex: Optional[float] = None
    total_net_dex: Optional[float] = None
    call_resistance_strike: Optional[float] = None
    put_support_strike: Optional[float] = None
    hvl_level: Optional[float] = None
    open_interest_without_greeks: float = 0.0
    """Open interest left out of the sums because no volatility could be found for it."""


def exposure_from_chain(chain_rows: Sequence[Dict[str, Any]], index_price: float, captured_at: datetime) -> StoredExposure:
    """
    GEX/DEX totals and levels of one expiry.

    Args:
        chain_rows: Every stored instrument of one expiry at one capture (``snapshots`` columns).
        index_price: The spot index at the capture.
        captured_at: Timezone-aware UTC capture time; time to expiry is measured from it.
    """
    if not chain_rows:
        return StoredExposure()
    filled, _ = fill_missing_implied_volatility(chain_rows, captured_at)
    expirations = {row["expiration"] for row in filled}
    instruments = build_priced_instruments(filled, expirations, index_price, captured_at, GAMMA_UNDERLYING_INDEX)
    at_forward = build_priced_instruments(filled, expirations, index_price, captured_at, GAMMA_UNDERLYING_FORWARD)
    for instrument, forward_priced, row in zip(instruments, at_forward, filled):
        instrument["delta"] = forward_priced["delta"]
        if instrument["gamma"] is None:
            delta = _intrinsic_delta(row, captured_at)
            if delta is not None:
                instrument["delta"], instrument["gamma"] = delta, 0.0

    if all(item["open_interest"] is None for item in instruments):
        return StoredExposure()
    result = GexDexCalculator(instruments, index_price, as_of=captured_at).calculate()
    total_open_interest = sum(item["open_interest"] or 0.0 for item in instruments)
    if result.oi_missing_gamma > MAXIMUM_UNPRICED_SHARE * total_open_interest:
        return StoredExposure(open_interest_without_greeks=result.oi_missing_gamma)
    levels = result.key_levels
    return StoredExposure(
        total_net_gex=result.total_net_gex,
        total_net_dex=result.total_net_dex,
        call_resistance_strike=levels.call_resistance.strike if levels.call_resistance else None,
        put_support_strike=levels.put_support.strike if levels.put_support else None,
        hvl_level=levels.hvl,
        open_interest_without_greeks=result.oi_missing_gamma,
    )


def _intrinsic_delta(row: Dict[str, Any], captured_at: datetime) -> Optional[float]:
    """
    Delta of an option whose mark price holds no time value, so that no volatility reproduces it: +1 (call) or -1 (put) in the
    money, 0 out of the money. Its gamma is 0. A price below intrinsic counts the same way (stored marks of deep in-the-money
    long-dated puts sit there). None when the price is missing, has time value, or the option has settled.
    """
    mark_price, forward, strike = row.get("mark_price"), row.get("underlying_price"), row.get("strike")
    settlement = parse_expiry_settlement(row["expiration"])
    if mark_price is None or not forward or not strike or settlement is None or settlement <= captured_at:
        return None
    direction = 1.0 if (row.get("option_type") or "").upper() == "C" else -1.0
    intrinsic = max(0.0, direction * (forward - strike))
    if mark_price > intrinsic / forward + INTRINSIC_TOLERANCE:
        return None
    return direction if intrinsic > 0 else 0.0
