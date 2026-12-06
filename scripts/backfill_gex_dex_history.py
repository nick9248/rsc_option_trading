"""
Recalculate total_net_gex, total_net_dex, call_resistance_strike, put_support_strike and hvl_level of the stored on-chain rows
from the full option chain.

Without --apply nothing is written. Try a copy of the database first (--database).

Usage:
    python -m scripts.backfill_gex_dex_history --before 2026-07-13T17:00 --database option_trading_copy
    python -m scripts.backfill_gex_dex_history --before 2026-07-13T17:00 --database option_trading_copy --apply
"""
import argparse
import logging
from datetime import datetime, timezone
from typing import List, Optional

from coding.core.analytics.menthorq_replication_calculator import parse_utc_timestamp
from coding.core.database.config import DatabaseConfig
from coding.core.database.repository import DatabaseRepository
from coding.core.logging.logging_setup import init_logging
from coding.service.on_chain.gex_history_recalculation_service import GexHistoryRecalculationService

logger = logging.getLogger(__name__)


FIRST_CORRECT_HOUR = datetime(2026, 7, 13, 17, 0, tzinfo=timezone.utc)
"""From this hour on the collector computed the rows from the full chain: they must not be overwritten."""


def _end(text: str) -> datetime:
    instant = parse_utc_timestamp(text)
    if instant > FIRST_CORRECT_HOUR:
        raise argparse.ArgumentTypeError(f"rows from {FIRST_CORRECT_HOUR:%Y-%m-%d %H:%M} UTC on are correct already")
    return instant


def parse_args(arguments: Optional[List[str]] = None) -> argparse.Namespace:
    """Command line options."""
    parser = argparse.ArgumentParser(description="Recalculate stored GEX/DEX rows from the full option chain.")
    parser.add_argument("--before", type=_end, default=FIRST_CORRECT_HOUR,
                        help="UTC end, exclusive (default and latest allowed: 2026-07-13T17:00).")
    parser.add_argument("--start", type=parse_utc_timestamp, default=None, help="UTC start (default: the first row).")
    parser.add_argument("--currency", choices=["BTC", "ETH", "both"], default="both")
    parser.add_argument("--database", default=None, help="Database name (default: DB_NAME).")
    parser.add_argument("--apply", action="store_true", help="Write the values (default: count only).")
    return parser.parse_args(arguments)


def main() -> None:
    """Run the recalculation and log one summary per currency."""
    init_logging(level="INFO")
    # Expiring and far-out contracts are expected in history; one warning per expiry and hour would bury the summary.
    logging.getLogger("coding.core.analytics.gamma_profile_calculator").setLevel(logging.ERROR)
    args = parse_args()
    config = DatabaseConfig(database=args.database) if args.database else DatabaseConfig()
    logger.info("Database %s, rows before %s, %s", config.database, args.before, "WRITING" if args.apply else "dry run")
    service = GexHistoryRecalculationService(DatabaseRepository(config=config))
    for currency in ("BTC", "ETH") if args.currency == "both" else (args.currency,):
        summary = service.recalculate(currency, args.before, start=args.start, apply=args.apply)
        logger.info("%s: %s", currency, summary)


if __name__ == "__main__":
    main()
