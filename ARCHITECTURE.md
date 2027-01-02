# Architecture

How it works, why it's built this way, and what it doesn't do.

```
Discord ──> bot (one process) ──> economy.py ──> ledger.post() ──> Postgres
                 │                                                    │
                 ├─ every 10 min: seal new entries into a block <─────┤
                 ├─ every hour:   write the latest block hash to Base │
                 └─ HTTP: /chain/headers (followers)  /rigs/ (workers)┘
```

## The ledger

All money moves through one function, `ledger.post()`. It writes a journal entry and its legs, and
the legs sum to zero. Balances are a cache of the legs.

The database enforces the rules too, because code has bugs: a trigger rejects unbalanced entries, a
CHECK rejects negative balances, and journal rows can't be updated or deleted.

- **Retries.** Anything that can be retried carries an idempotency key with a UNIQUE index. Discord
  redelivers, users double-click, connections die after the commit but before the reply.
- **Deadlocks.** Accounts are locked in id order, in one place. Paying several people is one entry,
  not a loop, or the loop's order would matter.
- **Isolation.** READ COMMITTED with explicit row locks. SERIALIZABLE would work, but every caller
  would need a retry loop and the hot rows would abort constantly.

## The chain

Each entry is hashed when written. A block holds the Merkle root of its entries and the hash of the
block before it, signed by the node.

None of that stops the operator, who has the database and the signing key. They can rewrite an entry,
rebuild every block after it, re-sign the lot, and `polybit audit` will pass. There's a test that does
exactly this. What catches it is a copy they don't control:

- `polybit follow` keeps the headers elsewhere. Two different signed blocks at one height is proof.
- Anchors on Base fix a block hash at a point in time.

So it's tamper-evident, not tamper-proof, and only as far back as somebody kept a copy.

Why not real consensus? One community, one operator. Running validators to settle who owes who in a
Discord server costs more than it protects.

## Keys

A wallet can bind an Ed25519 key, once. From then on a trigger refuses any debit without an entry
signed by that key, whoever is asking. Each signature covers the network name, a nonce and an
expiry, so it can't be replayed here or on another node.

Buying something from escrow is signed for one amount and one thing: the hash of the exact job. The
node can't take a signature for one purchase and spend it on another.

What it can't stop: the operator can refuse to process your transaction, or switch the trigger off.
The second shows up in the audit, since every signature is stored and checked again.

## Renting compute

`polybit/contrib/compute`. Nobody can check a stranger's answer without redoing the work, so the work
is redone: three copies, three different owners, and an answer needs a majority. Rigs that agree get
paid, the rest goes back to the renter.

- Workers pull. Nothing connects to a machine behind someone's router.
- A claim is a lease. Miss the heartbeat and the job goes to someone else. The late answer is refused.
- Copies finish in any order, and the last one settles. It locks the rental first and looks at the
  other copies second, so two finishing together can't both settle, or both leave it to the other.
- Rigs sign every request. There's no bearer token to steal, and each request works once.

It falls to collusion: someone with enough Discord accounts can be the majority. Staking would make
that expensive. It isn't built.

## Numbers

`python scripts/bench.py`, client and Postgres on one desktop (32 threads, Windows, fsync on, 1000
wallets). Yours will differ.

| | payments/s | p50 | p99 |
|---|---|---|---|
| 1 client | 886 | 1.0 ms | 1.8 ms |
| 8 clients | 2,366 | 3.3 ms | 3.8 ms |
| 32 clients | 2,445 | 13.0 ms | 15.6 ms |
| 32 clients, 1% fee | 1,326 | 3.5 ms | 308.9 ms |

It's flat after 8 clients: more only wait longer. With a fee, every payment updates the treasury row,
so they queue for one lock. The fix would be to write fee legs to one of N treasury rows and sum them
when reading. Not done: Discord's rate limits are nowhere near this.

The second half of the script kills Postgres in the middle of the load and restarts it. Clients retry
with the same keys. Every payment that was acknowledged has to be there once, and the audit has to
pass. It has, every time so far.

## Not serverless

The sealer, the anchorer and the lease reaper run all the time, and the ledger leans on Postgres
locks. More to the point, people should be able to run this at home without a cloud account.

## Known limits

- One bot process. The sealer and the anchorer take advisory locks, so a second one wouldn't corrupt
  anything, but Discord would deliver every command twice.
- `audit` and `follow` read everything. Fine for millions of entries, not for billions.
- Losing a wallet key loses the wallet. There's no rotation.
