<p align="center">
  <img src=".github/banner.svg" alt="polybit" width="720">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/coin-PB-76B900?style=flat-square&labelColor=0d1117" alt="coin PB">
  <img src="https://img.shields.io/badge/mining-GPU-76B900?style=flat-square&logo=nvidia&logoColor=white&labelColor=0d1117" alt="GPU mining">
  <img src="https://img.shields.io/badge/ledger-double--entry-76B900?style=flat-square&labelColor=0d1117" alt="double-entry ledger">
  <a href="https://discord.com/developers/docs/intro"><img src="https://img.shields.io/badge/network-Discord-5865F2?style=flat-square&logo=discord&logoColor=white&labelColor=0d1117" alt="Discord"></a>
  <img src="https://img.shields.io/badge/license-MIT-5865F2?style=flat-square&labelColor=0d1117" alt="MIT">
</p>

<p align="center"><b>Mine PB on your GPUs. Spend it on compute you don't own. Settled on-ledger, inside Discord.</b></p>

<p align="center">
  <img src=".github/flow.svg" alt="Three RTX 3070s mine PB, PB rents an H200" width="720">
</p>

## Spec

| Coin | PB, 6 decimals |
|---|---|
| Mining | GPU compute + daily `/mine` |
| Settlement | double-entry, append-only, balanced in the DB |
| Integrity | every tx SHA-256 hashed, `polybit audit` recomputes all |
| Blocks | every 10 min, Merkle root, linked to the previous block, hash posted to a channel |
| Custody | optional Ed25519 wallet keys, signed txs with nonces, nobody else can spend |
| Anchoring | latest block hash written to Base Sepolia, verifiable on basescan |
| Supply | minted on rewards, burnable, fully auditable |
| Network | Discord slash commands |

This repo is the node: bot + ledger. Rigs and the GPU market plug in as extensions.

## GPU nodes

The machines in the network right now: 11 nodes, 27 GPUs.

| Node | GPU | GPUs |
|---|---|---|
| 1 | NVIDIA H100 80GB | 4 |
| 2 | NVIDIA H100 80GB | 8 |
| 3 | NVIDIA H200 | 4 |
| 4 | NVIDIA RTX 6000 | 2 |
| 5 | NVIDIA L40S | 1 |
| 6 | NVIDIA RTX 5090 | 1 |
| 7 | NVIDIA RTX 5090 | 1 |
| 8 | NVIDIA RTX 5090 | 1 |
| 9 | NVIDIA RTX 5090 | 1 |
| 10 | NVIDIA RTX 4090 | 2 |
| 11 | NVIDIA RTX 3090 | 2 |

By model: 12× H100, 4× H200, 4× RTX 5090, 2× RTX 6000, 2× RTX 4090, 2× RTX 3090, 1× L40S.

## Run a node

```sh
# .env: PB_DISCORD_TOKEN, PB_ADMIN_IDS, PB_DB_PASSWORD (all settings in polybit/config.py)
docker compose up -d
```

`PB_API_PORT=9100` serves `/healthz` and Prometheus `/metrics` on localhost.

Anchor to Base: `polybit anchors new-key`, fund the address from a Base Sepolia faucet,
set `PB_ANCHOR_RPC_URL` (e.g. `https://sepolia.base.org`) and `PB_ANCHOR_KEY` in `.env`.
`polybit anchors` re-reads every anchor from the chain and checks it against the db.

## Backup

```sh
sh scripts/backup.sh                              # -> backups/*.dump, never committed
sh scripts/restore.sh backups/<file>.dump --yes   # wipes, restores, audits
```

## Wallet

`/getbalance` `/send` `/sendmany` `/mine` `/leaderboard` `/getinfo` `/pbadmin`

`/block` `/verify` check any tx against the chain yourself.

Self-custody: keep the key, sign offline, paste the result. Once a key is bound, `/send`,
admins and the database itself can't move that wallet's PB.

```sh
polybit wallet keygen                                      # ~/.polybit/wallet.key, never leaves your machine
polybit wallet bind --user <your discord id>               # -> /setkey
polybit wallet send --from <id> --to <id>=2.5 --nonce 1    # -> /submit
```

## Audit

```
$ polybit audit
Journal entries: 18,204   Accounts: 1,311
Issued: 412,900   Burned: 1,250   In wallets: 398,410   Treasury: 13,240   Escrow: 0
OK: all ledger invariants hold.
```

## Extensions

```python
# PB_EXTENSIONS=my_ext
MIGRATIONS = "my_ext.migrations"   # .sql, run once

def policy(settings):              # your rules, see polybit/policy.py
    return MyPolicy()

async def setup(bot):              # cogs, routes on bot.http_app
    await bot.add_cog(MyCog(bot))

# selling something? bot.economy.hold / release / refund (escrow)
```

### Work queue

Distributed workers for your extension (render farm, compute, batch jobs) without writing a scheduler.
Workers claim items under a lease and renew it while they run. If a worker dies, its items go back
in line, then fail after `max_attempts`.

```python
from polybit.workqueue import WorkQueue

q = WorkQueue(bot.pool, "render", lease_seconds=120, max_leased_per_owner=4)

async with bot.pool.acquire() as conn, conn.transaction():   # charge and queue together
    await bot.economy.hold(conn, user_id, price)
    item = await q.submit(conn, user_id, {"scene": "city"}, size=2)

items = await q.poll("box-1", capacity=4, running=[...])     # heartbeat + new work + what to run

async with bot.pool.acquire() as conn, conn.transaction():   # settle and pay together
    await q.complete(conn, item.id, ok=True, worker="box-1")
    await bot.economy.release(conn, owner_id, price)

await q.reap(on_failed=refund)                               # in a background loop
```

| | |
|---|---|
| Order | oldest first per lane; a big item holds a worker instead of starving behind small ones |
| Fair share | `max_leased_per_owner`, `max_queued_per_owner` |
| Safety | one item per transaction, `SKIP LOCKED`, fixed lock order: no double lease, no deadlock |
| Privacy | worker capacity stays with the caller; the queue never stores how big your machines are |

## Dev

```sh
pip install -e ".[dev]"
sh scripts/security/install-hooks.sh
ruff check polybit tests scripts && mypy
pytest --cov                      # needs PB_TEST_DATABASE_URL or pgserver; floor 75%
```

## Papers

What the design leans on.

- [Optimizing Resource Allocation in Hyperscale Datacenters](https://www.usenix.org/system/files/osdi24-kumar.pdf) (OSDI '24): matching jobs to machines at scale
- [Totoro: A Scalable Federated Learning Engine for the Edge](https://dl.acm.org/doi/10.1145/3627703.3629575) (EuroSys '24): ML across many small, flaky devices
- [Serverless in the Wild](https://www.usenix.org/system/files/atc20-shahrad.pdf) (ATC '20): what real job traffic looks like

[SECURITY.md](SECURITY.md)
