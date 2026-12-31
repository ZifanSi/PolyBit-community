"""`polybit setup` writes .env. `polybit doctor` says what's wrong with it."""

from __future__ import annotations

import getpass
import os
import re
import secrets
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg

from polybit import localdb, signing
from polybit.config import Settings

DISCORD = "https://discord.com/api/v10"
PORTAL = "https://discord.com/developers/applications"
PERMISSIONS = 2048 | 16384  # send messages, embed links: for the block channel
ID_RE = re.compile(r"^\d{15,20}$")


class SetupError(Exception):
    pass


@dataclass(frozen=True)
class App:
    id: int
    name: str
    owner_id: int | None  # None if a team owns it
    owner_name: str | None

    @property
    def invite(self) -> str:
        return (f"https://discord.com/oauth2/authorize?client_id={self.id}"
                f"&scope=bot+applications.commands&permissions={PERMISSIONS}")


async def lookup(token: str) -> App | None:
    """Ask Discord whose token this is. None if it's not a valid one."""
    headers = {"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (polybit, 0.1)"}
    try:
        async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as session, \
                session.get(DISCORD + "/applications/@me") as resp:
            if resp.status == 401:
                return None
            if resp.status != 200:
                raise SetupError(f"Discord answered HTTP {resp.status}, try again in a bit")
            data: dict[str, Any] = await resp.json()
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise SetupError(f"can't reach Discord ({exc.__class__.__name__})") from None
    owner = None if data.get("team") else data.get("owner")
    return App(
        id=int(data["id"]), name=data["name"],
        owner_id=int(owner["id"]) if owner else None, owner_name=owner["username"] if owner else None,
    )


def write_env(path: Path, values: dict[str, str]) -> None:
    """New file, readable by its owner only. Never overwrites."""
    body = "".join(f"{k}={v}\n" for k, v in values.items())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# Written by `polybit setup`. Secret: don't commit or share it.\n" + body)


def _admins(app: App, ask: Callable[[str], str]) -> str:
    if app.owner_id is not None and ask(f"Make {app.owner_name} the admin? [Y/n] ").strip().lower() in ("", "y", "yes"):
        return str(app.owner_id)
    print("Admins can mint and burn PB. Discord: Settings > Advanced > Developer Mode, then right-click a name.")
    while True:
        ids = [p for p in re.split(r"[,\s]+", ask("Admin user ids (comma separated): ")) if p]
        if ids and all(ID_RE.match(i) for i in ids):
            return ",".join(ids)
        print("Those don't look like Discord user ids.")


def _database(folder: Path, ask: Callable[[str], str]) -> dict[str, str]:
    options = []
    if localdb.find_bin() is not None:
        options.append(("local", f"on this machine, polybit runs it ({localdb.data_dir()})"))
    if shutil.which("docker") and (folder / "docker-compose.yml").exists():
        options.append(("docker", "docker compose, bot and database"))
    options.append(("url", "a Postgres you already have"))
    print("Database:")
    for i, (_, text) in enumerate(options, 1):
        print(f"  {i}) {text}")
    while True:
        answer = ask("Which one? [1] ").strip() or "1"
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            break
    choice = options[int(answer) - 1][0]
    if choice == "local":
        return {"PB_DATABASE_URL": localdb.LOCAL}
    if choice == "docker":
        return {"PB_DB_PASSWORD": secrets.token_urlsafe(24)}
    while not (url := ask("postgresql://user:CHANGE_ME@host:5432/name\n> ").strip()).startswith("postgres"):
        print("That isn't a Postgres URL.")
    return {"PB_DATABASE_URL": url}


async def setup(folder: Path, *, ask: Callable[[str], str] = input,
                ask_secret: Callable[[str], str] = getpass.getpass) -> int:
    path = folder / ".env"
    if path.exists():
        print(f"{path} is already there. Edit it, or move it away and run this again.")
        return 1
    print(f"1. Open {PORTAL}\n2. New Application, then Bot, then Reset Token\n3. Paste the token here\n")
    while True:
        token = ask_secret("Bot token (not shown): ").strip()
        app = await lookup(token) if token else None
        if app is not None:
            break
        print("Discord doesn't know that token. Copy it again.")
    print(f"Hello, {app.name}.")
    admins = _admins(app, ask)
    database = _database(folder, ask)
    block_seed = signing.new_key()
    write_env(path, {
        "PB_DISCORD_TOKEN": token, "PB_ADMIN_IDS": admins, **database,
        "PB_BLOCK_KEY": block_seed.private_bytes_raw().hex(),
    })
    print(f"\nWrote {path}. It has your token in it, keep it to yourself.")
    print(f"Blocks will be signed by {signing.public_bytes(block_seed).hex()}")
    print(f"\nInvite the bot:  {app.invite}")
    print("Start it:        " + ("docker compose up -d" if "PB_DB_PASSWORD" in database else "polybit run"))
    return 0


async def doctor(settings: Settings, env_file: str) -> int:
    """Read-only. One line per check, exit 1 if anything needs fixing."""
    bad = 0

    def line(ok: bool | None, what: str, fix: str = "") -> None:
        nonlocal bad
        bad += ok is False
        print({True: "ok  ", False: "BAD ", None: "    "}[ok] + what + (f"\n      {fix}" if fix else ""))

    line(True if env_file else None, f"config: {env_file or 'no .env, using the environment'}")
    if not settings.discord_token:
        line(False, "Discord: no token", "run `polybit setup`, or set PB_DISCORD_TOKEN")
    else:
        try:
            app = await lookup(settings.discord_token)
        except SetupError as exc:
            line(False, f"Discord: {exc}")
        else:
            if app is None:
                line(False, "Discord: token rejected", f"reset it at {PORTAL} and update PB_DISCORD_TOKEN")
            else:
                line(True, f"Discord: {app.name}")
                line(None, f"invite: {app.invite}")
    if settings.admin_ids:
        line(True, f"admins: {len(settings.admin_ids)}")
    else:
        line(False, "admins: none, so nobody can use /pbadmin", "set PB_ADMIN_IDS to your Discord user id")
    try:
        conn = await asyncpg.connect(settings.database_url, timeout=10)
    except (OSError, asyncpg.PostgresError, ValueError, TimeoutError) as exc:
        line(False, f"database: {db_problem(exc)}", "check PB_DATABASE_URL, or set it to `local`")
    else:
        try:
            line(True, f"database: Postgres {conn.get_server_version().major}")
            if await conn.fetchval("SELECT to_regclass('public.blocks')") is None:
                line(None, "ledger: empty, made on first run")
            else:
                height = await conn.fetchval("SELECT COALESCE(MAX(height), 0) FROM blocks")
                entries = await conn.fetchval("SELECT COUNT(*) FROM journal")
                line(True, f"ledger: {entries:,} transactions, block #{height}")
        finally:
            await conn.close()
    line(True if settings.block_key else None, f"signed blocks: {'on' if settings.block_key else 'off'}")
    line(True if settings.anchor_rpc_url else None, f"anchoring: {'on' if settings.anchor_rpc_url else 'off'}")
    print("\n" + (f"{bad} to fix." if bad else "Good to go: polybit run"))
    return 1 if bad else 0


def db_problem(exc: BaseException) -> str:
    """Why we couldn't connect, in a few words. Never the URL: it has the password in it."""
    if isinstance(exc, asyncpg.InvalidPasswordError | asyncpg.InvalidAuthorizationSpecificationError):
        return "wrong user or password"
    if isinstance(exc, asyncpg.InvalidCatalogNameError):
        return "that database doesn't exist on the server"
    if isinstance(exc, TimeoutError):
        return "no answer"
    if isinstance(exc, OSError):
        return "can't connect (is it running?)"
    return f"can't connect ({exc.__class__.__name__})"
