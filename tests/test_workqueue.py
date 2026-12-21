import asyncio
import random

import pytest

from polybit.errors import NotFound
from polybit.money import pb
from polybit.workqueue import PAYLOAD_MAX, Reaped, WorkQueue, WorkQueueError

ALICE, BOB, CAROL = 101, 102, 103


@pytest.fixture
def q(pool) -> WorkQueue:
    return WorkQueue(pool, "render")


async def _submit(q, owner, payload=None, **kw):
    async with q.pool.acquire() as conn, conn.transaction():
        return await q.submit(conn, owner, payload, **kw)


async def _complete(q, item_id, **kw):
    async with q.pool.acquire() as conn, conn.transaction():
        return await q.complete(conn, item_id, **kw)


async def _expire(pool, *ids):
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE work_items SET lease_until = now() - interval '1 second' WHERE id = ANY($1::bigint[])", list(ids)
        )


def _ids(items):
    return [i.id for i in items]


# ------------------------------------------------------------------- basics

def test_bad_settings_rejected(pool):
    for kwargs in ({"name": "Bad Name"}, {"name": "q", "lease_seconds": 1}, {"name": "q", "max_attempts": 0},
                   {"name": "q", "max_leased_per_owner": 0}):
        with pytest.raises(ValueError):
            WorkQueue(pool, **kwargs)


async def test_submit_poll_complete(q):
    item = await _submit(q, ALICE, {"scene": "city"}, idempotency_key="k1")
    assert (item.status, item.size, item.payload, item.worker) == ("queued", 1, {"scene": "city"}, None)
    assert await q.ahead(item) == 0
    [got] = await q.poll("box-1", capacity=1)
    assert (got.id, got.status, got.worker, got.attempts) == (item.id, "leased", "box-1", 1)
    assert got.lease_until is not None
    assert await q.ahead(got) is None
    done = await _complete(q, item.id, ok=True, worker="box-1", result={"frames": 3})
    assert (done.status, done.result, done.lease_until) == ("done", {"frames": 3}, None)
    assert await q.poll("box-1", capacity=1) == []
    assert _ids(await q.items(ALICE)) == [item.id]


async def test_submit_needs_a_transaction_and_sane_input(q):
    async with q.pool.acquire() as conn:
        with pytest.raises(RuntimeError):
            await q.submit(conn, ALICE)
        async with conn.transaction():
            with pytest.raises(WorkQueueError, match="Size"):
                await q.submit(conn, ALICE, size=0)
            with pytest.raises(WorkQueueError, match="too large"):
                await q.submit(conn, ALICE, {"x": "y" * PAYLOAD_MAX})
            with pytest.raises(WorkQueueError, match="JSON object"):
                await q.submit(conn, ALICE, ["not", "a", "dict"])  # type: ignore[arg-type]


async def test_idempotent_submit(q, pool):
    a = await _submit(q, ALICE, idempotency_key="job:1")
    b = await _submit(q, ALICE, idempotency_key="job:1")
    assert a.id == b.id
    with pytest.raises(WorkQueueError, match="another item"):
        await _submit(WorkQueue(pool, "other"), ALICE, idempotency_key="job:1")


async def test_submit_rolls_back_with_its_charge(q, economy):
    await economy.register(ALICE)
    with pytest.raises(RuntimeError):
        async with q.pool.acquire() as conn, conn.transaction():
            await economy.hold(conn, ALICE, pb(10))
            await q.submit(conn, ALICE, {"a": 1})
            raise RuntimeError("caller failed after queueing")
    assert await q.items(ALICE) == []
    assert await economy.balance(ALICE) == pb(100)


async def test_queues_and_lanes_are_separate(q, pool):
    other = WorkQueue(pool, "train")
    a = await _submit(q, ALICE, lane="fast")
    b = await _submit(other, ALICE)
    assert await q.poll("w", capacity=4) == []  # wrong lane
    assert _ids(await q.poll("w", capacity=4, lane="fast")) == [a.id]
    assert _ids(await other.poll("w", capacity=4)) == [b.id]
    with pytest.raises(NotFound):
        await q.get(b.id)


async def test_never_to_the_owner_own_worker(q):
    item = await _submit(q, ALICE)
    assert await q.poll("alice-box", capacity=1, exclude_owner=ALICE) == []
    assert _ids(await q.poll("bob-box", capacity=1, exclude_owner=BOB)) == [item.id]


async def test_draining_worker_keeps_its_items_and_takes_none(q):
    a = await _submit(q, ALICE)
    await q.poll("w", capacity=2)
    await _submit(q, ALICE)
    assert _ids(await q.poll("w", capacity=2, running=[a.id], accept=False)) == [a.id]


# ----------------------------------------------------------- capacity & fairness

async def test_worker_fills_up_to_capacity(q):
    items = [await _submit(q, ALICE) for _ in range(5)]
    assert _ids(await q.poll("w", capacity=4)) == _ids(items[:4])
    await _complete(q, items[0].id, ok=True)
    assert _ids(await q.poll("w", capacity=4)) == _ids(items[1:])


async def test_big_item_holds_the_worker_instead_of_starving(q):
    small = await _submit(q, ALICE)
    await q.poll("w", capacity=4)
    big = await _submit(q, ALICE, size=4)
    later = await _submit(q, ALICE)
    assert _ids(await q.poll("w", capacity=4)) == [small.id]  # 3 free, but `big` is next
    await _complete(q, small.id, ok=True)
    assert _ids(await q.poll("w", capacity=4)) == [big.id]
    assert (await q.get(later.id)).status == "queued"


async def test_item_bigger_than_a_worker_lets_others_pass(q):
    huge = await _submit(q, ALICE, size=8)
    small = await _submit(q, ALICE)
    assert _ids(await q.poll("small-box", capacity=2)) == [small.id]
    assert _ids(await q.poll("big-box", capacity=8)) == [huge.id]


async def test_fair_share_per_owner(pool):
    q = WorkQueue(pool, "render", max_leased_per_owner=2)
    a = [await _submit(q, ALICE) for _ in range(3)]
    c = await _submit(q, CAROL)
    assert _ids(await q.poll("w", capacity=4)) == [a[0].id, a[1].id, c.id]
    await _complete(q, a[0].id, ok=True)
    assert _ids(await q.poll("w", capacity=4)) == [a[1].id, a[2].id, c.id]
    with pytest.raises(WorkQueueError, match="at most 2"):
        await _submit(q, ALICE, size=3)  # could never start


async def test_queue_cap_per_owner(pool):
    q = WorkQueue(pool, "render", max_queued_per_owner=2)
    first = await _submit(q, ALICE, idempotency_key="1")
    await _submit(q, ALICE)
    with pytest.raises(WorkQueueError, match="2 items queued"):
        await _submit(q, ALICE)
    assert (await _submit(q, ALICE, idempotency_key="1")).id == first.id  # a retry is fine
    await _submit(q, BOB)  # others aren't affected


# ------------------------------------------------------------------- leases

async def test_lost_item_goes_back_to_the_queue(q, pool):
    item = await _submit(q, ALICE)
    await q.poll("dead", capacity=1)
    await _expire(pool, item.id)
    assert await q.reap() == Reaped(requeued=1)
    back = await q.get(item.id)
    assert (back.status, back.worker, back.attempts) == ("queued", None, 1)
    [moved] = await q.poll("alive", capacity=1)
    assert (moved.id, moved.attempts) == (item.id, 2)
    with pytest.raises(NotFound):
        await _complete(q, item.id, ok=True, worker="dead")  # the old worker can't settle it
    assert await q.poll("dead", capacity=1, running=[item.id], accept=False) == []  # and is told to drop it
    assert (await _complete(q, item.id, ok=True, worker="alive")).status == "done"


async def test_lost_too_often_fails_and_calls_back(pool, economy):
    q = WorkQueue(pool, "render", max_attempts=2)
    await economy.register(ALICE)
    async with pool.acquire() as conn, conn.transaction():
        await economy.hold(conn, ALICE, pb(10))
        item = await q.submit(conn, ALICE)

    async def refund(conn, failed):
        await economy.refund(conn, failed.owner_id, pb(10))

    for expected in (Reaped(requeued=1), Reaped(failed=1)):
        await q.poll("w", capacity=1)
        await _expire(pool, item.id)
        assert await q.reap(on_failed=refund) == expected
    failed = await q.get(item.id)
    assert failed.status == "failed" and "2 times" in failed.result["error"]
    assert await economy.balance(ALICE) == pb(100)
    assert (await economy.audit()).ok


async def test_only_renewed_items_keep_their_lease(q, pool):
    kept, forgotten = await _submit(q, ALICE), await _submit(q, ALICE)
    await q.poll("w", capacity=2)
    await _expire(pool, kept.id, forgotten.id)
    assert await q.renew("w", [kept.id, forgotten.id + 999]) == 1
    assert await q.reap() == Reaped(requeued=1)
    assert (await q.get(kept.id)).status == "leased"
    assert (await q.get(forgotten.id)).status == "queued"
    assert await q.renew("w", []) == 0
    with pytest.raises(WorkQueueError):
        await q.renew("w", list(range(1, 300)))


async def test_complete_and_cancel_rules(q):
    item = await _submit(q, ALICE)
    with pytest.raises(WorkQueueError, match="not running"):
        await _complete(q, item.id, ok=True)
    async with q.pool.acquire() as conn, conn.transaction():
        with pytest.raises(NotFound):
            await q.cancel(conn, item.id, owner_id=BOB)
        assert (await q.cancel(conn, item.id, owner_id=ALICE)).status == "cancelled"
    async with q.pool.acquire() as conn, conn.transaction():
        with pytest.raises(WorkQueueError, match="Only queued"):
            await q.cancel(conn, item.id)
    with pytest.raises(NotFound):
        await _complete(q, 999_999, ok=True)


async def test_stats(q):
    for size in (1, 1, 2):
        await _submit(q, ALICE, size=size)
    await _submit(q, ALICE, lane="fast")
    await q.poll("w", capacity=2)
    [default, fast] = await q.stats()
    assert (default.lane, default.leased, default.leased_size, default.queued, default.queued_size) == ("", 2, 2, 1, 2)
    assert default.oldest_wait_seconds is not None
    assert (fast.lane, fast.queued, fast.leased) == ("fast", 1, 0)


# -------------------------------------------------------------- concurrency

async def test_concurrent_workers_never_overfill_or_double_lease(pool):
    q = WorkQueue(pool, "render", max_leased_per_owner=4)
    rng = random.Random(11)
    workers = {"a": 4, "b": 4, "c": 2, "d": 1}
    owners = list(range(400, 408))
    items = await asyncio.gather(
        *(_submit(q, o, {"n": n}, size=rng.choice((1, 1, 2, 4))) for o in owners for n in range(3))
    )
    for _ in range(60):
        polled = await asyncio.gather(*(q.poll(w, capacity=c) for w, c in workers.items()))
        seen: set[int] = set()
        per_owner: dict[int, int] = {}
        for (w, c), mine in zip(workers.items(), polled, strict=True):
            assert sum(i.size for i in mine) <= c
            for i in mine:
                assert i.id not in seen and i.worker == w
                seen.add(i.id)
                per_owner[i.owner_id] = per_owner.get(i.owner_id, 0) + i.size
        assert all(n <= 4 for n in per_owner.values())
        if not seen:
            break
        finish = rng.sample(sorted(seen), k=max(1, len(seen) // 2))
        await asyncio.gather(*(_complete(q, i, ok=True) for i in finish))
    assert {(await q.get(i.id)).status for i in items} == {"done"}
