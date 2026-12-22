"""The schema and the migration runner, checked against a real Postgres."""

import asyncio
from datetime import date, datetime, timedelta

import asyncpg
import pytest

from common.config import IST, Settings
from common.db import PARTITION_DAYS_AHEAD, load_migrations, prepare_database, run_migrations

pytestmark = pytest.mark.integration

TABLES = {
    "teams",
    "api_keys",
    "models",
    "routes",
    "prompts",
    "prompt_versions",
    "prompt_labels",
    "datasets",
    "dataset_items",
    "eval_runs",
    "feedback",
    "eval_results",
    "cache_entries",
    "traces",
    "shadow_results",
}
PRIVATE_TABLES = {"api_keys", "cache_entries", "schema_migrations"}


async def add_team(db: asyncpg.Connection, name: str = "support") -> int:
    return await db.fetchval("INSERT INTO teams (name) VALUES ($1) RETURNING id", name)


async def add_prompt_version(db: asyncpg.Connection, team_id: int, name: str) -> tuple[int, int]:
    """Create a prompt with one version and return (prompt id, version id)."""
    prompt_id = await db.fetchval(
        "INSERT INTO prompts (team_id, name) VALUES ($1, $2) RETURNING id", team_id, name
    )
    version_id = await db.fetchval(
        "INSERT INTO prompt_versions (prompt_id, version, template) VALUES ($1, 1, 'Hi')"
        " RETURNING id",
        prompt_id,
    )
    return prompt_id, version_id


async def add_trace(
    db: asyncpg.Connection, trace_id: str, started_at: datetime, team_id: int | None = None
) -> None:
    """Insert the way the trace worker does: a replayed event is ignored."""
    await db.execute(
        "INSERT INTO traces (trace_id, started_at, team_id, latency_ms, status)"
        " VALUES ($1, $2, $3, 12.5, 'ok') ON CONFLICT DO NOTHING",
        trace_id,
        started_at,
        team_id,
    )


# --- Migration runner -------------------------------------------------------------------------


async def test_every_table_exists(db):
    rows = await db.fetch(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace"
        " AND relkind IN ('r', 'p') AND NOT relispartition"
    )
    assert {row["relname"] for row in rows} == TABLES | {"schema_migrations"}


async def test_second_run_applies_nothing(db):
    assert await run_migrations(db, load_migrations()) == []


async def test_services_can_all_start_at_once(empty_db_settings: Settings):
    await asyncio.gather(*[prepare_database(empty_db_settings) for _ in range(5)])

    conn = await asyncpg.connect(empty_db_settings.database_url)
    try:
        applied = await conn.fetch("SELECT name FROM schema_migrations ORDER BY name")
    finally:
        await conn.close()
    assert [row["name"] for row in applied] == [name for name, _ in load_migrations()]


async def test_broken_migration_leaves_nothing_behind(db):
    broken = [("999_broken.sql", "CREATE TABLE half_done (id int); SELECT 1 / 0;")]

    with pytest.raises(asyncpg.DivisionByZeroError):
        await run_migrations(db, broken)

    assert await db.fetchval("SELECT to_regclass('half_done')") is None
    assert not await db.fetchval(
        "SELECT EXISTS (SELECT FROM schema_migrations WHERE name = '999_broken.sql')"
    )


# --- Traces and their partitions --------------------------------------------------------------


async def test_startup_creates_partitions_for_the_coming_days(db):
    rows = await db.fetch(
        "SELECT inhrelid::regclass::text AS name FROM pg_inherits"
        " WHERE inhparent = 'traces'::regclass"
    )
    today = datetime.now(IST).date()
    days = [today + timedelta(days=ahead) for ahead in range(PARTITION_DAYS_AHEAD + 1)]
    assert {row["name"] for row in rows} == {f"traces_{day:%Y%m%d}" for day in days}


async def test_partitions_split_at_indian_midnight(db):
    # Session settings far from India, to prove that the bounds do not depend on them.
    await db.execute("SET TIME ZONE 'America/New_York'")
    await db.execute("SET datestyle = 'SQL, DMY'")
    await db.execute("SELECT create_trace_partition($1)", date(2030, 1, 1))
    await db.execute("SELECT create_trace_partition($1)", date(2030, 1, 2))

    await add_trace(db, "before", datetime(2030, 1, 1, 23, 59, tzinfo=IST))
    await add_trace(db, "after", datetime(2030, 1, 2, 0, 1, tzinfo=IST))

    rows = await db.fetch("SELECT trace_id, tableoid::regclass::text AS partition FROM traces")
    assert {row["trace_id"]: row["partition"] for row in rows} == {
        "before": "traces_20300101",
        "after": "traces_20300102",
    }


async def test_same_partition_can_be_created_by_many_callers_at_once(db, empty_db_settings):
    async with asyncpg.create_pool(empty_db_settings.database_url, min_size=8, max_size=8) as pool:
        await asyncio.gather(
            *[pool.execute("SELECT create_trace_partition($1)", date(2030, 1, 1)) for _ in range(8)]
        )
    assert await db.fetchval("SELECT to_regclass('traces_20300101')") is not None


async def test_trace_without_a_partition_is_refused(db):
    # There is no default partition, so a missing day is a loud error and not a hidden pile of rows.
    with pytest.raises(asyncpg.CheckViolationError, match="no partition"):
        await add_trace(db, "t1", datetime(2001, 1, 1, tzinfo=IST))


async def test_replayed_trace_is_stored_once(db):
    started_at = datetime.now(IST)
    await add_trace(db, "t1", started_at)
    await add_trace(db, "t1", started_at)
    assert await db.fetchval("SELECT count(*) FROM traces") == 1


# --- Rules the schema enforces ----------------------------------------------------------------


async def test_label_cannot_point_at_another_prompts_version(db):
    team_id = await add_team(db)
    prompt_id, version_id = await add_prompt_version(db, team_id, "refund-agent")
    _, other_version_id = await add_prompt_version(db, team_id, "greeting")
    add_label = "INSERT INTO prompt_labels (prompt_id, label, version_id) VALUES ($1, $2, $3)"

    await db.execute(add_label, prompt_id, "production", version_id)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await db.execute(add_label, prompt_id, "staging", other_version_id)


async def test_deleting_a_team_keeps_only_its_traces(db):
    team_id = await add_team(db)
    prompt_id, _ = await add_prompt_version(db, team_id, "refund-agent")
    await db.execute(
        "INSERT INTO api_keys (team_id, key_hash, prefix, rpm) VALUES ($1, 'hash', 'tmt_ab', 60)",
        team_id,
    )
    # A vector parameter is sent as its text form: "[0.1, 0.1, ...]".
    await db.execute(
        "INSERT INTO cache_entries (team_id, exact_hash, context_hash, entity_sig, embedding,"
        " response, prompt_id, expires_at)"
        " VALUES ($1, 'e', 'c', '', $2, '{}', $3, now() + interval '1 hour')",
        team_id,
        str([0.1] * 384),
        prompt_id,
    )
    await add_trace(db, "t1", datetime.now(IST), team_id)

    await db.execute("DELETE FROM teams WHERE id = $1", team_id)

    for table in ("api_keys", "cache_entries", "prompts", "prompt_versions"):
        assert await db.fetchval(f"SELECT count(*) FROM {table}") == 0, table
    assert await db.fetchval("SELECT team_id FROM traces") == team_id


# --- Read-only role ---------------------------------------------------------------------------


async def test_readonly_role_reads_traces_but_not_secrets(db):
    await add_trace(db, "t1", datetime.now(IST))
    # SET ROLE applies the role's grants without needing its password.
    await db.execute("SET ROLE tomato_readonly")

    assert await db.fetchval("SELECT count(*) FROM traces") == 1
    for table in TABLES - PRIVATE_TABLES:
        await db.execute(f"SELECT * FROM {table}")
    for table in PRIVATE_TABLES:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await db.execute(f"SELECT * FROM {table}")


async def test_readonly_role_cannot_write(db):
    # SET ROLE skips the role's own settings, so check the login default separately.
    config = await db.fetchval("SELECT rolconfig FROM pg_roles WHERE rolname = 'tomato_readonly'")
    assert "default_transaction_read_only=on" in config

    # The transaction here is writable, so these errors come from the missing grants alone.
    await db.execute("SET ROLE tomato_readonly")
    for statement in (
        "INSERT INTO teams (name) VALUES ('intruder')",
        "UPDATE teams SET budget_inr_month = NULL",
        "DELETE FROM traces",
        "SELECT create_trace_partition('2030-01-01')",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await db.execute(statement)
