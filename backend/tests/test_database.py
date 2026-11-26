"""Migrations from a clean database."""

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.database import ALEMBIC_INI, script_head
from tests.conftest import alembic_config, query_scalar


def test_migrations_have_one_head() -> None:
    heads = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_heads()
    assert heads == [script_head()]


def test_a_clean_database_migrates_to_the_head_and_again(clean_db: str) -> None:
    """Changed by DM-173: the base revision of meet makes no table, so the
    pair of the head is that ``alembic_version`` is the only table of the
    schema -- no longer that the blank's ``app_settings`` exists.

    Changed by DM-174 (the gate's answer, item 12): revision 0002 makes the
    tables of meet, so the tables of the schema are exactly those and
    ``alembic_version`` -- no longer ``alembic_version`` alone."""
    command.upgrade(alembic_config(), "head")
    command.upgrade(alembic_config(), "head")
    assert query_scalar(clean_db, "SELECT version_num FROM alembic_version") == (
        script_head()
    )
    assert (
        query_scalar(
            clean_db,
            "SELECT string_agg(tablename, ',' ORDER BY tablename) FROM pg_tables"
            " WHERE schemaname = 'public'",
        )
        == "alembic_version,events,meetings,participants,rooms"
    )
