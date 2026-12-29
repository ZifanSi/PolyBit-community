"""Signed blocks, receipts and the light node."""

import copy
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from polybit import anchor, chain, ledger, light, light_cli, signing
from polybit.__main__ import main
from polybit.bot.client import PolyBitBot
from polybit.config import ConfigError, Settings
from polybit.money import pb

ALICE, BOB = 101, 102
KEY, OTHER = signing.new_key(), signing.new_key()
PUB = signing.public_bytes(KEY)


async def _blocks(economy, pool, n, *, key=KEY, per_block=1):
    """n blocks of `per_block` payments. Returns the last payment's id."""
    await economy.register(ALICE)
    txid = None
    for _ in range(n):
        for _ in range(per_block):
            txid = (await economy.pay(ALICE, BOB, pb(1), memo="café")).journal_id
        await chain.seal_block(pool, signer=key)
    return txid


def _from_db(pool):
    async def fetch(start, limit):
        return [light.parse_header(light.header_json(b)) for b in await light.headers(pool, start, limit)]

    return fetch


async def _rewrite_history(pool, height, *, key):
    """The operator edits an entry in block `height`, then rebuilds and re-signs every block after it."""
    async with pool.acquire() as conn:
        await conn.execute("SET session_replication_role = replica")  # skip append-only triggers
        jid = await conn.fetchval("SELECT journal_id FROM block_entries WHERE height = $1 AND position = 0", height)
        await conn.execute("UPDATE journal SET memo = 'edited' WHERE id = $1", jid)
        row = await conn.fetchrow(ledger.ENTRY_QUERY + " WHERE j.id = $1 GROUP BY j.id", jid)
        await conn.execute("UPDATE journal SET hash = $2 WHERE id = $1", jid, ledger.recompute(row))
        prev = await conn.fetchval("SELECT hash FROM blocks WHERE height = $1", height - 1) or chain.GENESIS
        for b in await conn.fetch("SELECT * FROM blocks WHERE height >= $1 ORDER BY height", height):
            root = chain.merkle_root(await chain.leaves(conn, b["height"]))
            digest = chain.block_hash(height=b["height"], prev_hash=prev, merkle=root,
                                      tx_count=b["tx_count"], created_at=b["created_at"])
            await conn.execute("UPDATE blocks SET hash = $2, prev_hash = $3, merkle_root = $4 WHERE height = $1",
                               b["height"], digest, prev, root)
            await conn.execute("UPDATE block_signatures SET signature = $2 WHERE height = $1",
                               b["height"], key.sign(chain._signed_bytes("polybit", digest)))
            prev = digest
        await conn.execute("SET session_replication_role = DEFAULT")


# ------------------------------------------------------------------ signed blocks


async def test_blocks_are_signed(economy, pool):
    await _blocks(economy, pool, 1)
    b = await chain.get_block(pool)
    assert b.signer == PUB and chain.signature_ok(b)
    assert (await economy.audit()).ok


async def test_audit_catches_a_bad_block_signature(economy, pool):
    await _blocks(economy, pool, 1)
    async with pool.acquire() as conn:
        await conn.execute("SET session_replication_role = replica")
        await conn.execute("UPDATE block_signatures SET signature = $1", bytes(64))
        await conn.execute("SET session_replication_role = DEFAULT")
    assert "Block #1 signature doesn't verify." in (await economy.audit()).problems


async def test_signing_can_start_on_an_existing_chain(economy, pool, tmp_path):
    await _blocks(economy, pool, 2, key=None)
    await _blocks(economy, pool, 1)
    store = light.HeaderFile(tmp_path / "h")
    assert (await light.sync(store, _from_db(pool))).added == 3
    assert store.signer == PUB
    assert (await economy.audit()).ok


def test_block_key_setting():
    with pytest.raises(ConfigError, match="PB_BLOCK_KEY"):
        Settings(block_key="nope").validate()
    seed = KEY.private_bytes_raw().hex()
    s = Settings(block_key=seed)
    s.validate()
    assert seed not in repr(s)


# ---------------------------------------------------------------------- receipts


@pytest.mark.parametrize("per_block", [1, 2, 3, 5, 8])
async def test_receipt_for_every_position(economy, pool, per_block):
    last = await _blocks(economy, pool, 1, per_block=per_block)
    for txid in range(last - per_block, last + 1):  # the signup grant too
        data = json.loads(json.dumps(await light.make_receipt(pool, txid)))
        check = light.check_receipt(data, signer=PUB)
        assert check.ok and check.entry["id"] == txid


async def test_receipt_needs_a_trust_root(economy, pool, tmp_path):
    data = await light.make_receipt(pool, await _blocks(economy, pool, 2))
    assert not light.check_receipt(data).ok  # adds up, but anyone can build a chain
    assert not light.check_receipt(data, signer=signing.public_bytes(OTHER)).ok
    store = light.HeaderFile(tmp_path / "h")
    await light.sync(store, _from_db(pool))
    assert light.check_receipt(data, followed=store.by_height()).trusted_by == ["your copy of the chain"]


async def test_tampered_receipts_fail(economy, pool):
    good = await light.make_receipt(pool, await _blocks(economy, pool, 1, per_block=3))

    def broken(change):
        bad = copy.deepcopy(good)
        change(bad)
        with pytest.raises(light.LightError):
            light.check_receipt(bad, signer=PUB)

    broken(lambda r: r["entry"].update(memo="other"))
    broken(lambda r: r["entry"]["legs"][0].__setitem__(1, -5))
    broken(lambda r: r.update(position=r["position"] ^ 1))
    broken(lambda r: r.update(position=r["position"] + 4))
    broken(lambda r: r["path"].pop())
    broken(lambda r: r["headers"][0].update(count=9))
    broken(lambda r: r["headers"][0].update(sig="00" * 64))
    broken(lambda r: r["headers"][0].update(network="other"))
    broken(lambda r: r.update(headers=[]))
    broken(lambda r: r.update(entry=[]))
    for junk in (None, [], {}, {"type": "polybit-receipt", "v": 1}):
        with pytest.raises(light.LightError):
            light.check_receipt(junk)


async def test_no_receipt_before_the_block(economy, pool):
    await economy.register(ALICE)
    txid = (await economy.pay(ALICE, BOB, pb(1))).journal_id
    assert await light.make_receipt(pool, txid) is None
    assert await light.make_receipt(pool, 999_999) is None


class _Chain:
    """An RPC that knows one anchor transaction."""

    def __init__(self, sender, data, status="0x1"):
        self.tx = {"from": sender, "input": "0x" + data.hex()}
        self.status = status

    async def call(self, method, *params):
        return self.tx if method == "eth_getTransactionByHash" else {"status": self.status}


async def test_receipt_runs_up_to_its_anchor(economy, pool):
    txid = await _blocks(economy, pool, 1)
    await _blocks(economy, pool, 2)
    top = await chain.get_block(pool)
    sender = "0x" + "ab" * 20
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO anchors (height, block_hash, chain_id, address, tx_hash, status, l1_block, settled_at)
            VALUES (3, $1, 84532, $2, $3, 'confirmed', 9, now())
            """,
            top.hash, sender, bytes(32),
        )
    data = await light.make_receipt(pool, txid)
    assert [h["height"] for h in data["headers"]] == [1, 2, 3]

    async def run(rpc, address=sender):
        check = light.check_receipt(data)
        await light.check_receipt_anchor(data, check, rpc, address)
        return check

    right = anchor.anchor_data(3, top.hash)
    assert (await run(_Chain(sender, right))).trusted_by == ["the public chain"]
    assert not (await run(_Chain(sender, right), address="0x" + "cd" * 20)).ok
    assert not (await run(_Chain(sender, right, status="0x0"))).ok
    assert not (await run(_Chain(sender, anchor.anchor_data(3, bytes(32))))).ok

    data["headers"][1:2] = []  # a gap in the run
    with pytest.raises(light.LightError, match="link"):
        light.check_receipt(data)


# --------------------------------------------------------------------- following


async def test_follow_appends_and_survives_a_torn_write(economy, pool, tmp_path):
    path = tmp_path / "h"
    await _blocks(economy, pool, 3)
    assert await light.sync(light.HeaderFile(path), _from_db(pool)) == light.Sync(added=3)
    assert await light.sync(light.HeaderFile(path), _from_db(pool)) == light.Sync()
    path.write_bytes(path.read_bytes()[:-20])  # killed mid-write
    store = light.HeaderFile(path)
    assert len(store.blocks) == 2
    assert (await light.sync(store, _from_db(pool))).added == 1
    assert len(light.HeaderFile(path).blocks) == 3
    path.write_text(path.read_text().replace('"count": 1', '"count": 2', 1))
    with pytest.raises(light.LightError):
        light.HeaderFile(path)


@pytest.mark.parametrize("height", [1, 3, 5])
async def test_rewritten_history_is_caught_with_proof(economy, pool, tmp_path, height):
    await _blocks(economy, pool, 5)
    store = light.HeaderFile(tmp_path / "h")
    await light.sync(store, _from_db(pool))
    await _rewrite_history(pool, height, key=KEY)
    assert (await economy.audit()).ok  # flawless from the inside: the database alone can't tell

    fork = (await light.sync(store, _from_db(pool))).fork
    assert fork.ours.height == fork.theirs.height == height
    assert fork.signed_twice
    saved = fork.as_json()
    assert light.parse_header(saved["ours"]).hash != light.parse_header(saved["theirs"]).hash
    assert len(store.blocks) == 5  # our copy is untouched


async def test_shorter_chain_is_reported(economy, pool, tmp_path):
    await _blocks(economy, pool, 5)
    store = light.HeaderFile(tmp_path / "h")
    full = _from_db(pool)
    await light.sync(store, full)
    for kept in (0, 1, 3, 4):
        async def cut(start, limit, kept=kept):
            return [b for b in await full(start, limit) if b.height <= kept]

        assert (await light.sync(store, cut)).behind == 5 - kept


async def test_signer_cant_change_or_vanish(economy, pool, tmp_path):
    await _blocks(economy, pool, 2)
    await _blocks(economy, pool, 1, key=OTHER)
    store = light.HeaderFile(tmp_path / "h")
    with pytest.raises(light.LightError, match="isn't signed by"):
        await light.sync(store, _from_db(pool))
    assert store.blocks == [] and not store.path.exists()  # all or nothing
    with pytest.raises(light.LightError, match="unexpected key"):
        await light.sync(store, _from_db(pool), signer=signing.public_bytes(OTHER))


# --------------------------------------------------------------- over HTTP, CLI


@pytest.fixture
async def node(economy, pool):
    bot = PolyBitBot(Settings())
    bot.economy, bot.pool = economy, pool
    client = TestClient(TestServer(bot.http_app))
    await client.start_server()
    yield client
    await client.close()


async def test_headers_endpoint(economy, pool, node):
    await _blocks(economy, pool, 3)
    body = await (await node.get("/chain/headers?from=2&limit=1")).json()
    assert [h["height"] for h in body["headers"]] == [2]
    assert set(body["headers"][0]) == {"height", "hash", "prev", "merkle", "count", "at", "network", "signer", "sig"}
    for bad in ("from=0", "limit=0", "limit=501", "from=x", f"from={2**63}"):
        assert (await node.get("/chain/headers?" + bad)).status == 400


async def test_headers_before_startup_is_503():
    client = TestClient(TestServer(PolyBitBot(Settings()).http_app))
    await client.start_server()
    assert (await client.get("/chain/headers")).status == 503
    await client.close()


async def test_cli_follow_then_check(economy, pool, node, tmp_path, capsys):
    import asyncio

    txid = await _blocks(economy, pool, 3)
    url, headers = str(node.make_url("")), str(tmp_path / "h.jsonl")
    receipt = tmp_path / "r.json"
    receipt.write_text(json.dumps(await light.make_receipt(pool, txid)))

    async def cli(*argv):
        code = await asyncio.to_thread(main, list(argv))
        return code, capsys.readouterr().out

    code, out = await cli("check", str(receipt), "--file", headers)
    assert code == 1 and "UNPROVEN" in out
    code, out = await cli("follow", url, "--file", headers, "--signer", PUB.hex())
    assert code == 0 and "+3  tip #3" in out and PUB.hex() in out
    code, out = await cli("check", str(receipt), "--file", headers)
    assert code == 0 and "OK: vouched for by your copy of the chain" in out

    await _rewrite_history(pool, 2, key=KEY)
    code, out = await cli("follow", url, "--file", headers)
    assert code == 1 and "HISTORY REWRITTEN at block #2" in out and "this is proof" in out
    assert (tmp_path / "h.fork.json").exists()


def test_cli_bad_input(tmp_path, capsys):
    junk = tmp_path / "junk.json"
    junk.write_text("not json")
    assert light_cli.main(["check", str(junk), "--file", str(tmp_path / "none")]) == 2
    for argv in (["follow", "http://node.example"], ["check", str(junk), "--rpc", "https://rpc.example"]):
        with pytest.raises(SystemExit):
            light_cli.main(argv)
    assert main(["blocks", "new-key"]) == 0
