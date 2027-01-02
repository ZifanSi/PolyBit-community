"""Rentals and rigs. No Discord in here.

Lock order, everywhere: work item, then rental, then accounts (ledger.post sorts those).
The last copy to finish settles: it takes the rental's lock and only then looks at the
other copies, so of two copies finishing at once exactly one sees them all finished.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from polybit.config import ConfigError
from polybit.contrib.compute import tasks
from polybit.economy import Economy
from polybit.errors import InvalidTransfer, NotFound, PolyBitError
from polybit.money import pb
from polybit.signing import canonical
from polybit.workqueue import Reaped, WorkItem, WorkQueue

RIG_DOMAIN = b"polybit rig v1\n"
CLOCK_SKEW_MS = 60_000


class RentError(PolyBitError):
    pass


@dataclass(frozen=True)
class MarketSettings:
    price: int = pb(1)  # per copy
    copies: int = 3
    max_rigs_per_owner: int = 4
    max_open_per_renter: int = 10
    lease_seconds: int = 120

    @classmethod
    def from_env(cls) -> MarketSettings:
        try:
            s = cls(price=pb(os.environ.get("PB_RENT_PRICE", "1")), copies=int(os.environ.get("PB_RENT_COPIES", "3")))
        except (ValueError, PolyBitError, ArithmeticError):
            raise ConfigError("PB_RENT_PRICE must be an amount and PB_RENT_COPIES a number") from None
        if s.price <= 0 or not 3 <= s.copies <= 15 or s.copies % 2 == 0:
            raise ConfigError("PB_RENT_PRICE must be above 0 and PB_RENT_COPIES odd, 3-15")
        return s


@dataclass(frozen=True)
class Rig:
    id: int
    owner_id: int
    label: str | None
    agreed: int
    disagreed: int
    last_call_ms: int

    @property
    def worker(self) -> str:
        return f"rig:{self.id}"


@dataclass(frozen=True)
class Rental:
    id: int
    renter_id: int
    task: str
    args: dict[str, int]
    copies: int
    price: int
    status: str
    answer: dict[str, Any] | None
    created_at: datetime

    @property
    def total(self) -> int:
        return self.price * self.copies


def _rig(row: asyncpg.Record) -> Rig:
    return Rig(row["id"], row["owner_id"], row["label"], row["agreed"], row["disagreed"], row["last_call_ms"])


def _rental(row: asyncpg.Record) -> Rental:
    return Rental(
        row["id"], row["renter_id"], row["task"], json.loads(row["args"]), row["copies"], row["price"],
        row["status"], None if row["answer"] is None else json.loads(row["answer"]), row["created_at"],
    )


def signed_bytes(network: str, path: str, body: bytes) -> bytes:
    """What a rig signs: the whole request, and which network and endpoint it's for."""
    return RIG_DOMAIN + network.encode() + b"\n" + path.encode() + b"\n" + body


class Market:
    def __init__(self, economy: Economy, cfg: MarketSettings | None = None) -> None:
        self.economy = economy
        self.pool = economy.pool
        self.network = economy.settings.chain_id
        self.cfg = cfg or MarketSettings()
        self.queue = WorkQueue(
            self.pool, "rent", lease_seconds=self.cfg.lease_seconds,
            max_queued_per_owner=self.cfg.max_open_per_renter * self.cfg.copies,
        )

    # ------------------------------------------------------------------- rigs

    async def add_rig(self, owner_id: int, pubkey: bytes, label: str | None = None) -> Rig:
        if len(pubkey) != 32:
            raise RentError("That isn't a rig's public key.")
        label = " ".join(label.split())[:40] or None if label else None
        async with self.pool.acquire() as conn, conn.transaction():
            await self.economy.ensure_wallet(conn, owner_id)
            await conn.execute("SELECT 1 FROM users WHERE discord_id = $1 FOR UPDATE", owner_id)
            await self.economy.require_not_frozen(conn, owner_id)
            count = await conn.fetchval("SELECT COUNT(*) FROM rigs WHERE owner_id = $1 AND active", owner_id)
            if count >= self.cfg.max_rigs_per_owner:
                raise RentError(f"You already have {count} rigs. Remove one first.")
            row = await conn.fetchrow(
                "INSERT INTO rigs (owner_id, pubkey, label) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING RETURNING *",
                owner_id, pubkey, label,
            )
        if row is None:
            raise RentError("That key is already in use. Make a new one for each rig.")
        return _rig(row)

    async def rigs(self, owner_id: int) -> list[Rig]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM rigs WHERE owner_id = $1 AND active ORDER BY id", owner_id)
        return [_rig(r) for r in rows]

    async def remove_rig(self, owner_id: int, rig_id: int) -> None:
        """Its key stops working at once. Anything it was running goes to someone else."""
        async with self.pool.acquire() as conn:
            done = await conn.execute(
                "UPDATE rigs SET active = FALSE WHERE id = $1 AND owner_id = $2 AND active", rig_id, owner_id
            )
        if done == "UPDATE 0":
            raise NotFound(f"Rig #{rig_id} not found.")

    async def authenticate(
        self, path: str, body: bytes, signature: bytes, rig_id: int, at_ms: int, *, now_ms: int | None = None
    ) -> Rig | None:
        """The rig that signed this request, or None. Each request works once: its time must be
        recent and later than the last one we took from that rig."""
        now = int(time.time() * 1000) if now_ms is None else now_ms
        if abs(now - at_ms) > CLOCK_SKEW_MS:
            return None
        async with self.pool.acquire() as conn:
            pubkey = await conn.fetchval("SELECT pubkey FROM rigs WHERE id = $1 AND active", rig_id)
            if pubkey is None:
                return None
            try:
                Ed25519PublicKey.from_public_bytes(bytes(pubkey)).verify(
                    signature, signed_bytes(self.network, path, body)
                )
            except (InvalidSignature, ValueError):
                return None
            row = await conn.fetchrow(
                "UPDATE rigs SET last_call_ms = $2 WHERE id = $1 AND active AND last_call_ms < $2 RETURNING *",
                rig_id, at_ms,
            )
        return _rig(row) if row else None

    async def poll(self, rig: Rig, running: list[int], *, accept: bool = True) -> list[WorkItem]:
        """Heartbeat and new work. Never the owner's own rental, never two copies of one rental."""
        return await self.queue.poll(
            rig.worker, 1, running, exclude_owner=rig.owner_id, party=rig.owner_id, accept=accept
        )

    # ---------------------------------------------------------------- rentals

    def quote(self, task: str, args: dict[str, int]) -> int:
        tasks.check(task, args)
        return self.cfg.price * self.cfg.copies

    def ref(self, task: str, args: dict[str, int]) -> str:
        """Names exactly this job, for a self-custody renter to sign: the payment can't buy anything else."""
        job = canonical({"task": task, "args": args, "copies": self.cfg.copies})
        return "rent:" + hashlib.sha256(job).hexdigest()[:32]

    async def rent(
        self, renter_id: int, task: str, args: dict[str, int], *, token: str | None = None, key: str | None = None
    ) -> Rental:
        """Put the money in escrow and queue the copies, in one transaction. `token` is a signed
        hold, for renters who keep their own key. A retry returns the rental it already made."""
        total = self.quote(task, args)
        memo = f"rent {task}"
        async with self.pool.acquire() as conn, conn.transaction():
            if token is not None:
                payer, hold_id = await self.economy.hold_signed(
                    conn, token, amount=total, ref=self.ref(task, args), memo=memo
                )
                if payer != renter_id:
                    raise InvalidTransfer("That payment was signed by a different wallet.")
            else:
                hold_id = await self.economy.hold(conn, renter_id, total, memo=memo, idempotency_key=key)
            row = await conn.fetchrow("SELECT * FROM rentals WHERE hold_id = $1", hold_id)
            if row is not None:
                return _rental(row)
            row = await conn.fetchrow(
                """
                INSERT INTO rentals (renter_id, hold_id, task, args, copies, price)
                VALUES ($1, $2, $3, $4::jsonb, $5, $6) RETURNING *
                """,
                renter_id, hold_id, task, json.dumps(args), self.cfg.copies, self.cfg.price,
            )
            for _ in range(self.cfg.copies):
                await self.queue.submit(conn, renter_id, {"task": task, "args": args}, group=row["id"])
        return _rental(row)

    async def rental(self, renter_id: int, rental_id: int) -> Rental:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM rentals WHERE id = $1 AND renter_id = $2", rental_id, renter_id)
        if row is None:
            raise NotFound(f"Rental #{rental_id} not found.")
        return _rental(row)

    async def cancel(self, renter_id: int, rental_id: int) -> Rental:
        """Full refund, as long as no rig has started on it."""
        rental = await self.rental(renter_id, rental_id)
        async with self.pool.acquire() as conn, conn.transaction():
            items = await self.queue.group(conn, rental_id, lock=True)
            if any(i.status != "queued" for i in items):
                raise RentError("Too late, a rig has started on it.")
            for item in items:
                await self.queue.cancel(conn, item.id)
            await self._close(conn, rental, "cancelled", [], None)
        return await self.rental(renter_id, rental_id)

    async def report(self, rig: Rig, item_id: int, answer: dict[str, Any] | None) -> None:
        """A rig's answer to one copy. None: it couldn't do it."""
        async with self.pool.acquire() as conn, conn.transaction():
            result = None if answer is None else {"answer": answer, "rig": rig.id}
            item = await self.queue.complete(conn, item_id, ok=answer is not None, worker=rig.worker, result=result)
            await self._settle(conn, item)

    async def reap(self) -> Reaped:
        """Rigs that went quiet: their copies go to someone else, or count as failed."""
        return await self.queue.reap(on_failed=self._settle)

    async def _settle(self, conn: asyncpg.Connection, item: WorkItem) -> None:
        row = await conn.fetchrow("SELECT * FROM rentals WHERE id = $1 FOR UPDATE", item.group)
        rental = _rental(row)
        copies = await self.queue.group(conn, rental.id)
        if rental.status != "open" or any(c.status in ("queued", "leased") for c in copies):
            return
        votes: dict[bytes, list[WorkItem]] = defaultdict(list)
        for c in copies:
            if c.status == "done" and c.result is not None:
                votes[canonical(c.result["answer"])].append(c)
        best = max(votes.values(), key=len, default=[])
        if len(best) <= rental.copies // 2:
            await self._close(conn, rental, "failed", [], None)
            return
        agreed = best[0].result or {}
        await self._close(conn, rental, "done", best, agreed["answer"])
        for rig_ids, column in (
            ([c.result["rig"] for c in best if c.result], "agreed"),
            ([c.result["rig"] for v in votes.values() if v is not best for c in v if c.result], "disagreed"),
        ):
            await conn.execute(
                f"UPDATE rigs SET {column} = {column} + 1 WHERE id = ANY($1::bigint[])",  # noqa: S608  two fixed names
                sorted(rig_ids),
            )

    async def _close(
        self, conn: asyncpg.Connection, rental: Rental, status: str, winners: list[WorkItem],
        answer: dict[str, Any] | None,
    ) -> None:
        """Empty this rental's escrow in one ledger entry: winners get their price, the renter the rest."""
        payouts = [(w.party, rental.price) for w in winners if w.party is not None]
        back = rental.total - sum(amount for _, amount in payouts)
        if back:
            payouts.append((rental.renter_id, back))
        await self.economy.release_many(
            conn, payouts, kind="rent-settle", memo=f"rental #{rental.id} {status}",
            idempotency_key=f"rent-settle:{rental.id}",
        )
        await conn.execute(
            "UPDATE rentals SET status = $2, answer = $3::jsonb, settled_at = now() WHERE id = $1",
            rental.id, status, None if answer is None else json.dumps(answer),
        )
