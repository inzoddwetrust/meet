"""The schema of meet: the migration cycle, the model against the migration,
no data of a person (DM-174)."""

import asyncio
import re
from datetime import UTC, datetime, timedelta

from alembic import command
from sqlalchemy import text

from app.database import make_engine, script_head
from app.models import Base
from app.store import MeetingParams, create_meeting
from tests.conftest import alembic_config, execute, query_scalar

TABLES = "alembic_version,events,meetings,participants,rooms"
MODEL_SCHEMA = "model_check"

# Forms of a column that would hold something about a person, not a fact.
PERSON = re.compile(r"name|display|email|mail|phone|nick|avatar|birth|address")


def _tables(url: str) -> object:
    return query_scalar(
        url,
        "SELECT string_agg(tablename, ',' ORDER BY tablename) FROM pg_tables"
        " WHERE schemaname = 'public'",
    )


def _with_a_meeting(url: str) -> None:
    async def run() -> None:
        engine = make_engine(url)
        try:
            params = MeetingParams(
                max_participants=2, closes_at=datetime.now(UTC) + timedelta(days=3)
            )
            meeting, created = await create_meeting(
                engine, "alpha", params, creation_key="k1"
            )
            assert created and meeting.closed_at is None
        finally:
            await engine.dispose()

    asyncio.run(run())


def _open_term_index(url: str) -> object:
    return query_scalar(
        url,
        "SELECT indexdef FROM pg_indexes"
        " WHERE indexname = 'meetings_open_closes_at_idx'",
    )


def _version(url: str) -> object:
    return query_scalar(url, "SELECT version_num FROM alembic_version")


def test_the_migration_cycle_on_an_empty_database(clean_db: str) -> None:
    """Changed by DM-215: the last revision is 0003, the index of open
    meetings by term, so ``downgrade -1`` takes off the index alone; the
    tables of 0002 go with ``downgrade 0001``, checked after it."""
    command.upgrade(alembic_config(), "head")
    assert _tables(clean_db) == TABLES
    assert "WHERE (closed_at IS NULL)" in str(_open_term_index(clean_db))
    command.downgrade(alembic_config(), "-1")
    assert _version(clean_db) == "0002"
    assert _tables(clean_db) == TABLES
    assert _open_term_index(clean_db) is None
    command.upgrade(alembic_config(), "head")
    assert _version(clean_db) == script_head()
    assert _open_term_index(clean_db) is not None
    command.downgrade(alembic_config(), "0001")
    assert _tables(clean_db) == "alembic_version"
    command.upgrade(alembic_config(), "head")
    assert _tables(clean_db) == TABLES


def test_the_migration_cycle_on_a_database_with_data(clean_db: str) -> None:
    """Changed by DM-215: ``downgrade -1`` takes off the index of 0003 and
    keeps the data; ``downgrade 0001`` takes off the tables, as before."""
    command.upgrade(alembic_config(), "head")
    _with_a_meeting(clean_db)
    assert query_scalar(clean_db, "SELECT count(*) FROM meetings") == 1
    assert query_scalar(clean_db, "SELECT count(*) FROM rooms") == 1
    command.downgrade(alembic_config(), "-1")
    assert _open_term_index(clean_db) is None
    assert query_scalar(clean_db, "SELECT count(*) FROM meetings") == 1
    command.upgrade(alembic_config(), "head")
    assert _open_term_index(clean_db) is not None
    assert query_scalar(clean_db, "SELECT count(*) FROM meetings") == 1
    command.downgrade(alembic_config(), "0001")
    assert _tables(clean_db) == "alembic_version"
    command.upgrade(alembic_config(), "head")
    assert query_scalar(clean_db, "SELECT count(*) FROM meetings") == 0
    _with_a_meeting(clean_db)
    assert query_scalar(clean_db, "SELECT count(*) FROM meetings") == 1


CATALOG = """
SELECT string_agg(item, E'\\n' ORDER BY item) FROM (
  SELECT 'column ' || table_name || '.' || column_name || ' ' || data_type
         || ' ' || udt_name || ' null=' || is_nullable
         || ' default=' || coalesce(column_default, '-')
         || ' identity=' || is_identity AS item
  FROM information_schema.columns WHERE table_schema = :schema
    AND table_name <> 'alembic_version'
  UNION ALL
  SELECT 'constraint ' || cl.relname || '.' || co.conname || ' '
         || pg_get_constraintdef(co.oid)
  FROM pg_constraint co JOIN pg_class cl ON cl.oid = co.conrelid
  JOIN pg_namespace n ON n.oid = cl.relnamespace
  WHERE n.nspname = :schema AND cl.relname <> 'alembic_version'
  UNION ALL
  SELECT 'index ' || indexname || ' ' || indexdef
  FROM pg_indexes WHERE schemaname = :schema AND tablename <> 'alembic_version'
) AS catalog
"""


def _catalog(url: str, schema: str) -> str:
    async def run() -> str:
        engine = make_engine(url)
        try:
            async with engine.connect() as conn:
                await conn.execute(text(f"SET search_path TO {schema}"))
                found = await conn.scalar(text(CATALOG), {"schema": schema})
        finally:
            await engine.dispose()
        return str(found).replace(f"{schema}.", "")

    return asyncio.run(run())


def test_the_model_is_the_migration(migrated_db: str) -> None:
    """The tables ``Base.metadata`` creates are the tables the migrations
    make: columns, types, defaults, constraints with their definitions,
    indexes with their predicates -- read from the catalog of Postgres,
    which sees the ``CHECK`` and partial indexes alembic does not compare."""
    execute(
        migrated_db,
        f"DROP SCHEMA IF EXISTS {MODEL_SCHEMA} CASCADE",
        f"CREATE SCHEMA {MODEL_SCHEMA}",
    )

    async def create() -> None:
        engine = make_engine(migrated_db)
        try:
            async with engine.begin() as conn:
                await conn.execute(text(f"SET search_path TO {MODEL_SCHEMA}"))
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await engine.dispose()

    try:
        asyncio.run(create())
        migrated = _catalog(migrated_db, "public")
        model = _catalog(migrated_db, MODEL_SCHEMA)
    finally:
        execute(migrated_db, f"DROP SCHEMA {MODEL_SCHEMA} CASCADE")
    assert migrated.count("\n") > 40
    assert model == migrated


def test_no_column_holds_data_of_a_person(migrated_db: str) -> None:
    """par0 3 item 5: a participant is an opaque id; no name, no contact."""
    columns = str(
        query_scalar(
            migrated_db,
            "SELECT string_agg(table_name || '.' || column_name, ',')"
            " FROM information_schema.columns WHERE table_schema = 'public'"
            " AND table_name IN ('meetings', 'rooms', 'participants', 'events')",
        )
    ).split(",")
    assert "participants.participant_id" in columns
    assert len(columns) > 20
    assert [c for c in columns if PERSON.search(c.split(".")[1])] == []
