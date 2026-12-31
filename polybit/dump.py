"""`polybit backup` and `polybit restore`: dumps of any database the node can reach.

A dump holds every balance and transaction. Keep it private, and keep a copy off this machine.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import asyncpg

from polybit import localdb


class DumpError(Exception):
    pass


def _split(url: str) -> tuple[str, dict[str, str]]:
    """The URL without its password, and the password as an env var: other users can read
    a process's arguments."""
    parts = urlsplit(url)
    if parts.password is None:
        return url, {}
    host = parts.netloc.rpartition("@")[2]
    bare = urlunsplit(parts._replace(netloc=f"{parts.username}@{host}"))
    return bare, {"PGPASSWORD": unquote(parts.password)}


def _tool(name: str, url: str, *args: str) -> None:
    bare, env = _split(url)
    done = localdb.run(name, f"--dbname={bare}", *args, env=env)
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        raise DumpError(f"{name} failed: {lines[0] if lines else 'no message'}")


def backup(url: str, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"polybit-{datetime.now(UTC):%Y%m%d-%H%M%S-%f}.dump"
    partial = out.with_suffix(".partial")
    os.close(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        _tool("pg_dump", url, "--format=custom", f"--file={partial}")
        partial.replace(out)
    finally:
        partial.unlink(missing_ok=True)
    return out


def _load(url: str, file: Path) -> None:
    # File last: on Windows pg_restore ignores options that come after it.
    _tool("pg_restore", url, "--no-owner", "--no-privileges", "--schema=public", "--exit-on-error",
          "--single-transaction", str(file))


def _check_dump(file: Path) -> None:
    if not file.is_file():
        raise DumpError(f"no such file: {file}")
    listing = localdb.run("pg_restore", "--list", str(file))
    if listing.returncode != 0 or " journal " not in listing.stdout:
        raise DumpError(f"{file} isn't a PolyBit dump")


async def restore(url: str, file: Path, folder: Path) -> Path | None:
    """Replace the database with a dump. Saves what was there first and returns that file."""
    _check_dump(file)  # find out before wiping anything
    conn = await asyncpg.connect(url)
    try:
        others = await conn.fetchval(
            """
            SELECT COUNT(*) FROM pg_stat_activity
            WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend'
            """
        )
        if others:
            raise DumpError("something else is using the database. Stop the bot first")
        saved = backup(url, folder) if await conn.fetchval("SELECT to_regclass('public.journal')") else None
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()
    try:
        _load(url, file)
    except DumpError as exc:
        if saved is None:
            raise
        # One transaction, so a failed load left the database empty. Put back what was there.
        _load(url, saved)
        raise DumpError(f"{exc}. Put your old database back, nothing changed") from None
    return saved
