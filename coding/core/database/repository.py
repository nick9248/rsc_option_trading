"""
Database repository for on-chain analysis data storage.

Provides methods to save and retrieve data from PostgreSQL tables.
"""

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from psycopg2.extras import Json, execute_values

from coding.core.analytics.decision.decision_report import DecisionSnapshotRecord
from coding.core.analytics.futures_flow.taker_flow import TakerFlowHour
from coding.core.analytics.option_flow.block_structure import BlockTradeLeg
from coding.core.analytics.option_flow.strike_flow import OptionTrade
from coding.core.analytics.market_wide_calculator import DERIBIT_SETTLEMENT_HOUR_UTC
from coding.core.analytics.menthorq_monitor.alert_mute import MenthorqMonitorState
from coding.core.analytics.menthorq_monitor.level_record import (
    MenthorqLevelRecord,
    has_levels_sql_condition,
)
from coding.core.analytics.results.delta_flow_results import FlowBucket
from coding.core.analytics.results.expiry_results import ExpirationAnalysisResult
from coding.core.analytics.results.gex_dex_results import GexDexResult
from coding.core.database.config import ConnectionPool, DatabaseConfig

logger = logging.getLogger(__name__)


def _float_or_none(value: Any) -> Optional[float]:
    """A NUMERIC/REAL column value as float; NULL stays None."""
    return float(value) if value is not None else None


def _utc_or_none(value: Optional[datetime]) -> Optional[datetime]:
    """A timestamptz value (returned in the session time zone) in UTC; NULL stays None."""
    return value.astimezone(timezone.utc) if value is not None else None


class DatabaseRepository:
    """
    Repository for storing and retrieving on-chain analysis data.

    Handles all database operations for snapshots, max pain,
    open interest, volume, and levels tables.
    """

    def __init__(self, config: Optional[DatabaseConfig] = None):
        """
        Initialize repository with database configuration.

        Args:
            config: Database configuration. Uses default if not provided.
        """
        self.config = config or DatabaseConfig()
        self.pool = ConnectionPool()
        self.pool.initialize(self.config)

    def _get_connection(self):
        """Get a database connection from the pool."""
        return self.pool.get_connection()

    def _return_connection(self, conn):
        """Return a connection to the pool."""
        self.pool.return_connection(conn)

    @contextmanager
    def _db_cursor(self):
        """
        Context manager for database operations with automatic connection management.

        Handles connection acquisition, cursor creation, commit/rollback,
        and resource cleanup automatically.

        Yields:
            Database cursor for executing queries.

        Example:
            with self._db_cursor() as cursor:
                cursor.execute("SELECT * FROM table")
                results = cursor.fetchall()
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            yield cursor
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            self._return_connection(conn)

    def execute_query(self, query: str, params: Dict[str, Any] = None) -> List[Any]:
        """
        Execute a parameterized query and return results.

        Args:
            query: SQL query with named parameters (%(param_name)s format).
            params: Dictionary of parameter values.

        Returns:
            List of results (if query has RETURNING clause).
            Empty list for INSERT/UPDATE/DELETE without RETURNING.

        Example:
            result = repo.execute_query(
                "INSERT INTO trades (id, price) VALUES (%(id)s, %(price)s) RETURNING id",
                {"id": 123, "price": 50000}
            )
        """
        with self._db_cursor() as cursor:
            cursor.execute(query, params or {})
            # Check if query has RETURNING clause
            if query.strip().upper().find("RETURNING") != -1:
                return cursor.fetchall()
            return []

    def save_snapshot(
        self,
        currency: str,
        data: List[Dict[str, Any]],
        captured_at: Optional[datetime] = None
    ) -> int:
        """
        Save raw snapshot data to the snapshots table.

        Persists `mark_iv` from each book-summary item (institutional_metrics_spec.md
        Migration M1 / Decision D11) -- the full-chain hourly capture historically
        dropped it even though get_book_summary already returns it. NULL when the
        item lacks the key (defensive; the live API always includes it for options).

        Args:
            currency: Currency symbol (ETH, BTC).
            data: List of book summary items.
            captured_at: Timestamp of capture. Uses current time if not provided.

        Returns:
            Number of rows inserted.
        """
        if not data:
            return 0

        # Final verification sweep (post Wave J): naive-local datetime.now()
        # into a `TIMESTAMP` (no time zone) column -- this codebase's
        # established convention throughout is UTC-valued naive datetimes
        # for every such column (see e.g. Wave-J-E's identical fix for
        # hourly_snapshots.captured_at). Explicit UTC, then drop tzinfo.
        captured_at = captured_at or datetime.now(timezone.utc).replace(tzinfo=None)

        try:
            with self._db_cursor() as cursor:
                insert_sql = """
                    INSERT INTO snapshots (
                        captured_at, currency, instrument_name, expiration,
                        strike, option_type, open_interest, volume, volume_usd,
                        underlying_price, mark_price, bid_price, ask_price, mark_iv
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                """

                rows = []
                for item in data:
                    instrument_name = item.get("instrument_name", "")
                    parts = instrument_name.split("-")

                    if len(parts) < 4:
                        continue

                    expiration = parts[1]
                    try:
                        strike = float(parts[2])
                    except ValueError:
                        continue
                    option_type = parts[3][0].upper()

                    rows.append((
                        captured_at,
                        currency,
                        instrument_name,
                        expiration,
                        strike,
                        option_type,
                        item.get("open_interest"),
                        item.get("volume"),
                        item.get("volume_usd"),
                        item.get("underlying_price"),
                        item.get("mark_price"),
                        item.get("bid_price"),
                        item.get("ask_price"),
                        item.get("mark_iv"),
                    ))

                cursor.executemany(insert_sql, rows)

                logger.info(f"Saved {len(rows)} snapshot records for {currency}")
                return len(rows)           # rows offered; one already stored (migration 035 key) is skipped by the database

        except Exception as e:
            logger.error(f"Failed to save snapshot: {e}")
            raise

    def get_unaggregated_hours(
        self,
        currency: str,
        lookback_hours: int = 168
    ) -> List[datetime]:
        """
        Find hours that have trades but no hourly snapshots.

        This is used by HourlyAggregationService to discover gaps.

        The scan is bounded to the last `lookback_hours` so the query stays
        O(recent window) instead of rescanning the full, ever-growing trades
        table every collection cycle (unbounded, this took minutes on the VPS
        and stalled the pipeline). Gaps older than the window are filled
        manually via scripts/aggregate_hourly_snapshots.py.

        Args:
            currency: Currency symbol (BTC, ETH).
            lookback_hours: How far back to scan for gaps (default 7 days).

        Returns:
            List of datetime objects representing hour buckets that need aggregation.
        """
        lookback_ms = int(
            (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).timestamp() * 1000
        )
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT DISTINCT
                    date_trunc('hour', to_timestamp(t.trade_timestamp / 1000.0)) as hour_bucket
                FROM historical_trades t
                WHERE t.currency = %s
                  AND t.trade_timestamp >= %s
                  AND NOT EXISTS (
                      SELECT 1
                      FROM hourly_snapshots h
                      WHERE h.currency = %s
                        AND h.snapshot_hour =
                            date_trunc('hour', to_timestamp(t.trade_timestamp / 1000.0))
                  )
                ORDER BY hour_bucket
            """, (currency, lookback_ms, currency))

            return [row[0] for row in cursor.fetchall()]

    def get_trades_for_hour(
        self,
        currency: str,
        hour_start: datetime,
        hour_end: datetime
    ) -> List[tuple]:
        """
        Fetch all trades for a specific hour bucket.

        Returns trades in format needed by HourlyAggregationService:
        (instrument_name, price, amount, direction, iv, index_price, mark_price)

        Args:
            currency: Currency symbol.
            hour_start: Start of hour bucket.
            hour_end: End of hour bucket.

        Returns:
            List of trade tuples.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT
                    instrument_name,
                    price,
                    amount,
                    direction,
                    iv,
                    index_price,
                    mark_price
                FROM historical_trades
                WHERE currency = %s
                  AND to_timestamp(trade_timestamp / 1000.0) >= %s
                  AND to_timestamp(trade_timestamp / 1000.0) < %s
                ORDER BY trade_timestamp
            """, (currency, hour_start, hour_end))

            return cursor.fetchall()

    def get_trades_for_hour_and_expiration(
        self,
        currency: str,
        hour_start: datetime,
        hour_end: datetime,
        expiration: str
    ) -> List[Dict[str, Any]]:
        """
        Fetch trades for a specific hour bucket and expiration (for VWAP IV reconstruction).

        Mirrors the {iv, amount} shape VolatilityReconstructionService._calculate_vwap_iv
        consumes for its VWAP leg. Note: unlike
        OnChainAnalysisService._calculate_vwap_iv (on_chain_analysis_service.py:461,
        fixed per bugfix_spec.md Item 3 to use a volume-weighted "matched"
        mark-IV baseline), this query does not select instrument_name, so
        the reconstruction path cannot attribute a trade to a specific
        instrument's mark_iv and still uses the older, unweighted chain
        average as its second leg — see
        VolatilityReconstructionService._calculate_vwap_iv's docstring.

        Args:
            currency: Currency symbol.
            hour_start: Start of hour bucket.
            hour_end: End of hour bucket.
            expiration: Expiration date string (e.g., "27DEC24").

        Returns:
            List of dicts with {"iv": float, "amount": float}.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT iv, amount
                FROM historical_trades
                WHERE currency = %s
                  AND expiration = %s
                  AND to_timestamp(trade_timestamp / 1000.0) >= %s
                  AND to_timestamp(trade_timestamp / 1000.0) < %s
            """, (currency, expiration, hour_start, hour_end))

            return [
                {
                    "iv": float(row[0]) if row[0] is not None else None,
                    "amount": float(row[1]) if row[1] is not None else None,
                }
                for row in cursor.fetchall()
            ]

    def get_trades_for_flow_analysis(
        self,
        currency: str,
        expiration: str,
        start_ts: int,
        end_ts: int,
        trade_filter: str = "all",
    ) -> List[Dict[str, Any]]:
        """
        Fetch trades for buy/sell flow analysis (BuySellFlowAnalyzer).

        Args:
            currency: Currency symbol (BTC or ETH).
            expiration: Expiration date string (e.g., "27MAR26").
            start_ts: Window start, epoch milliseconds.
            end_ts: Window end, epoch milliseconds.
            trade_filter: "all" (no filter), "block" (notional >= $100k), or
                "non_block" (notional < $100k).

        Returns:
            List of trade dicts with keys: trade_id, trade_timestamp,
            instrument_name, strike, option_type, price, amount, direction,
            index_price.
        """
        filter_clause = {
            "block":     "AND (amount * index_price) >= 100000",
            "non_block": "AND (amount * index_price) < 100000",
        }.get(trade_filter, "")

        query = f"""
            SELECT
                trade_id, trade_timestamp, instrument_name, strike,
                option_type, price, amount, direction, index_price
            FROM historical_trades
            WHERE currency = %s
                AND expiration = %s
                AND trade_timestamp >= %s
                AND trade_timestamp <= %s
                AND strike IS NOT NULL
                AND direction IS NOT NULL
                {filter_clause}
            ORDER BY trade_timestamp ASC
        """

        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, expiration, start_ts, end_ts))

            columns = [
                "trade_id", "trade_timestamp", "instrument_name", "strike",
                "option_type", "price", "amount", "direction", "index_price"
            ]

            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_option_trades_between(self, currency: str, start_ts: int, end_ts: int,
                                  expiration: Optional[str] = None) -> List[OptionTrade]:
        """
        The option trades with ``start_ts <= trade_timestamp < end_ts`` (epoch milliseconds), optionally of one
        expiration, with what the buy/sell volume per strike needs: expiration, strike, option type, the taker's side
        (``direction``), size and whether it was a block trade (``block_trade_id`` is set).
        """
        query = """
            SELECT expiration, strike, option_type, direction, amount, (block_trade_id IS NOT NULL), index_price
            FROM historical_trades
            WHERE currency = %s AND trade_timestamp >= %s AND trade_timestamp < %s
              AND strike IS NOT NULL AND direction IS NOT NULL AND option_type IS NOT NULL
        """
        parameters: List[Any] = [currency, start_ts, end_ts]
        if expiration is not None:
            query += " AND expiration = %s"
            parameters.append(expiration)
        with self._db_cursor() as cursor:
            cursor.execute(query, parameters)
            rows = cursor.fetchall()
        return [OptionTrade(expiration=row[0], strike=float(row[1]), option_type=row[2], direction=row[3],
                            amount=float(row[4]), is_block=bool(row[5]),
                            index_price=float(row[6]) if row[6] is not None else None)
                for row in rows]

    def get_block_trade_legs_between(self, currency: str, start_ms: int, end_ms: int) -> List[BlockTradeLeg]:
        """
        Every stored leg of a block trade (``block_trade_id`` set) with ``start_ms <= trade_timestamp < end_ms``
        (epoch milliseconds, the same bounds as ``get_option_trades_between``), oldest first. A block's other legs may
        lie outside the window; compare ``block_trade_leg_count`` with the legs returned. A leg without a stored index price
        cannot be valued and is left out (every stored trade has one so far).
        """
        query = """
            SELECT block_trade_id, trade_id, trade_timestamp, expiration, strike, option_type, direction, amount,
                   block_trade_leg_count, combo_id, index_price
            FROM historical_trades
            WHERE currency = %s AND trade_timestamp >= %s AND trade_timestamp < %s
              AND block_trade_id IS NOT NULL
              AND expiration IS NOT NULL AND strike IS NOT NULL AND direction IS NOT NULL AND option_type IS NOT NULL
              AND index_price IS NOT NULL
            ORDER BY trade_timestamp, trade_id
        """
        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, start_ms, end_ms))
            rows = cursor.fetchall()
        return [BlockTradeLeg(
                    block_trade_id=row[0], trade_id=row[1],
                    trade_timestamp=datetime.fromtimestamp(row[2] / 1000, tz=timezone.utc),
                    expiration=row[3], strike=float(row[4]), option_type=row[5], direction=row[6],
                    amount=float(row[7]),
                    block_trade_leg_count=int(row[8]) if row[8] is not None else None, combo_id=row[9],
                    index_price=float(row[10]))
                for row in rows]

    def get_latest_trade_time(self, currency: str) -> Optional[datetime]:
        """The time of the newest stored option trade of the currency (UTC), or None when there is none."""
        with self._db_cursor() as cursor:
            cursor.execute("SELECT MAX(trade_timestamp) FROM historical_trades WHERE currency = %s", (currency,))
            row = cursor.fetchone()
        return datetime.fromtimestamp(row[0] / 1000, tz=timezone.utc) if row and row[0] is not None else None

    def get_first_block_trade_time(self, currency: str) -> Optional[datetime]:
        """Time of the oldest stored trade that carries a block id (UTC); earlier trades never had the id captured."""
        with self._db_cursor() as cursor:
            cursor.execute("SELECT MIN(trade_timestamp) FROM historical_trades WHERE currency = %s "
                           "AND block_trade_id IS NOT NULL", (currency,))
            row = cursor.fetchone()
        return datetime.fromtimestamp(row[0] / 1000, tz=timezone.utc) if row and row[0] is not None else None

    def get_traded_expirations(self, currency: str, start_ts: int, end_ts: int) -> List[str]:
        """The expiration labels with at least one stored option trade in ``[start_ts, end_ts)`` (ms), unsorted."""
        with self._db_cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT expiration FROM historical_trades "
                "WHERE currency = %s AND trade_timestamp >= %s AND trade_timestamp < %s "
                "AND expiration IS NOT NULL AND strike IS NOT NULL AND direction IS NOT NULL AND option_type IS NOT NULL",
                (currency, start_ts, end_ts))
            return [row[0] for row in cursor.fetchall()]

    def get_signed_taker_flow_by_strike(
        self,
        currency: str,
        expiration: str,
        since_ts: int,
    ) -> List[Dict[str, Any]]:
        """
        Signed cumulative taker flow per strike/option_type since ``since_ts``
        (institutional_metrics_spec.md section 2 -- Glassnode taker-flow
        method, task C3). Feeds ``DealerInventoryCalculator`` after negation
        (``dealer_net = -taker_net``); this method returns the raw taker-side
        signed sum, never flips it (``direction`` is the taker's side by
        Deribit convention -- spec §2(c) edge cases).

        ``AND direction IS NOT NULL`` is defensive, not dictated by the
        spec's own SQL: current data is verified clean (0 nulls across
        2.28M+ rows), but without this filter a future null direction would
        silently fall into the CASE's ELSE branch and be counted as a sell,
        corrupting the signed sum. Matches the filter already established at
        this same table for the same purpose in
        ``get_trades_for_flow_analysis``.

        Args:
            currency: Currency symbol (BTC or ETH).
            expiration: Expiration date string (e.g., "27MAR26").
            since_ts: Window start (T0), epoch milliseconds.

        Returns:
            List of dicts with keys: strike, option_type, taker_net,
            gross_volume, trade_count, first_ts.
        """
        query = """
            SELECT strike, option_type,
                   SUM(CASE WHEN direction='buy' THEN amount ELSE -amount END) AS taker_net,
                   SUM(amount) AS gross_volume,
                   COUNT(*) AS trade_count,
                   MIN(trade_timestamp) AS first_ts
            FROM historical_trades
            WHERE currency = %s
                AND expiration = %s
                AND trade_timestamp >= %s
                AND strike IS NOT NULL
                AND direction IS NOT NULL
            GROUP BY strike, option_type
        """

        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, expiration, since_ts))

            # strike/taker_net/gross_volume come back as Decimal (NUMERIC
            # columns) -- cast to float at the repository boundary (matches
            # the established get_previous_oi_snapshot convention). Left
            # uncast, DealerInventoryCalculator's arithmetic against
            # float-valued Greeks (dealer_net * gamma) would raise
            # `TypeError: unsupported operand type(s) for *: 'decimal.
            # Decimal' and 'float'` -- Decimal/float compare and hash equal
            # (dict-key lookups by (strike, option_type) are unaffected),
            # but Decimal/float arithmetic is not allowed.
            return [
                {
                    "strike": float(row[0]),
                    "option_type": row[1],
                    "taker_net": float(row[2]),
                    "gross_volume": float(row[3]),
                    "trade_count": int(row[4]),
                    "first_ts": int(row[5]) if row[5] is not None else None,
                }
                for row in cursor.fetchall()
            ]

    def get_trades_for_delta_flow(
        self,
        currency: str,
        start_ts: int,
        end_ts: int,
    ) -> List[Dict[str, Any]]:
        """
        Fetch trades for signed delta-weighted flow computation
        (institutional_metrics_spec.md section 6 / task C7 --
        ``DeltaFlowCalculator.enrich_trade``/``compute_hourly_buckets``).

        ``historical_trades`` has no delta column; the returned rows carry
        every column ``DeltaFlowCalculator`` needs to recompute BS delta
        itself (``iv``, ``strike``, ``index_price``, ``instrument_name`` for
        its expiry) plus ``direction``/``amount`` for the signed-
        contribution math and ``expiration`` as the per-expiry grouping
        key. Raw types returned uncast (matches ``get_trades_for_flow_
        analysis``'s convention at this same table) -- ``DeltaFlowCalculator.
        enrich_trade`` does its own float casting.

        ``AND direction IS NOT NULL AND strike IS NOT NULL`` mirrors the
        established filter at this same table
        (``get_signed_taker_flow_by_strike`` / ``get_trades_for_flow_
        analysis``) -- defensive; current data is verified clean (0 nulls
        over the last 7 days) but a future null direction must never
        silently reach ``DeltaFlowCalculator``'s own direction check in a
        way that's hard to attribute back to a query gap.

        Args:
            currency: Currency symbol (BTC or ETH).
            start_ts: Window start (hour bucket start), epoch milliseconds,
                inclusive.
            end_ts: Window end (hour bucket end), epoch milliseconds,
                exclusive.

        Returns:
            List of dicts with keys: trade_id, trade_timestamp,
            instrument_name, expiration, strike, option_type, direction,
            amount, price, index_price, iv.
        """
        query = """
            SELECT
                trade_id, trade_timestamp, instrument_name, expiration,
                strike, option_type, direction, amount, price, index_price, iv
            FROM historical_trades
            WHERE currency = %s
                AND trade_timestamp >= %s
                AND trade_timestamp < %s
                AND direction IS NOT NULL
                AND strike IS NOT NULL
            ORDER BY trade_timestamp ASC
        """

        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, start_ts, end_ts))

            columns = [
                "trade_id", "trade_timestamp", "instrument_name", "expiration",
                "strike", "option_type", "direction", "amount", "price",
                "index_price", "iv",
            ]

            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def save_delta_flow_hourly(
        self,
        currency: str,
        snapshot_hour: datetime,
        bucket: FlowBucket,
    ) -> None:
        """
        Upsert one ``flow_delta_hourly`` row (institutional_metrics_spec.md
        section 6 / infra_spec.md section 2 -- task C7). One row per
        ``(snapshot_hour, currency, expiration)`` -- ``expiration == "ALL"``
        is the currency-level rollup.

        ``ON CONFLICT ... DO UPDATE`` (not ``DO NOTHING``) mirrors the
        ``onchain_analysis_snapshots``/``hourly_snapshots`` convention at
        this same ``(snapshot_hour, currency, expiration)`` unique key: a
        daemon re-run for an hour that already has a row (crash/restart, or
        trades that arrived late) must REFRESH the aggregate from the
        latest trade data, not freeze at whatever partial data existed on
        the first attempt.

        Args:
            currency: Currency symbol (BTC or ETH).
            snapshot_hour: UTC hour bucket, already hour-aligned by the
                caller -- matches the convention established for
                ``hourly_snapshots``/``onchain_analysis_snapshots``.
            bucket: ``FlowBucket`` to persist.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                INSERT INTO flow_delta_hourly (
                    snapshot_hour, currency, expiration,
                    hiro_usd, premium_usd, gross_delta_usd,
                    net_contracts, gross_contracts,
                    trade_count, buy_count, sell_count, skipped_count
                ) VALUES (
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s
                )
                ON CONFLICT (snapshot_hour, currency, expiration) DO UPDATE SET
                    hiro_usd = EXCLUDED.hiro_usd,
                    premium_usd = EXCLUDED.premium_usd,
                    gross_delta_usd = EXCLUDED.gross_delta_usd,
                    net_contracts = EXCLUDED.net_contracts,
                    gross_contracts = EXCLUDED.gross_contracts,
                    trade_count = EXCLUDED.trade_count,
                    buy_count = EXCLUDED.buy_count,
                    sell_count = EXCLUDED.sell_count,
                    skipped_count = EXCLUDED.skipped_count
            """, (
                snapshot_hour, currency, bucket.expiration,
                bucket.hiro_usd, bucket.premium_usd, bucket.gross_delta_usd,
                bucket.net_contracts, bucket.gross_contracts,
                bucket.trade_count, bucket.buy_count, bucket.sell_count, bucket.skipped_count,
            ))

    def get_delta_flow_summary(
        self,
        currency: str,
        since: datetime,
    ) -> List[Dict[str, Any]]:
        """
        Sum ``flow_delta_hourly`` rows since ``since``, grouped by
        expiration (institutional_metrics_spec.md section 6 / task C7 --
        the report's "DELTA-ADJUSTED FLOW (24h)" section reads this instead
        of recomputing from raw trades at report time).

        Returns ``[]`` when no rows exist in the window (e.g. the feature
        just shipped, or the daemon hasn't run yet) -- never a fabricated
        zero-valued summary row. A currency/hour that genuinely had zero
        trades still has a real, persisted "ALL" row with trade_count == 0
        (``ProspectiveCollector._persist_delta_flow`` writes it
        explicitly) -- that is a legitimate SUM input, not degenerate.

        Args:
            currency: Currency symbol (BTC or ETH).
            since: Window start (inclusive) -- report callers pass
                ``now - timedelta(hours=24)``.

        Returns:
            List of dicts with keys: expiration, hiro_usd, premium_usd,
            gross_delta_usd, net_contracts, gross_contracts, trade_count,
            buy_count, sell_count, skipped_count.
        """
        query = """
            SELECT
                expiration,
                SUM(hiro_usd), SUM(premium_usd), SUM(gross_delta_usd),
                SUM(net_contracts), SUM(gross_contracts),
                SUM(trade_count), SUM(buy_count), SUM(sell_count), SUM(skipped_count)
            FROM flow_delta_hourly
            WHERE currency = %s
                AND snapshot_hour >= %s
            GROUP BY expiration
        """

        _INT_COLUMNS = ("trade_count", "buy_count", "sell_count", "skipped_count")

        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, since))

            columns = [
                "expiration", "hiro_usd", "premium_usd", "gross_delta_usd",
                "net_contracts", "gross_contracts", "trade_count", "buy_count",
                "sell_count", "skipped_count",
            ]

            results = []
            for row in cursor.fetchall():
                row_dict: Dict[str, Any] = {"expiration": row[0]}
                for col, val in zip(columns[1:], row[1:]):
                    row_dict[col] = int(val) if col in _INT_COLUMNS else float(val)
                results.append(row_dict)
            return results

    def get_delta_flow_coverage(
        self,
        currency: str,
        since: datetime,
    ) -> Dict[str, Any]:
        """
        Coverage/recency signal for ``flow_delta_hourly`` (institutional_
        metrics_spec.md section 6 / task C7 review fix, Important #4 --
        task-C7-brief.md explicitly named "a currency with a stale/lagging
        daemon" as a case to handle, and the original implementation
        didn't). ``get_delta_flow_summary``'s SUMs alone cannot disclose a
        gap: a daemon down for 12h still produces a confident-looking
        total over whatever rows DID land, with the report header still
        claiming the full lookback window.

        Counts ONLY ``expiration == 'ALL'`` rows -- ``ProspectiveCollector.
        _persist_delta_flow``'s always-write-ALL invariant guarantees
        exactly one such row per hour the daemon actually ran, so this is
        a clean "how many of the expected hours are present" signal.
        Counting per-expiration rows too would overstate presence
        (multiple rows can exist for the same hour, one per traded
        expiration).

        Args:
            currency: Currency symbol (BTC or ETH).
            since: Window start (inclusive) -- callers pass the SAME value
                given to ``get_delta_flow_summary``, so both describe the
                same window.

        Returns:
            Dict with ``hours_present`` (int, 0 if none) and
            ``max_snapshot_hour`` (the most recently persisted hour, or
            ``None`` if no rows at all since ``since``).
        """
        query = """
            SELECT COUNT(*), MAX(snapshot_hour)
            FROM flow_delta_hourly
            WHERE currency = %s AND expiration = 'ALL' AND snapshot_hour >= %s
        """

        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, since))
            row = cursor.fetchone()

        hours_present = int(row[0]) if row and row[0] is not None else 0
        max_snapshot_hour = row[1] if row else None
        return {"hours_present": hours_present, "max_snapshot_hour": max_snapshot_hour}

    def get_trade_hour_coverage(
        self,
        currency: str,
        since_ts: int,
    ) -> Tuple[int, int]:
        """
        Table-wide (currency-wide) trade-history hour coverage since
        ``since_ts`` (institutional_metrics_spec.md section 2 / task C3 --
        the trade-history half of decision D9's gate; the other half is
        ``DealerInventoryCalculator.coverage_report``'s violation rate).

        Deliberately NOT filtered by expiration (fix round, Important #2,
        orchestrator ruling -- a deviation from the spec's own listed
        3-argument signature, `get_trade_hour_coverage(currency, expiration,
        since_ts)`, which this task's first pass implemented literally and
        which turned out to measure the wrong thing). Section 2(a)'s own
        empirical validation measured collector-wide completeness ("Trailing
        90 days: 2,138 hours in range, 2,137 present") across ALL trades for
        a currency, not one contract's own trading activity. Filtering by
        expiration here measures that specific strike/expiry's LIQUIDITY (did
        anyone trade THIS contract every hour) rather than whether the
        collector was capturing trades AT ALL during that hour -- those are
        different questions, and D9's gate needs the second one. The
        per-expiry version inverted which expiries the spec's own violation-
        rate study validated as trustworthy: short-dated, fully-covered
        expiries (0% violations in that study) scored low on per-contract
        hour presence and got permanently gated out, while only thin-volume,
        high-open-interest long-dated contracts could ever pass.

        ``AND direction IS NOT NULL AND strike IS NOT NULL`` mirrors
        ``get_signed_taker_flow_by_strike``'s own filters (fix round, Minor
        #1) -- without them this method could count an hour as "present"
        from a row the flow query would exclude, overstating coverage in
        exactly the direction the gate exists to guard against.

        Args:
            currency: Currency symbol (BTC or ETH).
            since_ts: Window start (T0), epoch milliseconds.

        Returns:
            (present_hours, expected_hours) -- present_hours is the count of
            distinct UTC hour buckets with at least one trade (for this
            currency, any expiration) since since_ts; expected_hours is the
            wall-clock hours between since_ts and now (0 if since_ts is in
            the future / equal to now, never negative).
        """
        query = """
            SELECT COUNT(DISTINCT DATE_TRUNC('hour', TO_TIMESTAMP(trade_timestamp / 1000)))
            FROM historical_trades
            WHERE currency = %s
                AND trade_timestamp >= %s
                AND direction IS NOT NULL
                AND strike IS NOT NULL
        """

        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, since_ts))
            row = cursor.fetchone()
            present_hours = int(row[0]) if row and row[0] is not None else 0

        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        expected_hours = max(0, (now_ms - since_ts) // (3600 * 1000))

        return present_hours, expected_hours

    def get_first_trade_timestamp(self, currency: str, expiration: str) -> Optional[int]:
        """
        Earliest trade ever recorded for this expiry (no ``since`` filter --
        institutional_metrics_spec.md section 2 / task C3's T0 decision:
        ``T0 = max(first_listing_seen, coverage_start)``). ``None`` when no
        trades exist for this expiry at all (e.g. a brand-new listing, or an
        expiry the collector never covered).

        Args:
            currency: Currency symbol (BTC or ETH).
            expiration: Expiration date string.

        Returns:
            Earliest trade_timestamp (epoch milliseconds), or None.
        """
        query = """
            SELECT MIN(trade_timestamp)
            FROM historical_trades
            WHERE currency = %s AND expiration = %s
        """

        with self._db_cursor() as cursor:
            cursor.execute(query, (currency, expiration))
            row = cursor.fetchone()
            return int(row[0]) if row and row[0] is not None else None

    def get_onchain_snapshot_history(
        self,
        currency: str,
        expiration: str,
        limit: int = 2
    ) -> List[Dict[str, Any]]:
        """
        Get recent on-chain analysis snapshots for an expiration.

        Replaces the legacy max_pain/open_interest/volume history readers —
        those tables are frozen (writers removed 2026-07-13); the daemon
        writes the same metrics hourly into onchain_analysis_snapshots.

        Args:
            currency: Currency symbol.
            expiration: Expiration date string (e.g., "27MAR26").
            limit: Number of most-recent snapshots to return.

        Returns:
            List of snapshot dicts in chronological order (oldest first) with
            keys: snapshot_hour, max_pain_strike, total_call_oi, total_put_oi,
            put_call_ratio_oi, total_volume, put_call_ratio_volume,
            underlying_price.
        """
        columns = [
            "snapshot_hour", "max_pain_strike", "total_call_oi",
            "total_put_oi", "put_call_ratio_oi", "total_volume",
            "put_call_ratio_volume", "underlying_price"
        ]
        with self._db_cursor() as cursor:
            cursor.execute(f"""
                SELECT {', '.join(columns)}
                FROM onchain_analysis_snapshots
                WHERE currency = %s AND expiration = %s
                ORDER BY snapshot_hour DESC
                LIMIT %s
            """, (currency, expiration, limit))

            results = [dict(zip(columns, row)) for row in cursor.fetchall()]

            return list(reversed(results))  # Chronological order

    def get_latest_snapshot_oi(
        self,
        currency: str,
        around_time: datetime
    ) -> Dict[str, float]:
        """
        Get latest open interest values from snapshots table.

        Used to enrich hourly snapshots with OI data.

        Args:
            currency: Currency symbol.
            around_time: Timestamp to search around (finds closest snapshots).

        Returns:
            Dictionary mapping instrument_name -> open_interest.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT DISTINCT ON (instrument_name)
                    instrument_name,
                    open_interest
                FROM snapshots
                WHERE currency = %s
                  AND captured_at <= %s
                  AND open_interest IS NOT NULL
                ORDER BY instrument_name, captured_at DESC
            """, (currency, around_time))

            return {row[0]: row[1] for row in cursor.fetchall()}

    def save_hourly_snapshots(self, snapshots: List[Dict]) -> int:
        """
        Save aggregated hourly snapshots to database.

        Uses ON CONFLICT to handle duplicates (same instrument + hour).

        Args:
            snapshots: List of snapshot dictionaries from HourlyAggregationService.

        Returns:
            Number of snapshots inserted.
        """
        if not snapshots:
            return 0

        with self._db_cursor() as cursor:
            insert_sql = """
                INSERT INTO hourly_snapshots (
                    snapshot_hour, captured_at, instrument_name, currency,
                    strike, expiration, option_type,
                    trade_count, total_volume, vwap,
                    bid_price, ask_price, bid_is_estimated, ask_is_estimated,
                    mark_price, mark_iv,
                    open_interest, index_price, futures_price, basis,
                    avg_delta, avg_gamma, avg_theta, avg_vega
                ) VALUES (
                    %(snapshot_hour)s, %(captured_at)s, %(instrument_name)s, %(currency)s,
                    %(strike)s, %(expiration)s, %(option_type)s,
                    %(trade_count)s, %(total_volume)s, %(vwap)s,
                    %(bid_price)s, %(ask_price)s, %(bid_is_estimated)s, %(ask_is_estimated)s,
                    %(mark_price)s, %(mark_iv)s,
                    %(open_interest)s, %(index_price)s, %(futures_price)s, %(basis)s,
                    %(avg_delta)s, %(avg_gamma)s, %(avg_theta)s, %(avg_vega)s
                )
                ON CONFLICT (instrument_name, snapshot_hour)
                DO UPDATE SET
                    captured_at = EXCLUDED.captured_at,
                    trade_count = EXCLUDED.trade_count,
                    total_volume = EXCLUDED.total_volume,
                    vwap = EXCLUDED.vwap,
                    bid_price = EXCLUDED.bid_price,
                    ask_price = EXCLUDED.ask_price,
                    bid_is_estimated = EXCLUDED.bid_is_estimated,
                    ask_is_estimated = EXCLUDED.ask_is_estimated,
                    mark_price = EXCLUDED.mark_price,
                    mark_iv = EXCLUDED.mark_iv,
                    open_interest = EXCLUDED.open_interest,
                    index_price = EXCLUDED.index_price,
                    futures_price = EXCLUDED.futures_price,
                    basis = EXCLUDED.basis,
                    avg_delta = EXCLUDED.avg_delta,
                    avg_gamma = EXCLUDED.avg_gamma,
                    avg_theta = EXCLUDED.avg_theta,
                    avg_vega = EXCLUDED.avg_vega
            """

            rows_inserted = 0
            for snapshot in snapshots:
                cursor.execute(insert_sql, snapshot)
                rows_inserted += cursor.rowcount

            return rows_inserted

    def get_latest_index_price(self, currency: str) -> Optional[float]:
        """
        Latest known index (spot) price: the newest onchain_analysis_snapshots row,
        else the newest stored trade's index price. None when there is neither.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT index_price FROM onchain_analysis_snapshots
                WHERE currency = %s AND index_price IS NOT NULL
                ORDER BY snapshot_hour DESC LIMIT 1
            """, (currency,))
            row = cursor.fetchone()
            if row is None:
                cursor.execute("""
                    SELECT index_price FROM historical_trades
                    WHERE currency = %s AND index_price IS NOT NULL
                    ORDER BY trade_timestamp DESC LIMIT 1
                """, (currency,))
                row = cursor.fetchone()
        return float(row[0]) if row else None

    def get_index_price_at_or_before(
        self, currency: str, as_of: datetime
    ) -> Optional[Tuple[float, datetime]]:
        """
        Point-in-time index (spot) price: the index price stamped on the
        newest stored option trade whose exchange timestamp is at or before
        ``as_of`` (no lookahead). ``historical_trades`` is used because it is
        the only table that carries Deribit's index price at trade time with
        sub-hour resolution; ``hourly_snapshots``/``onchain_analysis_snapshots``
        are hourly and their rows for the current hour are written after it.

        Args:
            currency: "BTC" or "ETH".
            as_of: Timezone-aware UTC instant.

        Returns:
            (index_price, trade_time_utc) or None when no trade exists at or
            before ``as_of``.
        """
        as_of_milliseconds = int(as_of.timestamp() * 1000)
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT index_price, trade_timestamp FROM historical_trades
                WHERE currency = %s AND index_price IS NOT NULL
                  AND trade_timestamp <= %s
                ORDER BY trade_timestamp DESC LIMIT 1
            """, (currency, as_of_milliseconds))
            row = cursor.fetchone()
        if row is None:
            return None
        return float(row[0]), self._from_epoch_ms(int(row[1]))

    @staticmethod
    def _newest_snapshot_capture(cursor: Any, currency: str, as_of_naive_utc: datetime) -> Optional[datetime]:
        """MAX(snapshots.captured_at) at or before ``as_of_naive_utc`` (naive UTC, as stored), or None."""
        cursor.execute("""
            SELECT MAX(captured_at) FROM snapshots
            WHERE currency = %s AND captured_at <= %s
        """, (currency, as_of_naive_utc))
        return cursor.fetchone()[0]

    def get_latest_option_chain_capture_at_or_before(
        self, currency: str, as_of: datetime
    ) -> Optional[datetime]:
        """
        Capture time (UTC-aware) of the newest ``snapshots`` capture at or
        before ``as_of``, or None when there is none. One MAX query, no
        chain rows: a cheap check whether newer input data has arrived.
        """
        as_of_naive_utc = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        with self._db_cursor() as cursor:
            captured_at = self._newest_snapshot_capture(cursor, currency, as_of_naive_utc)
        return captured_at.replace(tzinfo=timezone.utc) if captured_at is not None else None

    def get_earliest_option_chain_capture(self, currency: str) -> Optional[datetime]:
        """
        Capture time (UTC-aware) of the oldest ``snapshots`` capture of
        ``currency``, or None when there is none. One MIN query, no chain
        rows: no instant before it can have a snapshot.
        """
        with self._db_cursor() as cursor:
            cursor.execute("SELECT MIN(captured_at) FROM snapshots WHERE currency = %s", (currency,))
            row = cursor.fetchone()
        captured_at = row[0] if row is not None else None
        return captured_at.replace(tzinfo=timezone.utc) if captured_at is not None else None

    def get_option_chain_snapshot_at_or_before(
        self, currency: str, as_of: datetime
    ) -> Optional[Tuple[datetime, List[Dict[str, Any]]]]:
        """
        The full option chain from the newest ``snapshots`` capture at or
        before ``as_of`` (no lookahead). ``snapshots.captured_at`` is stored
        as naive UTC, so ``as_of`` is converted to naive UTC for the query
        and the returned capture time is made UTC-aware again.

        Args:
            currency: "BTC" or "ETH".
            as_of: Timezone-aware UTC instant.

        Returns:
            (captured_at_utc, rows) where each row has instrument_name,
            expiration, strike, option_type, open_interest, mark_iv (percent,
            as stored), mark_price (in the underlying, e.g. BTC),
            underlying_price (the expiry's forward), volume, volume_usd,
            bid_price and ask_price (in the underlying). Numeric NULLs stay
            None. None when no capture exists at or before ``as_of``.
        """
        as_of_naive_utc = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        with self._db_cursor() as cursor:
            captured_at = self._newest_snapshot_capture(cursor, currency, as_of_naive_utc)
            if captured_at is None:
                return None
            cursor.execute("""
                SELECT instrument_name, expiration, strike, option_type,
                       open_interest, mark_iv, underlying_price, mark_price,
                       volume, volume_usd, bid_price, ask_price
                FROM snapshots
                WHERE currency = %s AND captured_at = %s
                ORDER BY expiration, strike, option_type
            """, (currency, captured_at))
            fetched_rows = cursor.fetchall()

        rows = [
            {
                "instrument_name": row[0],
                "expiration": row[1],
                "strike": _float_or_none(row[2]),
                "option_type": row[3],
                "open_interest": _float_or_none(row[4]),
                "mark_iv": _float_or_none(row[5]),
                "underlying_price": _float_or_none(row[6]),
                "mark_price": _float_or_none(row[7]),
                "volume": _float_or_none(row[8]),
                "volume_usd": _float_or_none(row[9]),
                "bid_price": _float_or_none(row[10]),
                "ask_price": _float_or_none(row[11]),
            }
            for row in fetched_rows
        ]
        return captured_at.replace(tzinfo=timezone.utc), rows

    # ------------------------------------------------------------------
    # MenthorQ-style level monitor (migration 031)
    # ------------------------------------------------------------------

    def missing_tables(self, table_names: Sequence[str]) -> List[str]:
        """
        The names in ``table_names`` that do not exist in the database's
        search path (one ``to_regclass`` query; reads no table).
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                "SELECT name FROM unnest(%s::text[]) AS name WHERE to_regclass(name) IS NULL",
                (list(table_names),),
            )
            return [row[0] for row in cursor.fetchall()]

    _MENTHORQ_LEVEL_COLUMNS = (
        "id, currency, mode, as_of_utc, computed_at, expiry_universe, gamma_underlying, "
        "spot, spot_time_utc, snapshot_captured_at_utc, open_interest_captured_at_utc, "
        "call_resistance, put_support, hvl, total_net_gex, gamma_regime, expirations, "
        "panel_levels, iv_source_counts, not_computed_reasons"
    )

    @staticmethod
    def _menthorq_level_record_from_row(row: Tuple[Any, ...]) -> MenthorqLevelRecord:
        """A ``menthorq_level_snapshots`` row (``_MENTHORQ_LEVEL_COLUMNS`` order) as a record."""
        return MenthorqLevelRecord(
            record_id=row[0], currency=row[1], mode=row[2],
            as_of_utc=row[3].astimezone(timezone.utc),          # NOT NULL column
            computed_at_utc=row[4].astimezone(timezone.utc),    # NOT NULL column
            expiry_universe=row[5], gamma_underlying=row[6],
            spot=_float_or_none(row[7]), spot_time_utc=_utc_or_none(row[8]),
            snapshot_captured_at_utc=_utc_or_none(row[9]),
            open_interest_captured_at_utc=_utc_or_none(row[10]), call_resistance=_float_or_none(row[11]),
            put_support=_float_or_none(row[12]), hvl=_float_or_none(row[13]),
            total_net_gex=_float_or_none(row[14]), gamma_regime=row[15],
            expirations=list(row[16]), panel_levels=dict(row[17]),
            iv_source_counts=dict(row[18]), not_computed_reasons=list(row[19]),
        )

    def save_menthorq_level_snapshot(self, record: MenthorqLevelRecord) -> Optional[int]:
        """
        Store one monitor run in ``menthorq_level_snapshots``.

        When a row with the same (currency, mode, expiry_universe,
        gamma_underlying, as_of_utc) exists, it is replaced only if it was
        NOT computed (no levels, ``MenthorqLevelRecord.has_levels``) and
        ``record`` is computed: a row with levels is never overwritten, and
        a not-computed retry does not rewrite a not-computed row. The replacement gets the new
        ``computed_at``, so the incremental VPS sync picks it up.

        Returns:
            The row id when a row was inserted or replaced, else None (the
            existing row is kept unchanged).
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO menthorq_level_snapshots (
                    currency, mode, as_of_utc, computed_at, expiry_universe, gamma_underlying,
                    spot, spot_time_utc, snapshot_captured_at_utc, open_interest_captured_at_utc,
                    call_resistance, put_support, hvl, total_net_gex, gamma_regime,
                    expirations, panel_levels, iv_source_counts, not_computed_reasons)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (currency, mode, expiry_universe, gamma_underlying, as_of_utc)
                DO UPDATE SET
                    computed_at = EXCLUDED.computed_at, spot = EXCLUDED.spot,
                    spot_time_utc = EXCLUDED.spot_time_utc,
                    snapshot_captured_at_utc = EXCLUDED.snapshot_captured_at_utc,
                    open_interest_captured_at_utc = EXCLUDED.open_interest_captured_at_utc,
                    call_resistance = EXCLUDED.call_resistance, put_support = EXCLUDED.put_support,
                    hvl = EXCLUDED.hvl, total_net_gex = EXCLUDED.total_net_gex,
                    gamma_regime = EXCLUDED.gamma_regime, expirations = EXCLUDED.expirations,
                    panel_levels = EXCLUDED.panel_levels, iv_source_counts = EXCLUDED.iv_source_counts,
                    not_computed_reasons = EXCLUDED.not_computed_reasons
                WHERE NOT {has_levels_sql_condition('menthorq_level_snapshots')}
                  AND {has_levels_sql_condition('EXCLUDED')}
                RETURNING id
                """,
                (
                    record.currency, record.mode, record.as_of_utc, record.computed_at_utc,
                    record.expiry_universe, record.gamma_underlying, record.spot,
                    record.spot_time_utc, record.snapshot_captured_at_utc,
                    record.open_interest_captured_at_utc, record.call_resistance,
                    record.put_support, record.hvl, record.total_net_gex, record.gamma_regime,
                    Json(record.expirations), Json(record.panel_levels),
                    Json(record.iv_source_counts), Json(record.not_computed_reasons),
                ),
            )
            row = cursor.fetchone()
        return int(row[0]) if row else None

    def get_menthorq_level_snapshot(
        self, currency: str, mode: str, expiry_universe: str, gamma_underlying: str,
        as_of_utc: datetime,
    ) -> Optional[MenthorqLevelRecord]:
        """The stored run with exactly this key, computed or not, or None when none is stored."""
        with self._db_cursor() as cursor:
            cursor.execute(
                f"SELECT {self._MENTHORQ_LEVEL_COLUMNS} FROM menthorq_level_snapshots "
                "WHERE currency = %s AND mode = %s AND expiry_universe = %s "
                "AND gamma_underlying = %s AND as_of_utc = %s",
                (currency, mode, expiry_universe, gamma_underlying, as_of_utc),
            )
            row = cursor.fetchone()
        return self._menthorq_level_record_from_row(row) if row else None

    def get_menthorq_level_snapshot_at_or_before(
        self, currency: str, mode: str, expiry_universe: str, gamma_underlying: str,
        instant: datetime, earliest: Optional[datetime] = None, strictly_before: bool = False,
    ) -> Optional[MenthorqLevelRecord]:
        """
        Newest computed run (with levels, ``has_levels``) at or before ``instant``
        (strictly before with ``strictly_before``) and, when ``earliest`` is
        given, not older than it.

        Returns:
            The record, or None when no such row exists.
        """
        comparison = "<" if strictly_before else "<="
        query = (
            f"SELECT {self._MENTHORQ_LEVEL_COLUMNS} FROM menthorq_level_snapshots "
            "WHERE currency = %s AND mode = %s AND expiry_universe = %s "
            "AND gamma_underlying = %s "
            f"AND {has_levels_sql_condition('menthorq_level_snapshots')} "
            f"AND as_of_utc {comparison} %s"
        )
        parameters: List[Any] = [currency, mode, expiry_universe, gamma_underlying, instant]
        if earliest is not None:
            query += " AND as_of_utc >= %s"
            parameters.append(earliest)
        query += " ORDER BY as_of_utc DESC LIMIT 1"
        with self._db_cursor() as cursor:
            cursor.execute(query, tuple(parameters))
            row = cursor.fetchone()
        return self._menthorq_level_record_from_row(row) if row else None

    def get_menthorq_level_snapshots_between(
        self, currency: str, mode: str, expiry_universe: str, gamma_underlying: str,
        earliest: datetime, before: datetime,
    ) -> List[MenthorqLevelRecord]:
        """
        Every computed run (with levels, ``has_levels``) with ``earliest`` <=
        ``as_of_utc`` < ``before``, oldest first (empty when none).
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                f"SELECT {self._MENTHORQ_LEVEL_COLUMNS} FROM menthorq_level_snapshots "
                "WHERE currency = %s AND mode = %s AND expiry_universe = %s "
                "AND gamma_underlying = %s "
                f"AND {has_levels_sql_condition('menthorq_level_snapshots')} "
                "AND as_of_utc >= %s AND as_of_utc < %s ORDER BY as_of_utc",
                (currency, mode, expiry_universe, gamma_underlying, earliest, before),
            )
            rows = cursor.fetchall()
        return [self._menthorq_level_record_from_row(row) for row in rows]

    def get_computed_menthorq_level_run_instants_between(
        self, currency: str, mode: str, expiry_universe: str, gamma_underlying: str,
        earliest: datetime, before: datetime,
    ) -> List[datetime]:
        """
        ``as_of_utc`` (UTC-aware) of every stored COMPUTED run (with levels,
        ``has_levels``, the condition the save rule uses) with ``earliest``
        <= ``as_of_utc`` < ``before``, oldest first. One query on the key and
        level columns (no record is built): the live backfill's list of the
        hours that need no replay; a not-computed row's hour is replayed and
        the save rule replaces that row.
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                "SELECT as_of_utc FROM menthorq_level_snapshots "
                "WHERE currency = %s AND mode = %s AND expiry_universe = %s "
                "AND gamma_underlying = %s AND as_of_utc >= %s AND as_of_utc < %s "
                f"AND {has_levels_sql_condition('menthorq_level_snapshots')} "
                "ORDER BY as_of_utc",
                (currency, mode, expiry_universe, gamma_underlying, earliest, before),
            )
            rows = cursor.fetchall()
        return [row[0].astimezone(timezone.utc) for row in rows]

    def save_taker_flow_hours(self, hours: Sequence[TakerFlowHour], collected_at: datetime) -> int:
        """
        Store hourly taker volumes in ``taker_flow_hourly``. An hour already
        stored for the symbol is kept unchanged (a closed hour never changes).

        Args:
            hours: Closed hours (``TakerFlowHour``).
            collected_at: Storage time (UTC-aware); the VPS sync watermark.

        Returns:
            The number of rows inserted.
        """
        if not hours:
            return 0
        rows = [(hour.symbol, hour.hour_utc, hour.taker_buy_usd, hour.taker_sell_usd,
                 hour.trade_count, collected_at) for hour in hours]
        with self._db_cursor() as cursor:
            inserted = execute_values(
                cursor,
                """
                INSERT INTO taker_flow_hourly
                    (symbol, hour_utc, taker_buy_usd, taker_sell_usd, trade_count, collected_at)
                VALUES %s
                ON CONFLICT (symbol, hour_utc) DO NOTHING
                RETURNING id
                """,
                rows, page_size=1000, fetch=True,
            )
        return len(inserted)

    def get_taker_flow_hours(self, symbol: str, first_hour: datetime, last_hour: datetime) -> List[TakerFlowHour]:
        """The stored hours of ``symbol`` from ``first_hour`` to ``last_hour`` (both inclusive), oldest first."""
        with self._db_cursor() as cursor:
            cursor.execute(
                "SELECT hour_utc, taker_buy_usd, taker_sell_usd, trade_count FROM taker_flow_hourly "
                "WHERE symbol = %s AND hour_utc >= %s AND hour_utc <= %s ORDER BY hour_utc",
                (symbol, first_hour, last_hour),
            )
            rows = cursor.fetchall()
        return [TakerFlowHour(symbol=symbol, hour_utc=row[0].astimezone(timezone.utc),
                              taker_buy_usd=float(row[1]), taker_sell_usd=float(row[2]),
                              trade_count=row[3]) for row in rows]

    # Decision maker snapshots (migration 036)

    def save_decision_snapshot(self, currency: str, computed_at: datetime, reference_price: float,
                               report: Dict[str, Any]) -> bool:
        """
        Store one decision report (``DecisionReport.to_dict()``). A report already stored for the same currency and
        ``computed_at`` is kept unchanged (point in time: a stored report is never rewritten).

        Returns:
            True when a row was inserted.

        Raises:
            ValueError: for a naive ``computed_at`` or a report holding NaN or infinity (not valid JSON).
        """
        if computed_at.tzinfo is None:
            raise ValueError("computed_at must be timezone-aware (UTC)")
        text = json.dumps(report, allow_nan=False, sort_keys=True)     # refuses NaN / infinity before touching the table
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO decision_snapshots (currency, computed_at, reference_price, report)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT ON CONSTRAINT unique_decision_snapshot DO NOTHING
                RETURNING id
                """,
                (currency, computed_at, reference_price, text))
            return cursor.fetchone() is not None

    def save_strategy_suggestion(self, row: Dict[str, Any]) -> int:
        """
        Store one answer of the model (migration 038); rows are only added.

        Args:
            row: currency, expiration, computed_at and facts_as_of (timezone-aware UTC), reference_price, model, status, facts, response,
                net_premium_usd (None allowed), input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd,
                request_id (None allowed).

        Returns:
            The id of the new row.

        Raises:
            ValueError: for a naive ``computed_at`` or ``facts_as_of``.
        """
        if row["computed_at"].tzinfo is None or row["facts_as_of"].tzinfo is None:
            raise ValueError("computed_at and facts_as_of must be timezone-aware (UTC)")
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO strategy_suggestions (
                    currency, expiration, computed_at, facts_as_of, reference_price, model, status, facts, response, net_premium_usd,
                    input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, request_id)
                VALUES (%(currency)s, %(expiration)s, %(computed_at)s, %(facts_as_of)s, %(reference_price)s, %(model)s, %(status)s, %(facts)s,
                        %(response)s, %(net_premium_usd)s, %(input_tokens)s, %(output_tokens)s, %(cache_read_tokens)s,
                        %(cache_write_tokens)s, %(cost_usd)s, %(request_id)s)
                RETURNING id
                """, row)
            return cursor.fetchone()[0]

    def get_latest_strategy_suggestions(self, currency: str) -> List[Dict[str, Any]]:
        """
        The newest stored suggestion of each expiry of a currency (migration 038), in no particular order. Each row is a dict with
        expiration, computed_at and facts_as_of (timezone-aware UTC; facts_as_of None on a row older than migration 039),
        reference_price, model, status, response and net_premium_usd (None when not priceable).
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                SELECT DISTINCT ON (expiration) expiration, computed_at, facts_as_of, reference_price, model, status, response,
                       net_premium_usd
                FROM strategy_suggestions WHERE currency = %s
                ORDER BY expiration, computed_at DESC
                """, (currency,))
            rows = cursor.fetchall()
        return [{"expiration": row[0], "computed_at": row[1].astimezone(timezone.utc),
                 "facts_as_of": None if row[2] is None else row[2].astimezone(timezone.utc), "reference_price": float(row[3]),
                 "model": row[4], "status": row[5], "response": row[6],
                 "net_premium_usd": None if row[7] is None else float(row[7])} for row in rows]

    # ------------------------------------------------------------------
    # Stored hourly analysis, point in time (written by the collector on the VPS and synced)
    # ------------------------------------------------------------------

    _ANALYSIS_COLUMNS = (
        "snapshot_hour", "created_at", "max_pain_strike", "max_pain_distance_pct", "put_call_ratio_oi", "put_call_ratio_volume",
        "total_call_oi", "total_put_oi", "total_net_gex", "total_net_dex", "call_resistance_strike", "put_support_strike", "hvl_level",
        "resistance_1_strike", "resistance_1_call_oi", "support_1_strike", "support_1_put_oi", "total_volume", "itm_call_oi_pct",
        "otm_call_oi_pct", "itm_put_oi_pct", "otm_put_oi_pct", "underlying_price", "index_price", "forward_price")
    _VOLATILITY_COLUMNS = (
        "snapshot_hour", "atm_iv", "skew_25d", "put_25d_iv", "call_25d_iv", "net_vanna", "net_charm", "vwap_iv", "vrp_absolute",
        "vrp_percentage", "realized_vol", "iv_percentile_expiry", "iv_percentile_365d", "iv_rank_365d", "expected_daily_move",
        "expected_weekly_move", "expected_monthly_move", "pc_atm_ratio", "pc_near_otm_ratio", "pc_far_otm_ratio", "underlying_price")

    @staticmethod
    def _row_dict(columns: Sequence[str], row: Sequence[Any]) -> Dict[str, Any]:
        """
        A row as a dict: numbers as floats (NULL stays None), timestamps UTC-aware. A timestamptz value arrives in the session time zone
        and is converted to UTC; a timestamp without time zone is stored as UTC by this project and is only labelled.
        """
        converted: Dict[str, Any] = {}
        for column, value in zip(columns, row):
            if isinstance(value, datetime):
                value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
            elif value is not None and not isinstance(value, (str, int, float, bool, dict, list)):
                value = float(value)
            converted[column] = value
        return converted

    HOUR_SETTLE_MINUTES = 15
    """
    Minutes after an hour's end before its row counts as final. Every collector run of an hour overwrites the hour's row (and keeps
    ``created_at`` of the first write), and a run that started just before the end still writes to that hour.
    """

    def get_onchain_analysis_snapshot_at_or_before(self, currency: str, expiration: str, as_of: datetime) -> Optional[Dict[str, Any]]:
        """
        The newest stored hourly analysis of one expiry that is certainly known at ``as_of``: written by then (``created_at``, stamped in UTC
        by the database) AND its hour over for ``HOUR_SETTLE_MINUTES``. Holds max pain, put/call ratios, GEX and DEX totals, key levels
        and open-interest shares.

        Returns:
            A dict of the columns (numbers as floats, NULL as None, ``snapshot_hour`` and ``created_at`` UTC-aware), or None.
        """
        as_of_naive = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        with self._db_cursor() as cursor:
            cursor.execute(
                f"SELECT {', '.join(self._ANALYSIS_COLUMNS)} FROM onchain_analysis_snapshots "
                "WHERE currency = %s AND expiration = %s AND created_at <= %s "
                "AND snapshot_hour + interval '1 hour' + make_interval(mins => %s) <= %s ORDER BY snapshot_hour DESC LIMIT 1",
                (currency, expiration, as_of_naive, self.HOUR_SETTLE_MINUTES, as_of_naive))
            row = cursor.fetchone()
        return None if row is None else self._row_dict(self._ANALYSIS_COLUMNS, row)

    _SKEW_COLUMNS = ("snapshot_hour", "atm_iv_interp", "call_25d_iv", "put_25d_iv")

    def get_volatility_skew_at_or_before(self, currency: str, expiration: str, as_of: datetime) -> Optional[Dict[str, Any]]:
        """
        The newest hourly full-chain implied volatility of one expiry (at the money, 25-delta call and put, in percent) that is certainly known
        at ``as_of``: written by then (``created_at``, stored in UTC on the collector's server) AND its hour over for ``HOUR_SETTLE_MINUTES``.

        This table (``volatility_skew_history``, migration 018) replaced the 25-delta and at-the-money columns of
        ``onchain_volatility_snapshots``, which come from a few traded instruments and are degenerate.
        """
        as_of_naive = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        with self._db_cursor() as cursor:
            cursor.execute(
                f"SELECT {', '.join(self._SKEW_COLUMNS)} FROM volatility_skew_history "
                "WHERE currency = %s AND expiration = %s AND created_at <= %s "
                "AND snapshot_hour + interval '1 hour' + make_interval(mins => %s) <= %s ORDER BY snapshot_hour DESC LIMIT 1",
                (currency, expiration, as_of_naive, self.HOUR_SETTLE_MINUTES, as_of_naive))
            row = cursor.fetchone()
        return None if row is None else self._row_dict(self._SKEW_COLUMNS, row)

    def get_onchain_volatility_snapshot_at_or_before(self, currency: str, expiration: str, as_of: datetime) -> Optional[Dict[str, Any]]:
        """
        The newest stored hourly volatility analysis of one expiry (ATM IV, 25-delta skew, variance risk premium, realised volatility,
        IV percentile, expected moves, vanna and charm) whose hour was over for ``HOUR_SETTLE_MINUTES`` at ``as_of`` (the table has no
        write time; rows made later by the backfill are computed as of their hour).
        """
        as_of_naive = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        with self._db_cursor() as cursor:
            cursor.execute(
                f"SELECT {', '.join(self._VOLATILITY_COLUMNS)} FROM onchain_volatility_snapshots "
                "WHERE currency = %s AND expiration = %s AND snapshot_hour + interval '1 hour' + make_interval(mins => %s) <= %s "
                "ORDER BY snapshot_hour DESC LIMIT 1",
                (currency, expiration, self.HOUR_SETTLE_MINUTES, as_of_naive))
            row = cursor.fetchone()
        return None if row is None else self._row_dict(self._VOLATILITY_COLUMNS, row)

    def get_latest_dvol_candle_start_before(self, asset: str, before_time: datetime) -> Optional[datetime]:
        """Start of the newest hourly DVOL candle that had closed by ``before_time`` (None when there is none): its age tells how stale the DVOL is."""
        with self._db_cursor() as cursor:
            cursor.execute("SELECT MAX(timestamp) FROM dvol_history WHERE asset = %s AND timestamp + interval '1 hour' <= %s",
                           (asset, before_time))
            newest = cursor.fetchone()[0]
        return None if newest is None else newest.astimezone(timezone.utc)

    def get_flow_delta_window(self, currency: str, expiration: str, as_of: datetime, hours: int = 24) -> Dict[str, Any]:
        """
        The delta-adjusted option flow of one expiry over the ``hours`` hours over for ``HOUR_SETTLE_MINUTES`` at ``as_of``: sums of the
        hourly rows (HIRO, premium, gross delta, trades), the number of hourly rows present and the newest hour among them.
        """
        as_of_naive = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        newest_hour = as_of_naive - timedelta(hours=1, minutes=self.HOUR_SETTLE_MINUTES)   # its row is written after the hour ends
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*), SUM(hiro_usd), SUM(premium_usd), SUM(gross_delta_usd), SUM(trade_count), MAX(snapshot_hour)
                FROM flow_delta_hourly
                WHERE currency = %s AND expiration = %s AND snapshot_hour <= %s AND snapshot_hour > %s
                """, (currency, expiration, newest_hour, newest_hour - timedelta(hours=hours)))
            count, hiro, premium, gross, trades, newest = cursor.fetchone()
        return {"hours_present": int(count), "newest_hour": None if newest is None else newest.replace(tzinfo=timezone.utc), "hiro_usd": None if hiro is None else float(hiro),
                "premium_usd": None if premium is None else float(premium),
                "gross_delta_usd": None if gross is None else float(gross), "trade_count": None if trades is None else int(trades)}

    def get_settlement_index_price(self, currency: str, settlement_at: datetime, window_minutes: int = 30
                                   ) -> Optional[Tuple[float, int]]:
        """
        An estimate of the delivery price of an expiry: the mean of the index prices stamped on the option trades of the
        ``window_minutes`` before ``settlement_at`` (Deribit settles on the average of the index over the last 30 minutes).
        It is a trade-weighted estimate, not the exchange's own figure.

        Returns:
            (mean index price, number of trades behind it), or None when no trade is in the window.
        """
        end_ms = int(settlement_at.timestamp() * 1000)
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                SELECT AVG(index_price), COUNT(*) FROM historical_trades
                WHERE currency = %s AND index_price IS NOT NULL AND trade_timestamp > %s AND trade_timestamp <= %s
                """, (currency, end_ms - window_minutes * 60_000, end_ms))
            mean, count = cursor.fetchone()
        return None if not count else (float(mean), int(count))

    def save_strategy_pick(self, row: Dict[str, Any]) -> Optional[int]:
        """
        Store one pick (migration 040).

        Args:
            row: currency, expiration, mode ("live" or "replay"), method_version, as_of and computed_at (timezone-aware UTC), spot, model, status, facts,
                candidates (a list of plain data), choice, ranking, response, quantity, max_loss_usd, risk_per_trade_usd, input_tokens,
                output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, request_id, baseline_id.

        Returns:
            The id of the new row, or None when the same (currency, expiration, as_of, mode, method_version) is already stored (nothing is changed).

        Raises:
            ValueError: for a naive time or a value that is not valid JSON (NaN, infinity).
        """
        if row["as_of"].tzinfo is None or row["computed_at"].tzinfo is None:
            raise ValueError("as_of and computed_at must be timezone-aware (UTC)")
        parameters = dict(row, candidates=json.dumps(row["candidates"], allow_nan=False),
                          ranking=None if row["ranking"] is None else json.dumps(row["ranking"], allow_nan=False))
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO strategy_picks (
                    currency, expiration, mode, method_version, as_of, computed_at, spot, model, status, facts, candidates, choice,
                    ranking, response, quantity, max_loss_usd, risk_per_trade_usd, input_tokens, output_tokens, cache_read_tokens,
                    cache_write_tokens, cost_usd, request_id, baseline_id)
                VALUES (%(currency)s, %(expiration)s, %(mode)s, %(method_version)s, %(as_of)s, %(computed_at)s, %(spot)s, %(model)s,
                        %(status)s, %(facts)s, %(candidates)s::jsonb, %(choice)s, %(ranking)s::jsonb, %(response)s, %(quantity)s, %(max_loss_usd)s,
                        %(risk_per_trade_usd)s, %(input_tokens)s, %(output_tokens)s, %(cache_read_tokens)s, %(cache_write_tokens)s,
                        %(cost_usd)s, %(request_id)s, %(baseline_id)s)
                ON CONFLICT ON CONSTRAINT unique_strategy_pick_version DO NOTHING
                RETURNING id
                """, parameters)
            fetched = cursor.fetchone()
        return None if fetched is None else fetched[0]

    _PICK_COLUMNS = ("id", "currency", "expiration", "mode", "method_version", "as_of", "computed_at", "spot", "model", "status", "facts", "candidates", "choice",
                     "ranking", "response", "quantity", "max_loss_usd", "risk_per_trade_usd", "cost_usd", "baseline_id", "evaluated_at",
                     "settlement_price", "outcomes")

    def get_strategy_picks(self, currency: str, mode: Optional[str] = None, evaluated: Optional[bool] = None,
                           expiration: Optional[str] = None, as_of: Optional[datetime] = None,
                           as_of_since: Optional[datetime] = None, method_version: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Stored picks of a currency, oldest instant first, optionally of one mode, only evaluated or only not yet evaluated ones, of one
        expiry, of one instant, or of an instant at or after ``as_of_since``, or of one method version. Times are UTC-aware, numbers floats, JSON columns as Python data.
        """
        conditions, parameters = ["currency = %s"], [currency]
        if mode is not None:
            conditions.append("mode = %s")
            parameters.append(mode)
        if evaluated is not None:
            conditions.append("evaluated_at IS NOT NULL" if evaluated else "evaluated_at IS NULL")
        if expiration is not None:
            conditions.append("expiration = %s")
            parameters.append(expiration)
        if as_of is not None:
            conditions.append("as_of = %s")
            parameters.append(as_of)
        if as_of_since is not None:
            conditions.append("as_of >= %s")
            parameters.append(as_of_since)
        if method_version is not None:
            conditions.append("method_version = %s")
            parameters.append(method_version)
        with self._db_cursor() as cursor:
            cursor.execute(f"SELECT {', '.join(self._PICK_COLUMNS)} FROM strategy_picks WHERE {' AND '.join(conditions)} ORDER BY as_of, expiration",
                           parameters)
            rows = cursor.fetchall()
        return [self._row_dict(self._PICK_COLUMNS, row) for row in rows]

    def save_strategy_pick_evaluation(self, pick_id: int, evaluated_at: datetime, settlement_price: float, baseline_id: Optional[str],
                                      outcomes: Dict[str, Any]) -> bool:
        """Store what the pick's candidates really earned (once, after settlement); an evaluation is never overwritten. True when stored."""
        if evaluated_at.tzinfo is None:
            raise ValueError("evaluated_at must be timezone-aware (UTC)")
        with self._db_cursor() as cursor:
            cursor.execute(
                "UPDATE strategy_picks SET evaluated_at = %s, settlement_price = %s, baseline_id = %s, outcomes = %s::jsonb "
                "WHERE id = %s AND evaluated_at IS NULL",
                (evaluated_at, settlement_price, baseline_id, json.dumps(outcomes, allow_nan=False), pick_id))
            return cursor.rowcount > 0

    def get_total_model_spend(self) -> float:
        """What all stored model calls of the strategy features cost, in USD: free-form suggestions and picks together."""
        with self._db_cursor() as cursor:
            cursor.execute("SELECT (SELECT COALESCE(SUM(cost_usd), 0) FROM strategy_suggestions) + "
                           "(SELECT COALESCE(SUM(cost_usd), 0) FROM strategy_picks)")
            return float(cursor.fetchone()[0])

    def get_strategy_suggestion_total_cost(self) -> float:
        """What all stored strategy suggestion calls cost, in USD (0.0 when there are none)."""
        with self._db_cursor() as cursor:
            cursor.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM strategy_suggestions")
            return float(cursor.fetchone()[0])

    def get_decision_snapshot_at_or_before(self, currency: str, instant: datetime) -> Optional[DecisionSnapshotRecord]:
        """The newest stored report with ``computed_at <= instant``, or None."""
        with self._db_cursor() as cursor:
            cursor.execute(
                "SELECT computed_at, reference_price, report FROM decision_snapshots "
                "WHERE currency = %s AND computed_at <= %s ORDER BY computed_at DESC LIMIT 1",
                (currency, instant))
            row = cursor.fetchone()
        if row is None:
            return None
        return DecisionSnapshotRecord(currency, row[0].astimezone(timezone.utc), float(row[1]), row[2])

    def get_decision_snapshots_between(self, currency: str, start: datetime, end: datetime) -> List[DecisionSnapshotRecord]:
        """The stored reports with ``start <= computed_at < end``, oldest first."""
        with self._db_cursor() as cursor:
            cursor.execute(
                "SELECT computed_at, reference_price, report FROM decision_snapshots "
                "WHERE currency = %s AND computed_at >= %s AND computed_at < %s ORDER BY computed_at",
                (currency, start, end))
            rows = cursor.fetchall()
        return [DecisionSnapshotRecord(currency, row[0].astimezone(timezone.utc), float(row[1]), row[2]) for row in rows]

    def save_menthorq_alert_deliveries(
        self, currency: str, alert_keys: List[str], delivered_at: datetime, message: str,
        level_snapshot_id: Optional[int] = None,
    ) -> None:
        """
        Record one delivered message under several alert keys in ONE
        transaction: either every key is saved or, on an error, none.
        """
        with self._db_cursor() as cursor:
            for alert_key in alert_keys:
                cursor.execute(
                    """
                    INSERT INTO menthorq_alert_deliveries
                        (currency, alert_key, delivered_at, level_snapshot_id, message)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (currency, alert_key, delivered_at, level_snapshot_id, message),
                )

    def get_last_menthorq_alert_delivery(self, currency: str, alert_key: str) -> Optional[datetime]:
        """When a message with ``alert_key`` was last delivered (UTC-aware), or None."""
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                SELECT MAX(delivered_at) FROM menthorq_alert_deliveries
                WHERE currency = %s AND alert_key = %s
                """,
                (currency, alert_key),
            )
            row = cursor.fetchone()
        return row[0].astimezone(timezone.utc) if row and row[0] is not None else None

    def get_latest_menthorq_level_run(
        self, currency: str, mode: str, expiry_universe: str, gamma_underlying: str,
    ) -> Optional[MenthorqLevelRecord]:
        """
        The newest stored run of ``mode``, computed or not (a not-computed
        run has no levels, ``has_levels`` False), or None when no run is stored.
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                f"SELECT {self._MENTHORQ_LEVEL_COLUMNS} FROM menthorq_level_snapshots "
                "WHERE currency = %s AND mode = %s AND expiry_universe = %s "
                "AND gamma_underlying = %s ORDER BY as_of_utc DESC LIMIT 1",
                (currency, mode, expiry_universe, gamma_underlying),
            )
            row = cursor.fetchone()
        return self._menthorq_level_record_from_row(row) if row else None

    def get_last_menthorq_alert_delivery_of_keys(
        self, currency: str, alert_keys: List[str],
    ) -> Optional[Tuple[str, datetime]]:
        """
        The newest delivered message whose key is one of ``alert_keys``:
        (alert_key, delivered_at UTC-aware), or None when none was delivered.
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                SELECT alert_key, delivered_at FROM menthorq_alert_deliveries
                WHERE currency = %s AND alert_key = ANY(%s)
                ORDER BY delivered_at DESC LIMIT 1
                """,
                (currency, list(alert_keys)),
            )
            row = cursor.fetchone()
        return (row[0], row[1].astimezone(timezone.utc)) if row else None

    # MenthorQ-style monitor alert state (migration 032)

    def get_menthorq_monitor_state(self, currency: str) -> Optional[MenthorqMonitorState]:
        """The persisted alert state (mute, last suppressed alert), or None when no row exists."""
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                SELECT alerts_muted_until, mute_updated_at, last_suppressed_at,
                       last_suppressed_alert_keys
                FROM menthorq_monitor_state WHERE currency = %s
                """,
                (currency,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return MenthorqMonitorState(
            currency=currency, alerts_muted_until=_utc_or_none(row[0]),
            mute_updated_at=_utc_or_none(row[1]),
            last_suppressed_at=_utc_or_none(row[2]), last_suppressed_alert_keys=list(row[3]),
        )

    def save_menthorq_alert_mute(
        self, currency: str, alerts_muted_until: Optional[datetime], updated_at: datetime,
    ) -> None:
        """Set (or with None clear) the end of the urgent-alert mute."""
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO menthorq_monitor_state (currency, alerts_muted_until, mute_updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (currency) DO UPDATE
                SET alerts_muted_until = EXCLUDED.alerts_muted_until,
                    mute_updated_at = EXCLUDED.mute_updated_at
                """,
                (currency, alerts_muted_until, updated_at),
            )

    def save_menthorq_suppressed_alerts(
        self, currency: str, alert_keys: List[str], suppressed_at: datetime,
    ) -> None:
        """Record the urgent alerts held back by the mute (newest only)."""
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO menthorq_monitor_state
                    (currency, last_suppressed_at, last_suppressed_alert_keys)
                VALUES (%s, %s, %s)
                ON CONFLICT (currency) DO UPDATE
                SET last_suppressed_at = EXCLUDED.last_suppressed_at,
                    last_suppressed_alert_keys = EXCLUDED.last_suppressed_alert_keys
                """,
                (currency, suppressed_at, Json(list(alert_keys))),
            )

    def save_futures_basis(self, rows: List[Dict[str, Any]]) -> int:
        """
        Store one hourly capture of the dated futures' basis.

        Args:
            rows: dicts with timestamp (hour, UTC-valued naive datetime), currency,
                futures_instrument, futures_price, spot_price, basis_absolute,
                basis_percentage, implied_repo_rate (annualized; None when the tenor
                is too short to annualize) and days_to_expiry.

        Returns:
            Number of rows inserted (an hour already stored is left untouched).
        """
        if not rows:
            return 0
        with self._db_cursor() as cursor:
            inserted = execute_values(
                cursor,
                """
                INSERT INTO futures_basis (
                    timestamp, currency, futures_instrument, futures_price, spot_price,
                    basis_absolute, basis_percentage, implied_repo_rate, days_to_expiry
                ) VALUES %s
                ON CONFLICT (futures_instrument, timestamp) DO NOTHING
                RETURNING 1
                """,
                [
                    (
                        row["timestamp"], row["currency"], row["futures_instrument"],
                        row["futures_price"], row["spot_price"], row["basis_absolute"],
                        row["basis_percentage"], row["implied_repo_rate"], row["days_to_expiry"],
                    )
                    for row in rows
                ],
                fetch=True,
            )
        return len(inserted)

    # ── Our own Deribit account (read-only API; migration 029) ─────────────

    @staticmethod
    def _from_epoch_ms(milliseconds: int) -> datetime:
        """Deribit epoch milliseconds -> UTC-aware datetime."""
        return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc)

    def save_account_snapshot(self, currency: str, snapshot_hour: datetime, summary: Dict[str, Any]) -> int:
        """
        Store one hourly account summary (equity, margin, session P&L, portfolio Greeks).

        Only the listed numeric fields are kept: the summary also carries personal data
        (email, username, deposit address) that must not be stored.

        Args:
            currency: BTC or ETH.
            snapshot_hour: Hour bucket, UTC-aware.
            summary: Deribit ``private/get_account_summary`` result.

        Returns:
            1 if a row was inserted, 0 if this hour was already stored.
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO account_snapshots (
                    snapshot_hour, currency, equity, balance, available_funds, margin_balance,
                    initial_margin, maintenance_margin, session_upl, session_rpl, total_pl,
                    futures_pl, options_pl, options_value, delta_total, options_delta,
                    options_gamma, options_vega, options_theta, margin_model
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (currency, snapshot_hour) DO NOTHING
                """,
                (
                    snapshot_hour, currency, summary.get("equity"), summary.get("balance"),
                    summary.get("available_funds"), summary.get("margin_balance"),
                    summary.get("initial_margin"), summary.get("maintenance_margin"),
                    summary.get("session_upl"), summary.get("session_rpl"), summary.get("total_pl"),
                    summary.get("futures_pl"), summary.get("options_pl"), summary.get("options_value"),
                    summary.get("delta_total"), summary.get("options_delta"),
                    summary.get("options_gamma"), summary.get("options_vega"),
                    summary.get("options_theta"), summary.get("margin_model"),
                ),
            )
            return cursor.rowcount

    def save_position_snapshots(self, currency: str, snapshot_hour: datetime, positions: List[Dict[str, Any]]) -> int:
        """
        Store the open positions of one hour.

        Args:
            currency: BTC or ETH.
            snapshot_hour: Hour bucket, UTC-aware.
            positions: Deribit ``private/get_positions`` result.

        Returns:
            Number of rows inserted (an hour already stored is left untouched).
        """
        if not positions:
            return 0
        with self._db_cursor() as cursor:
            inserted = execute_values(
                cursor,
                """
                INSERT INTO position_snapshots (
                    snapshot_hour, currency, instrument_name, kind, direction, size, average_price,
                    mark_price, index_price, delta, gamma, vega, theta, initial_margin,
                    maintenance_margin, floating_profit_loss, realized_profit_loss,
                    total_profit_loss, raw
                ) VALUES %s
                ON CONFLICT (snapshot_hour, instrument_name) DO NOTHING
                RETURNING 1
                """,
                [
                    (
                        snapshot_hour, currency, p["instrument_name"], p.get("kind"), p.get("direction"),
                        p.get("size"), p.get("average_price"), p.get("mark_price"), p.get("index_price"),
                        p.get("delta"), p.get("gamma"), p.get("vega"), p.get("theta"),
                        p.get("initial_margin"), p.get("maintenance_margin"),
                        p.get("floating_profit_loss"), p.get("realized_profit_loss"),
                        p.get("total_profit_loss"), Json(p),
                    )
                    for p in positions
                ],
                fetch=True,
            )
        return len(inserted)

    def get_latest_user_trade_ms(self, currency: str) -> Optional[int]:
        """Epoch milliseconds of our newest stored fill in this currency, or None if there is none."""
        with self._db_cursor() as cursor:
            cursor.execute("SELECT MAX(trade_time) FROM user_trades WHERE currency = %s", (currency,))
            newest = cursor.fetchone()[0]
        return None if newest is None else int(newest.timestamp() * 1000)

    def save_user_trades(self, currency: str, trades: List[Dict[str, Any]]) -> int:
        """
        Store our fills. A fill never changes after it happens, so known trade ids are skipped.

        Args:
            currency: BTC or ETH.
            trades: Deribit trade records (``private/get_user_trades_by_currency_and_time``).

        Returns:
            Number of new fills stored.
        """
        if not trades:
            return 0
        with self._db_cursor() as cursor:
            inserted = execute_values(
                cursor,
                """
                INSERT INTO user_trades (
                    trade_id, currency, trade_time, instrument_name, order_id, label, direction,
                    price, amount, index_price, mark_price, iv, fee, fee_currency, liquidity,
                    order_type, profit_loss, raw
                ) VALUES %s
                ON CONFLICT (trade_id) DO NOTHING
                RETURNING 1
                """,
                [
                    (
                        t["trade_id"], currency, self._from_epoch_ms(t["timestamp"]), t["instrument_name"],
                        t.get("order_id"), t.get("label"), t.get("direction"), t.get("price"),
                        t.get("amount"), t.get("index_price"), t.get("mark_price"), t.get("iv"),
                        t.get("fee"), t.get("fee_currency"), t.get("liquidity"), t.get("order_type"),
                        t.get("profit_loss"), Json(t),
                    )
                    for t in trades
                ],
                fetch=True,
            )
        return len(inserted)

    def save_orders(self, currency: str, orders: List[Dict[str, Any]]) -> int:
        """
        Store our order history. An order changes while it is open (fills, cancel), so a
        known order is updated when Deribit reports a newer ``last_update_timestamp``.

        Args:
            currency: BTC or ETH.
            orders: Deribit order records (``private/get_order_history_by_currency``).

        Returns:
            Number of orders inserted or updated.
        """
        if not orders:
            return 0
        with self._db_cursor() as cursor:
            changed = execute_values(
                cursor,
                """
                INSERT INTO orders AS t (
                    order_id, currency, created_at, last_update_at, instrument_name, label,
                    direction, order_state, order_type, time_in_force, price, amount,
                    filled_amount, average_price, post_only, reduce_only, api, cancel_reason, raw
                ) VALUES %s
                ON CONFLICT (order_id) DO UPDATE SET
                    last_update_at = EXCLUDED.last_update_at, order_state = EXCLUDED.order_state,
                    price = EXCLUDED.price, amount = EXCLUDED.amount,
                    filled_amount = EXCLUDED.filled_amount, average_price = EXCLUDED.average_price,
                    cancel_reason = EXCLUDED.cancel_reason, raw = EXCLUDED.raw
                WHERE t.last_update_at < EXCLUDED.last_update_at
                RETURNING 1
                """,
                [
                    (
                        o["order_id"], currency, self._from_epoch_ms(o["creation_timestamp"]),
                        self._from_epoch_ms(o["last_update_timestamp"]), o["instrument_name"],
                        o.get("label"), o.get("direction"), o.get("order_state"), o.get("order_type"),
                        o.get("time_in_force"), o.get("price") if isinstance(o.get("price"), (int, float)) else None,
                        o.get("amount"), o.get("filled_amount"), o.get("average_price"),
                        o.get("post_only"), o.get("reduce_only"), o.get("api"), o.get("cancel_reason"),
                        Json(o),
                    )
                    for o in orders
                ],
                fetch=True,
            )
        return len(changed)

    def save_settlements(self, currency: str, settlements: List[Dict[str, Any]]) -> int:
        """
        Store settlement / delivery / bankruptcy events that affected the account.

        Args:
            currency: BTC or ETH.
            settlements: Deribit records (``private/get_settlement_history_by_currency``).

        Returns:
            Number of new events stored.
        """
        if not settlements:
            return 0
        with self._db_cursor() as cursor:
            inserted = execute_values(
                cursor,
                """
                INSERT INTO settlements (
                    currency, settled_at, type, instrument_name, position, index_price,
                    mark_price, profit_loss, session_profit_loss, raw
                ) VALUES %s
                ON CONFLICT (currency, settled_at, type, instrument_name) DO NOTHING
                RETURNING 1
                """,
                [
                    (
                        currency, self._from_epoch_ms(e["timestamp"]), e["type"],
                        e.get("instrument_name", ""), e.get("position"), e.get("index_price"),
                        e.get("mark_price"), e.get("profit_loss"), e.get("session_profit_loss"), Json(e),
                    )
                    for e in settlements
                ],
                fetch=True,
            )
        return len(inserted)

    # ── Health-check history (migration 030) ───────────────────────────────

    def save_health_check_run(
        self,
        run_at: datetime,
        total: int,
        passed: int,
        problems: List[str],
        results: List[Dict[str, Any]],
        tables: Dict[str, Any],
        keep_days: int = 90,
    ) -> None:
        """
        Store one health-check run and delete runs older than ``keep_days``.

        Args:
            run_at: When the run happened, UTC-aware.
            total: Number of checks run.
            passed: Number of checks that passed.
            problems: Messages of the checks that did not pass.
            results: Every check result ({"ok", "label", "message"}).
            tables: Row count (or error) per watched table.
            keep_days: Runs older than this are removed.
        """
        with self._db_cursor() as cursor:
            cursor.execute(
                "INSERT INTO health_check_runs (run_at, total, passed, problems, results, tables) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (run_at, total, passed, Json(problems), Json(results), Json(tables)),
            )
            cursor.execute(
                "DELETE FROM health_check_runs WHERE run_at < %s",
                (run_at - timedelta(days=keep_days),),
            )

    def save_daily_oi_snapshot(
        self,
        currency: str,
        expiration: str,
        instruments: List[Dict[str, Any]],
        underlying_price: float,
        snapshot_date: Optional[datetime] = None,
        snapshot_hour_utc: int = DERIBIT_SETTLEMENT_HOUR_UTC,
    ) -> int:
        """
        Save daily OI snapshot for all instruments in an expiration.

        Uses UPSERT to avoid duplicates within the same (date, hour).

        institutional_metrics_spec.md section 7(c) Migration M8 (Task E4):
        ``snapshot_hour_utc`` (migration 023) is now part of the conflict
        key so ``ProspectiveCollector``'s daemon write at 08:00 UTC can
        never be silently overwritten by a later GUI run
        (``on_chain_analysis_service.py``, still calling this method with
        no explicit hour, per its "harmless, upserts the same day" design)
        at a DIFFERENT hour of the same day. The default here matches the
        column's own DB default and Deribit's settlement hour, and is now
        the single canonical constant
        (``MarketWideCalculator.DERIBIT_SETTLEMENT_HOUR_UTC``, Wave-I-B) --
        every other settlement-hour site in this module (including this
        class's own ``_FIXED_STRIKE_VOL_ANCHOR_HOUR_UTC``) reuses the same
        constant, so a caller that omits it (the GUI) still lands on the
        same anchor hour the daemon uses.

        Args:
            currency: Currency symbol.
            expiration: Expiration date string.
            instruments: List of enriched instrument dicts with strike, option_type,
                        open_interest, mark_iv.
            underlying_price: Current underlying price.
            snapshot_date: Date for snapshot. Uses today (UTC) if not provided.
            snapshot_hour_utc: UTC hour this row anchors to. Defaults to
                ``DERIBIT_SETTLEMENT_HOUR_UTC`` (Deribit settlement),
                matching the column's DB default.

        Returns:
            Number of rows upserted.
        """
        if not instruments:
            return 0

        # Independent review (Task C8 fix round, Important #2): this
        # method is called with no explicit snapshot_date from
        # OnChainAnalysisService._calculate_oi_changes_and_iv_percentile,
        # in the SAME analysis run that now also calls
        # _calculate_fixed_strike_vol_matrix -- Task C8's new exact-date
        # lookup (get_chain_iv_at) depends on this write's date label
        # being correct. The old `datetime.now().date()` default is this
        # (non-UTC) machine's LOCAL date -- on this UTC+2 machine, any run
        # between 00:00-02:00 local time would label a row with the WRONG
        # calendar day (a ~35-hour-old snapshot could be mislabelled as
        # "yesterday"), exactly the failure mode spec section 7(c)'s edge
        # cases forbid. UTC-explicit, matching every other day-boundary
        # fix in this campaign (Tasks C4/C5/C7/C8).
        snap_date = snapshot_date or datetime.now(timezone.utc).date()
        if isinstance(snap_date, datetime):
            snap_date = snap_date.date()

        try:
            with self._db_cursor() as cursor:
                # institutional_metrics_spec.md section 7(c) Migration M8
                # (Task E4): snapshot_hour_utc is now part of both the
                # inserted columns AND the ON CONFLICT target (migration
                # 023 widened the unique constraint to match) -- this is
                # what actually prevents a later run at a different hour
                # of the same day from overwriting the daemon's 08:00 UTC
                # anchor row.
                insert_sql = """
                    INSERT INTO daily_oi_snapshots (
                        snapshot_date, snapshot_hour_utc, currency, expiration, strike,
                        option_type, open_interest, mark_iv, underlying_price
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (snapshot_date, snapshot_hour_utc, currency, expiration, strike, option_type)
                    DO UPDATE SET
                        open_interest = EXCLUDED.open_interest,
                        mark_iv = EXCLUDED.mark_iv,
                        underlying_price = EXCLUDED.underlying_price
                """

                rows = []
                for inst in instruments:
                    rows.append((
                        snap_date,
                        snapshot_hour_utc,
                        currency,
                        expiration,
                        inst["strike"],
                        inst["option_type"],
                        inst.get("open_interest", 0),
                        inst.get("mark_iv"),
                        underlying_price,
                    ))

                cursor.executemany(insert_sql, rows)

                logger.info(
                    f"Saved {len(rows)} daily OI snapshots for "
                    f"{currency} {expiration} ({snap_date} {snapshot_hour_utc:02d}:00 UTC)"
                )
                return len(rows)

        except Exception as e:
            logger.error(f"Failed to save daily OI snapshot: {e}")
            raise

    def get_previous_oi_snapshot(
        self,
        currency: str,
        expiration: str,
        before_date: Optional[datetime] = None
    ) -> Dict[str, float]:
        """
        Get the most recent OI snapshot before a given date.

        Args:
            currency: Currency symbol.
            expiration: Expiration date string.
            before_date: Get snapshot before this date. Uses yesterday if not provided.

        Returns:
            Dict mapping (strike, option_type) -> open_interest.
        """
        from datetime import date as date_type, timedelta
        # Fix round 2 (Important, "paired sibling" pattern this campaign
        # has now hit in Tasks C3/C5/C7/C8): this method is this table's
        # READER, called ~8 lines away from save_daily_oi_snapshot's
        # WRITE in the same on_chain_analysis_service.py loop iteration.
        # save_daily_oi_snapshot's default was fixed to
        # datetime.now(timezone.utc).date() in the round-1 fix; leaving
        # THIS default on naive-local datetime.now() desynced the pair --
        # on this UTC+2 machine, a run during the UTC 22:00-24:00 window
        # (local 00:00-02:00) would write a row dated "today UTC" via the
        # sibling's now-correct default, then this method's still-local
        # "yesterday" would resolve to that SAME UTC date, comparing a
        # snapshot against itself and reporting ~zero OI change for every
        # strike. UTC-explicit, matching the sibling.
        if before_date is None:
            target_date = datetime.now(timezone.utc).date() - timedelta(days=1)
        elif isinstance(before_date, datetime):
            target_date = before_date.date()
        else:
            target_date = before_date

        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT strike, option_type, open_interest
                FROM daily_oi_snapshots
                WHERE currency = %s
                  AND expiration = %s
                  AND snapshot_date = (
                      SELECT MAX(snapshot_date)
                      FROM daily_oi_snapshots
                      WHERE currency = %s
                        AND expiration = %s
                        AND snapshot_date <= %s
                  )
            """, (currency, expiration, currency, expiration, target_date))

            result = {}
            for row in cursor.fetchall():
                strike, opt_type, oi = row
                result[(float(strike), opt_type)] = float(oi)

            return result

    # institutional_metrics_spec.md section 7(b): the snapshots fallback
    # anchors to this UTC hour, matching Deribit's daily settlement
    # convention -- the same anchor migration M8 would eventually pin
    # daily_oi_snapshots to (not yet implemented; see get_chain_iv_at's
    # docstring). Wave-I-B: bound to the single canonical constant
    # (MarketWideCalculator.DERIBIT_SETTLEMENT_HOUR_UTC) instead of its own
    # independent literal -- kept as a named class attribute since
    # "anchor hour" reads more clearly than the raw constant at the three
    # call sites below.
    _FIXED_STRIKE_VOL_ANCHOR_HOUR_UTC = DERIBIT_SETTLEMENT_HOUR_UTC

    # Independent review (Task C8 fix round, Minor #2): the nearest tick
    # to 08:00 UTC on the requested date must be a genuine local read of
    # that anchor, not "whatever tick happened to exist that day, however
    # far away" -- a tick at 23:30 silently used as "the 08:00 anchor"
    # with no warning would be exactly the kind of misleading-precision
    # bug this campaign's exhaustive-gate standard exists to catch.
    _FIXED_STRIKE_VOL_ANCHOR_TOLERANCE_HOURS = 3

    def get_chain_iv_at(
        self,
        currency: str,
        expiration: str,
        snapshot_date,
    ) -> Dict[str, Any]:
        """
        Fetch the full per-strike ``mark_iv`` chain for one (currency,
        expiration) on EXACTLY ``snapshot_date`` (institutional_metrics_
        spec.md section 7 / Task C8's fixed-strike vol change matrix).

        Never substitutes the nearest available date -- that decision
        belongs to the caller (``FixedStrikeVolCalculator``'s stale-prior
        guard, T7.3), which needs to know the exact requested date came up
        empty, not silently receive a plausible-looking older snapshot
        mislabelled as "yesterday".

        Reads ``daily_oi_snapshots`` first (real per-strike ``mark_iv``
        history, though GUI-triggered and therefore sparse/irregular --
        [verified 2026-08-01] 90 distinct dates all-time, non-consecutive,
        most recent two entries 7 days apart). Falls back to ``snapshots``
        (the daemon's full ~900-instrument hourly chain, ``mark_iv``
        populated by migration 017 / Decision D11) only when
        ``daily_oi_snapshots`` has no rows for this exact date -- picks the
        hour closest to ``_FIXED_STRIKE_VOL_ANCHOR_HOUR_UTC`` (08:00 UTC).

        [Verified 2026-08-01] As of this task, ``snapshots.mark_iv`` is
        100% NULL across all 6.2M+ rows in the live database -- the write
        path (``save_snapshot`` persisting ``item.get("mark_iv")``) exists
        in code (this branch) but has not yet reached the deployed VPS
        daemon, so this fallback is currently unreachable with real data.
        Implemented anyway per institutional_metrics_spec.md section 11
        judgment call #4: "ship the calculator + the stale-prior guard now
        and let it light up as the daemon fills in."

        ``snapshots.captured_at`` is written via naive ``datetime.now()``
        by the VPS collector; the VPS OS/DB clock is confirmed UTC
        elsewhere in this campaign (task-C7-report.md's Important #2), so
        it is treated as a UTC-labeled timestamp here, consistent with that
        established finding -- never re-derived from this (non-UTC) local
        dev machine's clock.

        Args:
            currency: Currency symbol.
            expiration: Expiration date string, e.g. "26MAR27".
            snapshot_date: The exact calendar date (UTC) to fetch --
                a ``datetime.date``.

        Returns:
            Dict with:
            - "rows": list of ``{"strike": float, "option_type": str,
              "mark_iv": float}``, empty if nothing found on either table
              for this exact date.
            - "underlying_price": float or None -- averaged across
              whichever rows had a non-null value (neither table
              guarantees exactly one distinct underlying_price per
              snapshot); None if every row's underlying_price was null.
            - "source": "daily_oi_snapshots" | "snapshots" | None.
        """
        rows, underlying_price = self._get_daily_oi_chain_iv(currency, expiration, snapshot_date)
        if rows:
            return {"rows": rows, "underlying_price": underlying_price, "source": "daily_oi_snapshots"}

        rows, underlying_price = self._get_hourly_snapshot_chain_iv(currency, expiration, snapshot_date)
        if rows:
            return {"rows": rows, "underlying_price": underlying_price, "source": "snapshots"}

        return {"rows": [], "underlying_price": None, "source": None}

    def _get_daily_oi_chain_iv(
        self, currency: str, expiration: str, snapshot_date,
    ) -> tuple:
        """Primary source for ``get_chain_iv_at`` -- see its docstring."""
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT strike, option_type, mark_iv, underlying_price
                FROM daily_oi_snapshots
                WHERE currency = %s
                  AND expiration = %s
                  AND snapshot_date = %s
                  AND mark_iv IS NOT NULL
                ORDER BY strike, option_type
            """, (currency, expiration, snapshot_date))
            return self._rows_and_avg_underlying_price(cursor.fetchall())

    def _get_hourly_snapshot_chain_iv(
        self, currency: str, expiration: str, snapshot_date,
    ) -> tuple:
        """
        Fallback source for ``get_chain_iv_at`` -- see its docstring.

        Independent review (Task C8 fix round, Minor #1/#2):
        - The inner subquery (picking the nearest tick to the 08:00 UTC
          anchor) now filters ``mark_iv IS NOT NULL`` and matches
          ``expiration`` -- without these, a pre-deploy tick near 08:00
          with a NULL ``mark_iv`` (or a tick that never even wrote this
          expiration) could win the "nearest" pick and make the whole
          lookup report "no data" even though a later same-day tick has
          real IV for this expiration.
        - The window is bounded to +/- ``_FIXED_STRIKE_VOL_ANCHOR_
          TOLERANCE_HOURS`` around the anchor, not the whole calendar
          day -- a tick that happens to be the day's ONLY one but sits
          hours away from 08:00 (e.g. 23:30) is no longer silently
          accepted as "the 08:00 anchor"; beyond tolerance, this returns
          empty, same as no data at all.
        """
        anchor_ts = datetime(
            snapshot_date.year, snapshot_date.month, snapshot_date.day,
            self._FIXED_STRIKE_VOL_ANCHOR_HOUR_UTC, 0, 0,
        )
        tolerance = timedelta(hours=self._FIXED_STRIKE_VOL_ANCHOR_TOLERANCE_HOURS)
        window_start = anchor_ts - tolerance
        window_end = anchor_ts + tolerance

        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT strike, option_type, mark_iv, underlying_price
                FROM snapshots
                WHERE currency = %s
                  AND expiration = %s
                  AND mark_iv IS NOT NULL
                  AND captured_at = (
                      SELECT captured_at
                      FROM snapshots
                      WHERE currency = %s
                        AND expiration = %s
                        AND mark_iv IS NOT NULL
                        AND captured_at >= %s
                        AND captured_at <= %s
                      ORDER BY ABS(EXTRACT(EPOCH FROM (captured_at - %s)))
                      LIMIT 1
                  )
                ORDER BY strike, option_type
            """, (
                currency, expiration, currency, expiration,
                window_start, window_end, anchor_ts,
            ))
            return self._rows_and_avg_underlying_price(cursor.fetchall())

    def get_latest_chain_iv_date(
        self, currency: str, expiration: str, before_date,
    ) -> Optional[Any]:
        """
        Find the most recent date <= ``before_date`` that has ANY chain
        IV data for (currency, expiration), across both
        ``daily_oi_snapshots`` and ``snapshots`` (independent review, Task
        C8 fix round, Important #3).

        Diagnostic-only -- used SOLELY to power the "insufficient history"
        message's actual date (institutional_metrics_spec.md section 7(c):
        "no comparable prior snapshot (last: 2026-07-20)"). Never used to
        fetch data to compare against; ``get_chain_iv_at``'s exact-date-
        only contract (never substitutes a different date) is unaffected
        and unchanged by this method's existence.

        Args:
            currency: Currency symbol.
            expiration: Expiration date string.
            before_date: Upper bound (inclusive) on the date searched --
                typically the requested "prior" date that came up empty.

        Returns:
            The latest matching ``date``, or ``None`` if neither table has
            ANY row for this (currency, expiration) on or before
            ``before_date``.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT MAX(snapshot_date)
                FROM daily_oi_snapshots
                WHERE currency = %s
                  AND expiration = %s
                  AND snapshot_date <= %s
                  AND mark_iv IS NOT NULL
            """, (currency, expiration, before_date))
            daily_oi_date = cursor.fetchone()[0]

        # Fix round 2 (Low #2): apply the SAME +/- anchor tolerance
        # get_chain_iv_at's snapshots fallback enforces for the actual
        # comparison -- without it, this diagnostic method could report
        # a date as "having data" (e.g. a 14:00 UTC tick, hours from the
        # 08:00 anchor) that get_chain_iv_at would then refuse to use,
        # letting the two methods disagree about whether a given date
        # "has data". Hour-of-day filtering is sufficient here (no
        # per-day timestamp arithmetic needed) since the tolerance window
        # (05:00-11:00 UTC) never wraps past a calendar-day boundary.
        anchor_hour_low = (
            self._FIXED_STRIKE_VOL_ANCHOR_HOUR_UTC
            - self._FIXED_STRIKE_VOL_ANCHOR_TOLERANCE_HOURS
        )
        anchor_hour_high = (
            self._FIXED_STRIKE_VOL_ANCHOR_HOUR_UTC
            + self._FIXED_STRIKE_VOL_ANCHOR_TOLERANCE_HOURS
        )
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT MAX(DATE(captured_at))
                FROM snapshots
                WHERE currency = %s
                  AND expiration = %s
                  AND DATE(captured_at) <= %s
                  AND mark_iv IS NOT NULL
                  AND EXTRACT(HOUR FROM captured_at) BETWEEN %s AND %s
            """, (currency, expiration, before_date, anchor_hour_low, anchor_hour_high))
            snapshots_date = cursor.fetchone()[0]

        candidates = [d for d in (daily_oi_date, snapshots_date) if d is not None]
        return max(candidates) if candidates else None

    @staticmethod
    def _rows_and_avg_underlying_price(fetched_rows) -> tuple:
        """Shared shaping for both ``get_chain_iv_at`` sources: strike/
        option_type/mark_iv rows plus the underlying_price averaged across
        whichever rows had a non-null value."""
        rows = []
        underlying_prices = []
        for strike, option_type, mark_iv, underlying_price in fetched_rows:
            rows.append({
                "strike": float(strike),
                "option_type": option_type,
                "mark_iv": float(mark_iv),
            })
            if underlying_price is not None:
                underlying_prices.append(float(underlying_price))

        avg_underlying = (
            sum(underlying_prices) / len(underlying_prices) if underlying_prices else None
        )
        return rows, avg_underlying

    def save_funding_rate(
        self,
        currency: str,
        instrument_name: str,
        timestamp: int,
        date,
        funding_rate: float
    ) -> None:
        """
        Save funding rate from a perpetual contract to the database.

        Args:
            currency: Currency symbol (e.g., "BTC", "ETH").
            instrument_name: Perpetual instrument name (e.g., "BTC-PERPETUAL").
            timestamp: Unix timestamp in milliseconds.
            date: Datetime object for this entry.
            funding_rate: Funding rate as a decimal (e.g., 0.0001 for 0.01%).
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                INSERT INTO funding_rate_history (
                    currency, instrument_name, timestamp, date, funding_rate
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (instrument_name, timestamp) DO NOTHING
            """, (currency, instrument_name, timestamp, date, funding_rate))
            logger.info(f"Saved funding rate for {instrument_name}: {funding_rate:.8f}")

    def save_dvol_candles(self, asset: str, candles: List[Tuple[datetime, float]]) -> int:
        """
        Upsert hourly DVOL candle closes into dvol_history.

        ``dvol_history`` is the single DVOL table: one row per (asset, hour),
        ``timestamp`` = the candle's start (UTC), ``dvol_value`` = the candle's
        FINAL close. Callers must pass completed candles only. An existing row
        is corrected when its value differs (this repairs values captured while
        a candle was still forming); identical rows are left untouched.

        The candle still forming (start >= the current UTC hour) is never stored: its
        close is provisional. It is dropped here so no caller can write it by mistake.

        Args:
            asset: Asset symbol (BTC or ETH).
            candles: (candle start as UTC-aware datetime, close value) pairs.

        Returns:
            Number of rows inserted or corrected.
        """
        current_hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        candles = [candle for candle in candles if candle[0] < current_hour]
        if not candles:
            return 0
        with self._db_cursor() as cursor:
            changed = execute_values(
                cursor,
                """
                INSERT INTO dvol_history AS t (asset, timestamp, dvol_value)
                VALUES %s
                ON CONFLICT (asset, timestamp) DO UPDATE SET dvol_value = EXCLUDED.dvol_value
                WHERE t.dvol_value IS DISTINCT FROM EXCLUDED.dvol_value
                RETURNING 1
                """,
                [(asset, timestamp, value) for timestamp, value in candles],
                fetch=True,
            )
        logger.info(f"dvol_history: {asset} {len(changed)} of {len(candles)} candles inserted or corrected")
        return len(changed)

    def save_ohlcv(
        self,
        currency: str,
        instrument_name: str,
        timestamp: int,
        date,
        open_price: float,
        high: float,
        low: float,
        close: float,
        volume: float
    ) -> None:
        """
        Save one OHLCV daily candle to ohlcv_history; a candle already stored for the same instrument and start is OVERWRITTEN.

        The collector fetches the newest candles every 30 minutes, so the candle of the running day is stored while it forms and must be
        replaced as it grows. (With the former ``DO NOTHING`` the first, nearly empty version of every day stayed: close, high, low and
        volume were frozen at the first minutes of the day from 2026-03-15 to 2026-11-21.) A candle is complete only when its day is over:
        readers must use ``last_completed_candle_start``.

        Args:
            currency: Currency symbol (e.g., "BTC", "ETH").
            instrument_name: Perpetual instrument (e.g., "BTC-PERPETUAL").
            timestamp: Unix timestamp in milliseconds.
            date: Datetime object for this candle.
            open_price: Opening price.
            high: High price.
            low: Low price.
            close: Closing price.
            volume: Trading volume.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                INSERT INTO ohlcv_history (
                    currency, instrument_name, timestamp, date,
                    open, high, low, close, volume
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (instrument_name, timestamp) DO UPDATE SET
                    open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
                    close = EXCLUDED.close, volume = EXCLUDED.volume
            """, (currency, instrument_name, timestamp, date,
                  open_price, high, low, close, volume))
            logger.debug(f"Saved OHLCV candle for {instrument_name} at {date}: close={close:.2f}")

    def get_onchain_exposure_rows(
        self, currency: str, before: datetime, start: Optional[datetime] = None
    ) -> List[Tuple[datetime, str]]:
        """
        (snapshot_hour, expiration), the hour UTC-aware, of the ``onchain_analysis_snapshots`` rows with
        ``start <= snapshot_hour < before``, oldest first.
        """
        query = """
            SELECT snapshot_hour, expiration FROM onchain_analysis_snapshots
            WHERE currency = %s AND snapshot_hour < %s
        """
        parameters: List[Any] = [currency, before.astimezone(timezone.utc).replace(tzinfo=None)]
        if start is not None:
            query += " AND snapshot_hour >= %s"
            parameters.append(start.astimezone(timezone.utc).replace(tzinfo=None))
        with self._db_cursor() as cursor:
            cursor.execute(query + " ORDER BY snapshot_hour, expiration", parameters)
            rows = cursor.fetchall()
        return [(hour.replace(tzinfo=timezone.utc), expiration) for hour, expiration in rows]

    def update_onchain_exposure(self, currency: str, snapshot_hour: datetime, values_by_expiration: Mapping[str, Any]) -> None:
        """
        Overwrite only the GEX/DEX columns of one hour, in one transaction. None is stored as NULL (not computed).

        Args:
            currency: "BTC" or "ETH".
            snapshot_hour: Timezone-aware UTC hour.
            values_by_expiration: Expiry label -> object with total_net_gex, total_net_dex, call_resistance_strike,
                put_support_strike and hvl_level.
        """
        hour = snapshot_hour.astimezone(timezone.utc).replace(tzinfo=None)
        with self._db_cursor() as cursor:
            for expiration, values in values_by_expiration.items():
                cursor.execute("""
                    UPDATE onchain_analysis_snapshots
                    SET total_net_gex = %s, total_net_dex = %s, call_resistance_strike = %s,
                        put_support_strike = %s, hvl_level = %s
                    WHERE snapshot_hour = %s AND currency = %s AND expiration = %s
                """, (values.total_net_gex, values.total_net_dex, values.call_resistance_strike,
                      values.put_support_strike, values.hvl_level, hour, currency, expiration))

    def save_onchain_snapshot(
        self,
        snapshot_hour,
        currency: str,
        expiration: str,
        analysis_data: ExpirationAnalysisResult,
        gex_dex_data: GexDexResult,
        underlying_price: float,
        forward_price: Optional[float] = None,
    ) -> None:
        """
        Save on-chain analysis snapshot to the database.

        refactor_design_spec.md section T10 (compatibility-map row #9):
        ``analysis_data``/``gex_dex_data`` are the typed results now
        (attribute access), not the legacy dicts (``.get()``) --
        ``OnChainMetricsCalculator.analyze_expiration()`` and
        ``GexDexCalculator.calculate()`` both return typed results
        directly as of this same task. ``ProspectiveCollector`` (the only
        production caller) updated in the same commit.

        bugfix_spec.md Item 7 / F7.3.3: ``underlying_price`` is DEPRECATED as
        a name -- new rows expect the INDEX price here (not the old
        arbitrary highest-volume future), and it is now ALSO written into
        the new ``index_price`` column for clarity. ``forward_price`` (this
        expiration's own future price) is new -- used for
        ``max_pain_distance_pct`` (a strike-vs-settlement, settlement-space
        distance) and stored in its own new column. Falls back to
        ``underlying_price`` when omitted so an un-migrated caller still
        gets a value, just a less precise one.

        Args:
            snapshot_hour: Timestamp of the snapshot hour.
            currency: Currency symbol (e.g., "BTC", "ETH").
            expiration: Expiration date string (e.g., "27DEC24").
            analysis_data: Output of OnChainMetricsCalculator.analyze_expiration().
            gex_dex_data: Output of GexDexCalculator.calculate().
            underlying_price: Current spot index price.
            forward_price: This expiration's own future price. Defaults to
                ``underlying_price`` when not given.
        """
        if forward_price is None:
            forward_price = underlying_price

        max_pain = analysis_data.max_pain
        put_call = analysis_data.put_call_ratio
        volume_stats = analysis_data.volume_stats
        moneyness = analysis_data.moneyness
        support_resistance = analysis_data.support_resistance
        key_levels = gex_dex_data.key_levels

        max_pain_strike = max_pain.max_pain_strike
        max_pain_distance_pct = (
            (max_pain_strike - forward_price) / forward_price * 100
            if max_pain_strike and forward_price
            else None
        )

        resistance_levels = support_resistance.resistance_levels
        support_levels = support_resistance.support_levels
        resistance_1 = resistance_levels[0] if resistance_levels else None
        support_1 = support_levels[0] if support_levels else None

        # key_levels.call_resistance/put_support are GexDexLevel instances
        # ({"strike", "net_gex"}) when greeks are non-zero, else None -- the
        # table stores only the strike scalar.
        call_resistance = key_levels.call_resistance
        put_support = key_levels.put_support

        volume_stats_call = volume_stats.total_call_volume
        volume_stats_put = volume_stats.total_put_volume
        put_call_ratio_volume = (
            volume_stats_put / volume_stats_call if volume_stats_call > 0 else None
        )

        with self._db_cursor() as cursor:
            cursor.execute("""
                INSERT INTO onchain_analysis_snapshots (
                    snapshot_hour, currency, expiration,
                    max_pain_strike, max_pain_distance_pct,
                    put_call_ratio_oi, put_call_ratio_volume,
                    total_call_oi, total_put_oi,
                    total_net_gex, total_net_dex,
                    call_resistance_strike, put_support_strike, hvl_level,
                    resistance_1_strike, resistance_1_call_oi,
                    support_1_strike, support_1_put_oi,
                    total_volume,
                    itm_call_oi_pct, otm_call_oi_pct,
                    itm_put_oi_pct, otm_put_oi_pct,
                    underlying_price,
                    index_price, forward_price
                ) VALUES (
                    %s, %s, %s,
                    %s, %s,
                    %s, %s,
                    %s, %s,
                    %s, %s,
                    %s, %s, %s,
                    %s, %s,
                    %s, %s,
                    %s,
                    %s, %s,
                    %s, %s,
                    %s,
                    %s, %s
                )
                ON CONFLICT (snapshot_hour, currency, expiration) DO UPDATE SET
                    max_pain_strike = EXCLUDED.max_pain_strike,
                    max_pain_distance_pct = EXCLUDED.max_pain_distance_pct,
                    put_call_ratio_oi = EXCLUDED.put_call_ratio_oi,
                    put_call_ratio_volume = EXCLUDED.put_call_ratio_volume,
                    total_call_oi = EXCLUDED.total_call_oi,
                    total_put_oi = EXCLUDED.total_put_oi,
                    total_net_gex = EXCLUDED.total_net_gex,
                    total_net_dex = EXCLUDED.total_net_dex,
                    call_resistance_strike = EXCLUDED.call_resistance_strike,
                    put_support_strike = EXCLUDED.put_support_strike,
                    hvl_level = EXCLUDED.hvl_level,
                    resistance_1_strike = EXCLUDED.resistance_1_strike,
                    resistance_1_call_oi = EXCLUDED.resistance_1_call_oi,
                    support_1_strike = EXCLUDED.support_1_strike,
                    support_1_put_oi = EXCLUDED.support_1_put_oi,
                    total_volume = EXCLUDED.total_volume,
                    itm_call_oi_pct = EXCLUDED.itm_call_oi_pct,
                    otm_call_oi_pct = EXCLUDED.otm_call_oi_pct,
                    itm_put_oi_pct = EXCLUDED.itm_put_oi_pct,
                    otm_put_oi_pct = EXCLUDED.otm_put_oi_pct,
                    underlying_price = EXCLUDED.underlying_price,
                    index_price = EXCLUDED.index_price,
                    forward_price = EXCLUDED.forward_price
            """, (
                snapshot_hour, currency, expiration,
                max_pain_strike, max_pain_distance_pct,
                put_call.ratio, put_call_ratio_volume,
                put_call.total_call_oi, put_call.total_put_oi,
                gex_dex_data.total_net_gex, gex_dex_data.total_net_dex,
                call_resistance.strike if call_resistance else None,
                put_support.strike if put_support else None,
                key_levels.hvl,
                resistance_1.strike if resistance_1 else None,
                resistance_1.open_interest if resistance_1 else None,
                support_1.strike if support_1 else None,
                support_1.open_interest if support_1 else None,
                volume_stats.total_volume,
                moneyness.calls.itm_pct,
                moneyness.calls.otm_pct,
                moneyness.puts.itm_pct,
                moneyness.puts.otm_pct,
                underlying_price,
                underlying_price,
                forward_price,
            ))
            logger.info(f"Saved on-chain snapshot for {currency} {expiration} at {snapshot_hour}")

    def get_ohlcv_by_date_range(
        self,
        currency: str,
        start: datetime,
        end: datetime
    ) -> List[Dict[str, Any]]:
        """
        Retrieve OHLCV candles for a currency's perpetual instrument within a date range.

        Queries ohlcv_history filtered by instrument_name = '{currency}-PERPETUAL'
        and date BETWEEN start AND end. Both start and end are timezone-naive UTC datetimes.

        Args:
            currency: Currency symbol (e.g., "BTC", "ETH").
            start: Start of date range (timezone-naive UTC).
            end: End of date range (timezone-naive UTC).

        Returns:
            List of dicts with {"date": datetime, "close": float}, ordered by date ASC.
        """
        instrument_name = f"{currency}-PERPETUAL"
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT date, close
                FROM ohlcv_history
                WHERE instrument_name = %s
                  AND date BETWEEN %s AND %s
                ORDER BY date ASC
            """, (instrument_name, start, end))
            return [{"date": row[0], "close": float(row[1])} for row in cursor.fetchall()]

    def get_atm_iv_history(
        self,
        currency: str,
        expiration: str,
        strike: float,
        option_type: str = "C",
        limit: int = 90
    ) -> List[Dict[str, Any]]:
        """
        Get historical ATM IV values for IV percentile calculation.

        Args:
            currency: Currency symbol.
            expiration: Expiration date string.
            strike: ATM strike price.
            option_type: Option type to query (default "C").
            limit: Maximum days of history.

        Returns:
            List of dicts with snapshot_date and mark_iv.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT snapshot_date, mark_iv
                FROM daily_oi_snapshots
                WHERE currency = %s
                  AND expiration = %s
                  AND strike = %s
                  AND option_type = %s
                  AND mark_iv IS NOT NULL
                ORDER BY snapshot_date DESC
                LIMIT %s
            """, (currency, expiration, strike, option_type, limit))

            columns = ["snapshot_date", "mark_iv"]
            results = [dict(zip(columns, row)) for row in cursor.fetchall()]

            return list(reversed(results))

    # ── Volatility Reconstruction (backfill) ─────────────────────────────────

    def get_distinct_snapshot_hours_with_expirations(
        self,
        currency: str,
        start: datetime,
        end: datetime
    ) -> List[tuple]:
        """
        Find (snapshot_hour, expiration) pairs that have option data in hourly_snapshots.

        Drives the iteration loop for the volatility-metric backfill: each pair
        identifies one (hour, expiration) slice to reconstruct.

        Args:
            currency: Currency symbol (e.g., "BTC", "ETH").
            start: Start of date range (inclusive, timezone-naive UTC).
            end: End of date range (inclusive, timezone-naive UTC).

        Returns:
            List of (snapshot_hour, expiration) tuples ordered by hour then expiration.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT DISTINCT snapshot_hour, expiration
                FROM hourly_snapshots
                WHERE currency = %s
                  AND option_type IN ('C', 'P')
                  AND snapshot_hour >= %s
                  AND snapshot_hour <= %s
                ORDER BY snapshot_hour, expiration
            """, (currency, start, end))

            return [(row[0], row[1]) for row in cursor.fetchall()]

    def get_hourly_snapshots_for_hour(
        self,
        currency: str,
        hour: datetime,
        expiration: str
    ) -> List[Dict[str, Any]]:
        """
        Fetch option instruments from hourly_snapshots for one (hour, expiration) slice,
        mapped into the instrument-dict shape VolatilitySurfaceCalculator expects.

        Field renames: avg_delta->delta, avg_gamma->gamma, avg_theta->theta,
        avg_vega->vega (matching the live on-chain analysis input contract).

        Task Wave-J-E Fix 1: bid_price/ask_price are now selected too.
        VolatilitySurfaceCalculator._build_delta_points requires an instrument
        to be "quoted" (bid_price > 0 or ask_price > 0) before it will trust
        its delta for RR25/BF25 interpolation. Without these two columns in
        this SELECT, every instrument dict this method returned was missing
        both keys, so ``inst.get("bid_price") or 0`` / ``inst.get("ask_price")
        or 0`` always evaluated to 0 -- the quoted filter failed for every
        row unconditionally, and VolatilityReconstructionService silently
        persisted skew_25d/put_25d_iv/call_25d_iv as None ("insufficient
        chain") for every historical hour it ever processed, regardless of
        the real market data underneath. hourly_snapshots.bid_price/
        ask_price are populated (as trade-derived estimates -- see Task
        Wave-J-E Fix 2 / bid_is_estimated, ask_is_estimated below) by
        HourlyAggregationService._aggregate_instrument; they were simply
        never read back out by this method.

        Fix 2 (same task): bid_is_estimated/ask_is_estimated are also
        selected. hourly_snapshots.bid_price/ask_price are ALWAYS derived
        from trade prices (HourlyAggregationService), never a real
        order-book quote -- these two flags disclose, per side, whether
        that side's value is backed by an actual observed trade that hour
        (False) or is the vwap+/-0.5% fallback used when no trade occurred
        on that side (True). VolatilitySurfaceCalculator._build_delta_points
        uses them to keep the "quoted" filter meaningful now that this
        method actually returns bid/ask: a row where BOTH sides are pure
        fallback (no real trade evidence at all) must not silently pass as
        if it were a genuine quote.

        Args:
            currency: Currency symbol (e.g., "BTC", "ETH").
            hour: Snapshot hour (timezone-naive UTC).
            expiration: Expiration date string (e.g., "27DEC24").

        Returns:
            List of instrument dicts with strike, option_type, mark_iv, delta,
            gamma, theta, vega, open_interest, index_price, bid_price,
            ask_price, bid_is_estimated, ask_is_estimated.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT
                    instrument_name, strike, option_type, mark_iv,
                    avg_delta, avg_gamma, avg_theta, avg_vega,
                    open_interest, index_price,
                    bid_price, ask_price, bid_is_estimated, ask_is_estimated
                FROM hourly_snapshots
                WHERE currency = %s
                  AND snapshot_hour = %s
                  AND expiration = %s
                  AND option_type IN ('C', 'P')
                ORDER BY strike, option_type
            """, (currency, hour, expiration))

            columns = [
                "instrument_name", "strike", "option_type", "mark_iv",
                "delta", "gamma", "theta", "vega",
                "open_interest", "index_price",
                "bid_price", "ask_price", "bid_is_estimated", "ask_is_estimated",
            ]
            numeric_fields = {
                "strike", "mark_iv", "delta", "gamma", "theta", "vega",
                "open_interest", "index_price", "bid_price", "ask_price",
            }
            instruments = []
            for row in cursor.fetchall():
                inst = dict(zip(columns, row))
                for field in numeric_fields:
                    if inst[field] is not None:
                        inst[field] = float(inst[field])
                # Matches the live normalization at on_chain_analyzer.py:145
                # (`item.get("open_interest", 0) or 0`) — NULL OI must become 0,
                # not None, or VolatilitySurfaceCalculator._calculate_pc_by_moneyness
                # crashes on `buckets[bucket]["call_oi"] += oi`.
                inst["open_interest"] = inst["open_interest"] or 0
                # bid_is_estimated/ask_is_estimated are NULL for any row
                # written before Task Wave-J-E's migration 025 (backfilled
                # DEFAULT TRUE) -- coerce None to True (conservative: treat
                # unknown provenance as estimated, matching the DEFAULT).
                inst["bid_is_estimated"] = True if inst["bid_is_estimated"] is None else bool(inst["bid_is_estimated"])
                inst["ask_is_estimated"] = True if inst["ask_is_estimated"] is None else bool(inst["ask_is_estimated"])
                instruments.append(inst)
            return instruments

    def save_volatility_snapshot(
        self,
        snapshot_hour,
        currency: str,
        expiration: str,
        metrics: Dict[str, Any],
        underlying_price: float
    ) -> None:
        """
        Save a reconstructed on-chain volatility snapshot to the database.

        Args:
            snapshot_hour: Timestamp of the snapshot hour.
            currency: Currency symbol (e.g., "BTC", "ETH").
            expiration: Expiration date string (e.g., "27DEC24").
            metrics: Dict with the ~22 reconstructed metric fields (keys match
                onchain_volatility_snapshots columns; missing keys default to None).
            underlying_price: Underlying asset price for this snapshot.
        """
        fields = [
            "atm_iv", "skew_25d", "put_25d_iv", "call_25d_iv",
            "net_vanna", "net_charm",
            "vwap_iv", "mark_iv_avg",
            "vrp_absolute", "vrp_percentage", "realized_vol",
            "iv_percentile_expiry", "iv_percentile_365d", "iv_rank_365d",
            "expected_daily_move", "expected_weekly_move", "expected_monthly_move",
            "pc_atm_ratio", "pc_near_otm_ratio", "pc_far_otm_ratio",
            # institutional_metrics_spec.md section 4 / Task C5 (Migration
            # 019's 6 new columns) -- per-expiry VEX/CEX aggregates. Legacy
            # net_vanna/net_charm above are untouched (frozen, migration
            # 019's own header comment) -- these are additive, not a
            # replacement.
            "vex_holder", "cex_holder",
            "vex_assumed_dealer", "cex_assumed_dealer",
            "vex_peak_strike", "cex_peak_strike",
        ]
        values = {field: metrics.get(field) for field in fields}

        with self._db_cursor() as cursor:
            cursor.execute("""
                INSERT INTO onchain_volatility_snapshots (
                    snapshot_hour, currency, expiration,
                    atm_iv, skew_25d, put_25d_iv, call_25d_iv,
                    net_vanna, net_charm,
                    vwap_iv, mark_iv_avg,
                    vrp_absolute, vrp_percentage, realized_vol,
                    iv_percentile_expiry, iv_percentile_365d, iv_rank_365d,
                    expected_daily_move, expected_weekly_move, expected_monthly_move,
                    pc_atm_ratio, pc_near_otm_ratio, pc_far_otm_ratio,
                    vex_holder, cex_holder,
                    vex_assumed_dealer, cex_assumed_dealer,
                    vex_peak_strike, cex_peak_strike,
                    underlying_price
                ) VALUES (
                    %(snapshot_hour)s, %(currency)s, %(expiration)s,
                    %(atm_iv)s, %(skew_25d)s, %(put_25d_iv)s, %(call_25d_iv)s,
                    %(net_vanna)s, %(net_charm)s,
                    %(vwap_iv)s, %(mark_iv_avg)s,
                    %(vrp_absolute)s, %(vrp_percentage)s, %(realized_vol)s,
                    %(iv_percentile_expiry)s, %(iv_percentile_365d)s, %(iv_rank_365d)s,
                    %(expected_daily_move)s, %(expected_weekly_move)s, %(expected_monthly_move)s,
                    %(pc_atm_ratio)s, %(pc_near_otm_ratio)s, %(pc_far_otm_ratio)s,
                    %(vex_holder)s, %(cex_holder)s,
                    %(vex_assumed_dealer)s, %(cex_assumed_dealer)s,
                    %(vex_peak_strike)s, %(cex_peak_strike)s,
                    %(underlying_price)s
                )
                ON CONFLICT (snapshot_hour, currency, expiration) DO UPDATE SET
                    atm_iv = EXCLUDED.atm_iv,
                    skew_25d = EXCLUDED.skew_25d,
                    put_25d_iv = EXCLUDED.put_25d_iv,
                    call_25d_iv = EXCLUDED.call_25d_iv,
                    net_vanna = EXCLUDED.net_vanna,
                    net_charm = EXCLUDED.net_charm,
                    vwap_iv = EXCLUDED.vwap_iv,
                    mark_iv_avg = EXCLUDED.mark_iv_avg,
                    vrp_absolute = EXCLUDED.vrp_absolute,
                    vrp_percentage = EXCLUDED.vrp_percentage,
                    realized_vol = EXCLUDED.realized_vol,
                    iv_percentile_expiry = EXCLUDED.iv_percentile_expiry,
                    iv_percentile_365d = EXCLUDED.iv_percentile_365d,
                    iv_rank_365d = EXCLUDED.iv_rank_365d,
                    expected_daily_move = EXCLUDED.expected_daily_move,
                    expected_weekly_move = EXCLUDED.expected_weekly_move,
                    expected_monthly_move = EXCLUDED.expected_monthly_move,
                    pc_atm_ratio = EXCLUDED.pc_atm_ratio,
                    pc_near_otm_ratio = EXCLUDED.pc_near_otm_ratio,
                    pc_far_otm_ratio = EXCLUDED.pc_far_otm_ratio,
                    vex_holder = EXCLUDED.vex_holder,
                    cex_holder = EXCLUDED.cex_holder,
                    vex_assumed_dealer = EXCLUDED.vex_assumed_dealer,
                    cex_assumed_dealer = EXCLUDED.cex_assumed_dealer,
                    vex_peak_strike = EXCLUDED.vex_peak_strike,
                    cex_peak_strike = EXCLUDED.cex_peak_strike,
                    underlying_price = EXCLUDED.underlying_price
            """, {
                "snapshot_hour": snapshot_hour,
                "currency": currency,
                "expiration": expiration,
                "underlying_price": underlying_price,
                **values,
            })
            logger.info(f"Saved volatility snapshot for {currency} {expiration} at {snapshot_hour}")

    def save_volatility_skew(
        self,
        snapshot_hour,
        currency: str,
        expiration: str,
        dte_years: Optional[float],
        skew: Dict[str, Any],
    ) -> None:
        """
        Persist one delta-interpolated RR25/BF25 term-structure row to
        ``volatility_skew_history`` (migration 018 /
        institutional_metrics_spec.md Migration M3, section 3, Task C4).

        Decision D10 (BINDING, migration 018's header): this table is a
        fresh series, unrelated to and NOT backfilled from the degenerate
        ``onchain_volatility_snapshots.skew_25d``/``call_25d_iv``/
        ``put_25d_iv`` history -- that history is untouched.

        Args:
            snapshot_hour: Timestamp of the snapshot hour.
            currency: Currency symbol (e.g., "BTC", "ETH").
            expiration: Expiration date string (e.g., "25JUL26").
            dte_years: Days-to-expiry in years, or None if it could not be
                computed (never blocks the write -- the row is still
                persisted with a NULL dte_years).
            skew: The dict returned by ``VolatilitySurfaceCalculator.
                calculate_risk_reversal_butterfly()`` -- rr_25d, bf_25d,
                call_25d_iv, put_25d_iv, call_25d_strike, put_25d_strike,
                atm_iv_interp, n_quotes_used, method. Any of the
                interpolated values may be None (T3.2/T3.3: chain does not
                bracket the target delta) -- written as SQL NULL, never
                coerced to 0. ``call_bracket``/``put_bracket`` (also in the
                dict) are not persisted -- the schema has no column for
                them; they exist for report/debugging use only.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                INSERT INTO volatility_skew_history (
                    snapshot_hour, currency, expiration, dte_years,
                    atm_iv_interp, call_25d_iv, put_25d_iv,
                    call_25d_strike, put_25d_strike,
                    rr_25d, bf_25d, n_quotes_used, interp_method
                ) VALUES (
                    %(snapshot_hour)s, %(currency)s, %(expiration)s, %(dte_years)s,
                    %(atm_iv_interp)s, %(call_25d_iv)s, %(put_25d_iv)s,
                    %(call_25d_strike)s, %(put_25d_strike)s,
                    %(rr_25d)s, %(bf_25d)s, %(n_quotes_used)s, %(interp_method)s
                )
                ON CONFLICT (snapshot_hour, currency, expiration) DO UPDATE SET
                    dte_years = EXCLUDED.dte_years,
                    atm_iv_interp = EXCLUDED.atm_iv_interp,
                    call_25d_iv = EXCLUDED.call_25d_iv,
                    put_25d_iv = EXCLUDED.put_25d_iv,
                    call_25d_strike = EXCLUDED.call_25d_strike,
                    put_25d_strike = EXCLUDED.put_25d_strike,
                    rr_25d = EXCLUDED.rr_25d,
                    bf_25d = EXCLUDED.bf_25d,
                    n_quotes_used = EXCLUDED.n_quotes_used,
                    interp_method = EXCLUDED.interp_method
            """, {
                "snapshot_hour": snapshot_hour,
                "currency": currency,
                "expiration": expiration,
                "dte_years": dte_years,
                "atm_iv_interp": skew.get("atm_iv_interp"),
                "call_25d_iv": skew.get("call_25d_iv"),
                "put_25d_iv": skew.get("put_25d_iv"),
                "call_25d_strike": skew.get("call_25d_strike"),
                "put_25d_strike": skew.get("put_25d_strike"),
                "rr_25d": skew.get("rr_25d"),
                "bf_25d": skew.get("bf_25d"),
                "n_quotes_used": skew.get("n_quotes_used"),
                "interp_method": skew.get("method", "linear_delta"),
            })
            logger.info(
                f"Saved volatility skew (RR25/BF25) for {currency} {expiration} at {snapshot_hour}"
            )

    def get_volatility_snapshots_for_percentile_backfill(
        self,
        currency: str,
        start: datetime,
        end: datetime
    ) -> List[Dict[str, Any]]:
        """
        Fetch the (snapshot_hour, expiration, atm_iv) series for the per-expiry
        IV-percentile backfill pass (pass 2 of volatility reconstruction — needs
        the ATM-IV series from pass 1 to exist before percentiles can be computed).

        Args:
            currency: Currency symbol (e.g., "BTC", "ETH").
            start: Start of date range (inclusive, timezone-naive UTC).
            end: End of date range (inclusive, timezone-naive UTC).

        Returns:
            List of dicts with {"snapshot_hour", "expiration", "atm_iv"}.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT snapshot_hour, expiration, atm_iv
                FROM onchain_volatility_snapshots
                WHERE currency = %s
                  AND snapshot_hour >= %s
                  AND snapshot_hour <= %s
                ORDER BY expiration, snapshot_hour
            """, (currency, start, end))

            columns = ["snapshot_hour", "expiration", "atm_iv"]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def update_iv_percentile_expiry(
        self,
        snapshot_hour,
        currency: str,
        expiration: str,
        iv_percentile_expiry: float
    ) -> None:
        """
        Update the per-expiry IV percentile for an existing volatility snapshot row.

        Pass 2 of volatility reconstruction — called once the trailing-window
        percentile has been computed against the row's own (currency, expiration)
        ATM-IV series.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                UPDATE onchain_volatility_snapshots
                SET iv_percentile_expiry = %s
                WHERE snapshot_hour = %s AND currency = %s AND expiration = %s
            """, (iv_percentile_expiry, snapshot_hour, currency, expiration))

    def get_iv_percentile_with_window(
        self,
        currency: str,
        expiration: str
    ) -> Dict[str, Any]:
        """
        Freshly computed per-expiry IV percentile that excludes invalid
        atm_iv (NULL or <= 0) observations from the ranking population, and
        reports how much history backs the number.

        Unlike the pre-computed iv_percentile_expiry column (written by
        VolatilityReconstructionService against an UNFILTERED population), this method recomputes the
        percentile at query time against a population that has zero/NULL
        atm_iv rows stripped out first -- those are missing-data artifacts,
        not real "cheap IV" observations, and must never rank as cheap.

        Definition differs from the stored column in two ways: this method
        counts values <= the latest observation within a population that
        INCLUDES the latest observation; the stored column counts values
        strictly below the row's own value among strictly EARLIER rows only,
        within a trailing 90-day window (this method uses the expiry's full
        history, see window_days below). It also differs when the stored
        column's unfiltered population held a zero/NULL atm_iv row.

        Args:
            currency: Currency symbol (e.g., "BTC", "ETH").
            expiration: Expiration date string (e.g., "27DEC24").

        Returns:
            Dict: {percentile, n_obs, window_days, latest_atm_iv}.
              percentile: float in [0, 100], or None if no valid
                observations exist yet for this (currency, expiration).
              n_obs: count of valid (non-NULL, non-zero) atm_iv
                observations backing the percentile, including the latest.
              window_days: days spanned by the valid population (latest
                snapshot_hour - earliest), 0.0 if fewer than 2 observations.
              latest_atm_iv: the most recent valid atm_iv value, or None.
        """
        with self._db_cursor() as cursor:
            cursor.execute("""
                SELECT snapshot_hour, atm_iv
                FROM onchain_volatility_snapshots
                WHERE currency = %s AND expiration = %s
                  AND atm_iv IS NOT NULL AND atm_iv > 0
                ORDER BY snapshot_hour ASC
            """, (currency, expiration))
            rows = cursor.fetchall()

        if not rows:
            return {"percentile": None, "n_obs": 0, "window_days": 0, "latest_atm_iv": None}

        valid = [(row[0], float(row[1])) for row in rows]
        n_obs = len(valid)
        latest_atm_iv = valid[-1][1]
        window_days = (
            (valid[-1][0] - valid[0][0]).total_seconds() / 86400.0 if n_obs > 1 else 0.0
        )

        below_or_equal = sum(1 for _, iv in valid if iv <= latest_atm_iv)
        percentile = (below_or_equal / n_obs) * 100.0

        return {
            "percentile": percentile,
            "n_obs": n_obs,
            "window_days": window_days,
            "latest_atm_iv": latest_atm_iv,
        }

    # ── OTM Contract Finder ───────────────────────────────────────────────────

    def get_dvol_history_before(
        self,
        asset: str,
        before_time: datetime,
        days: int = 365
    ) -> List[float]:
        """
        Return DVOL close values for the trailing window ending at a historical time.

        Used for reconstructing 365d IV percentile against a past snapshot_hour
        (the live system anchors this window on "now" — see
        OnChainAnalysisService._fetch_market_metrics, on_chain_analysis_service.py:896).
        Returns oldest-first, plain floats (dvol_value), empty list on error.

        Note: dvol_history only stores one close per hourly candle, not
        high/low — so this can reconstruct iv_percentile_365d (close-based)
        but NOT iv_rank_365d (true-range based, needs high/low that was never persisted).

        Point in time: rows are stamped with the candle START and hold its FINAL
        close, which is only known one hour later. So a candle is returned only
        when start + 1 hour <= before_time (otherwise the result would contain
        the close of a candle that had not ended yet: look-ahead).

        Args:
            asset: Currency symbol (e.g., "BTC", "ETH").
            before_time: Anchor — only candles that had closed by this time are included.
            days: Trailing window size in days (default 365, matches live lookback).
        """
        try:
            window_start = before_time - timedelta(days=days)
            latest_candle_start = before_time - timedelta(hours=1)
            with self._db_cursor() as cursor:
                cursor.execute(
                    "SELECT dvol_value FROM dvol_history "
                    "WHERE asset = %s AND timestamp >= %s AND timestamp <= %s "
                    "ORDER BY timestamp ASC",
                    (asset, window_start, latest_candle_start),
                )
                return [float(r[0]) for r in cursor.fetchall()]
        except Exception as exc:
            logger.warning("get_dvol_history failed for %s: %s", asset, exc)
            return []

    # institutional_metrics_spec.md section 1(c): whitelist of (table,
    # column) pairs get_metric_history is allowed to read, plus the
    # time_column each table uses for its trailing-window filter. One
    # generic reader replaces ad-hoc
    # per-metric SQL for every AVAILABLE metric in section 1(a): net GEX,
    # PCR-OI (+ PCR-volume for bugfix_spec.md Item 10), total call/put OI,
    # DVOL, VRP, funding.
    _METRIC_HISTORY_WHITELIST = {
        ("onchain_analysis_snapshots", "total_net_gex"): "snapshot_hour",
        ("onchain_analysis_snapshots", "put_call_ratio_oi"): "snapshot_hour",
        ("onchain_analysis_snapshots", "put_call_ratio_volume"): "snapshot_hour",
        ("onchain_analysis_snapshots", "total_call_oi"): "snapshot_hour",
        ("onchain_analysis_snapshots", "total_put_oi"): "snapshot_hour",
        ("onchain_volatility_snapshots", "vrp_absolute"): "snapshot_hour",
        ("dvol_history", "dvol_value"): "timestamp",
        ("funding_rate_history", "funding_rate"): "date",
        # institutional_metrics_spec.md section 3(c) (Task C4): RR25/BF25
        # term-structure percentile history.
        ("volatility_skew_history", "rr_25d"): "snapshot_hour",
        ("volatility_skew_history", "bf_25d"): "snapshot_hour",
    }

    # institutional_metrics_spec.md section 3(c): "so section 1 can filter
    # thin rows out of the percentile window (WHERE n_quotes_used >= 8)".
    # A per-table extra WHERE clause, not a second whitelist mechanism --
    # get_metric_history appends this for the one table that needs it.
    _METRIC_HISTORY_EXTRA_FILTER = {
        "volatility_skew_history": "n_quotes_used >= 8",
    }

    # Column that holds the currency in each metric-history table. Most use
    # "currency"; dvol_history (DVOL, hourly) calls it "asset".
    _TABLE_CURRENCY_COLUMNS = {"dvol_history": "asset"}

    def get_metric_history(
        self,
        table: str,
        column: str,
        currency: str,
        lookback_hours: int,
        expiration: Optional[str] = None,
        time_column: Optional[str] = None,
    ) -> List[float]:
        """
        Generic trailing-history reader for HistoricalNormalizer
        (institutional_metrics_spec.md section 1(c)).

        Args:
            table: Source table. Must be one of the whitelisted tables.
            column: Source column. Must be whitelisted for ``table``.
            currency: Currency symbol.
            lookback_hours: Trailing window size in hours (30d ~= 720,
                90d ~= 2160).
            expiration: When set, filters to one (currency, expiration)
                series (onchain_analysis_snapshots / onchain_volatility_
                snapshots). Market-wide tables (dvol_history,
                funding_rate_history) have no expiration column -- omit it.
            time_column: Overrides the whitelist's default time column.
                Callers normally rely on the whitelist default; this exists
                so tests/callers can be explicit without a second lookup.

        Returns:
            Plain floats, oldest-first, NULLs dropped, Decimal cast to
            float at this boundary (never inside HistoricalNormalizer,
            which must not know about psycopg2's Decimal type).

        Raises:
            ValueError: (table, column) is not in the whitelist.
        """
        key = (table, column)
        if key not in self._METRIC_HISTORY_WHITELIST:
            raise ValueError(
                f"get_metric_history: ({table!r}, {column!r}) is not whitelisted. "
                f"Allowed pairs: {sorted(self._METRIC_HISTORY_WHITELIST)}"
            )
        col = self._METRIC_HISTORY_WHITELIST[key] if time_column is None else time_column
        currency_column = self._TABLE_CURRENCY_COLUMNS.get(table, "currency")
        extra_filter = self._METRIC_HISTORY_EXTRA_FILTER.get(table)
        extra_clause = f" AND {extra_filter}" if extra_filter else ""

        if expiration is not None:
            sql = (
                f"SELECT {column} FROM {table} "
                f"WHERE {currency_column} = %s AND expiration = %s "
                f"AND {col} >= NOW() - INTERVAL '1 hour' * %s"
                f"{extra_clause} "
                f"ORDER BY {col} ASC"
            )
            params = (currency, expiration, lookback_hours)
        else:
            sql = (
                f"SELECT {column} FROM {table} "
                f"WHERE {currency_column} = %s "
                f"AND {col} >= NOW() - INTERVAL '1 hour' * %s"
                f"{extra_clause} "
                f"ORDER BY {col} ASC"
            )
            params = (currency, lookback_hours)

        try:
            with self._db_cursor() as cursor:
                cursor.execute(sql, params)
                rows = cursor.fetchall()
        except Exception as exc:
            logger.warning("get_metric_history(%s, %s) failed: %s", table, column, exc)
            return []

        return [float(row[0]) for row in rows if row[0] is not None]

    def get_metric_history_oldest_timestamp(
        self,
        table: str,
        column: str,
        currency: str,
        lookback_hours: int,
        expiration: Optional[str] = None,
        time_column: Optional[str] = None,
    ) -> Optional[datetime]:
        """
        Timestamp of the oldest non-NULL observation ``get_metric_history``
        (same args) would return for this exact same window (Task G2-E).

        HistoricalNormalizer's 30d/90d sufficiency gate previously only
        checked observation COUNT (n >= MIN_OBS). Confirmed bug: a
        per-expiry series keyed to one specific expiration string (e.g. net
        GEX for "8AUG26") can satisfy n >= MIN_OBS for BOTH the 30d and 90d
        windows while spanning only a few calendar days -- a front-month
        expiry, by definition, has not existed (and so has not been
        observed by the hourly collector) 30 or 90 days before its own
        expiration. The caller compares this timestamp's age against the
        claimed window size to add a calendar-span requirement on top of
        the count gate (see ``HistoricalNormalizer.has_sufficient_span``).

        Filters identically to ``get_metric_history`` -- same whitelist,
        same lookback/expiration predicate, and the same NULL-dropping
        (``AND {column} IS NOT NULL``) -- so "how many observations" and
        "how far back do they go" always describe the exact same row set.
        Deliberately a separate query rather than folding a timestamp
        column into ``get_metric_history``'s own SELECT: that method has
        many other callers (PCR classification, RR/BF skew percentiles)
        that don't need span data and whose existing ``List[float]``
        return contract this task must not disturb.

        Returns:
            The oldest matching row's time-column value, or None if the
            window has zero qualifying rows.

        Raises:
            ValueError: (table, column) is not in the whitelist -- same
                whitelist, same "programming bug, not a data issue"
                contract as ``get_metric_history``, so callers can apply
                the identical except-ValueError-vs-except-Exception
                handling to both calls.
        """
        key = (table, column)
        if key not in self._METRIC_HISTORY_WHITELIST:
            raise ValueError(
                f"get_metric_history_oldest_timestamp: ({table!r}, {column!r}) is not "
                f"whitelisted. Allowed pairs: {sorted(self._METRIC_HISTORY_WHITELIST)}"
            )
        col = self._METRIC_HISTORY_WHITELIST[key] if time_column is None else time_column
        currency_column = self._TABLE_CURRENCY_COLUMNS.get(table, "currency")
        extra_filter = self._METRIC_HISTORY_EXTRA_FILTER.get(table)
        extra_clause = f" AND {extra_filter}" if extra_filter else ""

        if expiration is not None:
            sql = (
                f"SELECT MIN({col}) FROM {table} "
                f"WHERE {currency_column} = %s AND expiration = %s "
                f"AND {col} >= NOW() - INTERVAL '1 hour' * %s "
                f"AND {column} IS NOT NULL"
                f"{extra_clause}"
            )
            params = (currency, expiration, lookback_hours)
        else:
            sql = (
                f"SELECT MIN({col}) FROM {table} "
                f"WHERE {currency_column} = %s "
                f"AND {col} >= NOW() - INTERVAL '1 hour' * %s "
                f"AND {column} IS NOT NULL"
                f"{extra_clause}"
            )
            params = (currency, lookback_hours)

        try:
            with self._db_cursor() as cursor:
                cursor.execute(sql, params)
                row = cursor.fetchone()
        except Exception as exc:
            logger.warning(
                "get_metric_history_oldest_timestamp(%s, %s) failed: %s", table, column, exc,
            )
            return None

        return row[0] if row and row[0] is not None else None

    # institutional_metrics_spec.md section 1(c) / C1 review Important #4:
    # "STALE: history ends {ts}" requires knowing how fresh the queried
    # history actually is. Derived from the same table set
    # _METRIC_HISTORY_WHITELIST already covers, keeping one time-column
    # mapping instead of a second one that could drift out of sync (kept
    # as an explicit dict, not a class-body comprehension over
    # _METRIC_HISTORY_WHITELIST, to sidestep Python's class-body
    # comprehension scoping rule).
    _TABLE_TIME_COLUMNS = {
        "onchain_analysis_snapshots": "snapshot_hour",
        "onchain_volatility_snapshots": "snapshot_hour",
        "dvol_history": "timestamp",
        "funding_rate_history": "date",
        # Task C4 review Minor #2: was added to _METRIC_HISTORY_WHITELIST
        # (get_metric_history) but not here, which meant the "STALE:
        # history ends {ts}" mechanism could never cover this table.
        "volatility_skew_history": "snapshot_hour",
    }

    def get_metric_freshness(
        self,
        table: str,
        currency: str,
        expiration: Optional[str] = None,
        time_column: Optional[str] = None,
    ) -> Optional[datetime]:
        """
        Most recent timestamp available for ``table`` (institutional_metrics
        _spec.md section 1(c)'s staleness gate: "if max(snapshot_hour) <
        now() - 3h, prefix the whole normalization block with STALE:
        history ends {ts}").

        Args:
            table: Must be one of ``_TABLE_TIME_COLUMNS``'s keys (the same
                tables ``get_metric_history`` is whitelisted against).
            currency: Currency symbol.
            expiration: When set, filters to one (currency, expiration)
                series. Market-wide tables have no expiration column.
            time_column: Overrides the table's default time column.

        Returns:
            The max timestamp, or ``None`` if the table has no rows for
            this currency/expiration, the table is not whitelisted, or the
            query failed (logged, not raised -- freshness is a display
            nicety, not something that should crash analysis).
        """
        if table not in self._TABLE_TIME_COLUMNS:
            logger.warning("get_metric_freshness: table %r is not whitelisted", table)
            return None
        col = self._TABLE_TIME_COLUMNS[table] if time_column is None else time_column
        currency_column = self._TABLE_CURRENCY_COLUMNS.get(table, "currency")

        if expiration is not None:
            sql = f"SELECT MAX({col}) FROM {table} WHERE {currency_column} = %s AND expiration = %s"
            params = (currency, expiration)
        else:
            sql = f"SELECT MAX({col}) FROM {table} WHERE {currency_column} = %s"
            params = (currency,)

        try:
            with self._db_cursor() as cursor:
                cursor.execute(sql, params)
                row = cursor.fetchone()
        except Exception as exc:
            logger.warning("get_metric_freshness(%s) failed: %s", table, exc)
            return None

        return row[0] if row and row[0] is not None else None
