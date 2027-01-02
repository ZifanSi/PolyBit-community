"""A leased work queue that extensions can build distributed workers on.

Items wait in a named queue. A worker (any string id the extension picks: a machine,
a process, a bot) has some capacity and claims items that fit, oldest first, under a
lease. While it works it renews the lease; an item whose lease runs out goes back to
the queue, and fails after `max_attempts` tries. So workers can come and go, crash or
lose their network, and no item is lost or run by two workers at once.

    q = WorkQueue(pool, "render", lease_seconds=120, max_leased_per_owner=4)

    async with pool.acquire() as conn, conn.transaction():
        await economy.hold(conn, user_id, price)            # charge, if you charge
        item = await q.submit(conn, user_id, {"scene": "x"}, size=2, idempotency_key=key)

    # on the worker's check-in: renew what it runs, hand it new work, list all of it
    mine = await q.poll("box-1", capacity=4, running=[...])

    async with pool.acquire() as conn, conn.transaction():
        item = await q.complete(conn, item_id, worker="box-1", ok=True, result={...})
        await economy.release(conn, worker_owner, price)     # pay, in the same transaction

    await q.reap(on_failed=refund)                           # from a background loop

Scheduling, per queue and lane:

* oldest first;
* an item never goes to a worker of the same owner if the caller says so (`exclude_owner`);
* a worker never takes more than its capacity (`size` is how much of it an item needs);
* the oldest item that fits a worker's full capacity but not what's free right now
  holds that worker, so big items can't starve behind a stream of small ones;
* items in one `group` go to different parties (`party` is who a worker belongs to), for
  running the same job several times and comparing the answers;
* fair share: an owner can hold at most `max_leased_per_owner` of leased size at
  once, and queue at most `max_queued_per_owner` items.

Nothing here moves PB or knows what the work is. Capacity lives with the caller, so
the queue never records how big your workers are.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from polybit.errors import NotFound, PolyBitError

QUEUE_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
PAYLOAD_MAX = 16 * 1024
WORKER_MAX = 128
LANE_MAX = 64
SIZE_MAX = 1024
RENEW_MAX = 256  # item ids one renewal may carry


class WorkQueueError(PolyBitError):
    """A work queue request that can't be done (full queue, wrong state)."""


@dataclass(frozen=True)
class WorkItem:
    id: int
    queue: str
    lane: str
    owner_id: int
    size: int
    payload: dict[str, Any]
    status: str  # queued, leased, done, failed, cancelled
    worker: str | None
    attempts: int
    max_attempts: int
    lease_until: datetime | None
    created_at: datetime
    queued_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    result: dict[str, Any] | None
    idempotency_key: str | None = None
    group: int | None = None
    party: int | None = None


def _item(row: asyncpg.Record) -> WorkItem:
    return WorkItem(
        id=row["id"],
        queue=row["queue"],
        lane=row["lane"],
        owner_id=row["owner_id"],
        size=row["size"],
        payload=json.loads(row["payload"]),
        status=row["status"],
        worker=row["worker"],
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        lease_until=row["lease_until"],
        created_at=row["created_at"],
        queued_at=row["queued_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        result=None if row["result"] is None else json.loads(row["result"]),
        idempotency_key=row["idempotency_key"],
        group=row["group_id"],
        party=row["party"],
    )


@dataclass(frozen=True)
class LaneStats:
    lane: str
    queued: int = 0
    queued_size: int = 0
    leased: int = 0
    leased_size: int = 0
    oldest_wait_seconds: float | None = None


@dataclass(frozen=True)
class Reaped:
    requeued: int = 0
    failed: int = 0


def _json(value: dict[str, Any] | None, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise WorkQueueError(f"The {what} must be a JSON object.")
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if len(text.encode()) > PAYLOAD_MAX:
        raise WorkQueueError(f"The {what} is too large (max {PAYLOAD_MAX // 1024} KB).")
    return text


def _worker_id(worker: str) -> str:
    if not isinstance(worker, str) or not 1 <= len(worker) <= WORKER_MAX:
        raise WorkQueueError(f"Worker ids are 1-{WORKER_MAX} characters.")
    return worker


def _lane(lane: str) -> str:
    if not isinstance(lane, str) or len(lane) > LANE_MAX:
        raise WorkQueueError(f"Lanes are at most {LANE_MAX} characters.")
    return lane


class WorkQueue:
    def __init__(
        self,
        pool: asyncpg.Pool,
        name: str,
        *,
        lease_seconds: int = 120,
        max_attempts: int = 3,
        max_leased_per_owner: int | None = None,
        max_queued_per_owner: int | None = None,
    ) -> None:
        if not QUEUE_RE.match(name):
            raise ValueError(f"queue name {name!r}: lowercase letters, digits and _.:- only, up to 64")
        if lease_seconds < 5 or max_attempts < 1:
            raise ValueError("lease_seconds must be at least 5 and max_attempts at least 1")
        for limit in (max_leased_per_owner, max_queued_per_owner):
            if limit is not None and limit < 1:
                raise ValueError("per-owner limits must be at least 1")
        self.pool = pool
        self.name = name
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.max_leased_per_owner = max_leased_per_owner
        self.max_queued_per_owner = max_queued_per_owner

    async def _lock(self, conn: asyncpg.Connection, kind: str, key: object) -> None:
        """Transaction-scoped advisory lock on one worker or owner within this queue."""
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))", f"wq:{self.name}:{kind}", str(key)
        )

    # ----------------------------------------------------------------- submit

    async def submit(
        self,
        conn: asyncpg.Connection,
        owner_id: int,
        payload: dict[str, Any] | None = None,
        *,
        lane: str = "",
        size: int = 1,
        group: int | None = None,
        idempotency_key: str | None = None,
    ) -> WorkItem:
        """Queue an item. Runs in the caller's transaction, so a charge for it can commit with it.
        A retry with the same idempotency key returns the item it already made."""
        if not conn.is_in_transaction():
            raise RuntimeError("WorkQueue.submit must run inside a transaction")
        if not 1 <= size <= SIZE_MAX:
            raise WorkQueueError(f"Size must be 1-{SIZE_MAX}.")
        if self.max_leased_per_owner is not None and size > self.max_leased_per_owner:
            raise WorkQueueError(f"Size can be at most {self.max_leased_per_owner} in this queue.")
        body = _json(payload or {}, "payload")
        lane = _lane(lane)
        await self._lock(conn, "owner", owner_id)  # one owner's submissions go one at a time
        if idempotency_key is not None:
            row = await conn.fetchrow("SELECT * FROM work_items WHERE idempotency_key = $1", idempotency_key)
            if row is not None:
                if row["queue"] != self.name or row["owner_id"] != owner_id:
                    raise WorkQueueError("That idempotency key belongs to another item.")
                return _item(row)
        if self.max_queued_per_owner is not None:
            queued = await conn.fetchval(
                "SELECT COUNT(*) FROM work_items WHERE queue = $1 AND owner_id = $2 AND status = 'queued'",
                self.name, owner_id,
            )
            if queued >= self.max_queued_per_owner:
                raise WorkQueueError(
                    f"You already have {self.max_queued_per_owner} items queued. Cancel one or wait for them to start."
                )
        row = await conn.fetchrow(
            """
            INSERT INTO work_items (queue, lane, owner_id, size, payload, max_attempts, idempotency_key, group_id)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8)
            RETURNING *
            """,
            self.name, lane, owner_id, size, body, self.max_attempts, idempotency_key, group,
        )
        return _item(row)

    # ------------------------------------------------------------ workers

    async def poll(
        self,
        worker: str,
        capacity: int,
        running: Sequence[int] = (),
        *,
        lane: str = "",
        exclude_owner: int | None = None,
        party: int | None = None,
        accept: bool = True,
    ) -> list[WorkItem]:
        """A worker checking in: renew the leases of what it is `running`, hand it new items
        while it has `capacity` free (unless `accept` is False: paused or shutting down), and
        return every item leased to it. It should stop anything not in the list. An item of
        its own it leaves out of `running` runs out of lease and goes back to the queue."""
        await self.renew(worker, running)
        if accept:
            await self.claim(worker, capacity, lane=lane, exclude_owner=exclude_owner, party=party)
        return await self.leased(worker)

    async def renew(self, worker: str, item_ids: Sequence[int]) -> int:
        """Extend the leases of these items, if they are leased to this worker. Returns how many."""
        worker = _worker_id(worker)
        ids = list(item_ids)
        if not ids:
            return 0
        if len(ids) > RENEW_MAX:
            raise WorkQueueError(f"Renew at most {RENEW_MAX} items at a time.")
        async with self.pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE work_items SET lease_until = now() + make_interval(secs => $4)
                WHERE queue = $1 AND worker = $2 AND status = 'leased' AND id = ANY($3::bigint[])
                """,
                self.name, worker, ids, self.lease_seconds,
            )
        return int(status.split()[-1])

    async def claim(
        self, worker: str, capacity: int, *, lane: str = "", exclude_owner: int | None = None,
        party: int | None = None,
    ) -> list[WorkItem]:
        """Lease the worker new items until its capacity is used. Returns the new ones."""
        worker, lane = _worker_id(worker), _lane(lane)
        if not 1 <= capacity <= SIZE_MAX:
            raise WorkQueueError(f"Capacity must be 1-{SIZE_MAX}.")
        claimed: list[WorkItem] = []
        async with self.pool.acquire() as conn:
            for _ in range(capacity):  # each item uses at least 1
                item = await self._claim_one(conn, worker, capacity, lane, exclude_owner, party)
                if item is None:
                    break
                claimed.append(item)
        return claimed

    async def _claim_one(
        self, conn: asyncpg.Connection, worker: str, capacity: int, lane: str, exclude_owner: int | None,
        party: int | None,
    ) -> WorkItem | None:
        # One item per transaction, locks always worker -> party -> item -> owner: two workers
        # claiming at once can't deadlock, and SKIP LOCKED keeps them off each other's item.
        cap = self.max_leased_per_owner
        async with conn.transaction():
            await self._lock(conn, "worker", worker)
            if party is not None:  # two machines of one party must not take two items of one group
                await self._lock(conn, "party", party)
            busy = await conn.fetchval(
                "SELECT COALESCE(SUM(size), 0) FROM work_items WHERE queue = $1 AND worker = $2 AND status = 'leased'",
                self.name, worker,
            )
            free = capacity - busy
            if free <= 0:
                return None
            row = await conn.fetchrow(
                """
                SELECT i.id, i.size, i.owner_id FROM work_items i
                WHERE i.queue = $1 AND i.lane = $2 AND i.status = 'queued' AND i.size <= $3
                  AND ($4::bigint IS NULL OR i.owner_id <> $4)
                  AND ($5::int IS NULL OR i.size + (
                        SELECT COALESCE(SUM(o.size), 0) FROM work_items o
                        WHERE o.queue = i.queue AND o.owner_id = i.owner_id AND o.status = 'leased') <= $5)
                  AND (i.group_id IS NULL OR $6::bigint IS NULL OR NOT EXISTS (
                        SELECT 1 FROM work_items g
                        WHERE g.queue = i.queue AND g.group_id = i.group_id AND g.party = $6 AND g.id <> i.id))
                ORDER BY i.id
                LIMIT 1
                FOR UPDATE OF i SKIP LOCKED
                """,
                self.name, lane, capacity, exclude_owner, cap, party,
            )
            # The oldest item that fits this worker needs more than is free: hold the worker
            # for it rather than backfill smaller ones, so it can't starve.
            if row is None or row["size"] > free:
                return None
            if cap is not None:  # two workers may have picked the same owner's items at once
                await self._lock(conn, "owner", row["owner_id"])
                held = await conn.fetchval(
                    """
                    SELECT COALESCE(SUM(size), 0) FROM work_items
                    WHERE queue = $1 AND owner_id = $2 AND status = 'leased'
                    """,
                    self.name, row["owner_id"],
                )
                if held + row["size"] > cap:
                    return None
            leased = await conn.fetchrow(
                """
                UPDATE work_items
                SET status = 'leased', worker = $2, started_at = now(), attempts = attempts + 1,
                    lease_until = now() + make_interval(secs => $3), party = $4
                WHERE id = $1
                RETURNING *
                """,
                row["id"], worker, self.lease_seconds, party,
            )
        return _item(leased)

    async def leased(self, worker: str) -> list[WorkItem]:
        """Every item leased to this worker right now."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM work_items WHERE queue = $1 AND worker = $2 AND status = 'leased' ORDER BY id",
                self.name, _worker_id(worker),
            )
        return [_item(r) for r in rows]

    # ------------------------------------------------------------ settle

    async def _locked(self, conn: asyncpg.Connection, item_id: int) -> asyncpg.Record:
        row = await conn.fetchrow(
            "SELECT * FROM work_items WHERE id = $1 AND queue = $2 FOR UPDATE", item_id, self.name
        )
        if row is None:
            raise NotFound(f"Item #{item_id} not found.")
        return row

    async def complete(
        self,
        conn: asyncpg.Connection,
        item_id: int,
        *,
        ok: bool,
        worker: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> WorkItem:
        """Finish a leased item as done or failed. Runs in the caller's transaction, so payment or
        refund commits with it. With `worker`, the item must be leased to exactly that worker,
        so a worker that lost an item can't settle it after it moved elsewhere."""
        if not conn.is_in_transaction():
            raise RuntimeError("WorkQueue.complete must run inside a transaction")
        body = _json(result, "result")
        row = await self._locked(conn, item_id)
        if worker is not None and row["worker"] != worker:
            raise NotFound(f"Item #{item_id} not found.")
        if row["status"] != "leased":
            raise WorkQueueError(f"Item #{item_id} is {row['status']}, not running.")
        row = await conn.fetchrow(
            """
            UPDATE work_items SET status = $2, finished_at = now(), lease_until = NULL, result = $3::jsonb
            WHERE id = $1
            RETURNING *
            """,
            item_id, "done" if ok else "failed", body,
        )
        return _item(row)

    async def cancel(self, conn: asyncpg.Connection, item_id: int, *, owner_id: int | None = None) -> WorkItem:
        """Cancel a queued item (with owner_id: only that owner's). In the caller's transaction."""
        if not conn.is_in_transaction():
            raise RuntimeError("WorkQueue.cancel must run inside a transaction")
        row = await self._locked(conn, item_id)
        if owner_id is not None and row["owner_id"] != owner_id:
            raise NotFound(f"Item #{item_id} not found.")
        if row["status"] != "queued":
            raise WorkQueueError(f"Item #{item_id} is {row['status']}. Only queued items can be cancelled.")
        row = await conn.fetchrow(
            "UPDATE work_items SET status = 'cancelled', finished_at = now() WHERE id = $1 RETURNING *", item_id
        )
        return _item(row)

    async def reap(
        self, on_failed: Callable[[asyncpg.Connection, WorkItem], Awaitable[None]] | None = None
    ) -> Reaped:
        """Leased items whose worker stopped renewing: back to the queue (at their old place in
        line), or failed once they've used their attempts. `on_failed` runs in the same
        transaction as the failure, e.g. to refund the owner."""
        async with self.pool.acquire() as conn:
            ids = await conn.fetch(
                "SELECT id FROM work_items WHERE queue = $1 AND status = 'leased' AND lease_until < now() ORDER BY id",
                self.name,
            )
            requeued = failed = 0
            for r in ids:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        """
                        SELECT * FROM work_items
                        WHERE id = $1 AND status = 'leased' AND lease_until < now()
                        FOR UPDATE
                        """,
                        r["id"],
                    )
                    if row is None:  # renewed or finished meanwhile
                        continue
                    if row["attempts"] >= row["max_attempts"]:
                        row = await conn.fetchrow(
                            """
                            UPDATE work_items SET status = 'failed', finished_at = now(), lease_until = NULL,
                                                  result = $2::jsonb
                            WHERE id = $1
                            RETURNING *
                            """,
                            r["id"], json.dumps({"error": f"lost by its worker {row['attempts']} times"}),
                        )
                        if on_failed is not None:
                            await on_failed(conn, _item(row))
                        failed += 1
                    else:
                        await conn.execute(
                            """
                            UPDATE work_items SET status = 'queued', worker = NULL, party = NULL, started_at = NULL,
                                                  lease_until = NULL, queued_at = now()
                            WHERE id = $1
                            """,
                            r["id"],
                        )
                        requeued += 1
        return Reaped(requeued=requeued, failed=failed)

    # ------------------------------------------------------------- reads

    async def get(self, item_id: int) -> WorkItem:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM work_items WHERE id = $1 AND queue = $2", item_id, self.name)
        if row is None:
            raise NotFound(f"Item #{item_id} not found.")
        return _item(row)

    async def group(self, conn: asyncpg.Connection, group: int, *, lock: bool = False) -> list[WorkItem]:
        """All items of a group, in the caller's transaction. `lock` keeps them as they are until it ends."""
        query = "SELECT * FROM work_items WHERE queue = $1 AND group_id = $2 ORDER BY id"
        rows = await conn.fetch(query + " FOR UPDATE" if lock else query, self.name, group)
        return [_item(r) for r in rows]

    async def items(self, owner_id: int, *, limit: int = 10) -> list[WorkItem]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM work_items WHERE queue = $1 AND owner_id = $2 ORDER BY id DESC LIMIT $3",
                self.name, owner_id, limit,
            )
        return [_item(r) for r in rows]

    async def ahead(self, item: WorkItem) -> int | None:
        """How many queued items in the same lane are offered first. None if it isn't queued."""
        if item.status != "queued":
            return None
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT COUNT(*) FROM work_items WHERE queue = $1 AND lane = $2 AND status = 'queued' AND id < $3",
                self.name, item.lane, item.id,
            )

    async def stats(self) -> list[LaneStats]:
        """Queue depth and load per lane. Work only: worker capacity is the caller's to know."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT lane,
                       COUNT(*) FILTER (WHERE status = 'queued') AS queued,
                       COALESCE(SUM(size) FILTER (WHERE status = 'queued'), 0) AS queued_size,
                       COUNT(*) FILTER (WHERE status = 'leased') AS leased,
                       COALESCE(SUM(size) FILTER (WHERE status = 'leased'), 0) AS leased_size,
                       EXTRACT(EPOCH FROM now() - MIN(queued_at) FILTER (WHERE status = 'queued'))::float8 AS wait
                FROM work_items WHERE queue = $1 AND status IN ('queued', 'leased')
                GROUP BY lane ORDER BY lane
                """,
                self.name,
            )
        return [
            LaneStats(
                lane=r["lane"],
                queued=r["queued"],
                queued_size=r["queued_size"],
                leased=r["leased"],
                leased_size=r["leased_size"],
                oldest_wait_seconds=r["wait"],
            )
            for r in rows
        ]
