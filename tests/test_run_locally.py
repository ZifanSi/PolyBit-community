"""Getting a node up without Docker: setup, doctor, the local database, backup and restore."""

import asyncio
import os
import re
import subprocess
import sys

import asyncpg
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from polybit import chain, dump, localdb, setup_cli
from polybit.__main__ import main
from polybit.config import Settings
from polybit.economy import Economy
from polybit.money import pb

ALICE, BOB = 101, 102
OWNER = 123456789012345  # 15 digits: right shape, not a real id
GOOD = "good-token"

needs_postgres = pytest.mark.skipif(localdb.find_bin() is None, reason="no Postgres programs on this machine")


@pytest.fixture
async def discord_api(monkeypatch):
    team = {"on": False}

    async def me(request):
        if request.headers.get("Authorization") != f"Bot {GOOD}":
            return web.json_response({"message": "401: Unauthorized"}, status=401)
        owner = {"id": str(OWNER), "username": "satoshi"}
        return web.json_response({"id": "42", "name": "PB", "owner": owner, "team": {"id": 1} if team["on"] else None})

    app = web.Application()
    app.router.add_get("/applications/@me", me)
    server = TestServer(app)
    await server.start_server()
    monkeypatch.setattr(setup_cli, "DISCORD", str(server.make_url("")).rstrip("/"))
    yield team
    await server.close()


def _answers(*lines):
    left = list(lines)
    return lambda prompt: left.pop(0)


def _env(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if not line.startswith("#"))


# ------------------------------------------------------------------------- setup


async def test_setup_writes_a_working_env(discord_api, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(localdb, "find_bin", lambda tool="initdb": tmp_path)
    code = await setup_cli.setup(tmp_path, ask=_answers("", ""), ask_secret=_answers("", "typo", GOOD))
    out = capsys.readouterr().out
    assert code == 0
    env = _env(tmp_path / ".env")
    assert env["PB_DISCORD_TOKEN"] == GOOD
    assert env["PB_ADMIN_IDS"] == str(OWNER)
    assert env["PB_DATABASE_URL"] == "local"
    assert "client_id=42" in out and "polybit run" in out
    assert GOOD not in out and env["PB_BLOCK_KEY"] not in out  # secrets stay off the screen
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    Settings.from_env().validate(require_token=True)
    if os.name != "nt":
        assert (tmp_path / ".env").stat().st_mode & 0o077 == 0


async def test_setup_never_overwrites(tmp_path):
    (tmp_path / ".env").write_text("mine")
    assert await setup_cli.setup(tmp_path, ask=_answers(), ask_secret=_answers()) == 1
    assert (tmp_path / ".env").read_text() == "mine"


async def test_setup_team_bot_and_own_database(discord_api, tmp_path, monkeypatch):
    discord_api["on"] = True  # no single owner to suggest
    monkeypatch.setattr(localdb, "find_bin", lambda tool="initdb": None)
    ask = _answers("me", f"{OWNER}, {OWNER + 1}", "1", "nope", "postgresql://u@db/x")
    assert await setup_cli.setup(tmp_path, ask=ask, ask_secret=_answers(GOOD)) == 0
    env = _env(tmp_path / ".env")
    assert env["PB_ADMIN_IDS"] == f"{OWNER},{OWNER + 1}"
    assert env["PB_DATABASE_URL"] == "postgresql://u@db/x"


# ------------------------------------------------------------------------ doctor


async def test_doctor(discord_api, economy, database_url, capsys):
    await economy.register(ALICE)
    good = Settings(discord_token=GOOD, admin_ids=frozenset({1}), database_url=database_url)
    assert await setup_cli.doctor(good, ".env") == 0
    out = capsys.readouterr().out
    assert "Discord: PB" in out and "1 transactions" in out and "Good to go" in out

    dead = "postgresql://u:CHANGE_ME@127.0.0.1:1/x"
    assert await setup_cli.doctor(Settings(discord_token="stale", database_url=dead), "") == 1
    out = capsys.readouterr().out
    assert "token rejected" in out and "admins: none" in out and "is it running?" in out and "3 to fix" in out
    assert "CHANGE_ME" not in out and "stale" not in out


# --------------------------------------------------------------------------- CLI


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """An empty folder and no PB_ settings. main() loads .env into os.environ, so put that back too."""
    before = dict(os.environ)
    for name in [n for n in os.environ if n.startswith("PB_") and n != "PB_PG_BIN"]:
        monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    for name in [n for n in os.environ if n.startswith("PB_") and n not in before]:
        del os.environ[name]


def test_env_file_is_read_from_the_current_folder(clean_env, capsys):
    (clean_env / ".env").write_text("PB_BLOCK_MINUTES=-5\n")
    assert main(["migrate"]) == 2
    assert "PB_BLOCK_MINUTES" in capsys.readouterr().err


def test_mistakes_get_one_line_not_a_traceback(clean_env, capsys):
    (clean_env / ".env").write_text("PB_DATABASE_URL=postgresql://u:CHANGE_ME@127.0.0.1:1/x\n")
    assert main(["migrate"]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "polybit doctor" in err and "CHANGE_ME" not in err
    assert main(["run"]) == 2
    assert "PB_DISCORD_TOKEN" in capsys.readouterr().err
    for argv in (["restore", "x.dump"], ["restore", "--yes"], ["audit", "extra"]):
        with pytest.raises(SystemExit):
            main(argv)


def test_missing_postgres_says_what_to_do(clean_env, monkeypatch, capsys):
    monkeypatch.setenv("PB_PG_BIN", str(clean_env / "nothing"))
    monkeypatch.setenv("PB_DATA_DIR", str(clean_env / "data"))
    monkeypatch.setenv("PB_DATABASE_URL", "local")
    assert main(["migrate"]) == 1
    assert "polybit[local]" in capsys.readouterr().err


# ---------------------------------------------------------- local database, dumps


@needs_postgres
def test_local_database_from_nothing_to_restore(clean_env, monkeypatch, capsys):
    """The whole life of a node on a machine with no database server."""
    data = clean_env / "with space"
    monkeypatch.setenv("PB_DATA_DIR", str(data))
    monkeypatch.setenv("PB_DATABASE_URL", "local")
    assert main(["migrate"]) == 0
    cluster = localdb.Cluster(data)
    assert not cluster.running()  # stopped again on the way out

    async def pay(url):
        pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
        economy = Economy(pool, Settings())
        await economy.register(ALICE)
        await economy.pay(ALICE, BOB, pb(5))
        await chain.seal_block(pool)
        balance = await economy.balance(BOB)
        await pool.close()
        return balance

    async def bob(url):
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval("SELECT balance FROM accounts WHERE owner_id = $1", BOB)
        finally:
            await conn.close()

    async def wrong_password(url):
        with pytest.raises(asyncpg.InvalidPasswordError):
            await asyncpg.connect(re.sub(r":[^:@/]+@", ":wrong@", url))

    with localdb.database("local") as url:
        assert asyncio.run(pay(url)) == pb(5)
        asyncio.run(wrong_password(url))
        assert main(["backup"]) == 0  # a second command shares the running server
        assert cluster.running()  # and leaves it up
        assert asyncio.run(pay(url)) == pb(10)
    [first] = (clean_env / "backups").glob("*.dump")
    capsys.readouterr()

    junk = clean_env / "junk.dump"
    junk.write_text("not a dump")
    assert main(["restore", str(junk), "--yes"]) == 1  # refused before anything is wiped

    real = dump._load

    def fails_once(url, file):
        monkeypatch.setattr(dump, "_load", real)
        raise dump.DumpError("disk full")

    monkeypatch.setattr(dump, "_load", fails_once)
    assert main(["restore", str(first), "--yes"]) == 1  # wiped, load failed: the old data must be back
    assert "nothing changed" in capsys.readouterr().err
    with localdb.database("local") as url:
        assert asyncio.run(bob(url)) == pb(10)

    assert main(["restore", str(first), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "saved what was there" in out and "OK: all ledger invariants hold" in out

    with localdb.database("local") as url:
        assert asyncio.run(bob(url)) == pb(5)

        async def busy():
            conn = await asyncpg.connect(url)
            try:
                with pytest.raises(dump.DumpError, match="Stop the bot"):
                    await dump.restore(url, first, clean_env / "backups")
            finally:
                await conn.close()

        asyncio.run(busy())
    assert not cluster.running()
    # What was there before the restore is still around, with the second payment in it.
    assert len(list((clean_env / "backups").glob("*.dump"))) == 3


def test_dump_password_is_not_on_the_command_line():
    login = "u:p%40ss"
    bare, env = dump._split(f"postgresql://{login}@h:5/db?sslmode=require")
    assert bare == "postgresql://u@h:5/db?sslmode=require" and env == {"PGPASSWORD": "p@ss"}


def test_setup_needs_a_terminal(tmp_path):
    done = subprocess.run(
        [sys.executable, "-m", "polybit", "setup"], input="", capture_output=True, text=True, cwd=tmp_path
    )
    assert done.returncode == 2 and "terminal" in done.stderr
