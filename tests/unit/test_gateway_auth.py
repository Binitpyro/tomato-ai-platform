"""Who gets in."""

import asyncio
import time

import pytest
from test_gateway_fakes import AUTH, KEY, FakeDb

import gateway.auth
from common.errors import GatewayError
from gateway.auth import CACHE_S, KeyStore, hash_key


@pytest.fixture
def db():
    return FakeDb()


@pytest.fixture
def clock(monkeypatch):
    """A clock that a test moves by hand."""
    now = [1000.0]
    monkeypatch.setattr(gateway.auth.time, "monotonic", lambda: now[0])
    return now


async def refused(keys: KeyStore, authorization: str | None) -> GatewayError:
    with pytest.raises(GatewayError) as caught:
        await keys.caller(authorization)
    return caught.value


async def test_a_good_key_gives_the_key_and_its_team(db):
    caller = await KeyStore(db).caller(AUTH["authorization"])
    assert (caller.key_id, caller.team_id, caller.rpm) == (7, 3, 60)
    assert caller.routing_policy == "cheapest"
    assert caller.budget_inr_month == 50


@pytest.mark.parametrize("header", [f"bearer {KEY}", f"BEARER  {KEY} "])
async def test_case_and_spaces_do_not_matter(db, header):
    assert (await KeyStore(db).caller(header)).key_id == 7


@pytest.mark.parametrize("header", [None, "", "Bearer", "Bearer ", KEY, f"Basic {KEY}"])
async def test_a_missing_key_is_a_401_without_asking_the_database(db, header):
    error = await refused(KeyStore(db), header)
    assert (error.status, error.code) == (401, "invalid_api_key")
    assert db.lookups == 0


async def test_an_unknown_key_is_a_401_that_does_not_repeat_the_key(db):
    error = await refused(KeyStore(db), "Bearer wrong-key")
    assert (error.status, error.code) == (401, "invalid_api_key")
    assert "wrong-key" not in error.message


async def test_a_key_is_remembered_for_30_seconds(db, clock):
    keys = KeyStore(db)
    await keys.caller(AUTH["authorization"])
    clock[0] += CACHE_S - 1
    await keys.caller(AUTH["authorization"])
    assert db.lookups == 1
    clock[0] += 1
    await keys.caller(AUTH["authorization"])
    assert db.lookups == 2


async def test_a_revoked_key_stops_working_when_the_memory_runs_out(db, clock):
    keys = KeyStore(db)
    await keys.caller(AUTH["authorization"])
    db.keys.clear()
    clock[0] += CACHE_S
    assert (await refused(keys, AUTH["authorization"])).status == 401


async def test_a_new_key_works_at_once_even_if_it_was_tried_before(db):
    keys = KeyStore(db)
    row = db.keys.pop(hash_key(KEY))
    await refused(keys, AUTH["authorization"])
    db.keys[hash_key(KEY)] = row
    assert (await keys.caller(AUTH["authorization"])).key_id == 7


async def test_the_memory_does_not_grow_for_ever(db, monkeypatch):
    monkeypatch.setattr(gateway.auth, "CACHE_MAX_KEYS", 3)
    keys = KeyStore(db)
    row = db.keys[hash_key(KEY)]
    for number in range(10):
        db.keys[hash_key(f"key-{number}")] = row
        await keys.caller(f"Bearer key-{number}")
    assert len(keys._cache) <= 3


class BrokenDb(FakeDb):
    """Fails or hangs once `trouble` is set."""

    trouble: Exception | float | None = None

    async def fetchrow(self, sql: str, key_hash: str):
        if isinstance(self.trouble, Exception):
            raise self.trouble
        if self.trouble:
            # Like asyncpg with a frozen server: cancelling it does not end the wait.
            await asyncio.shield(asyncio.sleep(self.trouble))
        return await super().fetchrow(sql, key_hash)


@pytest.mark.parametrize("trouble", [ConnectionRefusedError(), 0.5])
async def test_a_known_key_works_on_while_the_database_is_away(monkeypatch, trouble):
    monkeypatch.setattr(gateway.auth, "CACHE_S", 0)
    monkeypatch.setattr(gateway.auth, "LOOKUP_TIMEOUT_S", 0.05)
    db = BrokenDb()
    keys = KeyStore(db)
    await keys.caller(AUTH["authorization"])
    db.trouble = trouble
    assert (await keys.caller(AUTH["authorization"])).key_id == 7
    started = time.perf_counter()
    with pytest.raises(OSError):  # a key we have never seen: an error, but a quick one
        await keys.caller("Bearer another-key")
    assert time.perf_counter() - started < 0.4
