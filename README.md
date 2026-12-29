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

GPU coin that lives in Discord. Mine PB, spend it on compute you don't own.
This repo is the bot and the ledger. The GPU market is an extension.

<p align="center">
  <img src=".github/flow.svg" alt="Three RTX 3070s mine PB, PB rents an H200" width="720">
</p>

## nodes

<p align="center">
  <img src=".github/nodes.svg" alt="11 nodes: 4x H100, 8x H100, 4x H200, 2x RTX 6000, L40S, 4 single RTX 5090, 2x RTX 4090, 2x RTX 3090" width="720">
</p>

## run

```sh
# .env: PB_DISCORD_TOKEN, PB_ADMIN_IDS, PB_DB_PASSWORD. rest is in polybit/config.py
docker compose up -d
```

## chain

Every tx is hashed. Every 10 min they go into a block, linked to the last one.
`PB_BLOCK_KEY` signs blocks, `PB_ANCHOR_KEY` pins them to Base Sepolia.

```sh
polybit blocks new-key
polybit anchors new-key
polybit audit        # recheck everything in the db
polybit anchors      # recheck everything on Base
```

Don't trust the node? Good. Keep your own headers:

```sh
polybit follow https://node.example --watch 10
polybit check receipt-12.json       # from /receipt
```

If the node ever rewrites a block you already have, `follow` says so and saves both copies.

Node side: set `PB_API_PORT`, proxy `/chain/` over https, nothing else.

## wallet

`/getbalance` `/send` `/sendmany` `/mine` `/block` `/verify` `/receipt`

Hold your own key. After `/setkey` nobody moves your PB but you, admins included.

```sh
polybit wallet keygen
polybit wallet bind --user <discord id>                    # paste into /setkey
polybit wallet send --from <id> --to <id>=2.5 --nonce 1    # paste into /submit
```

## extend

```python
# PB_EXTENSIONS=my_ext
MIGRATIONS = "my_ext.migrations"

async def setup(bot):
    await bot.add_cog(MyCog(bot))
```

Escrow is `economy.hold / release / refund`. Job queue is `polybit/workqueue.py`.
Mint rules are `polybit/policy.py`.

## backup

```sh
sh scripts/backup.sh
sh scripts/restore.sh backups/<file>.dump --yes    # wipes the db first
```

## hack

```sh
pip install -e ".[dev]"
sh scripts/security/install-hooks.sh
pytest               # needs PB_TEST_DATABASE_URL. it gets wiped
```

## papers

[Hyperscale Datacenters](https://www.usenix.org/system/files/osdi24-kumar.pdf),
[Totoro](https://dl.acm.org/doi/10.1145/3627703.3629575),
[Serverless in the Wild](https://www.usenix.org/system/files/atc20-shahrad.pdf)

MIT. Found a hole? [SECURITY.md](SECURITY.md)
