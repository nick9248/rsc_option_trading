r"""
Download Deribit option trades from the history server (history.deribit.com), one compressed file per currency and month. Read only, free, no key.

The live server keeps about one day of trades; the history server serves them back to 2019. Checked 2026-12-02: October 2026 BTC, 199,523 trades,
identical to the collector's own historical_trades table in every field (one implied volatility differs in rounding).

Usage (from repo root):
    .venv\Scripts\python -m scripts.backfill_deribit_history --currency BTC --from 2019-01 --to 2026-11
    .venv\Scripts\python -m scripts.backfill_deribit_history --currency ETH --from 2019-01 --to 2026-11

Output: output/history/trades/<CURRENCY>/<YYYY-MM>.csv.gz (git-ignored). A finished month is never downloaded again; a month is written only when complete
(first to a .part file). Only complete months are fetched. Trades carry price, mark price, implied volatility, index price, direction and the instrument
name (which holds expiry, strike and type). The file does NOT hold order-book quotes or open interest: Deribit does not keep them.
"""

import argparse
import csv
import gzip
import json
import logging
import sys
import time
import http.client
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from coding.core.logging.logging_setup import init_logging

logger = logging.getLogger(__name__)

HISTORY_URL = "https://history.deribit.com/api/v2/public/get_last_trades_by_currency_and_time"
PAGE_SIZE = 1000
PAUSE_SECONDS = 0.12
TEMPORARY_ERROR_WORDS = ("too many requests", "rate limit", "too busy", "temporarily unavailable", "timed out", "overloaded")
SETTLE_DAYS = 1
"""A month is fetched only this many days after it ended, so the history server has indexed its last hours."""
RETRIES = 6
OUTPUT_FOLDER = Path(__file__).parents[1] / "output" / "history" / "trades"
COLUMNS = ("trade_id", "timestamp", "trade_seq", "instrument_name", "direction", "price", "amount", "contracts", "iv", "mark_price", "index_price", "tick_direction",
           "block_trade_id", "block_trade_leg_count", "combo_id", "liquidation")


def month_start(text: str) -> datetime:
    """The first instant (UTC) of a month written YYYY-MM."""
    return datetime.strptime(text, "%Y-%m").replace(tzinfo=timezone.utc)


def months_between(first: datetime, last: datetime) -> Iterator[Tuple[datetime, datetime]]:
    """(start, end) of every month from ``first`` to ``last`` inclusive."""
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        following = (year + (month == 12), month % 12 + 1)
        yield datetime(year, month, 1, tzinfo=timezone.utc), datetime(following[0], following[1], 1, tzinfo=timezone.utc)
        year, month = following


def fetch_page(currency: str, start_milliseconds: int, end_milliseconds: int) -> Dict:
    """
    One page of trades (ascending). Network errors, truncated answers, HTTP 429 and 5xx, and error replies about rate or load are retried with growing
    pauses; any other error reply (a bad parameter) stops at once with the server's message.

    Raises:
        RuntimeError: when the server keeps failing or answers with a permanent error.
    """
    url = (f"{HISTORY_URL}?currency={currency}&kind=option&start_timestamp={start_milliseconds}&end_timestamp={end_milliseconds}"
           f"&count={PAGE_SIZE}&sorting=asc")
    failure: Optional[str] = None
    for attempt in range(1, RETRIES + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "research-client"})
            with urllib.request.urlopen(request, timeout=60) as response:
                body = json.load(response)
            if "result" in body and "trades" in body["result"]:
                return body["result"]
            message = str(body.get("error"))
            if any(word in message.lower() for word in TEMPORARY_ERROR_WORDS):
                failure = f"temporary error reply: {message}"
            else:
                raise RuntimeError(f"the history server answered with an error for {url}: {message}")
        except urllib.error.HTTPError as error:
            if error.code != 429 and error.code < 500:
                raise RuntimeError(f"the history server refused {url}: HTTP {error.code} {error.read()[:300]!r}") from error
            failure = f"HTTP {error.code}"
        except (OSError, json.JSONDecodeError, http.client.HTTPException) as error:            # network, TLS, truncated or garbled answers
            failure = str(error)
        logger.warning("request failed (%s), attempt %d of %d", failure, attempt, RETRIES)
        if attempt < RETRIES:
            time.sleep(2 * attempt)
    raise RuntimeError(f"the history server kept failing for {url}: {failure}")


def download_month(currency: str, start: datetime, end: datetime) -> List[Dict]:
    """
    Every option trade of the currency with start <= timestamp < end, each once (trades are keyed by trade_id).

    The next page starts at the last timestamp seen (inclusive), so trades sharing a millisecond across a page border are not lost.

    Raises:
        RuntimeError: when a FULL page lies in one single millisecond: the API cannot page inside a millisecond, so trades would be lost silently.
            (Known limit: more than one page of trades in one millisecond is not expected; if it happens the run stops loudly, never silently.)
    """
    trades: Dict[str, Dict] = {}
    cursor, end_milliseconds = int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1
    while cursor <= end_milliseconds:
        result = fetch_page(currency, cursor, end_milliseconds)
        page = result["trades"]
        for trade in page:
            trades[trade["trade_id"]] = trade
        if not page or not result.get("has_more"):
            break
        last = page[-1]["timestamp"]
        if len(page) >= PAGE_SIZE and all(trade["timestamp"] == page[0]["timestamp"] for trade in page):
            raise RuntimeError(f"a full page of {PAGE_SIZE} trades lies in one millisecond ({page[0]['timestamp']}): trades would be lost")
        if all(trade["timestamp"] == cursor for trade in page):          # fewer than a page, all at the cursor: they are all of that millisecond
            cursor += 1
        else:
            cursor = last
        time.sleep(PAUSE_SECONDS)
    return sorted(trades.values(), key=lambda trade: (trade["timestamp"], trade.get("trade_seq") or 0, str(trade["trade_id"])))     # early ids are not all numbers


def write_month(path: Path, trades: Sequence[Dict]) -> None:
    """Write the month to a .part file, then rename it (a half-written month is never mistaken for a finished one)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    with gzip.open(part, "wt", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        for trade in trades:
            writer.writerow([trade.get(column) for column in COLUMNS])
    part.replace(path)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Download the months not yet on disk."""
    parser = argparse.ArgumentParser(description="Download Deribit option trades from history.deribit.com")
    parser.add_argument("--currency", required=True, choices=["BTC", "ETH"])
    parser.add_argument("--from", dest="first", required=True, help="first month, YYYY-MM")
    parser.add_argument("--to", dest="last", required=True, help="last month, YYYY-MM (must be complete)")
    arguments = parser.parse_args(argv)
    try:
        first, last = month_start(arguments.first), month_start(arguments.last)
    except ValueError:
        parser.error("--from and --to must be months written YYYY-MM")
    if first > last:
        parser.error("--from must not be after --to")
    init_logging(task_name="backfill_deribit_history", log_to_file=False)
    now = datetime.now(timezone.utc)
    for start, end in months_between(first, last):
        if end + timedelta(days=SETTLE_DAYS) > now:
            logger.warning("%s: not finished and settled yet, NOT downloaded", start.strftime("%Y-%m"))
            continue
        path = OUTPUT_FOLDER / arguments.currency / f"{start.strftime('%Y-%m')}.csv.gz"
        if path.exists():
            continue
        began = time.time()
        trades = download_month(arguments.currency, start, end)
        if not trades:
            logger.warning("%s %s: the server returned NO trades; nothing written (it is asked again on the next run; normal only before options existed)",
                           arguments.currency, start.strftime("%Y-%m"))
            continue
        write_month(path, trades)
        logger.info("%s %s: %s trades, %.0f s", arguments.currency, start.strftime("%Y-%m"), f"{len(trades):,}", time.time() - began)
    return 0


if __name__ == "__main__":
    sys.exit(main())
