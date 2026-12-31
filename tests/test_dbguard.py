import asyncio
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from polybit.db import create_pool, migrate
from polybit.economy import Economy
from tests import dbguard

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
async def spare(database_url):
    """A second, empty database on the test server."""
    admin = await asyncpg.connect(database_url)
    name = f"pb_guard_{os.getpid()}"
    await admin.execute(f"CREATE DATABASE {name}")
    yield urlunsplit(urlsplit(database_url)._replace(path=f"/{name}"))
    await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await admin.close()


async def test_real_ledger_survives_someone_running_the_tests_on_it(spare, settings):
    pool = await create_pool(spare)
    await migrate(pool)
    await Economy(pool, settings).register(101)

    # The whole thing, as a person would do it: pytest pointed at the wrong database.
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_chain.py"],
        cwd=ROOT, env={**os.environ, "PB_TEST_DATABASE_URL": spare}, capture_output=True, text=True,
    )
    assert done.returncode == 3, done.stdout
    assert "REFUSING TO RUN" in done.stdout + done.stderr
    assert "1 transactions" in done.stdout + done.stderr
    assert await pool.fetchval("SELECT COUNT(*) FROM journal") == 1  # still there
    await pool.close()


async def test_other_peoples_tables_are_refused_too(spare):
    conn = await asyncpg.connect(spare)
    await conn.execute("CREATE SCHEMA shop; CREATE TABLE shop.orders (id INT)")
    with pytest.raises(dbguard.NotOurs, match="Nothing was touched"):
        await dbguard.check(spare)
    await conn.close()


async def test_empty_database_is_claimed_once_and_stays_usable(spare):
    await dbguard.check(spare)
    conn = await asyncpg.connect(spare)
    await conn.execute("CREATE TABLE leftovers (id INT)")  # what a test run leaves behind
    await dbguard.check(spare)
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")  # wiping keeps the mark
    await dbguard.check(spare)
    await conn.close()
