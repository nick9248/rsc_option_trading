"""
Tables for the short-history search (March 2026 on, real quotes): the net return of every contract cell at every daily entry, and the item states at entry.

Cells: option type (call, put) x delta x expiry x holding time. Entry: 09:00 UTC, buy at the ask; exit: sell at the bid after the hold, or settle at the
expiry index when the contract ends first. All inputs are read from the local database and the downloaded candles; nothing is written to the database.
"""

import gzip
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from coding.core.analytics.research.entry_items import candle_items, tercile_states
from coding.core.analytics.research.entry_outcomes import (
    DAY_MILLISECONDS, net_return, prepare_chain, select_contract, settlement_value)
from coding.core.database.repository import DatabaseRepository

logger = logging.getLogger(__name__)

CANDLE_FOLDER = Path(__file__).parents[3] / "output" / "history" / "candles"
DELTAS = (0.05, 0.10, 0.15, 0.25, 0.35, 0.50)
EXPIRY_DAYS = (1, 3, 7, 14, 30, 60)
HOLD_DAYS = (1, 3, 7, 14, None)
"""None = hold to expiry."""
FIRST_ENTRY = datetime(2026, 3, 16, 9, tzinfo=timezone.utc)
HOUR_MILLISECONDS = 3_600_000
ENTRY_HOUR = 9
CURRENCIES = ("BTC", "ETH")


@dataclass
class SearchTables:
    """Everything the search needs: one row per (coin, day)."""

    entries: pd.DataFrame
    """Columns: currency, entry_ms."""
    returns: np.ndarray
    """Net return per entry and cell, shape (entries, 2 types, deltas, expiries, holds); NaN where the cell did not exist or a quote is missing."""
    expiry_ms: np.ndarray
    """Expiry of the contract chosen per entry, type, delta and expiry cell (NaN where none)."""
    states: pd.DataFrame
    """Boolean item states per entry."""


def read_candles(source: str, currency: str) -> pd.DataFrame:
    """Hourly candles indexed by the candle start in ms."""
    with gzip.open(CANDLE_FOLDER / f"{source}_{currency}_1h.csv.gz", "rt", encoding="utf-8") as handle:
        return pd.read_csv(handle).set_index("time_ms")


class ChainReader:
    """Reads the full option chain of one hour (the FIRST snapshot of each instrument in that hour, so it is as close to the hour start as stored), cached."""

    def __init__(self, repository: DatabaseRepository):
        self.repository = repository
        self.cache: Dict = {}

    def chain(self, currency: str, hour_ms: int) -> Optional[pd.DataFrame]:
        """The chain of the hour starting at hour_ms, or None when nothing was stored."""
        key = (currency, hour_ms)
        if key not in self.cache:
            start = datetime.fromtimestamp(hour_ms / 1000, timezone.utc).replace(tzinfo=None)
            connection = self.repository._get_connection()
            try:
                cursor = connection.cursor()
                cursor.execute("""select distinct on (instrument_name) instrument_name, expiration, strike, option_type, bid_price, ask_price, mark_price,
                                  underlying_price, open_interest from snapshots where currency=%s and captured_at>=%s and captured_at<%s
                                  order by instrument_name, captured_at asc""", (currency, start, start + timedelta(hours=1)))
                rows = cursor.fetchall()
            finally:
                self.repository._return_connection(connection)
            if not rows:
                self.cache[key] = None
            else:
                frame = pd.DataFrame(rows, columns=["name", "expiration", "strike", "kind", "bid", "ask", "mark", "underlying", "open_interest"])
                frame["expiry_ms"] = [int(datetime.strptime(text.title(), "%d%b%y").replace(hour=8, tzinfo=timezone.utc).timestamp() * 1000) for text in frame.expiration]
                frame["is_call"] = frame.kind == "C"
                for column in ("strike", "bid", "ask", "mark", "underlying", "open_interest"):
                    frame[column] = frame[column].astype(float)
                self.cache[key] = frame.drop(columns=["expiration", "kind"])
        return self.cache[key]


def build_outcomes(reader: ChainReader, currency: str, entry_ms: int, index_at: pd.Series, last_ms: int, counts: Optional[Dict[str, int]] = None) -> tuple:
    """Net return and expiry of every cell for one entry; also the chain-based items at entry. ``counts`` collects how many exits had no contract or no bid."""
    counts = counts if counts is not None else {"missing_contract": 0, "no_bid": 0}
    shape = (2, len(DELTAS), len(EXPIRY_DAYS))
    returns = np.full(shape + (len(HOLD_DAYS),), np.nan)
    expiries = np.full(shape, np.nan)
    chain = reader.chain(currency, entry_ms)
    if chain is None:
        return returns, expiries, {}
    chain = prepare_chain(chain, entry_ms)
    exit_chains = {}
    for hold_index, hold in enumerate(HOLD_DAYS):
        if hold is not None:
            exit_chains[hold] = reader.chain(currency, entry_ms + hold * DAY_MILLISECONDS)
    for type_index, is_call in enumerate((True, False)):
        for delta_index, delta in enumerate(DELTAS):
            for expiry_index, days in enumerate(EXPIRY_DAYS):
                label = select_contract(chain, is_call, delta, float(days))
                if label is None:
                    continue
                row = chain.loc[label]
                expiries[type_index, delta_index, expiry_index] = row.expiry_ms
                for hold_index, hold in enumerate(HOLD_DAYS):
                    exit_ms = None if hold is None else entry_ms + hold * DAY_MILLISECONDS
                    if exit_ms is None or row.expiry_ms <= exit_ms:
                        settle_at = int(row.expiry_ms) - HOUR_MILLISECONDS
                        if row.expiry_ms > last_ms or settle_at not in index_at.index:
                            continue
                        value = settlement_value(row.strike, float(index_at[settle_at]), is_call)
                        returns[type_index, delta_index, expiry_index, hold_index] = net_return(row.ask, value, True)
                    else:
                        later = exit_chains[hold]
                        if later is None:
                            continue
                        match = later[later.name == row["name"]]
                        if match.empty:
                            counts["missing_contract"] += 1                         # not listed in that hour's snapshot: unknown, not a loss
                            continue
                        bid = match.bid.iloc[0]
                        if np.isnan(bid):
                            counts["no_bid"] += 1                                   # still listed but nobody bids: it sells for nothing
                            bid = 0.0
                        returns[type_index, delta_index, expiry_index, hold_index] = net_return(row.ask, float(bid), False)
    return returns, expiries, chain_items(chain)


def chain_items(chain: pd.DataFrame) -> Dict[str, float]:
    """Items read from the option chain at entry: ATM implied volatility, term slope, skew, put/call open interest."""
    items: Dict[str, float] = {}
    usable = chain[chain.delta.notna()]

    def atm_iv(target_days: float) -> float:
        days = usable.days.groupby(usable.expiry_ms).first()
        if days.empty:
            return np.nan
        expiry = (days - target_days).abs().idxmin()
        rows = usable[usable.expiry_ms == expiry]
        return float(rows.iv.iloc[(rows.delta.abs() - 0.5).abs().argsort().iloc[:2]].mean())

    items["atm_iv_30d"] = atm_iv(30.0)
    items["term_slope_7d_30d"] = atm_iv(7.0) - items["atm_iv_30d"]
    days = usable.days.groupby(usable.expiry_ms).first()
    if not days.empty:
        rows = usable[usable.expiry_ms == (days - 30.0).abs().idxmin()]
        put = rows[~rows.is_call]
        call = rows[rows.is_call]
        if len(put) and len(call):
            items["skew_25_delta_30d"] = float(put.iv.iloc[(put.delta.abs() - 0.25).abs().argsort().iloc[0]] - call.iv.iloc[(call.delta.abs() - 0.25).abs().argsort().iloc[0]])
    near = chain[(chain.days <= 60) & (chain.days > 0)]
    calls, puts = near[near.is_call].open_interest.sum(), near[~near.is_call].open_interest.sum()
    items["put_call_open_interest"] = float(puts / calls) if calls > 0 else np.nan
    return items


def load_external_items(repository: DatabaseRepository, currency: str, entry_ms: pd.Index) -> pd.DataFrame:
    """Funding and DVOL items at each entry time (latest value known at or before it)."""
    connection = repository._get_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("select timestamp, funding_rate from funding_rate_history where instrument_name=%s order by 1", (f"{currency}-PERPETUAL",))
        funding = pd.DataFrame(cursor.fetchall(), columns=["time_ms", "funding"]).astype({"time_ms": "int64", "funding": "float64"})
        cursor.execute("select timestamp, dvol_value from dvol_history where asset=%s order by 1", (currency,))
        dvol = pd.DataFrame(cursor.fetchall(), columns=["time", "dvol"])
    finally:
        repository._return_connection(connection)
    dvol["time_ms"] = [int(moment.timestamp() * 1000) for moment in dvol.time]
    dvol = dvol[["time_ms", "dvol"]].astype({"dvol": "float64"})
    dvol["time_ms"] += HOUR_MILLISECONDS          # the bucket is not known to be closed at its stamp: use a value only one hour after it
    targets = pd.DataFrame({"time_ms": np.asarray(entry_ms, dtype="int64")})
    frame = pd.DataFrame(index=entry_ms)
    for name, source, column, tolerance in (("funding_rate", funding, "funding", DAY_MILLISECONDS), ("dvol_level", dvol, "dvol", 2 * HOUR_MILLISECONDS)):
        merged = pd.merge_asof(targets, source, on="time_ms", tolerance=tolerance)[column]
        frame[name] = merged.to_numpy()
        for label, days in (("change_1d", 1), ("change_7d", 7)):
            earlier = pd.merge_asof(pd.DataFrame({"time_ms": targets.time_ms - days * DAY_MILLISECONDS}), source, on="time_ms", tolerance=tolerance)[column]
            if name == "dvol_level" or label == "change_7d":
                frame[f"{name.split('_')[0]}_{label}"] = merged.to_numpy() - earlier.to_numpy()
    return frame


def build_tables(last_entry: Optional[datetime] = None) -> SearchTables:
    """Build the outcome and state tables for BTC and ETH (several minutes)."""
    repository = DatabaseRepository()
    reader = ChainReader(repository)
    candles = {currency: read_candles("deribit", currency) for currency in CURRENCIES}
    takers = {currency: read_candles("binance", currency) for currency in CURRENCIES}
    candle_end = min(int(frame.index[-1]) for frame in list(candles.values()) + list(takers.values())) + HOUR_MILLISECONDS
    latest = datetime.fromtimestamp(candle_end / 1000, timezone.utc).replace(hour=ENTRY_HOUR, minute=0, second=0, microsecond=0)
    if latest.timestamp() * 1000 > candle_end:
        latest -= timedelta(days=1)                       # the entry hour must be covered by closed candles
    last_entry = min(last_entry, latest) if last_entry else latest
    entry_times = pd.date_range(FIRST_ENTRY, last_entry, freq="1D")
    entry_ms = [int(moment.timestamp() * 1000) for moment in entry_times]
    last_ms = candle_end - HOUR_MILLISECONDS
    counts = {"missing_contract": 0, "no_bid": 0}
    entry_rows, return_blocks, expiry_blocks, state_blocks = [], [], [], []
    for currency in CURRENCIES:
        other = candles["ETH" if currency == "BTC" else "BTC"].close
        items = candle_items(candles[currency], other, takers[currency])
        external = load_external_items(repository, currency, items.index)
        items = items.join(external)
        items["implied_minus_realised"] = items.dvol_level - 100.0 * items.realised_volatility_30d
        chain_rows = {}
        for moment in entry_ms:
            returns, expiries, from_chain = build_outcomes(reader, currency, moment, candles[currency].close, last_ms, counts)
            entry_rows.append((currency, moment)), return_blocks.append(returns), expiry_blocks.append(expiries)
            chain_rows[moment] = from_chain
            reader.cache = {key: value for key, value in reader.cache.items() if key[1] >= moment}      # keep memory bounded
        chain_frame = pd.DataFrame.from_dict(chain_rows, orient="index")
        full = items.join(chain_frame, how="left")
        full["iv_minus_realised"] = full.atm_iv_30d - 100.0 * full.realised_volatility_30d
        states = tercile_states(full)
        state_blocks.append(states.loc[entry_ms])
        logger.info("%s: %d entries done", currency, len(entry_ms))
    logger.info("exits where the contract was missing from the later snapshot (left unknown): %d; exits with no bid (counted as a sale for nothing): %d", counts["missing_contract"], counts["no_bid"])
    return SearchTables(pd.DataFrame(entry_rows, columns=["currency", "entry_ms"]), np.stack(return_blocks), np.stack(expiry_blocks), pd.concat(state_blocks).reset_index(drop=True))


def purge_overlap(returns: np.ndarray, expiry_ms: np.ndarray, entry_ms: np.ndarray, boundary_ms: int) -> np.ndarray:
    """
    Copy of ``returns`` (entries, type, delta, expiry, hold) with every cell set to NaN whose exit lies at or after ``boundary_ms``: a training outcome must not
    depend on prices of the held-out period. Exit = entry + hold, or the contract's expiry when that comes first or the hold is to expiry.
    """
    purged = returns.copy()
    for hold_index, hold in enumerate(HOLD_DAYS):
        exit_ms = expiry_ms if hold is None else np.minimum(expiry_ms, (entry_ms + hold * DAY_MILLISECONDS)[:, None, None, None])
        purged[..., hold_index][~(exit_ms < boundary_ms)] = np.nan
    return purged
