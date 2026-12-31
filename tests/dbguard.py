"""Keeps the tests from wiping a database that matters.

Tests may only wipe a database that was empty when they first saw it. They mark it then
(an empty schema, outside `public`, so wiping `public` keeps the mark). A database with
something in it and no mark belongs to someone.
"""

from __future__ import annotations

import asyncio
import threading

import asyncpg

MARK = "polybit_tests_may_wipe_this"


class NotOurs(Exception):
    pass


async def check(url: str) -> None:
    conn = await asyncpg.connect(url)
    try:
        if await conn.fetchval("SELECT to_regnamespace($1) IS NOT NULL", MARK):
            return
        name = await conn.fetchval("SELECT current_database()")
        tables = await conn.fetchval(
            """
            SELECT COUNT(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
              AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'
            """
        )
        if tables:
            what = f"{tables} tables, views or sequences"
            if await conn.fetchval("SELECT to_regclass('public.journal')"):
                entries = await conn.fetchval("SELECT COUNT(*) FROM public.journal")
                what = f"a ledger with {entries:,} transactions"
            raise NotOurs(
                f"\n\nREFUSING TO RUN: the tests wipe their database, and '{name}' has {what} in it.\n"
                "Nothing was touched. Point PB_TEST_DATABASE_URL at an empty database.\n"
            )
        await conn.execute("CREATE SCHEMA polybit_tests_may_wipe_this")  # MARK
    finally:
        await conn.close()


def claim(url: str) -> None:
    """`check`, from sync code. In a thread, because pytest may have an event loop here already."""
    error: list[BaseException] = []

    def work() -> None:
        try:
            asyncio.run(check(url))
        except BaseException as exc:
            error.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    if error:
        raise error[0]
