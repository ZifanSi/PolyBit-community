"""Command-line entry point.

    polybit run       start the Discord bot (default)
    polybit migrate   apply database migrations and exit
    polybit audit     verify ledger integrity and exit (non-zero status on problems)
    polybit anchors   check every anchor against the public chain (non-zero status on problems)
    polybit anchors new-key   make a key for PB_ANCHOR_KEY (offline)
    polybit blocks new-key    make a key for PB_BLOCK_KEY (offline)
    polybit follow    keep your own checked copy of a node's block headers (see polybit/light.py)
    polybit check     check a receipt from /receipt without the node
    polybit wallet    offline self-custody wallet (see polybit/wallet_cli.py)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from dotenv import load_dotenv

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
    from polybit.bot.client import PolyBitBot

    bot = PolyBitBot(settings)
    bot.run(settings.discord_token, log_handler=None)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["wallet"]:  # offline: no .env, no database
        from polybit.wallet_cli import main as wallet_main

        return wallet_main(argv[1:])
    if argv[:1] in (["follow"], ["check"]):  # offline from us too
        from polybit.light_cli import main as light_main

        return light_main(argv)
    if argv == ["blocks", "new-key"]:
        return _new_block_key()
    if argv == ["anchors", "new-key"]:
        return _new_anchor_key()
    parser = argparse.ArgumentParser(prog="polybit", description="PolyBit: Discord-native PB currency")
    parser.add_argument("command", nargs="?", default="run", choices=["run", "migrate", "audit", "anchors"])
    args = parser.parse_args(argv)

    load_dotenv()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
        settings.validate(require_token=args.command == "run")
    except ConfigError as exc:
        print(f"Bad config: {exc} (see polybit/config.py)", file=sys.stderr)
        return 2

    if args.command == "migrate":
        return asyncio.run(_migrate(settings))
    if args.command == "audit":
        return asyncio.run(_audit(settings))
    if args.command == "anchors":
        return asyncio.run(_anchors(settings))
    return _run(settings)


if __name__ == "__main__":
    sys.exit(main())
