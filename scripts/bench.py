"""How fast is the ledger, and does it survive a crash?

    python scripts/bench.py [--seconds 10] [--clients 32] [--wallets 1000] [--fee-bps 0]

Runs on its own throwaway Postgres with stock settings (fsync on), on this machine.

1. Load: clients send payments between random wallets as fast as they can.
2. Crash: same load, and the database is killed without warning (`pg_ctl stop -m immediate`,
   no shutdown checkpoint). Clients retry what they were doing with the same idempotency key.
   Afterwards: every payment a client was told went through is there, exactly once, and the
   full audit passes.

Exit 1 if anything is missing, doubled or out of balance.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import platform
import random
import sys
import tempfile
import time
from pathlib import Path

import asyncpg

from polybit import chain
from polybit.config import Settings
from polybit.db import create_pool, migrate
from polybit.economy import Economy
from polybit.errors import InsufficientFunds
from polybit.localdb import Cluster
from polybit.money import pb

# Everything a client sees from a database that is dying, dead or coming back.
GONE = (
    OSError, TimeoutError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.OperatorInterventionError,
    asyncpg.InternalClientError,
)


async def load(economy: Economy, wallets: int, clients: int, seconds: float, tag: str):
    """Returns (latencies of acknowledged payments, {idempotency key: journal id}, retries)."""
    latencies: list[float] = []
    acked: dict[str, int] = {}
    retries = 0
    end = time.perf_counter() + seconds

    async def client(n: int) -> None:
        nonlocal retries
        rng = random.Random(n)  # noqa: S311  load pattern, not a secret
        i = 0
        while time.perf_counter() < end:
            i += 1
            key = f"{tag}:{n}:{i}"
            sender, receiver = rng.sample(range(1, wallets + 1), 2)
            amount = rng.randint(1, pb(1))
            started = time.perf_counter()
            while True:
                try:
                    acked[key] = (await economy.pay(sender, receiver, amount, idempotency_key=key)).journal_id
                    latencies.append(time.perf_counter() - started)
                except InsufficientFunds:
                    pass
                except GONE:
                    retries += 1
                    await asyncio.sleep(0.05)
                    continue
                break

    await asyncio.gather(*(client(n) for n in range(clients)))
    return latencies, acked, retries


def percentile(values: list[float], p: float) -> float:
    return sorted(values)[min(len(values) - 1, int(len(values) * p))] * 1000


async def bench(cluster: Cluster, args: argparse.Namespace) -> int:
    pool = await create_pool(cluster.url(), min_size=args.clients, max_size=args.clients)
    await migrate(pool)
    economy = Economy(pool, Settings(signup_grant=pb(1000), transfer_fee_bps=args.fee_bps))
    for start in range(1, args.wallets + 1, 50):
        await asyncio.gather(*(economy.register(u) for u in range(start, min(start + 50, args.wallets + 1))))

    print(f"{platform.system()} {platform.machine()}, {os.cpu_count()} threads, Python {platform.python_version()}, "
          f"Postgres {await pool.fetchval('SHOW server_version')}")
    print(f"{args.clients} clients, {args.wallets} wallets, {args.seconds:g}s, fee {args.fee_bps} bps, "
          f"fsync {await pool.fetchval('SHOW fsync')}\n")

    latencies, _, _ = await load(economy, args.wallets, args.clients, args.seconds, "load")
    print(f"load    {len(latencies) / args.seconds:,.0f} payments/s   "
          f"p50 {percentile(latencies, .5):.1f} ms   p99 {percentile(latencies, .99):.1f} ms")
    started = time.perf_counter()
    sealed = 0
    while (block := await chain.seal_block(pool)) is not None:
        sealed += block.tx_count
    print(f"seal    {sealed:,} entries in {time.perf_counter() - started:.2f}s")

    running = asyncio.create_task(load(economy, args.wallets, args.clients, args.seconds, "crash"))
    await asyncio.sleep(args.seconds / 2)
    await asyncio.to_thread(cluster._ctl, "stop", "-m", "immediate")
    down = time.perf_counter()
    await asyncio.to_thread(cluster.start)
    down = time.perf_counter() - down
    _, acked, retries = await running
    print(f"crash   killed mid-load, back after {down:.1f}s, {retries} retries, {len(acked):,} payments acknowledged")

    rows = await pool.fetch("SELECT id, idempotency_key FROM journal WHERE idempotency_key LIKE 'crash:%'")
    found = {r["idempotency_key"]: r["id"] for r in rows}
    lost = sum(found.get(key) != journal_id for key, journal_id in acked.items())
    extra = len(found) - len(acked)
    started = time.perf_counter()
    report = await economy.audit()
    print(f"check   lost {lost}, doubled {len(rows) - len(found)}, unexpected {extra}")
    print(f"audit   {report.journal_entries:,} entries in {time.perf_counter() - started:.1f}s: "
          f"{'ok' if report.ok else report.problems[:3]}")
    await pool.close()
    return 0 if report.ok and not lost and not extra else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Ledger load and crash test on a throwaway database.")
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--clients", type=int, default=32)
    parser.add_argument("--wallets", type=int, default=1000)
    parser.add_argument("--fee-bps", type=int, default=0, help="above 0, every payment also updates the treasury row")
    args = parser.parse_args()
    logging.getLogger("asyncpg").setLevel(logging.CRITICAL)  # it's loud about the crash we cause
    with tempfile.TemporaryDirectory(prefix="polybit-bench-", ignore_cleanup_errors=True) as folder:
        cluster = Cluster(Path(folder))
        cluster.start()
        port = cluster.url().rsplit(":", 1)[1].split("/")[0]
        cluster.fixed_port = int(port)  # come back on the same port after the crash
        try:
            return asyncio.run(bench(cluster, args))
        finally:
            cluster.stop()


if __name__ == "__main__":
    sys.exit(main())
