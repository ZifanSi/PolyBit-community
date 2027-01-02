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

PB is a coin you mine with a GPU and spend on a bigger GPU. It lives in Discord, because
that's where everyone already was.

This repo is the bot, the chain under it, and a small compute market. Our GPU pricing lives in a
separate extension.

PB isn't worth money and there's no token sale. If someone is selling you PB, it's not us.

<p align="center">
  <img src=".github/flow.svg" alt="Three RTX 3070s mine PB, PB rents an H200" width="720">
</p>

## The network

<p align="center">
  <img src=".github/nodes.svg" alt="Subway map. Line A: 4x H100, 8x H100, 4x H200, 2x RTX 6000, L40S. Line B: four single RTX 5090, 2x RTX 4090, 2x RTX 3090. Both end at PB." width="720">
</p>

## Running a node

No Docker, no database server. You need [uv](https://docs.astral.sh/uv/), git and a Discord account.

```sh
uv tool install --python 3.12 "polybit[local] @ git+https://github.com/ZifanSi/PolyBit-community"
mkdir pb && cd pb
polybit setup      # asks for a bot token, writes .env, gives you the invite link
polybit run
```

Run it from that folder, that's where `.env` is. Ctrl-C stops the bot and its database. The data
is in `~/.polybit`. New slash commands can take a while to show up, restart Discord if they don't.

Something off? `polybit doctor` checks the token, the database and the config, and tells you what
to fix.

Already have a Postgres? Set `PB_DATABASE_URL`. Like Docker better? Clone this, run `polybit setup`,
pick docker, then `docker compose up -d`. Every other knob is in `polybit/config.py` with a comment
next to it.

Take backups:

```sh
polybit backup                      # ./backups, copy them somewhere else
polybit restore <file> --yes        # saves what you have, then replaces it
```

On compose it's `scripts/backup.sh` and `scripts/restore.sh`. That restore doesn't save first.

## The chain

It's Postgres with a hash chain on top, not proof of work. One node seals a block every ten
minutes. That means you'd have to trust whoever runs the node, so most of the work here went
into making that person easy to catch:

- set `PB_BLOCK_KEY` and every block gets signed (`polybit blocks new-key`)
- set `PB_ANCHOR_RPC_URL` and `PB_ANCHOR_KEY` and block hashes get written to Base Sepolia (`polybit anchors new-key`)
- anyone can keep their own copy of the headers and compare

That last one is the one that matters. Run it somewhere the operator can't touch:

```sh
polybit follow https://node.example --watch 10
```

If a block you already have ever changes, it yells and saves both versions. Two signatures from
the same key at the same height is not something you can explain away.

To prove a single payment, get the file from `/receipt` and run `polybit check receipt-12.json`.
No node needed.

If you're the operator: `polybit audit` rechecks the db, `polybit anchors` rechecks Base.
For followers, set `PB_API_PORT` and put `/chain/` behind https (and `/rigs/`, if you rent compute).
Not `/metrics`, that's yours.

## Wallets

`/getbalance`, `/send`, `/mine`, `/block`, `/verify`. If you've used bitcoin-cli you know the rest.

By default the node holds your coins. Not your keys, etc. To fix that:

```sh
polybit wallet keygen
polybit wallet bind --user <discord id>                    # paste into /setkey
polybit wallet send --from <id> --to <id>=2.5 --nonce 1    # paste into /submit
```

After `/setkey` nobody can spend from that wallet without your signature, admins included.
There's no undo and no recovery. Lose the key, lose the coins. Back it up first.

## Renting compute

Off by default. Turn it on with `PB_EXTENSIONS=polybit.contrib.compute` and set `PB_API_PORT`.

`/rent run primes start=2 end=1000000` holds your PB and sends the job to three machines owned by
three different people. At least two have to give the same answer or you get your money back. Whoever
got it wrong isn't paid.

To earn with your own box:

```sh
polybit rig keygen                                   # paste the public key into /rig add
polybit rig run --url https://node.example --id 1
```

Rigs run a fixed list of tasks, never code somebody sent them. It ships with two CPU ones. A GPU task
is a function in `tasks.py` that gives the same answer on every card.

Works from a self-custody wallet too, it gives you something to sign.

## Extensions

A Python module with a `setup(bot)`. Name it in `PB_EXTENSIONS` and it loads at startup.

```python
MIGRATIONS = "my_ext.migrations"   # optional

async def setup(bot):
    await bot.add_cog(MyCog(bot))
```

If you charge for something, use `economy.hold` / `release` / `refund` and don't touch the ledger
tables yourself. If you need workers, there's a job queue in `polybit/workqueue.py`. The docstring
is the manual.

## Hacking on it

```sh
pip install -e ".[dev]"
sh scripts/security/install-hooks.sh
pytest
```

Tests need a Postgres in `PB_TEST_DATABASE_URL` and they wipe it between tests. Give them an empty
database. If there's something in it they didn't put there, they refuse to run.

`python scripts/bench.py` loads the ledger, kills Postgres halfway, and checks nobody lost money. About
2,400 payments a second on my desktop. Why things are the way they are is in
[ARCHITECTURE.md](ARCHITECTURE.md).

Patches welcome. If it touches the ledger, bring a test that fails without it.

Security bugs go through [SECURITY.md](SECURITY.md), not issues.

## Reading

[Hyperscale Datacenters](https://www.usenix.org/system/files/osdi24-kumar.pdf),
[Totoro](https://dl.acm.org/doi/10.1145/3627703.3629575),
[Serverless in the Wild](https://www.usenix.org/system/files/atc20-shahrad.pdf)

MIT.
