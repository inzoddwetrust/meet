# The statements are built from the constants of this file, no outside input.
# ruff: noqa: S608
"""Every constraint and unique index of the schema refuses by its own name,
past the data layer (DM-174, FIX).

The data layer checks much of the same in Python before the database; these
tests go around it -- plain SQL -- so that a constraint that refuses nothing
is red here. Each case is a pair: its good statements pass, each of its bad
ones is refused with the constraint's name in the error. The list of cases
is the list of the catalog (``test_every_refusing_object_has_a_case``): a new
constraint without a case is red.
"""

from dataclasses import dataclass

import pytest
from sqlalchemy.exc import IntegrityError

from tests.conftest import execute, query_scalar

M1 = "11111111-1111-1111-1111-111111111111"
M2 = "22222222-2222-2222-2222-222222222222"
M3 = "33333333-3333-3333-3333-333333333333"
M4 = "44444444-4444-4444-4444-444444444444"
M5 = "55555555-5555-5555-5555-555555555555"
M6 = "66666666-6666-6666-6666-666666666666"
R1 = "a1111111-1111-1111-1111-111111111111"
R2 = "a2222222-2222-2222-2222-222222222222"
R3 = "a3333333-3333-3333-3333-333333333333"
R4 = "a4444444-4444-4444-4444-444444444444"
R5 = "a5555555-5555-5555-5555-555555555555"


def meeting(
    id_: str,
    consumer: str = "alpha",
    limit: str = "2",
    key: str = "NULL",
) -> str:
    return (
        "INSERT INTO meetings (id, consumer_id, max_participants, closes_at,"
        f" creation_key) VALUES ('{id_}', '{consumer}', {limit}, now(), {key})"
    )


def room(
    id_: str,
    meeting_id: str,
    consumer: str = "alpha",
    main: str = "false",
    host: str = "NULL",
) -> str:
    return (
        "INSERT INTO rooms (id, consumer_id, meeting_id, is_main,"
        f" host_participant_id) VALUES ('{id_}', '{consumer}', '{meeting_id}',"
        f" {main}, {host})"
    )


def participant(
    meeting_id: str, pid: str, role: str = "'host'", consumer: str = "alpha"
) -> str:
    return (
        "INSERT INTO participants (consumer_id, meeting_id, participant_id, role)"
        f" VALUES ('{consumer}', '{meeting_id}', {pid}, {role})"
    )


def event(
    meeting_id: str = M1,
    *,
    room_id: str = f"'{R1}'",
    pid: str = "'p-1'",
    kind: str = "'entered'",
    key: str = "'e1'",
    closed_by: str = "NULL",
    consumer: str = "alpha",
    id_: str | None = None,
) -> str:
    columns = "consumer_id, meeting_id, room_id, participant_id, kind, at, key"
    columns += ", closed_by"
    values = (
        f"'{consumer}', '{meeting_id}', {room_id}, {pid}, {kind}, now(), {key},"
        f" {closed_by}"
    )
    if id_ is not None:
        return (
            f"INSERT INTO events (id, {columns}) OVERRIDING SYSTEM VALUE"
            f" VALUES ({id_}, {values})"
        )
    return f"INSERT INTO events ({columns}) VALUES ({values})"


def closed(meeting_id: str, by: str = "'host'", consumer: str = "alpha") -> str:
    return event(
        meeting_id,
        room_id="NULL",
        pid="NULL",
        kind="'closed'",
        key="NULL",
        closed_by=by,
        consumer=consumer,
    )


# Two meetings of alpha, each with its main room and one participant.
SETUP = (
    meeting(M1),
    meeting(M2),
    room(R1, M1, main="true"),
    room(R2, M2, main="true"),
    participant(M1, "'p-1'"),
    participant(M2, "'p-2'", "'participant'"),
)


@dataclass(frozen=True)
class Case:
    good: tuple[str, ...]
    bad: tuple[str, ...]


CASES = {
    "meetings_pkey": Case((meeting(M3, "beta"),), (meeting(M1, "beta"),)),
    "meetings_consumer_id_check": Case(
        (meeting(M3, "b"),), (meeting(M4, ""), meeting(M5, "a" * 64))
    ),
    "meetings_creation_key_check": Case(
        (meeting(M3, key="'k'"),),
        (meeting(M4, key="''"), meeting(M5, key=f"'{'k' * 129}'")),
    ),
    "meetings_max_participants_check": Case(
        (meeting(M3, limit="1"),), (meeting(M4, limit="0"), meeting(M5, limit="-1"))
    ),
    "meetings_closed_check": Case(
        (
            f"UPDATE meetings SET closed_at = now(), closed_by = 'host'"
            f" WHERE id = '{M2}'",
        ),
        (
            f"UPDATE meetings SET closed_at = now() WHERE id = '{M1}'",
            f"UPDATE meetings SET closed_by = 'host' WHERE id = '{M1}'",
            f"UPDATE meetings SET closed_at = now(), closed_by = 'other'"
            f" WHERE id = '{M1}'",
        ),
    ),
    "meetings_consumer_id_creation_key_key": Case(
        (meeting(M3, key="'k1'"), meeting(M4, "beta", key="'k1'"), meeting(M5)),
        (meeting(M6, key="'k1'"),),
    ),
    "participants_pkey": Case(
        (participant(M1, "'p-3'"),), (participant(M1, "'p-1'", "'participant'"),)
    ),
    "participants_meeting_fkey": Case(
        (participant(M2, "'p-9'"),), (participant(M1, "'p-9'", consumer="beta"),)
    ),
    "participants_participant_id_check": Case(
        (participant(M1, "'x'"),),
        (participant(M1, "''"), participant(M1, f"'{'p' * 129}'")),
    ),
    "participants_role_check": Case(
        (participant(M1, "'p-4'", "'participant'"),),
        (participant(M1, "'p-5'", "'owner'"),),
    ),
    "rooms_pkey": Case((room(R3, M2),), (room(R1, M2),)),
    "rooms_meeting_fkey": Case((room(R3, M1),), (room(R4, M1, consumer="beta"),)),
    "rooms_host_participant_fkey": Case(
        (room(R3, M1, host="'p-1'"),), (room(R4, M1, host="'p-2'"),)
    ),
    "rooms_one_main_per_meeting": Case(
        (room(R3, M1), room(R4, M1)), (room(R5, M1, main="true"),)
    ),
    "events_pkey": Case(
        (event(),),
        (event(key="'e2'", id_="(SELECT max(id) FROM events)"),),
    ),
    "events_meeting_fkey": Case((closed(M2),), (closed(M1, consumer="beta"),)),
    "events_room_fkey": Case((event(),), (event(room_id=f"'{R2}'", key="'e2'"),)),
    "events_participant_fkey": Case((event(),), (event(pid="'p-2'", key="'e2'"),)),
    "events_meeting_id_key_key": Case(
        (event(), event(M2, room_id=f"'{R2}'", pid="'p-2'")),
        (event(kind="'left'"),),
    ),
    "events_kind_check": Case(
        (event(kind="'left'"),),
        (
            event(kind="'joined'", key="'e2'"),
            event(
                M1,
                room_id="NULL",
                pid="NULL",
                kind="'closedx'",
                key="NULL",
                closed_by="'host'",
            ),
        ),
    ),
    "events_key_check": Case(
        (event(key="'k'"),),
        (event(key="''"), event(key=f"'{'k' * 201}'")),
    ),
    "events_fields_check": Case(
        (event(), closed(M2)),
        (
            event(room_id="NULL", key="'e2'"),
            event(pid="NULL", key="'e3'"),
            event(kind="'left'", key="NULL"),
            event(key="'e4'", closed_by="'host'"),
            closed(M1, by="NULL"),
            closed(M1, by="'other'"),
            event(M1, kind="'closed'", key="NULL", closed_by="'host'"),
            event(M1, room_id="NULL", pid="NULL", kind="'closed'", closed_by="'host'"),
        ),
    ),
    "events_one_closed_per_meeting": Case(
        (closed(M1), closed(M2)), (closed(M1, "'term'"),)
    ),
}

# Unique keys that can never refuse by their own name: ``id`` alone is the
# primary key, so ``(x, id)`` is unique whenever the key is -- a duplicate is
# refused as ``*_pkey``. They exist as the targets of the composite foreign
# keys: without them the migration cannot make those keys at all.
FOREIGN_KEY_TARGETS = {
    "meetings_consumer_id_id_key": ("meetings_pkey", meeting(M1, "alpha")),
    "rooms_meeting_id_id_key": ("rooms_pkey", room(R1, M1)),
}

CATALOG = """
SELECT string_agg(name, ',' ORDER BY name) FROM (
  SELECT conname AS name FROM pg_constraint
  WHERE connamespace = 'public'::regnamespace AND contype IN ('p', 'f', 'u', 'c')
    AND conrelid::regclass::text <> 'alembic_version'
  UNION ALL
  SELECT c.relname FROM pg_index i
  JOIN pg_class c ON c.oid = i.indexrelid
  WHERE c.relnamespace = 'public'::regnamespace AND i.indisunique
    AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid
                    AND k.contype IN ('p', 'u'))
    AND i.indrelid::regclass::text <> 'alembic_version'
) AS refusing
"""


def test_every_refusing_object_has_a_case(migrated_db: str) -> None:
    """The constraints and unique indexes of the catalog are exactly the
    cases here and the foreign key targets: 25, none without its test."""
    found = str(query_scalar(migrated_db, CATALOG)).split(",")
    assert len(found) == 25
    assert sorted(found) == sorted([*CASES, *FOREIGN_KEY_TARGETS])


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_constraint_refuses_by_its_name(name: str, migrated_db: str) -> None:
    case = CASES[name]
    execute(migrated_db, *SETUP)
    for statement in case.good:
        execute(migrated_db, statement)
    assert case.bad
    for statement in case.bad:
        with pytest.raises(IntegrityError, match=f'"{name}"'):
            execute(migrated_db, statement)


@pytest.mark.parametrize("name", sorted(FOREIGN_KEY_TARGETS))
def test_a_foreign_key_target_is_refused_as_its_primary_key(
    name: str, migrated_db: str
) -> None:
    primary, duplicate = FOREIGN_KEY_TARGETS[name]
    execute(migrated_db, *SETUP)
    with pytest.raises(IntegrityError, match=f'"{primary}"'):
        execute(migrated_db, duplicate)


@pytest.mark.parametrize("name", sorted(FOREIGN_KEY_TARGETS))
def test_a_foreign_key_target_backs_a_foreign_key(name: str, migrated_db: str) -> None:
    backed = query_scalar(
        migrated_db,
        "SELECT string_agg(f.conname, ',' ORDER BY f.conname) FROM pg_constraint f"
        " JOIN pg_constraint u ON u.conindid = f.conindid AND u.contype = 'u'"
        f" WHERE f.contype = 'f' AND u.conname = '{name}'",
    )
    assert backed
    assert str(backed).split(",") == sorted(
        {
            "meetings_consumer_id_id_key": [
                "events_meeting_fkey",
                "participants_meeting_fkey",
                "rooms_meeting_fkey",
            ],
            "rooms_meeting_id_id_key": ["events_room_fkey"],
        }[name]
    )
