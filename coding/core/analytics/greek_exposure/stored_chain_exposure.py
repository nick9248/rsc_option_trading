"""
The GEX/DEX columns of one expiry, rebuilt from its full stored option chain (pure).

Same conventions as the live collector: gamma is priced at the index (the GEX scaling uses the index), delta at the expiry's own
forward. A row without a mark IV (stored chains before 2026-08-25) gets the volatility rebuilt from its mark price.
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
)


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
    for instrument, forward_priced in zip(instruments, at_forward):
        instrument["delta"] = forward_priced["delta"]

    if not any(item["gamma"] is not None and item["open_interest"] for item in instruments):
        return StoredExposure()
    result = GexDexCalculator(instruments, index_price, as_of=captured_at).calculate()
    levels = result.key_levels
    return StoredExposure(
        total_net_gex=result.total_net_gex,
        total_net_dex=result.total_net_dex,
        call_resistance_strike=levels.call_resistance.strike if levels.call_resistance else None,
        put_support_strike=levels.put_support.strike if levels.put_support else None,
        hvl_level=levels.hvl,
        open_interest_without_greeks=result.oi_missing_gamma,
    )
