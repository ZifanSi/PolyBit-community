"""Command-line entry point.

    polybit setup     ask a few questions, write .env
    polybit doctor    check the config, Discord and the database, change nothing
    polybit run       start the Discord bot (default)
    polybit migrate   apply database migrations and exit
    polybit backup [FOLDER]        dump the database (default ./backups)
    polybit restore FILE --yes     replace the database with a dump, saving the old one first
    polybit audit     verify ledger integrity and exit (non-zero status on problems)
    polybit anchors   check every anchor against the public chain (non-zero status on problems)
    polybit anchors new-key   make a key for PB_ANCHOR_KEY (offline)
    polybit blocks new-key    make a key for PB_BLOCK_KEY (offline)
    polybit follow    keep your own checked copy of a node's block headers (see polybit/light.py)
    polybit check     check a receipt from /receipt without the node
    polybit rig       run jobs for other members (see polybit/contrib/compute)
    polybit wallet    offline self-custody wallet (see polybit/wallet_cli.py)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import replace
from pathlib import Path

import asyncpg
from dotenv import find_dotenv, load_dotenv

from polybit.config import ConfigError, Settings
from polybit.money import format_amount


async def _migrate(settings: Settings) -> int:
    from polybit import extensions
    from polybit.db import create_pool

    modules = extensions.load(settings.extensions)
    pool = await create_pool(settings.database_url, max_size=2)
    try:
        applied = await extensions.migrate_all(pool, modules)
        print("Applied: " + ", ".join(applied) if applied else "Database is up to date.")
    finally:
        await pool.close()
    return 0


async def _audit(settings: Settings) -> int:
    from polybit.db import create_pool
    from polybit.economy import Economy

    pool = await create_pool(settings.database_url, max_size=2)
    try:
        economy = Economy(pool, settings)
        report = await economy.audit()
        supply = await economy.supply()
    finally:
        await pool.close()
    print(f"Journal entries: {report.journal_entries:,}   Accounts: {report.accounts:,}")
    print(f"Issued: {format_amount(supply.issued)}   Burned: {format_amount(supply.burned)}   "
          f"In wallets: {format_amount(supply.circulating)}   Treasury: {format_amount(supply.treasury)}   "
          f"Escrow: {format_amount(supply.escrow)}")
    if report.ok:
        print("OK: all ledger invariants hold.")
        return 0
    for problem in report.problems:
        print(f"PROBLEM: {problem}")
    return 1


async def _anchors(settings: Settings) -> int:
    import aiohttp

    from polybit import anchor
    from polybit.db import create_pool

    if not settings.anchor_rpc_url:
        print("PB_ANCHOR_RPC_URL is not set: nothing to check against.", file=sys.stderr)
        return 2
    pool = await create_pool(settings.database_url, max_size=2)
    try:
        async with aiohttp.ClientSession() as session:
            results = await anchor.verify_anchors(pool, anchor.Rpc(session, settings.anchor_rpc_url))
    finally:
        await pool.close()
    for r in results:
        mark = "OK " if r.ok else "BAD"
        detail = "" if r.ok else f"  {r.problem}"
        print(f"{mark} block #{r.anchor.height}  {anchor.tx_url(settings, r.anchor)}{detail}")
    if not results:
        print("No confirmed anchors yet.")
    return 0 if all(r.ok for r in results) else 1


def _new_anchor_key() -> int:
    from eth_account import Account

    account = Account.create()
    print("New anchor key. Put it in .env as PB_ANCHOR_KEY, never commit it:")
    print(account.key.hex())
    print(f"Address (fund it with a little testnet ETH): {account.address}")
    return 0


def _new_block_key() -> int:
    from polybit import signing

    key = signing.new_key()
    print("New block key. Put it in .env as PB_BLOCK_KEY, never commit it:")
    print(key.private_bytes_raw().hex())
    print("Public key. Publish it, people pass it to `polybit follow --signer`:")
    print(signing.public_bytes(key).hex())
    return 0


def _run(settings: Settings) -> int:
    import discord

    from polybit.bot.client import PolyBitBot

    bot = PolyBitBot(settings)
    try:
        bot.run(settings.discord_token, log_handler=None)
    except discord.LoginFailure:
        print("Discord rejected the token. Reset it in the developer portal and update PB_DISCORD_TOKEN.",
              file=sys.stderr)
        return 1
    return 0


async def _restore(settings: Settings, file: Path) -> int:
    from polybit import dump

    saved = await dump.restore(settings.database_url, file, Path("backups"))
    if saved is not None:
        print(f"saved what was there to {saved}")
    await _migrate(settings)  # the dump may be from an older version
    return await _audit(settings)


def _command(args: argparse.Namespace, settings: Settings, env_file: str) -> int:
    from polybit import dump, setup_cli

    match args.command:
        case "doctor":
            return asyncio.run(setup_cli.doctor(settings, env_file))
        case "backup":
            print(f"saved {dump.backup(settings.database_url, Path(args.path or 'backups'))}")
            return 0
        case "restore":
            return asyncio.run(_restore(settings, Path(args.path)))
        case "migrate":
            return asyncio.run(_migrate(settings))
        case "audit":
            return asyncio.run(_audit(settings))
        case "anchors":
            return asyncio.run(_anchors(settings))
        case _:
            return _run(settings)


def _setup() -> int:
    from polybit import setup_cli

    if not sys.stdin.isatty():
        print("setup asks questions, run it in a terminal", file=sys.stderr)
        return 2
    try:
        return asyncio.run(setup_cli.setup(Path.cwd()))
    except (KeyboardInterrupt, EOFError):
        print("\nnothing written")
        return 1
    except setup_cli.SetupError as exc:
        print(f"{exc}. Nothing written.", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["wallet"]:  # offline: no .env, no database
        from polybit.wallet_cli import main as wallet_main

        return wallet_main(argv[1:])
    if argv[:1] == ["rig"]:
        from polybit.contrib.compute.rig import main as rig_main

        return rig_main(argv[1:])
    if argv[:1] in (["follow"], ["check"]):  # offline from us too
        from polybit.light_cli import main as light_main

        return light_main(argv)
    if argv == ["blocks", "new-key"]:
        return _new_block_key()
    if argv == ["anchors", "new-key"]:
        return _new_anchor_key()
    if argv == ["setup"]:
        return _setup()
    parser = argparse.ArgumentParser(
        prog="polybit", description="PolyBit: Discord-native PB currency",
        epilog="also: setup, wallet, rig, follow, check, blocks new-key, anchors new-key",
    )
    parser.add_argument(
        "command", nargs="?", default="run",
        choices=["run", "doctor", "backup", "restore", "migrate", "audit", "anchors"],
    )
    parser.add_argument("path", nargs="?", help="backup: folder. restore: the dump file")
    parser.add_argument("--yes", action="store_true", help="restore: yes, replace the database")
    args = parser.parse_args(argv)
    if args.path and args.command not in ("backup", "restore"):
        parser.error(f"{args.command} takes no arguments")
    if args.command == "restore" and not (args.path and args.yes):
        parser.error("restore replaces the whole database: polybit restore FILE --yes")

    # The .env where you are, not where polybit is installed; then the checkout's own.
    env_file = find_dotenv(usecwd=True) or find_dotenv()
    load_dotenv(env_file)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
        settings.validate(require_token=args.command == "run")
    except ConfigError as exc:
        hint = "run `polybit setup`" if not env_file else "see polybit/config.py"
        print(f"Bad config: {exc} ({hint})", file=sys.stderr)
        return 2

    from polybit import dump, localdb, setup_cli

    try:
        with localdb.database(settings.database_url) as url:
            return _command(args, replace(settings, database_url=url), env_file)
    except (localdb.LocalDbError, dump.DumpError) as exc:
        print(exc, file=sys.stderr)
    except (ConnectionError, asyncpg.InvalidAuthorizationSpecificationError, asyncpg.InvalidCatalogNameError) as exc:
        print(f"database: {setup_cli.db_problem(exc)}. Try `polybit doctor`.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
