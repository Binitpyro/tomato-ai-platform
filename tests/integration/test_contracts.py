"""The shared code in common/ and the real tables must agree with each other."""

import dataclasses
from dataclasses import replace
from decimal import Decimal

import pytest

from common.pricing import ModelInfo, load_catalog, sync_catalog
from common.trace import TraceEvent

pytestmark = pytest.mark.integration

FAST = ModelInfo(
    id="groq/fast",
    provider="groq",
    provider_model="fast-v1",
    inr_per_1m_in=Decimal("53.1"),
    inr_per_1m_out=Decimal("71.1"),
    quality_score=0.5,
    supports_tools=True,
    supports_json=False,
    context_tokens=8192,
)
SMART = replace(
    FAST,
    id="gemini/smart",
    provider="gemini",
    provider_model="smart-v1",
    rpm_limit=15,
    rpd_limit=500,
    last_resort=True,
    supports_images=True,
)


async def test_trace_event_fields_are_the_columns_of_the_traces_table(db):
    columns = await db.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'traces'"
    )
    fields = {field.name for field in dataclasses.fields(TraceEvent)}
    assert {row["column_name"] for row in columns} == fields


async def test_catalog_survives_the_trip_through_the_database(db):
    await sync_catalog(db, [FAST, SMART])
    assert await load_catalog(db) == {FAST.id: FAST, SMART.id: SMART}


async def test_a_new_price_does_not_undo_what_evals_and_admins_set(db):
    await sync_catalog(db, [FAST, SMART])
    await db.execute("UPDATE models SET quality_score = 0.75 WHERE id = $1", FAST.id)
    await db.execute("UPDATE models SET enabled = false WHERE id = $1", SMART.id)

    await sync_catalog(db, [replace(FAST, inr_per_1m_in=Decimal("60")), SMART])

    models = await load_catalog(db)
    assert set(models) == {FAST.id}  # still switched off
    assert models[FAST.id].inr_per_1m_in == 60
    assert models[FAST.id].quality_score == 0.75


async def test_a_model_that_left_the_file_is_switched_off_not_deleted(db):
    await sync_catalog(db, [FAST, SMART])
    await sync_catalog(db, [FAST])
    assert set(await load_catalog(db)) == {FAST.id}
    # False, not None: the row is still there, so old traces can show its name.
    assert await db.fetchval("SELECT listed FROM models WHERE id = $1", SMART.id) is False


async def test_going_back_a_version_and_forward_again_loses_no_model(db):
    for version in ([FAST, SMART], [FAST], [FAST, SMART]):
        await sync_catalog(db, version)
        assert set(await load_catalog(db)) == {model.id for model in version}


async def test_a_model_can_get_a_new_id(db):
    await sync_catalog(db, [FAST])
    renamed = replace(FAST, id="groq/faster")
    await sync_catalog(db, [renamed])
    assert await load_catalog(db) == {renamed.id: renamed}
