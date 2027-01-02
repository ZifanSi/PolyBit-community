"""Verified compute rental (polybit.contrib.compute) and the signed escrow it takes."""

import asyncio
import json
import time

import aiohttp
import asyncpg
import pytest
from aiohttp.test_utils import TestClient, TestServer

from polybit import extensions, signing, wallet_cli
from polybit.bot.client import PolyBitBot
from polybit.config import ConfigError, Settings
from polybit.contrib import compute
from polybit.contrib.compute import api, tasks
from polybit.contrib.compute import rig as rig_client
from polybit.contrib.compute.cog import ComputeCog, parse_args
from polybit.contrib.compute.market import Market, MarketSettings, RentError, signed_bytes
from polybit.errors import InsufficientFunds, InvalidTransfer, NotFound, SelfCustody
from polybit.money import pb
from polybit.workqueue import WorkQueueError

RENTER, OWNERS = 101, [201, 202, 203, 204]
JOB = ("primes", {"start": 2, "end": 100})
RIGHT, WRONG = {"count": 25, "sum": "1060"}, {"count": 1, "sum": "2"}


@pytest.fixture
async def market(pool, economy):
    await extensions.migrate_all(pool, [compute])
    await economy.register(RENTER)
    return Market(economy, MarketSettings())


async def _rigs(market, owners):
    return [await market.add_rig(o, signing.public_bytes(signing.new_key())) for o in owners]


async def _take(market, rig):
    jobs = await market.poll(rig, [])
    return jobs[0].id if jobs else None


# ------------------------------------------------------------------------- tasks


def test_tasks_give_known_answers():
    assert tasks.run(*JOB) == RIGHT
    brute = [n for n in range(1000, 2000) if all(n % d for d in range(2, 45))]
    assert tasks.run("primes", {"start": 1000, "end": 1999}) == {"count": len(brute), "sum": str(sum(brute))}
    assert tasks.run("matmul", {"n": 8, "seed": 1}) == tasks.run("matmul", {"n": 8, "seed": 1})
    assert tasks.run("matmul", {"n": 8, "seed": 1}) != tasks.run("matmul", {"n": 8, "seed": 2})


@pytest.mark.parametrize(
    "task, args",
    [("rm", {}), ("primes", {}), ("primes", {"start": 2, "end": 10**13}), ("primes", {"start": 5, "end": 4}),
     ("primes", {"start": 2, "end": 9_000_000}), ("primes", {"start": "2", "end": 3}),
     ("matmul", {"n": 999, "seed": 1}),
     ("matmul", {"n": True, "seed": 1}), ("primes", [1, 2])],
)
def test_bad_jobs_are_refused(task, args):
    with pytest.raises(tasks.TaskError):
        tasks.check(task, args)


# ---------------------------------------------------------------- paying and agreeing


async def test_agreeing_rigs_get_paid(market, economy):
    rental = await market.rent(RENTER, *JOB)
    assert (await economy.supply()).escrow == pb(3)
    for rig in await _rigs(market, OWNERS[:3]):
        await market.report(rig, await _take(market, rig), RIGHT)
    done = await market.rental(RENTER, rental.id)
    assert (done.status, done.answer) == ("done", RIGHT)
    assert [await economy.balance(o) for o in OWNERS[:3]] == [pb(1)] * 3
    assert (await economy.supply()).escrow == 0
    assert (await economy.audit()).ok


async def test_a_liar_earns_nothing_and_the_renter_gets_that_share_back(market, economy):
    rental = await market.rent(RENTER, *JOB)
    rigs = await _rigs(market, OWNERS[:3])
    for rig, answer in zip(rigs, (WRONG, RIGHT, RIGHT), strict=True):
        await market.report(rig, await _take(market, rig), answer)
    assert (await market.rental(RENTER, rental.id)).answer == RIGHT
    assert [await economy.balance(o) for o in OWNERS[:3]] == [0, pb(1), pb(1)]
    assert await economy.balance(RENTER) == pb(98)
    assert [(await market.rigs(o))[0].disagreed for o in OWNERS[:3]] == [1, 0, 0]


async def test_no_majority_means_full_refund(market, economy):
    rental = await market.rent(RENTER, *JOB)
    for rig, answer in zip(await _rigs(market, OWNERS[:3]), (WRONG, RIGHT, None), strict=True):
        await market.report(rig, await _take(market, rig), answer)
    assert (await market.rental(RENTER, rental.id)).status == "failed"
    assert await economy.balance(RENTER) == pb(100)


async def test_one_person_cant_take_two_copies(market):
    await market.rent(RENTER, *JOB)
    a1, a2, b = await _rigs(market, [OWNERS[0], OWNERS[0], OWNERS[1]])
    got = await asyncio.gather(_take(market, a1), _take(market, a2))  # both machines at once
    assert sorted(g is None for g in got) == [False, True]
    assert await _take(market, b) is not None


async def test_never_on_the_renters_own_rig(market):
    await market.rent(RENTER, *JOB)
    [mine] = await _rigs(market, [RENTER])
    assert await _take(market, mine) is None


async def test_last_two_answers_at_once_settle_exactly_once(market, economy):
    for _ in range(8):
        rental = await market.rent(RENTER, *JOB)
        rigs = await _rigs(market, OWNERS[:3])
        jobs = [await _take(market, r) for r in rigs]
        await asyncio.gather(*(market.report(r, j, RIGHT) for r, j in zip(rigs, jobs, strict=True)))
        assert (await market.rental(RENTER, rental.id)).status == "done"
        for r in rigs:
            await market.remove_rig(r.owner_id, r.id)
    assert await economy.balance(OWNERS[0]) == pb(8)
    assert (await economy.supply()).escrow == 0


async def test_a_rig_that_vanishes(market, economy, pool):
    rental = await market.rent(RENTER, *JOB)
    gone, *rest = await _rigs(market, OWNERS)
    lost = await _take(market, gone)
    for rig in rest[:2]:
        await market.report(rig, await _take(market, rig), RIGHT)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE work_items SET lease_until = now() - interval '1s' WHERE id = $1", lost)
    assert (await market.reap()).requeued == 1
    with pytest.raises(NotFound):
        await market.report(gone, lost, RIGHT)
    assert await _take(market, rest[2]) == lost
    await market.report(rest[2], lost, RIGHT)
    assert (await market.rental(RENTER, rental.id)).status == "done"
    with pytest.raises(WorkQueueError):
        await market.report(rest[2], lost, RIGHT)  # no second payday
    assert await economy.balance(OWNERS[0]) == 0


async def test_copy_lost_for_good_still_settles(market, economy, pool):
    await market.rent(RENTER, *JOB)
    gone, *rest = await _rigs(market, OWNERS[:3])
    await _take(market, gone)
    for rig in rest:
        await market.report(rig, await _take(market, rig), RIGHT)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE work_items SET lease_until = now() - interval '1s', attempts = max_attempts "
                           "WHERE status = 'leased'")
    assert (await market.reap()).failed == 1  # two of three agree: enough
    assert await economy.balance(RENTER) == pb(98)


async def test_cancel(market, economy):
    rental = await market.rent(RENTER, *JOB)
    with pytest.raises(NotFound):
        await market.cancel(OWNERS[0], rental.id)
    assert (await market.cancel(RENTER, rental.id)).status == "cancelled"
    assert await economy.balance(RENTER) == pb(100)
    with pytest.raises(RentError):
        await market.cancel(RENTER, rental.id)
    started = await market.rent(RENTER, *JOB)
    [rig] = await _rigs(market, OWNERS[:1])
    await _take(market, rig)
    with pytest.raises(RentError, match="Too late"):
        await market.cancel(RENTER, started.id)


async def test_retry_and_no_money(market, economy):
    a, b = await asyncio.gather(*(market.rent(RENTER, *JOB, key="k") for _ in range(2)))
    assert a.id == b.id and await economy.balance(RENTER) == pb(97)
    with pytest.raises(InsufficientFunds):
        await market.rent(999, *JOB)


async def test_rig_limits(market):
    await _rigs(market, [OWNERS[0]] * 4)
    with pytest.raises(RentError, match="already have 4"):
        await _rigs(market, [OWNERS[0]])
    key = signing.public_bytes(signing.new_key())
    await market.add_rig(OWNERS[1], key)
    with pytest.raises(RentError, match="in use"):
        await market.add_rig(OWNERS[2], key)
    with pytest.raises(RentError):
        await market.add_rig(OWNERS[2], b"short")
    with pytest.raises(NotFound):
        await market.remove_rig(OWNERS[2], 1)


def test_settings(monkeypatch):
    monkeypatch.setenv("PB_RENT_PRICE", "2.5")
    assert MarketSettings.from_env().price == pb("2.5")
    for copies in ("1", "4", "x"):  # an even number can tie
        monkeypatch.setenv("PB_RENT_COPIES", copies)
        with pytest.raises(ConfigError):
            MarketSettings.from_env()


# --------------------------------------------------------- renting from your own key


@pytest.fixture
async def wallet_key(market, economy):
    key = signing.new_key()
    bind = signing.bind_payload(chain="polybit", user_id=RENTER, pubkey=signing.public_bytes(key))
    await economy.bind_key(RENTER, signing.sign(key, bind))
    return key


def _hold(key, market, *, nonce=1, amount=3_000_000, ref=None, chain="polybit", exp=None):
    return signing.sign(key, signing.hold_payload(
        chain=chain, sender_id=RENTER, amount=amount, ref=ref or market.ref(*JOB), nonce=nonce, expires_at=exp))


async def test_self_custody_wallet_rents_with_a_signature(market, economy, wallet_key):
    with pytest.raises(SelfCustody):
        await market.rent(RENTER, *JOB)  # the bot can't do it on its own word
    token = _hold(wallet_key, market)
    rental = await market.rent(RENTER, *JOB, token=token)
    assert (await market.rent(RENTER, *JOB, token=token)).id == rental.id  # pasted twice, charged once
    assert await economy.balance(RENTER) == pb(97)
    assert (await economy.wallet_key(RENTER)).next_nonce == 2
    for rig in await _rigs(market, OWNERS[:3]):
        await market.report(rig, await _take(market, rig), RIGHT)
    assert (await market.rental(RENTER, rental.id)).status == "done"
    assert (await economy.audit()).ok


async def test_a_signed_payment_buys_only_what_it_says(market, economy, wallet_key):
    other = ("primes", {"start": 2, "end": 101})
    refused = [
        (other, _hold(wallet_key, market)),                       # a different job
        (JOB, _hold(wallet_key, market, amount=pb(2))),           # a different price
        (JOB, _hold(wallet_key, market, nonce=2)),
        (JOB, _hold(wallet_key, market, chain="other")),
        (JOB, _hold(wallet_key, market, exp=1)),
        (JOB, _hold(signing.new_key(), market)),                  # someone else's key
        (JOB, signing.sign(wallet_key, signing.transfer_payload(  # a transfer isn't a hold
            chain="polybit", sender_id=RENTER, payouts=[(OWNERS[0], pb(3))], nonce=1))),
    ]
    for job, token in refused:
        with pytest.raises((InvalidTransfer, signing.SignatureError)):
            await market.rent(RENTER, *job, token=token)
    with pytest.raises(InvalidTransfer, match="different wallet"):
        await market.rent(OWNERS[0], *JOB, token=_hold(wallet_key, market))  # paying for a stranger
    with pytest.raises(signing.SignatureError):
        await economy.submit(_hold(wallet_key, market))  # and a hold isn't a transfer
    assert await economy.balance(RENTER) == pb(100)
    assert (await economy.wallet_key(RENTER)).next_nonce == 1  # nothing used up


async def test_audit_catches_an_edited_hold(market, economy, wallet_key, pool):
    await market.rent(RENTER, *JOB, token=_hold(wallet_key, market))
    async with pool.acquire() as conn:
        await conn.execute("SET session_replication_role = replica")
        await conn.execute("UPDATE postings SET amount = amount * 2 WHERE journal_id = "
                           "(SELECT id FROM journal WHERE kind = 'escrow-hold')")
        await conn.execute("SET session_replication_role = DEFAULT")
    assert any("moves different amounts than were signed" in p for p in (await economy.audit()).problems)


async def test_cli_signs_a_hold(market, wallet_key, tmp_path, capsys):
    path = tmp_path / "k"
    signing.save_key(wallet_key, path)
    assert wallet_cli.main(["--key", str(path), "hold", "--from", str(RENTER), "--amount", "3",
                            "--for", market.ref(*JOB), "--nonce", "1"]) == 0
    assert (await market.rent(RENTER, *JOB, token=capsys.readouterr().out.strip())).status == "open"


# ------------------------------------------------------------------ rigs over HTTP


@pytest.fixture
async def node(market):
    bot = PolyBitBot(Settings())
    api.add_routes(bot.http_app, market)
    client = TestClient(TestServer(bot.http_app))
    await client.start_server()
    yield client
    await client.close()


async def test_real_rigs_end_to_end(market, economy, node):
    rental = await market.rent(RENTER, "matmul", {"n": 16, "seed": 7})
    async with aiohttp.ClientSession() as session:
        for owner in OWNERS[:3]:
            key = signing.new_key()
            rig = await market.add_rig(owner, signing.public_bytes(key))
            client = rig_client.Rig(session, str(node.make_url("")), rig.id, key)
            assert await client.step()
            assert not await client.step()
    done = await market.rental(RENTER, rental.id)
    assert done.status == "done" and done.answer == tasks.run("matmul", {"n": 16, "seed": 7})
    assert (await economy.audit()).ok


async def test_long_job_keeps_its_lease(market, node, monkeypatch):
    await market.rent(RENTER, *JOB)
    key = signing.new_key()
    rig = await market.add_rig(OWNERS[0], signing.public_bytes(key))
    monkeypatch.setattr(rig_client.tasks, "run", lambda task, args: time.sleep(0.3) or RIGHT)
    async with aiohttp.ClientSession() as session:
        client = rig_client.Rig(session, str(node.make_url("")), rig.id, key, every=0.05)
        calls = []
        real = client.call

        async def spy(path, **fields):
            calls.append((path, fields.get("running")))
            return await real(path, **fields)

        client.call = spy
        assert await client.step()
    assert sum(path == "/rigs/poll" and bool(running) for path, running in calls) >= 2
    assert calls[-1][0] == "/rigs/result"


async def test_requests_must_be_signed_fresh_and_used_once(market, node):
    key = signing.new_key()
    rig = await market.add_rig(OWNERS[0], signing.public_bytes(key))
    now = int(time.time() * 1000)

    async def post(body, *, path="/rigs/poll", signer=key, network="polybit", signed_path=None, raw=None):
        raw = raw if raw is not None else json.dumps(body).encode()
        sig = signer.sign(signed_bytes(network, signed_path or path, raw)).hex()
        return (await node.post(path, data=raw, headers={"X-Rig-Signature": sig})).status

    good = {"rig": rig.id, "at_ms": now}
    assert await post(good) == 200
    assert await post(good) == 401  # replayed
    assert await post({**good, "at_ms": now - 1}) == 401  # older than the last one
    assert await post({**good, "at_ms": now + 3_600_000}) == 401
    later = {**good, "at_ms": now + 1000}
    assert await post(later, signer=signing.new_key()) == 401
    assert await post(later, network="other") == 401
    assert await post(later, signed_path="/rigs/result") == 401  # signed for another endpoint
    assert await post({**later, "rig": 999}) == 401
    assert await post({"rig": rig.id}) == 400
    assert await post(None, raw=b"{") == 400
    assert await post(None, raw=b"x" * 20_000) == 413
    assert await post({**later, "running": "1"}) == 400
    assert await post({**good, "at_ms": now + 2000, "job": 1, "answer": 5}, path="/rigs/result") == 400
    assert await post({**good, "at_ms": now + 3000, "job": 1, "answer": None}, path="/rigs/result") == 404
    await market.remove_rig(OWNERS[0], rig.id)
    assert await post({**good, "at_ms": now + 4000}) == 401


def test_rig_cli(tmp_path, capsys):
    path = str(tmp_path / "rig.key")
    assert rig_client.main(["--key", path, "keygen"]) == 0
    assert len(capsys.readouterr().out.split()[-1]) == 64
    assert rig_client.main(["--key", path, "keygen"]) == 1
    assert rig_client.main(["--key", path + "x", "run", "--url", "https://n.example", "--id", "1"]) == 1
    with pytest.raises(SystemExit):
        rig_client.main(["run", "--url", "http://n.example", "--id", "1"])


def test_parse_args():
    assert parse_args("start=2 end=9") == {"start": 2, "end": 9}
    for bad in ("start", "a=b", "a=1 a=2", "a=-1"):
        with pytest.raises(RentError):
            parse_args(bad)


async def test_loads_as_an_extension(pool, economy, monkeypatch):
    monkeypatch.setattr(ComputeCog, "cog_load", lambda self: asyncio.sleep(0))
    bot = PolyBitBot(Settings())
    bot.economy, bot.pool = economy, pool
    modules = extensions.load(("polybit.contrib.compute",))
    assert await extensions.migrate_all(pool, modules) == ["polybit.contrib.compute.migrations:0001_rentals"]
    await extensions.setup_all(bot, modules)
    assert {c.name for c in bot.tree.get_commands()} == {"rent", "rig"}
    async with pool.acquire() as conn:
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("UPDATE rentals SET status = 'x'; INSERT INTO rentals "
                               "(renter_id, hold_id, task, args, copies, price) VALUES (1, 1, 'x', '{}', 2, 1)")
