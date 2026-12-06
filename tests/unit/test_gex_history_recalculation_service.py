"""
The recalculation of stored GEX/DEX rows, against a throw-away database (never `option_trading`).
"""
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import pytest

from coding.core.database.config import ConnectionPool, DatabaseConfig
from coding.core.database.repository import DatabaseRepository
from coding.service.on_chain.gex_history_recalculation_service import FIRST_CORRECT_HOUR, GexHistoryRecalculationService

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
HOUR = datetime(2026, 3, 17, 8, 0, tzinfo=timezone.utc)
CUTOFF = FIRST_CORRECT_HOUR


@pytest.fixture
def repository():
    base = DatabaseConfig().get_connection_dict()
    scratch_name = f"scratch_gex_{uuid.uuid4().hex[:10]}"
    try:
        admin = psycopg2.connect(**dict(base, database="postgres"))
    except psycopg2.OperationalError as error:
        pytest.skip(f"local PostgreSQL not reachable: {error}")
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE {scratch_name}")
    try:
        scratch = dict(base, database=scratch_name)
        with psycopg2.connect(**scratch) as connection:
            with connection.cursor() as cursor:
                for name in ("000_base_schema.sql", "006_add_prospective_collection_tables.sql",
                             "008_add_onchain_analysis_snapshots.sql", "016_add_onchain_index_forward_price.sql",
                             "017_add_snapshots_mark_iv.sql"):
                    cursor.execute((MIGRATIONS / name).read_text(encoding="utf8"))
        ConnectionPool().close_all()
        scratch_repository = DatabaseRepository(config=DatabaseConfig(**scratch))
        scratch_repository._scratch = scratch
        yield scratch_repository
    finally:
        ConnectionPool().close_all()
        with admin.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS {scratch_name} WITH (FORCE)")
        admin.close()


def _execute(repository, sql, parameters=()):
    with psycopg2.connect(**repository._scratch) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, parameters)
            return cursor.fetchall() if cursor.description else None


def _stored_time(instant):
    """The tables keep naive UTC."""
    return instant.replace(tzinfo=None)


def _add_capture(repository, captured_at, call_wall_strike):
    for strike, option_type, size in ((95_000, "P", 300), (call_wall_strike, "C", 500)):
        _execute(repository, """
            INSERT INTO snapshots (captured_at, currency, instrument_name, expiration, strike, option_type,
                                   open_interest, underlying_price, mark_iv)
            VALUES (%s, 'BTC', %s, '27MAR26', %s, %s, %s, 100000, 50)
        """, (_stored_time(captured_at), f"BTC-27MAR26-{strike}-{option_type}", strike, option_type, size))


def _add_stored_row(repository, snapshot_hour, created_at):
    _execute(repository, """
        INSERT INTO onchain_analysis_snapshots (snapshot_hour, currency, expiration, total_net_gex, total_net_dex,
            call_resistance_strike, put_support_strike, hvl_level, total_call_oi, underlying_price, created_at)
        VALUES (%s, 'BTC', '27MAR26', 1, 2, 3, 4, 5, 777, 100000, %s)
    """, (_stored_time(snapshot_hour), _stored_time(created_at)))


def _stored(repository):
    return _execute(repository, """SELECT snapshot_hour, total_net_gex, call_resistance_strike, put_support_strike, total_call_oi
                                   FROM onchain_analysis_snapshots ORDER BY snapshot_hour""")


def test_a_dry_run_writes_nothing(repository):
    _add_capture(repository, HOUR.replace(minute=1), 105_000)
    _add_stored_row(repository, HOUR, HOUR.replace(minute=2))
    before = _stored(repository)

    summary = GexHistoryRecalculationService(repository).recalculate("BTC", CUTOFF, apply=False)

    assert summary.recalculated == 1
    assert _stored(repository) == before


def test_the_row_is_rebuilt_from_the_last_capture_of_its_hour(repository):
    _add_capture(repository, HOUR.replace(minute=19), 105_000)
    _add_capture(repository, HOUR.replace(minute=49), 110_000)  # overwrote the row; created_at still says :19
    _add_capture(repository, HOUR.replace(hour=9, minute=19), 120_000)  # next hour: not this row's data
    _add_stored_row(repository, HOUR, HOUR.replace(minute=19, second=1))

    GexHistoryRecalculationService(repository).recalculate("BTC", CUTOFF, apply=True)

    (_, total_net_gex, call_wall, put_wall, total_call_oi), = _stored(repository)
    assert (float(call_wall), float(put_wall)) == (110_000.0, 95_000.0)
    assert float(total_net_gex) != 1.0
    assert float(total_call_oi) == 777.0  # only the GEX/DEX columns change


def test_an_hour_without_a_capture_becomes_not_computed(repository):
    _add_capture(repository, HOUR.replace(hour=6, minute=1), 105_000)  # an earlier hour only
    _add_stored_row(repository, HOUR, HOUR.replace(minute=2))

    summary = GexHistoryRecalculationService(repository).recalculate("BTC", CUTOFF, apply=True)

    assert summary.not_computed == 1
    (_, total_net_gex, call_wall, put_wall, _), = _stored(repository)
    assert (total_net_gex, call_wall, put_wall) == (None, None, None)


def test_rows_from_the_cutoff_on_are_left_alone(repository):
    later = datetime(2026, 7, 14, 0, 0, tzinfo=timezone.utc)
    _add_capture(repository, later.replace(minute=1), 105_000)
    _add_stored_row(repository, later, later.replace(minute=2))
    before = _stored(repository)

    summary = GexHistoryRecalculationService(repository).recalculate("BTC", CUTOFF, apply=True)

    assert summary.rows == 0
    assert _stored(repository) == before


def test_an_end_that_would_reach_correct_rows_is_refused(repository):
    with pytest.raises(ValueError):
        GexHistoryRecalculationService(repository).recalculate("BTC", datetime(2026, 12, 1, tzinfo=timezone.utc), apply=True)
