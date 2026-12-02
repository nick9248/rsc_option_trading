r"""
Download hourly price candles: Deribit perpetuals from the history server (2019 onward) and Binance USDT perpetuals (taker buy volume, 2019-09 onward).

Usage (from repo root):
    .venv\Scripts\python -m scripts.backfill_price_history

Output: output/history/candles/<source>_<CURRENCY>_1h.csv.gz (git-ignored). Binance blocks US addresses (the project reaches it through a relay on the
server); this script talks to Binance directly and fails with a clear message when it is blocked.
Columns: time_ms (candle start), open, high, low, close, volume, taker_buy_volume (Binance only: base-asset volume bought by takers).
"""

import csv
import gzip
import json
import logging
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from coding.core.logging.logging_setup import init_logging

logger = logging.getLogger(__name__)

OUTPUT_FOLDER = Path(__file__).parents[1] / "output" / "history" / "candles"
HOUR_MILLISECONDS = 3_600_000
DERIBIT_URL = "https://history.deribit.com/api/v2/public/get_tradingview_chart_data"
DERIBIT_BARS_PER_REQUEST = 4000
BINANCE_URL = "https://fapi.binance.com/fapi/v1/klines"
BINANCE_BARS_PER_REQUEST = 1500
COLUMNS = ("time_ms", "open", "high", "low", "close", "volume", "taker_buy_volume")


def get_json(url: str, retries: int = 5):
    """The JSON body of a GET request, retried with growing pauses on network trouble; raises RuntimeError for a refusal or when it keeps failing."""
    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "research-client"})
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code in (403, 451):
                raise RuntimeError(f"refused (HTTP {error.code}): this source may block your address: {url}") from error
            last = error
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as error:
            last = error
        time.sleep(2 * attempt)
    raise RuntimeError(f"kept failing: {url}: {last}")


def deribit_page(currency: str, start_ms: int, end_ms: int) -> List[List[float]]:
    """Hourly perpetual candles [time_ms, open, high, low, close, volume, ""] from start_ms to end_ms."""
    body = get_json(f"{DERIBIT_URL}?instrument_name={currency}-PERPETUAL&start_timestamp={start_ms}&end_timestamp={end_ms}&resolution=60")
    if "result" not in body:
        raise RuntimeError(f"Deribit answered with an error: {body.get('error')}")
    result = body["result"]
    ticks = result.get("ticks") or []                      # a window before the instrument existed holds no candles
    return [[tick, opening, high, low, close, volume, ""] for tick, opening, high, low, close, volume
            in zip(ticks, result["open"], result["high"], result["low"], result["close"], result["volume"])]


def binance_page(symbol: str, start_ms: int) -> List[List[float]]:
    """Up to 1500 hourly candles of a Binance USDT perpetual starting at start_ms, with taker buy volume."""
    rows = get_json(f"{BINANCE_URL}?symbol={symbol}&interval=1h&startTime={start_ms}&limit={BINANCE_BARS_PER_REQUEST}")
    return [[row[0], row[1], row[2], row[3], row[4], row[5], row[9]] for row in rows]


def collect(fetch: Callable[[int], List[List[float]]], start_ms: int, end_ms: int,
            window_milliseconds: int = DERIBIT_BARS_PER_REQUEST * HOUR_MILLISECONDS) -> List[List[float]]:
    """Pages from start_ms to end_ms; an empty page moves on by one window; candles are unique by start time and sorted."""
    candles = {}
    cursor = start_ms
    while cursor < end_ms:
        page = fetch(cursor)
        if not page:
            cursor += window_milliseconds                   # nothing in this window (before the market existed): look at the next one
            continue
        for row in page:
            candles[int(row[0])] = row
        last = int(page[-1][0])
        if last < cursor:
            break
        cursor = last + HOUR_MILLISECONDS
        time.sleep(0.15)
    return [candles[key] for key in sorted(candles) if key < end_ms]


def missing_hours(rows: Sequence[Sequence]) -> int:
    """Hours missing between the first and the last candle (the study refuses a series with gaps, so report them at download time)."""
    if len(rows) < 2:
        return 0
    return int((int(rows[-1][0]) - int(rows[0][0])) // HOUR_MILLISECONDS + 1 - len(rows))


def write(path: Path, rows: Sequence[Sequence]) -> None:
    """Write the candles to a .part file and rename it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    with gzip.open(part, "wt", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        writer.writerows(rows)
    part.replace(path)


def main() -> int:
    """Download both sources for BTC and ETH (a finished hour only: the running hour is excluded)."""
    init_logging(task_name="backfill_price_history", log_to_file=False)
    now_ms = int(time.time() * 1000) // HOUR_MILLISECONDS * HOUR_MILLISECONDS
    start_deribit = int(datetime(2019, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    start_binance = int(datetime(2019, 9, 1, tzinfo=timezone.utc).timestamp() * 1000)
    for currency in ("BTC", "ETH"):
        rows = collect(lambda cursor: deribit_page(currency, cursor, min(cursor + DERIBIT_BARS_PER_REQUEST * HOUR_MILLISECONDS, now_ms)), start_deribit, now_ms)
        write(OUTPUT_FOLDER / f"deribit_{currency}_1h.csv.gz", rows)
        logger.info("Deribit %s: %d hourly candles, %d hours missing", currency, len(rows), missing_hours(rows))
        rows = collect(lambda cursor: binance_page(f"{currency}USDT", cursor), start_binance, now_ms, BINANCE_BARS_PER_REQUEST * HOUR_MILLISECONDS)
        write(OUTPUT_FOLDER / f"binance_{currency}_1h.csv.gz", rows)
        logger.info("Binance %s: %d hourly candles, %d hours missing", currency, len(rows), missing_hours(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
