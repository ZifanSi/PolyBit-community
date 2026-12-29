"""Light node: check the PB chain without the database, and without trusting the operator.

Two halves.

The node serves block headers (`GET /chain/headers`) and hands out receipts (`/receipt`).
A header carries hashes and a count, nothing about who paid whom. A receipt is one
transaction, its Merkle path, and the headers from its block up to one that's anchored.

Anyone else runs:

    polybit follow https://node.example     keep your own copy of the headers
    polybit check receipt.json              check a receipt against that copy

`follow` only ever appends. If the node later serves a different block at a height you
already have, history was rewritten: you still hold the old header, and if the node
signs its blocks, the two signatures together prove it. That proof is written to disk.

A receipt that adds up proves nothing by itself, since anyone can build a chain of their
own. `check` passes only if it also ties to something you trust: your followed headers,
a signer you name, or an anchor sent from an address you name.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg

from polybit import anchor, chain, ledger, signing

PAGE = 500  # headers per request
RECEIPT_HEADERS = 1000  # longest header run a receipt carries to reach an anchor
MAX_REPLY = 4 * 1024 * 1024

Fetch = Callable[[int, int], Awaitable[list[chain.Block]]]


class LightError(Exception):
    """The node sent something that doesn't check out, or a file is damaged."""


# ------------------------------------------------------------------ wire format


def header_json(b: chain.Block) -> dict[str, Any]:
    out: dict[str, Any] = {
        "height": b.height,
        "hash": b.hash.hex(),
        "prev": b.prev_hash.hex(),
        "merkle": b.merkle_root.hex(),
        "count": b.tx_count,
        "at": b.created_at.isoformat(timespec="microseconds"),
    }
    if b.signer is not None and b.signature is not None:
        out.update(network=b.network, signer=b.signer.hex(), sig=b.signature.hex())
    return out


def _hex(value: Any, size: int) -> bytes:
    raw = bytes.fromhex(value) if isinstance(value, str) else b""
    if len(raw) != size:
        raise ValueError("bad hex field")
    return raw


def _int(value: Any, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError("bad number")
    return value


def parse_header(data: Any) -> chain.Block:
    """A header from outside. Its hash and signature (if any) are checked here, always."""
    try:
        at = datetime.fromisoformat(data["at"])
        if at.tzinfo is None:
            raise ValueError("no timezone")
        signed = "sig" in data
        b = chain.Block(
            height=_int(data["height"], 1),
            hash=_hex(data["hash"], 32),
            prev_hash=_hex(data["prev"], 32),
            merkle_root=_hex(data["merkle"], 32),
            tx_count=_int(data["count"], 1),
            created_at=at,
            network=str(data["network"]) if signed else None,
            signer=_hex(data["signer"], 32) if signed else None,
            signature=_hex(data["sig"], 64) if signed else None,
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        raise LightError("malformed block header") from None
    if chain.recompute(b) != b.hash:
        raise LightError(f"block #{b.height}: hash doesn't match its header")
    if signed and not chain.signature_ok(b):
        raise LightError(f"block #{b.height}: bad signature")
    return b


# ------------------------------------------------------------------ node side


async def headers(pool: asyncpg.Pool, start: int, limit: int = PAGE) -> list[chain.Block]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(chain.BLOCK_QUERY + " WHERE b.height >= $1 ORDER BY b.height LIMIT $2", start, limit)
    return [chain.from_row(r) for r in rows]


async def make_receipt(pool: asyncpg.Pool, journal_id: int) -> dict[str, Any] | None:
    """Everything needed to check one transaction offline. None if it isn't in a block yet.
    The caller decides who may have it: it holds the full entry, memo included."""
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        row = await conn.fetchrow(ledger.ENTRY_QUERY + " WHERE j.id = $1 GROUP BY j.id", journal_id)
        placed = await conn.fetchrow("SELECT height, position FROM block_entries WHERE journal_id = $1", journal_id)
        if row is None or placed is None:
            return None
        height = placed["height"]
        pin = await conn.fetchrow(
            """
            SELECT height, chain_id, address, tx_hash FROM anchors
            WHERE status = 'confirmed' AND height >= $1 ORDER BY height LIMIT 1
            """,
            height,
        )
        if pin is not None and pin["height"] - height >= RECEIPT_HEADERS:
            pin = None
        top = pin["height"] if pin is not None else height
        run = await conn.fetch(
            chain.BLOCK_QUERY + " WHERE b.height BETWEEN $1 AND $2 ORDER BY b.height", height, top
        )
        path = chain.merkle_proof(await chain.leaves(conn, height), placed["position"])
    return {
        "v": 1,
        "type": "polybit-receipt",
        "entry": ledger.body_of(row),
        "position": placed["position"],
        "path": [sibling.hex() for sibling, _ in path],
        "headers": [header_json(chain.from_row(r)) for r in run],
        "anchor": None if pin is None else {
            "chain_id": pin["chain_id"], "address": pin["address"], "tx": "0x" + bytes(pin["tx_hash"]).hex(),
        },
    }


# --------------------------------------------------------------- checking a receipt


@dataclass
class ReceiptCheck:
    entry: dict[str, Any]
    headers: list[chain.Block]
    trusted_by: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """It adds up, and it ties to something the checker trusts."""
        return not self.problems and bool(self.trusted_by)


def check_receipt(
    receipt: Any, *, followed: dict[int, chain.Block] | None = None, signer: bytes | None = None
) -> ReceiptCheck:
    """Offline check. Raises LightError if the receipt doesn't add up."""
    if not isinstance(receipt, dict) or receipt.get("type") != "polybit-receipt" or receipt.get("v") != 1:
        raise LightError("that isn't a PolyBit receipt")
    try:
        entry = receipt["entry"]
        position = _int(receipt["position"], 0)
        path = [_hex(h, 32) for h in receipt["path"]]
        run = [parse_header(h) for h in receipt["headers"]]
        leaf = ledger.hash_body(entry)
        total = sum(_int(amount, -(2**63)) for _, amount in entry["legs"])
        signed = entry["v"] == 2
        sig_ok = not signed or signing.verify(
            _hex(entry["signer"], 32), entry["payload"].encode("utf-8"), _hex(entry["sig"], 64)
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise LightError("damaged receipt") from None
    if not run:
        raise LightError("receipt has no block header")
    if not sig_ok:
        raise LightError("the sender's signature on the transaction doesn't verify")
    if total != 0:
        raise LightError("transaction doesn't balance")

    first = run[0]
    # The tree's shape follows from the count in the header. Holding the path to it stops an
    # inner node from passing as a transaction, and the duplicated odd leaf from passing as another.
    if position >= first.tx_count or len(path) != (first.tx_count - 1).bit_length():
        raise LightError("Merkle path doesn't fit the block")
    steps = [(sibling, not (position >> i) & 1) for i, sibling in enumerate(path)]
    if not chain.verify_proof(leaf, steps, first.merkle_root):
        raise LightError(f"transaction isn't in block #{first.height}")
    for prev, b in pairwise(run):
        if b.height != prev.height + 1 or b.prev_hash != prev.hash:
            raise LightError(f"block #{b.height} doesn't link to #{prev.height}")

    result = ReceiptCheck(entry, run)
    if followed is not None and first.height in followed:
        if followed[first.height].hash == first.hash:
            result.trusted_by.append("your copy of the chain")
        else:
            result.problems.append(f"your copy of the chain has a different block #{first.height}")
    if signer is not None:
        # Signing a block vouches for every block before it.
        if any(b.signer == signer for b in run):
            result.trusted_by.append("the signer you named")
        else:
            result.problems.append("no block in it is signed by the signer you named")
    return result


async def check_receipt_anchor(receipt: dict[str, Any], check: ReceiptCheck, rpc: anchor.Rpc, address: str) -> None:
    """Look the receipt's anchor up on the public chain. `address` is who must have sent it."""
    pin = receipt.get("anchor")
    if not isinstance(pin, dict):
        check.problems.append("receipt has no anchor (get a new one after the next anchor)")
        return
    top = check.headers[-1]
    tx_hash = str(pin.get("tx"))
    tx = await rpc.call("eth_getTransactionByHash", tx_hash)
    mined = await rpc.call("eth_getTransactionReceipt", tx_hash)
    try:
        if tx is None or mined is None or int(mined["status"], 16) != 1:
            check.problems.append("anchor transaction not found on the public chain")
        elif tx["from"].lower() != address.lower():
            check.problems.append("anchor was sent by a different address")
        elif anchor.parse_anchor_data(bytes.fromhex(tx["input"].removeprefix("0x"))) != (top.height, top.hash):
            check.problems.append(f"anchor doesn't pin block #{top.height}")
        else:
            check.trusted_by.append("the public chain")
    except (KeyError, TypeError, ValueError, AttributeError):
        check.problems.append("the RPC sent a malformed transaction")


# -------------------------------------------------------------------- following


class HeaderFile:
    """Headers on disk, one JSON object per line, height 1 first. Only ever appended to."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.blocks: list[chain.Block] = []
        if not path.exists():
            return
        raw = path.read_bytes()
        whole = raw[: raw.rfind(b"\n") + 1]
        if whole != raw:  # a crash mid-write left half a line; drop it and sync it again
            with path.open("r+b") as f:
                f.truncate(len(whole))
        try:
            parsed = [parse_header(json.loads(line)) for line in whole.splitlines()]
        except ValueError:
            raise LightError(f"{path} is damaged") from None
        signer = None
        for b in parsed:
            signer = self._check_next(b, signer)
            self.blocks.append(b)

    @property
    def signer(self) -> bytes | None:
        """The key that signed the newest signed block we hold."""
        return next((b.signer for b in reversed(self.blocks) if b.signer is not None), None)

    def by_height(self) -> dict[int, chain.Block]:
        return {b.height: b for b in self.blocks}

    def _check_next(self, b: chain.Block, signer: bytes | None) -> bytes | None:
        tip = self.blocks[-1] if self.blocks else None
        if b.height != (tip.height + 1 if tip else 1) or b.prev_hash != (tip.hash if tip else chain.GENESIS):
            raise LightError(f"block #{b.height} doesn't link to the block before it")
        if signer is not None and b.signer != signer:
            raise LightError(f"block #{b.height} isn't signed by the key that signed the blocks before it")
        return b.signer or signer

    def append(self, new: list[chain.Block], *, signer: bytes | None = None) -> None:
        """Check each header against the chain so far, then write them. All or nothing."""
        held = len(self.blocks)
        pinned = self.signer
        try:
            for b in new:
                if signer is not None and b.signer is not None and b.signer != signer:
                    raise LightError(f"block #{b.height} is signed by an unexpected key")
                pinned = self._check_next(b, pinned)
                self.blocks.append(b)
        except LightError:
            del self.blocks[held:]
            raise
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as f:
            f.writelines(json.dumps(header_json(b), sort_keys=True).encode() + b"\n" for b in new)
            f.flush()
            os.fsync(f.fileno())


@dataclass(frozen=True)
class Fork:
    """The node serves a different block than the one we already hold."""

    ours: chain.Block
    theirs: chain.Block

    @property
    def signed_twice(self) -> bool:
        """The same key signed both. Nobody but its owner can have done that."""
        return self.ours.signer is not None and self.ours.signer == self.theirs.signer

    def as_json(self) -> dict[str, Any]:
        return {"type": "polybit-fork", "ours": header_json(self.ours), "theirs": header_json(self.theirs)}


@dataclass(frozen=True)
class Sync:
    added: int = 0
    fork: Fork | None = None
    behind: int = 0  # the node's chain is shorter than ours by this many blocks


async def sync(store: HeaderFile, fetch: Fetch, *, signer: bytes | None = None) -> Sync:
    """Pull new headers. First re-ask for the tip we hold: if that changed, so did history."""
    if store.blocks:
        ours = store.blocks
        newest = await _newest_served(ours, fetch)
        fork = await _find_fork(ours, newest, fetch) if newest >= 0 else None
        if fork is not None:
            return Sync(fork=fork)
        if newest < len(ours) - 1:
            return Sync(behind=len(ours) - 1 - newest)
    added = 0
    while True:
        page = await fetch(len(store.blocks) + 1, PAGE)
        if not page:
            return Sync(added=added)
        store.append(page, signer=signer)
        added += len(page)


async def _newest_served(ours: list[chain.Block], fetch: Fetch) -> int:
    """Index of the newest block we hold that the node still has a block for. -1: none."""
    if await fetch(ours[-1].height, 1):
        return len(ours) - 1
    low, high = -1, len(ours) - 1
    while high - low > 1:
        mid = (low + high) // 2
        low, high = (mid, high) if await fetch(ours[mid].height, 1) else (low, mid)
    return low


async def _find_fork(ours: list[chain.Block], newest: int, fetch: Fetch) -> Fork | None:
    """The first block that differs. Every block after a changed one changes too, so halve the range."""

    async def theirs_if_changed(i: int) -> chain.Block | None:
        got = await fetch(ours[i].height, 1)
        return got[0] if got and got[0].hash != ours[i].hash else None

    theirs = await theirs_if_changed(newest)
    if theirs is None:
        return None
    low, high = -1, newest
    while high - low > 1:
        mid = (low + high) // 2
        got = await theirs_if_changed(mid)
        if got is None:
            low = mid
        else:
            high, theirs = mid, got
    return Fork(ours[high], theirs)


def http_fetch(session: aiohttp.ClientSession, url: str) -> Fetch:
    async def fetch(start: int, limit: int) -> list[chain.Block]:
        try:
            async with session.get(
                url.rstrip("/") + "/chain/headers",
                params={"from": str(start), "limit": str(limit)},
                timeout=aiohttp.ClientTimeout(total=30),
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise LightError(f"node answered HTTP {resp.status}")
                raw = await resp.content.read(MAX_REPLY + 1)
                while len(raw) <= MAX_REPLY and (more := await resp.content.read(MAX_REPLY + 1 - len(raw))):
                    raw += more
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise LightError(f"can't reach the node ({exc.__class__.__name__})") from None
        try:
            items = json.loads(raw)["headers"] if len(raw) <= MAX_REPLY else None
        except (ValueError, KeyError, TypeError):
            items = None
        if not isinstance(items, list) or len(items) > limit:
            raise LightError("node sent a malformed reply")
        blocks = [parse_header(h) for h in items]
        if [b.height for b in blocks] != list(range(start, start + len(blocks))):
            raise LightError("node sent the wrong blocks")
        return blocks

    return fetch
