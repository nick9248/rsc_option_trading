"""
Rebuild the stored GEX/DEX columns of `onchain_analysis_snapshots` from the full option chain in `snapshots`.

Rows written before the collector attached Greeks (fixed 2026-07-13) were first refilled from `hourly_snapshots`, which holds only
the instruments traded in that hour, so their walls, HVL and totals are mostly wrong. Rows from then until 2026-08-25 used older rules
(gamma priced at a future instead of the index, and an HVL fallback that gave a level where there is no sign change).
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Dict, List, Optional

from coding.core.analytics.greek_exposure.stored_chain_exposure import StoredExposure, exposure_from_chain
from coding.core.analytics.menthorq_replication_calculator import parse_expiry_settlement
from coding.core.database.repository import DatabaseRepository

logger = logging.getLogger(__name__)

FIRST_CORRECT_HOUR = datetime(2026, 8, 25, 15, 0, tzinfo=timezone.utc)
"""From this hour on the collector computed the rows with the current rules: they must not be overwritten."""

MAXIMUM_INDEX_PRICE_AGE = timedelta(minutes=15)
"""Oldest stored trade whose index price still counts as the index of the capture."""


@dataclass
class RecalculationSummary:
    """What one run did (or, without `apply`, would do)."""

    rows: int = 0
    recalculated: int = 0
    not_computed: int = 0
    """Rows set to None: no capture in their hour, or nothing in it can be priced."""
    hours_with_index_from_forward: int = 0
    open_interest_without_greeks: float = 0.0
    """Counted over the rows whose chain was read; a row without any capture adds nothing here, only to `not_computed`."""


class GexHistoryRecalculationService:
    """Recalculates stored GEX/DEX rows hour by hour."""

    def __init__(self, repository: DatabaseRepository):
        self.repository = repository

    def recalculate(self, currency: str, before: datetime, start: Optional[datetime] = None,
                    apply: bool = False) -> RecalculationSummary:
        """
        Rebuild every row of ``currency`` with ``start <= snapshot_hour < before``.

        Args:
            currency: "BTC" or "ETH".
            before: Timezone-aware UTC end, exclusive.
            start: Timezone-aware UTC start (default: the first row).
            apply: Write the values; False only counts.

        Raises:
            ValueError: if ``before`` is later than ``FIRST_CORRECT_HOUR``.
        """
        if before > FIRST_CORRECT_HOUR:
            raise ValueError(f"rows from {FIRST_CORRECT_HOUR:%Y-%m-%d %H:%M} UTC on are correct already")
        rows_by_hour: Dict[datetime, List[str]] = {}
        for snapshot_hour, expiration in self.repository.get_onchain_exposure_rows(currency, before, start):
            rows_by_hour.setdefault(snapshot_hour, []).append(expiration)

        summary = RecalculationSummary()
        for position, (snapshot_hour, expirations) in enumerate(sorted(rows_by_hour.items()), start=1):
            values = self._hour_values(currency, snapshot_hour, expirations, summary)
            if apply:
                self.repository.update_onchain_exposure(currency, snapshot_hour, values)
            if position % 500 == 0:
                logger.info("%s: %d of %d hours", currency, position, len(rows_by_hour))
        return summary

    def _hour_values(self, currency: str, snapshot_hour: datetime, expirations: List[str],
                     summary: RecalculationSummary) -> Dict[str, StoredExposure]:
        """
        The new values per expiry of one hour, from the hour's last capture: the collector overwrites a row at every capture of the
        hour, so the row's other columns (open interest, max pain) come from the last one. `created_at` keeps the first write.
        """
        last_instant = snapshot_hour + timedelta(hours=1) - timedelta(microseconds=1)
        found = self.repository.get_option_chain_snapshot_at_or_before(currency, last_instant)
        chain = found if found is not None and found[0] >= snapshot_hour else None

        values: Dict[str, StoredExposure] = {}
        index_price = self._index_price(currency, chain, summary) if chain else None
        for expiration in expirations:
            exposure = StoredExposure()
            if chain and index_price:
                expiry_rows = [row for row in chain[1] if row["expiration"] == expiration]
                exposure = exposure_from_chain(expiry_rows, index_price, chain[0])
            values[expiration] = exposure
            summary.rows += 1
            if exposure.total_net_gex is None:
                summary.not_computed += 1
            else:
                summary.recalculated += 1
            summary.open_interest_without_greeks += exposure.open_interest_without_greeks
        return values

    def _index_price(self, currency: str, chain: tuple, summary: RecalculationSummary) -> Optional[float]:
        """
        The index at the capture: from the last stored trade, else the nearest expiry's forward (the live analysis falls back the
        same way); None when there is neither.
        """
        captured_at, chain_rows = chain
        found = self.repository.get_index_price_at_or_before(currency, captured_at)
        if found is not None and captured_at - found[1] <= MAXIMUM_INDEX_PRICE_AGE:
            return found[0]
        forwards: Dict[datetime, List[float]] = {}
        for row in chain_rows:
            settlement = parse_expiry_settlement(row["expiration"])
            if settlement is not None and settlement > captured_at and row["underlying_price"]:
                forwards.setdefault(settlement, []).append(row["underlying_price"])
        if not forwards:
            return None
        summary.hours_with_index_from_forward += 1
        return median(forwards[min(forwards)])
