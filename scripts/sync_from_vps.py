"""
VPS → Local Sync Script

Opens an SSH tunnel to the VPS and pulls all new rows from each
collection table into the local PostgreSQL database.

Usage:
    python scripts/sync_from_vps.py

Runs on Windows local PC. Requires:
- SSH config with 'option-server' alias (C:\\Users\\Nick\\.ssh\\config)
- Local PostgreSQL on port 5433 (postgres user)
- VPS PostgreSQL on port 5432 (nick user, accessed via tunnel on port 5434)
"""

import os
import sys
import time
import logging
import subprocess
from datetime import datetime, timedelta

import psycopg2
from psycopg2.extras import Json, execute_values
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(dotenv_path=Path(__file__).parents[1] / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# Connection settings
# ─────────────────────────────────────────────
LOCAL_CONN = {
    "host": "localhost",
    "port": 5433,
    "database": "option_trading",
    "user": "postgres",
    "password": os.getenv("DB_PASSWORD"),
}

VPS_TUNNEL_PORT = 5434  # Local port forwarded to VPS:5432
VPS_TUNNEL_CONN = {
    "host": "localhost",
    "port": VPS_TUNNEL_PORT,
    "database": "option_trading",
    "user": "nick",
    "password": os.getenv("DB_PASSWORD"),
    "connect_timeout": 15,                # seconds; a connect that hangs fails instead of waiting forever
    "options": "-c statement_timeout=300000",  # one page read may take 5 minutes at most
}

FETCH_BATCH_SIZE = 50_000    # Rows read from the VPS per batch (bounds memory use)
LOG_EVERY_BATCHES = 10       # Progress line every 10 committed batches (500k rows)
MAX_WATERMARK_GROUP_ROWS = 1_000_000  # Safety cap for rows sharing one watermark value
SSH_HOST = "option-server"   # Matches C:\Users\Nick\.ssh\config
TUNNEL_WAIT_SEC = 3          # Seconds to wait for tunnel to establish

# ─────────────────────────────────────────────
# Table sync configuration
#
# watermark_col  : column used to find "what's new" (timestamp/bigint)
# watermark_type : "timestamp" or "bigint" (affects comparison query)
# conflict_target: ON CONFLICT clause suffix, or None for plain INSERT
# upsert_key     : optional. For tables whose rows are UPDATED on the VPS after
#                  insertion: the unique key columns. The whole table is re-read
#                  each sync and local rows that differ from the VPS are updated.
#                  conflict_target is not used for these tables.
# lookback_hours : optional, upsert tables only. Re-read only the last N hours before
#                  the newest local watermark instead of the whole table. Use it when
#                  rows are only ever changed shortly after insertion. Timestamp
#                  watermarks only.
# Every table the collector rewrites on the VPS (ON CONFLICT ... DO UPDATE) needs upsert_key: with
# DO NOTHING the local copy keeps the first version for ever (found 2026-11-25: daily candles and
# on-chain rows copied mid-hour stayed stale). A rewrite older than the lookback (a backfill script run
# on the VPS) is not picked up: sync such a table once without lookback_hours. That full re-read makes
# every differing local row equal to the VPS, so FIRST check that no repair was made only locally (a
# backfill script run on this PC): it would be undone.
# optional       : optional, default False. True only for a table whose migration may
#                  not be applied on the VPS yet: missing there, it is SKIPPED (logged).
#                  Any other table missing on the VPS is an error (a schema fault).
# ─────────────────────────────────────────────
SYNC_TABLES = [
    {
        "name": "historical_trades",
        "watermark_col": "captured_at",
        "watermark_type": "timestamp",
        "conflict_target": "(trade_id, trade_timestamp) DO NOTHING",
    },
    {
        "name": "snapshots",
        "watermark_col": "captured_at",
        "watermark_type": "timestamp",
        "conflict_target": "(captured_at, instrument_name) DO NOTHING",     # migration 035 must be applied locally
    },
    {
        "name": "hourly_snapshots",
        "watermark_col": "snapshot_hour",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["instrument_name", "snapshot_hour"],
        "lookback_hours": 168,  # the collector fills a missing hour up to 7 days later; manual re-aggregation rewrites hours
    },
    {
        "name": "onchain_analysis_snapshots",
        "watermark_col": "snapshot_hour",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["snapshot_hour", "currency", "expiration"],
        "lookback_hours": 24,  # the hour's second collector run overwrites it
    },
    {
        # institutional_metrics_spec.md section 6 / infra_spec.md section 2
        # -- task C7 review fix, Important #3. The daemon writes this table
        # on the VPS only (ProspectiveCollector._persist_delta_flow); the
        # GUI and report read from the LOCAL DB. Without a sync entry here,
        # local queries return empty indefinitely -- never "until 24h of
        # daemon runs accumulate" as originally (incorrectly) characterized
        # in task-C7-report.md, but "forever," because the data never
        # reaches the machine that renders the report.
        "name": "flow_delta_hourly",
        "watermark_col": "snapshot_hour",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["snapshot_hour", "currency", "expiration"],
        "lookback_hours": 24,  # late trades refresh the hour in place
    },
    {
        "name": "funding_rate_history",
        "watermark_col": "date",
        "watermark_type": "timestamp",
        "conflict_target": "(instrument_name, timestamp) DO NOTHING",
    },
    {
        "name": "ohlcv_history",
        "watermark_col": "date",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["instrument_name", "timestamp"],
        "lookback_hours": 72,  # a day's candle changes until the day ends (the collector re-reads 2 days)
    },
    {
        "name": "onchain_volatility_snapshots",
        "watermark_col": "reconstructed_at",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["snapshot_hour", "currency", "expiration"],
        "lookback_hours": 24,  # recomputed in place; reconstructed_at keeps its first value
    },
    {
        # The VPS rewrites open_interest/mark_iv/underlying_price in place when the
        # same (date, hour) is analysed again (ON CONFLICT ... DO UPDATE), and an
        # update does not change created_at, so a watermark would never see it.
        "name": "daily_oi_snapshots",
        "watermark_col": "created_at",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["snapshot_date", "snapshot_hour_utc", "currency", "expiration", "strike", "option_type"],
        "lookback_hours": 6,  # rewritten only while the same (date, hour) is re-analysed
    },
    {
        # Our own Deribit account (read-only collector). Hourly snapshots, fills and
        # settlements are never changed after they are stored.
        "name": "account_snapshots",
        "watermark_col": "snapshot_hour",
        "watermark_type": "timestamp",
        "conflict_target": "(currency, snapshot_hour) DO NOTHING",
    },
    {
        "name": "position_snapshots",
        "watermark_col": "snapshot_hour",
        "watermark_type": "timestamp",
        "conflict_target": "(snapshot_hour, instrument_name) DO NOTHING",
    },
    {
        "name": "user_trades",
        "watermark_col": "trade_time",
        "watermark_type": "timestamp",
        "conflict_target": "(trade_id) DO NOTHING",
    },
    {
        "name": "settlements",
        "watermark_col": "settled_at",
        "watermark_type": "timestamp",
        "conflict_target": "(currency, settled_at, type, instrument_name) DO NOTHING",
    },
    {
        # An order changes while it is open (fills, cancel), so it is re-read and updated.
        "name": "orders",
        "watermark_col": "last_update_at",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["order_id"],
    },
    {
        # One row per listed dated future per hour (history accumulates from the first
        # capture: Deribit does not serve expired futures). Never updated afterwards.
        "name": "futures_basis",
        "watermark_col": "timestamp",
        "watermark_type": "timestamp",
        "conflict_target": "(futures_instrument, timestamp) DO NOTHING",
    },
    {
        # MenthorQ-style level monitor (migration 031). A computed row (one with levels)
        # is never changed; a NOT-computed row (call_resistance, put_support, hvl and
        # total_net_gex all NULL) is replaced on the VPS by a computed one with a new
        # computed_at, so the watermark sees it and the same rule replaces it here. The
        # condition is the repository's (has_levels_sql_condition in level_record.py;
        # a test keeps the two equal).
        "name": "menthorq_level_snapshots",
        "optional": True,   # migration 031 is applied on the VPS only when the monitor is deployed
        "watermark_col": "computed_at",
        "watermark_type": "timestamp",
        "conflict_target": (
            "(currency, mode, expiry_universe, gamma_underlying, as_of_utc) DO UPDATE SET "
            "computed_at = EXCLUDED.computed_at, spot = EXCLUDED.spot, "
            "spot_time_utc = EXCLUDED.spot_time_utc, "
            "snapshot_captured_at_utc = EXCLUDED.snapshot_captured_at_utc, "
            "open_interest_captured_at_utc = EXCLUDED.open_interest_captured_at_utc, "
            "call_resistance = EXCLUDED.call_resistance, put_support = EXCLUDED.put_support, "
            "hvl = EXCLUDED.hvl, total_net_gex = EXCLUDED.total_net_gex, "
            "gamma_regime = EXCLUDED.gamma_regime, expirations = EXCLUDED.expirations, "
            "panel_levels = EXCLUDED.panel_levels, iv_source_counts = EXCLUDED.iv_source_counts, "
            "not_computed_reasons = EXCLUDED.not_computed_reasons "
            "WHERE NOT (menthorq_level_snapshots.call_resistance IS NOT NULL "
            "OR menthorq_level_snapshots.put_support IS NOT NULL "
            "OR menthorq_level_snapshots.hvl IS NOT NULL "
            "OR menthorq_level_snapshots.total_net_gex IS NOT NULL) "
            "AND (EXCLUDED.call_resistance IS NOT NULL OR EXCLUDED.put_support IS NOT NULL "
            "OR EXCLUDED.hvl IS NOT NULL OR EXCLUDED.total_net_gex IS NOT NULL)"
        ),
    },
    {
        # Hourly taker buy/sell volume of the Binance perpetuals (migration 033). A closed
        # hour is never changed, so rows are only added.
        "name": "taker_flow_hourly",
        "optional": True,   # migration 033 is applied on the VPS only when taker flow is deployed
        "watermark_col": "collected_at",
        "watermark_type": "timestamp",
        "conflict_target": "(symbol, hour_utc) DO NOTHING",
    },
    {
        # Hourly DVOL candle closes. The daemon re-checks the last 48 hours every
        # cycle and corrects values that were captured while a candle was forming,
        # so only the last 72 hours are re-read (older history never changes, and
        # a repaired local history must not be overwritten by an unrepaired VPS).
        "name": "dvol_history",
        "watermark_col": "timestamp",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["asset", "timestamp"],
        "lookback_hours": 72,
    },
    {
        # Recomputed in place within the same hour (ON CONFLICT ... DO UPDATE).
        "name": "volatility_skew_history",
        "watermark_col": "snapshot_hour",
        "watermark_type": "timestamp",
        "conflict_target": None,
        "upsert_key": ["snapshot_hour", "currency", "expiration"],
        "lookback_hours": 6,  # recomputed only within its own hour
    },
]


# Status message prefix of a table marked "optional" that does not exist on the VPS
# (its migration has not been applied there yet).
SKIPPED_PREFIX = "SKIPPED: "


def get_columns(cur, table_name: str) -> list[str]:
    """Get all columns for a table, excluding 'id' (auto-generated locally)."""
    cur.execute("""
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
        ORDER BY ordinal_position
    """, (table_name,))
    return [row[0] for row in cur.fetchall() if row[0] != "id"]


def get_json_columns(cursor, table_name: str) -> set[str]:
    """Names of the table's json and jsonb columns.

    psycopg2 reads those columns as Python dict/list/str/int/float/bool, and writing
    them back needs psycopg2.extras.Json (a dict cannot be adapted, a list would become
    an array, a str or number would not be JSON).
    Real array columns (text[] etc.) report data_type 'ARRAY' and are not included.
    """
    cursor.execute("""
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s AND data_type IN ('json', 'jsonb')
    """, (table_name,))
    return {row[0] for row in cursor.fetchall()}


def wrap_json_values(rows: list, columns: list, json_columns: set[str]) -> list:
    """Return the rows with every non-None value of a json/jsonb column wrapped in Json.

    Objects, arrays and scalars alike: psycopg2 reads a JSON string, number or bool
    as a Python str/int/float/bool, and sent back unwrapped Postgres rejects it.
    None stays None (NULL; a JSON null is also read as None, so it arrives as NULL);
    other columns, including real array columns, are left untouched.
    """
    json_indexes = [index for index, column in enumerate(columns) if column in json_columns]
    if not json_indexes:
        return rows
    wrapped_rows = []
    for row in rows:
        values = list(row)
        for index in json_indexes:
            if values[index] is not None:
                values[index] = Json(values[index])
        wrapped_rows.append(tuple(values))
    return wrapped_rows


def get_local_watermark(cur, table: dict):
    """Get the max watermark value on the local DB (None if table is empty)."""
    col = table["watermark_col"]
    cur.execute(f"SELECT MAX({col}) FROM {table['name']}")
    result = cur.fetchone()[0]
    return result


def _best_effort(action) -> None:
    """Run a cleanup step. A broken connection must not mask the original error."""
    try:
        action()
    except psycopg2.Error as error:
        logger.warning(f"Cleanup step failed (ignored so the original error is kept): {error}")


def _fetch_rows(vps_conn, query: str, params: tuple) -> list:
    """Run one short read on the VPS and return all its rows."""
    try:
        with vps_conn.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()
        vps_conn.commit()  # no-op in autocommit mode; otherwise ends the read transaction
        return rows
    except Exception:
        _best_effort(vps_conn.rollback)  # never leave an aborted transaction behind
        raise


def iter_new_row_batches(vps_conn, table: dict, columns: list, local_max, batch_size: int):
    """
    Yield lists of rows from the VPS newer than local_max, in watermark order.

    The VPS is read in short pages (ORDER BY watermark LIMIT n), one query each,
    so no long transaction is held open on the production database and memory
    use stays bounded (a 16M-row table would need ~19 GB with fetchall()).

    Rows that share a watermark value (e.g. every row of one capture) are never
    split across batches: the last, possibly unfinished, group of a full page is
    dropped and re-read at the start of the next page, and a group bigger than a
    whole page is read in one go. Every batch therefore ends on a complete
    group, so committing batch by batch and resuming from the local MAX()
    watermark neither skips nor duplicates rows.

    The VPS connection is expected to be in autocommit mode (both callers set it).

    Assumptions (checked against the VPS on 2026-10-11):
      * the large incremental tables have an index starting with their watermark
        column, so each page is an index range scan. Upsert tables are re-read in
        full and some have no such index (scan histories, daily_oi_snapshots,
        volatility_skew_history: <100k rows each at the time of writing), so each
        page costs a scan; revisit if they grow into the millions;
      * a single watermark value holds few rows (largest recent group: 960); a group
        that fills a whole page is read in one go, capped at
        MAX_WATERMARK_GROUP_ROWS (the sync stops with an error above that);
      * no table has NULL watermarks; such rows are never synced.
    Like every watermark sync, rows written late with an older watermark, or into
    a group that is still being written when it is copied, are not picked up.
    """
    col_list = ", ".join(columns)
    watermark_col = table["watermark_col"]
    watermark_index = columns.index(watermark_col)
    select = f"SELECT {col_list} FROM {table['name']}"

    last_seen = local_max
    while True:
        if last_seen is None:
            query = f"{select} WHERE {watermark_col} IS NOT NULL ORDER BY {watermark_col} LIMIT %s"
            params = (batch_size,)
        else:
            query = f"{select} WHERE {watermark_col} > %s ORDER BY {watermark_col} LIMIT %s"
            params = (last_seen, batch_size)
        page = _fetch_rows(vps_conn, query, params)

        if not page:
            return
        if len(page) < batch_size:
            yield page  # last page: nothing follows, so every group in it is complete
            return

        newest = page[-1][watermark_index]
        complete = [row for row in page if row[watermark_index] < newest]
        if complete:
            last_seen = complete[-1][watermark_index]
        else:
            # One watermark value fills the whole page: read that group in full.
            complete = _fetch_rows(
                vps_conn,
                f"{select} WHERE {watermark_col} = %s LIMIT %s",
                (newest, MAX_WATERMARK_GROUP_ROWS + 1),
            )
            if len(complete) > MAX_WATERMARK_GROUP_ROWS:
                raise RuntimeError(
                    f"{table['name']}: more than {MAX_WATERMARK_GROUP_ROWS:,} rows share "
                    f"{watermark_col} = {newest}; refusing to load them into memory at once"
                )
            last_seen = newest
        yield complete


def insert_rows(local_cur, table: dict, columns: list, rows: list) -> int:
    """Insert rows into local DB. Returns the number of rows actually inserted
    (rows skipped by ON CONFLICT DO NOTHING are not counted)."""
    if not rows:
        return 0

    col_list = ", ".join(columns)

    if table["conflict_target"]:
        sql = f"INSERT INTO {table['name']} ({col_list}) VALUES %s ON CONFLICT {table['conflict_target']} RETURNING 1"
    else:
        sql = f"INSERT INTO {table['name']} ({col_list}) VALUES %s RETURNING 1"

    inserted = execute_values(local_cur, sql, rows, fetch=True)
    return len(inserted)


def upsert_rows(local_cur, table: dict, columns: list, rows: list) -> int:
    """Insert new rows and update local rows that differ from the VPS.
    Returns the number of rows inserted or changed (unchanged rows are not counted)."""
    if not rows:
        return 0

    key = table["upsert_key"]
    value_columns = [column for column in columns if column not in key]
    if not value_columns:
        raise ValueError(f"{table['name']}: upsert_key covers every column, there is nothing to update")
    col_list = ", ".join(columns)
    assignments = ", ".join(f"{column} = EXCLUDED.{column}" for column in value_columns)
    local_values = ", ".join(f"t.{column}" for column in value_columns)
    vps_values = ", ".join(f"EXCLUDED.{column}" for column in value_columns)

    sql = (
        f"INSERT INTO {table['name']} AS t ({col_list}) VALUES %s "
        f"ON CONFLICT ({', '.join(key)}) DO UPDATE SET {assignments} "
        f"WHERE ({local_values}) IS DISTINCT FROM ({vps_values}) RETURNING 1"
    )
    changed = execute_values(local_cur, sql, rows, fetch=True)
    return len(changed)


def sync_table(vps_conn, local_conn, table: dict) -> tuple[int, str]:
    """
    Sync one table from VPS to local.
    Returns (rows_synced, status_message).

    Incremental tables: the VPS is read in batches that never split a group of
    rows sharing a watermark value, and each batch is committed locally as soon
    as it is inserted. An interrupted run leaves a gap-free prefix and the next
    run resumes after it.

    Tables with an "upsert_key" (rows are updated on the VPS after insertion):
    the whole table (or, with "lookback_hours", the last N hours before the newest
    local watermark) is re-read every run, in the same batches, and only rows that
    differ from the local copy are written. Nothing is resumed; each run starts
    from the beginning of that range. The local database is a read-only mirror: rows
    deleted on the VPS are not removed locally.

    A table that does not exist on the VPS is skipped only when it is marked "optional"
    in SYNC_TABLES: nothing is read or written, and the returned message starts with
    SKIPPED_PREFIX so the caller can log it. Any other missing table is an error (-1).
    """
    vps_cur = None
    local_cur = None
    fetched = 0
    inserted = 0
    try:
        vps_cur = vps_conn.cursor()
        local_cur = local_conn.cursor()

        # Get columns from VPS (source of truth — avoids local schema drift)
        columns = get_columns(vps_cur, table["name"])
        vps_cur.close()  # nothing may stay open on the VPS connection while paging
        if not columns:
            if not table.get("optional", False):
                logger.error(f"Table {table['name']} not found on the VPS (schema fault: it is "
                             f"not marked optional)")
                return -1, "ERROR: table not found on the VPS (not marked optional: check the VPS schema)"
            logger.warning(f"Optional table {table['name']} not found on the VPS: skipped "
                           f"(apply its migration on the VPS to sync it)")
            return 0, (f"{SKIPPED_PREFIX}table not found on the VPS "
                       f"(apply its migration there to sync it)")

        # Tables whose rows change after insertion are re-read in full and upserted;
        # all others are read incrementally from the local watermark.
        is_upsert_table = bool(table.get("upsert_key"))
        if is_upsert_table:
            local_max = None
            lookback_hours = table.get("lookback_hours")
            if lookback_hours:
                newest_local = get_local_watermark(local_cur, table)
                if newest_local is not None:
                    local_max = newest_local - timedelta(hours=lookback_hours)
            write_rows = upsert_rows
        else:
            local_max = get_local_watermark(local_cur, table)
            write_rows = insert_rows
        # The local column types decide how values are written (json/jsonb need wrapping).
        json_columns = get_json_columns(local_cur, table["name"])

        # Copy rows from VPS, committing batch by batch
        batch_number = 0
        for rows in iter_new_row_batches(vps_conn, table, columns, local_max, FETCH_BATCH_SIZE):
            fetched += len(rows)
            inserted += write_rows(local_cur, table, columns, wrap_json_values(rows, columns, json_columns))
            local_conn.commit()
            batch_number += 1
            if batch_number % LOG_EVERY_BATCHES == 0:
                logger.info(f"      {table['name']}: {inserted:,} rows committed")

        if fetched == 0:
            # End the read-only transaction opened by the watermark query.
            local_conn.rollback()
            return 0, "up to date"

        if is_upsert_table:
            if inserted == 0:
                return 0, f"up to date ({fetched:,} rows checked)"
            return inserted, f"{inserted:,} new or updated ({fetched:,} rows checked)"

        already_present = fetched - inserted
        note = f" ({already_present:,} already present)" if already_present else ""
        return inserted, f"+{inserted} rows{note}"

    except Exception as e:
        logger.exception(f"Sync of {table['name']} failed")
        _best_effort(local_conn.rollback)
        resume_hint = ""
        if inserted:
            next_run = "run it again: an upsert table is re-read, it does not resume" if table.get("upsert_key") else "the next run resumes after them"
            resume_hint = f" ({inserted:,} rows already committed; {next_run})"
        return -1, f"ERROR: {e}{resume_hint}"

    finally:
        for cursor in (vps_cur, local_cur):
            if cursor is not None:
                _best_effort(cursor.close)


def _pull_health_json():
    """Copy vps_health.json from VPS to local logs/ directory."""
    try:
        local_logs = Path(__file__).parents[1] / "logs"
        local_logs.mkdir(exist_ok=True)
        result = subprocess.run(
            ["ssh", SSH_HOST, "cat /home/nick/option_trading/logs/vps_health.json"],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0 and result.stdout.strip():
            (local_logs / "vps_health.json").write_text(result.stdout)
            logger.info("  [OK ] vps_health.json                      pulled")
        else:
            logger.warning("  [WARN] vps_health.json not found on VPS yet")
    except Exception as e:
        logger.warning(f"  [WARN] Could not pull vps_health.json: {e}")


def open_ssh_tunnel() -> subprocess.Popen:
    """Open SSH tunnel: local 5434 → VPS 5432."""
    logger.info(f"Opening SSH tunnel: localhost:{VPS_TUNNEL_PORT} → {SSH_HOST}:5432 ...")
    proc = subprocess.Popen(
        ["ssh", "-L", f"{VPS_TUNNEL_PORT}:localhost:5432", "-N",
         "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
         # Exit when the local port is taken (e.g. by another sync's tunnel) instead of running
         # without the forward while the connection silently uses the other tunnel.
         "-o", "ExitOnForwardFailure=yes",
         # A stalled link closes the tunnel after ~45 s, so the database connection fails
         # with an error instead of waiting forever.
         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
         SSH_HOST],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    time.sleep(TUNNEL_WAIT_SEC)

    if proc.poll() is not None:
        raise RuntimeError(f"SSH tunnel failed to start (exit code {proc.returncode})")

    logger.info(f"Tunnel established (pid {proc.pid})")
    return proc


def run():
    start = datetime.now()
    logger.info("=" * 60)
    logger.info(f"VPS SYNC STARTED — {start.strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    tunnel = None
    vps_conn = None
    local_conn = None

    try:
        # 1. Open tunnel
        tunnel = open_ssh_tunnel()

        # 2. Connect to VPS via tunnel
        logger.info("Connecting to VPS database via tunnel...")
        vps_conn = psycopg2.connect(**VPS_TUNNEL_CONN)
        vps_conn.autocommit = True

        # 3. Connect to local DB
        logger.info("Connecting to local database...")
        local_conn = psycopg2.connect(**LOCAL_CONN)

        # 4. Sync each table
        logger.info(f"\nSyncing {len(SYNC_TABLES)} tables...")
        logger.info("-" * 60)

        total_rows = 0
        errors = []
        skipped = []

        for table in SYNC_TABLES:
            count, msg = sync_table(vps_conn, local_conn, table)
            was_skipped = msg.startswith(SKIPPED_PREFIX)
            status = "SKIP" if was_skipped else ("OK " if count >= 0 else "ERR")
            logger.info(f"  [{status}] {table['name']:<35} {msg}")
            if count > 0:
                total_rows += count
            if was_skipped:
                skipped.append(table["name"])
            elif count < 0:
                errors.append(f"{table['name']}: {msg}")
            if vps_conn.closed in (1, 2):  # psycopg2: 0 open, 1 closed, 2 broken
                raise RuntimeError(f"VPS connection lost while syncing {table['name']}; remaining tables not tried")

        # 5. Pull VPS health JSON
        _pull_health_json()

        # 6. Summary
        duration = (datetime.now() - start).total_seconds()
        logger.info("-" * 60)
        logger.info(f"\nSYNC COMPLETE in {duration:.1f}s")
        logger.info(f"  Total rows synced: {total_rows:,}")
        logger.info(f"  Tables synced: {len(SYNC_TABLES) - len(skipped)}")
        if skipped:
            logger.warning(f"  Optional tables SKIPPED (not on the VPS): {', '.join(skipped)}")

        if errors:
            logger.error(f"\nERRORS ({len(errors)}):")
            for err in errors:
                logger.error(f"  - {err}")
        else:
            logger.info("  All tables synced successfully.")

        logger.info("=" * 60)
        return len(errors) == 0

    except Exception as e:
        logger.error(f"Sync failed: {e}")
        return False

    finally:
        if vps_conn:
            vps_conn.close()
        if local_conn:
            local_conn.close()
        if tunnel:
            tunnel.terminate()
            logger.info("SSH tunnel closed.")


if __name__ == "__main__":
    success = run()
    sys.exit(0 if success else 1)
