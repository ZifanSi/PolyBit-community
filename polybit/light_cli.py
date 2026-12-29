"""`polybit follow` and `polybit check`: no .env, no database, no trust in the node."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

from polybit import anchor, light
from polybit.config import safe_url
from polybit.money import format_amount

DEFAULT_FILE = Path.home() / ".polybit" / "headers.jsonl"


def _key(text: str) -> bytes:
    raw = bytes.fromhex(text)
    if len(raw) != 32:
        raise ValueError
    return raw


def _url(text: str) -> str:
    if not safe_url(text):
        raise ValueError
    return text


def _minutes(text: str) -> float:
    value = float(text)
    if not 0 < value < 1e6:
        raise ValueError
    return value


async def _sync_once(store: light.HeaderFile, args: argparse.Namespace) -> int:
    async with aiohttp.ClientSession() as session:
        result = await light.sync(store, light.http_fetch(session, args.url), signer=args.signer)
    if result.fork is not None:
        fork = result.fork
        proof = store.path.with_suffix(".fork.json")
        proof.write_text(json.dumps(fork.as_json(), indent=1), encoding="utf-8")
        print(f"HISTORY REWRITTEN at block #{fork.ours.height}")
        print(f"  you hold    {fork.ours.hash.hex()}")
        print(f"  node serves {fork.theirs.hash.hex()}")
        if fork.signed_twice:
            print("  both signed by the same key: this is proof")
        print(f"  saved {proof}")
        return 1
    if result.behind:
        print(f"node is {result.behind} blocks behind your copy: restored from an old backup, or hiding them")
        return 1
    if args.signer is not None and store.signer != args.signer:
        print("no block signed by that key")
        return 1
    if not store.blocks:
        print("no blocks yet")
        return 0
    tip = store.blocks[-1]
    print(f"+{result.added}  tip #{tip.height} {tip.hash.hex()}")
    if store.signer is not None:
        print(f"signer {store.signer.hex()}")
    return 0


async def _follow(args: argparse.Namespace) -> int:
    store = light.HeaderFile(args.file)
    while True:
        try:
            code = await _sync_once(store, args)
        except light.LightError as exc:
            print(f"BAD: {exc}")
            code = 1
        if args.watch is None:
            return code
        await asyncio.sleep(args.watch * 60)


async def _check(args: argparse.Namespace) -> int:
    receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
    followed = light.HeaderFile(args.file).by_height() if args.file.exists() else None
    result = light.check_receipt(receipt, followed=followed, signer=args.signer)
    if args.rpc:
        async with aiohttp.ClientSession() as session:
            await light.check_receipt_anchor(receipt, result, anchor.Rpc(session, args.rpc), args.anchor_address)
    entry, block = result.entry, result.headers[0]
    print(f"tx #{entry['id']}  {entry['kind']}  {entry['at']}")
    for account, amount in entry["legs"]:
        print(f"  account {account:<8} {'+' if amount > 0 else '-'}{format_amount(abs(amount))}")
    print(f"in block #{block.height} {block.hash.hex()}")
    for problem in result.problems:
        print(f"BAD: {problem}")
    if result.problems:
        return 1
    if not result.trusted_by:
        print("UNPROVEN: it adds up, but nothing ties it to a chain you trust.")
        print("Run `polybit follow` first, or pass --signer, or --rpc with --anchor-address.")
        return 1
    print("OK: vouched for by " + " and ".join(result.trusted_by))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="polybit")
    sub = parser.add_subparsers(dest="command", required=True)
    follow = sub.add_parser("follow", help="keep and check your own copy of a node's block headers")
    follow.add_argument("url", type=_url, help="https://node.example")
    follow.add_argument("--watch", type=_minutes, metavar="MIN", help="keep running, sync this often")
    check = sub.add_parser("check", help="check a receipt from /receipt")
    check.add_argument("receipt", type=Path)
    check.add_argument("--rpc", type=_url, help="look the anchor up on the public chain")
    check.add_argument("--anchor-address", help="address the node anchors from (needed with --rpc)")
    for p in (follow, check):
        p.add_argument("--file", type=Path, default=DEFAULT_FILE, help=f"header file (default {DEFAULT_FILE})")
        p.add_argument("--signer", type=_key, help="hex public key the node signs blocks with")
    args = parser.parse_args(argv)
    if args.command == "check" and bool(args.rpc) != bool(args.anchor_address):
        parser.error("--rpc and --anchor-address go together")
    try:
        return asyncio.run(_follow(args) if args.command == "follow" else _check(args))
    except KeyboardInterrupt:
        return 0
    except (light.LightError, anchor.RpcError) as exc:
        print(f"BAD: {exc}")
        return 1
    except (OSError, ValueError) as exc:
        print(f"can't read that file: {exc}", file=sys.stderr)
        return 2
