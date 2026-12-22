"""Fixtures for tests that need a real Postgres or Redis. Every test starts with empty ones."""

import os
from collections.abc import AsyncIterator
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from common.config import Settings
from common.db import prepare_database

# The database we connect to only to create and drop the throwaway ones.
ADMIN_URL = os.environ.get("TEST_DATABASE_URL") or Settings().database_url
REDIS_URL = os.environ.get("TEST_REDIS_URL") or Settings().redis_url


async def _connect_as_admin() -> asyncpg.Connection:
    try:
        return await asyncpg.connect(ADMIN_URL, timeout=5)
    except (OSError, asyncpg.PostgresError) as error:
        # Fail, never skip: a skipped database test looks like a passing one.
        # Show only host and port, because the URL also holds a password.
        url = urlsplit(ADMIN_URL)
        pytest.fail(
            f"Postgres is not reachable at {url.hostname}:{url.port} ({error!r})."
            " Start the Compose stack or set TEST_DATABASE_URL.",
            pytrace=False,
        )


@pytest.fixture
async def empty_db_settings() -> AsyncIterator[Settings]:
    """Settings that point at a new, empty database, which is dropped after the test."""
    name = f"tomato_test_{uuid4().hex}"
    admin = await _connect_as_admin()
    try:
        await admin.execute(f"CREATE DATABASE {name}")
        try:
            # No read-only password here: the role is shared by the whole server, so setting one
            # would change the login of a development stack that runs on the same Postgres.
            yield Settings(database_url=urlsplit(ADMIN_URL)._replace(path=f"/{name}").geturl())
        finally:
            # FORCE closes connections that a failed test left open.
            await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    finally:
        await admin.close()


@pytest.fixture
async def db(empty_db_settings: Settings) -> AsyncIterator[asyncpg.Connection]:
    """A connection to a database that went through the same start-up as a real service."""
    await prepare_database(empty_db_settings)
    conn = await asyncpg.connect(empty_db_settings.database_url)
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
async def redis() -> AsyncIterator[Redis]:
    """An empty Redis: database 15 of the local one. A running stack uses database 0."""
    url = urlsplit(REDIS_URL)._replace(path="/15").geturl()
    async with Redis.from_url(url, decode_responses=True) as client:
        try:
            await client.flushdb()
        except (OSError, RedisError) as error:
            pytest.fail(
                f"Redis is not reachable at {urlsplit(url).hostname}:{urlsplit(url).port}"
                f" ({type(error).__name__}). Start the Compose stack or set TEST_REDIS_URL.",
                pytrace=False,
            )
        yield client
        await client.flushdb()
