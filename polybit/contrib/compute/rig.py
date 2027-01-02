"""The rig: runs on a member's machine, asks the node for work, answers.

    polybit rig keygen                                  # paste the public key into /rig add
    polybit rig run --url https://node.example --id 1

It only ever runs the tasks in tasks.py. Ctrl-C finishes the job at hand, twice stops now.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polybit import signing
from polybit.config import safe_url
from polybit.contrib.compute import tasks
from polybit.contrib.compute.market import signed_bytes

DEFAULT_KEY = Path.home() / ".polybit" / "rig.key"
log = logging.getLogger("polybit.rig")


class Rejected(Exception):
    """The node doesn't accept this rig's key."""


class Rig:
    def __init__(
        self, session: aiohttp.ClientSession, url: str, rig_id: int, signer: Ed25519PrivateKey,
        *, network: str = "polybit", every: float = 10.0,
    ) -> None:
        self.session, self.url, self.id, self.signer = session, url.rstrip("/"), rig_id, signer
        self.network, self.every = network, every
        self.stopping = False
        self._last_ms = 0
        self._calls = asyncio.Lock()  # requests carry rising timestamps, so send one at a time

    async def call(self, path: str, **fields: Any) -> tuple[int, dict]:
        async with self._calls:
            self._last_ms = max(int(time.time() * 1000), self._last_ms + 1)
            raw = json.dumps({"rig": self.id, "at_ms": self._last_ms, **fields}).encode()
            signature = self.signer.sign(signed_bytes(self.network, path, raw)).hex()
            async with self.session.post(
                self.url + path, data=raw, headers={"X-Rig-Signature": signature, "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=30), allow_redirects=False,
            ) as resp:
                if resp.status == 401:
                    raise Rejected((await resp.json()).get("error", "rejected"))
                return resp.status, await resp.json()

    async def step(self) -> bool:
        """One poll, and the job it gives if any. True if there was one."""
        status, reply = await self.call("/rigs/poll", running=[], accept=not self.stopping)
        jobs = reply.get("jobs") if status == 200 else None
        if not jobs:
            return False
        await self.work(jobs[0])
        return True

    async def work(self, job: dict) -> None:
        log.info("job %s: %s %s", job["id"], job["task"], job["args"])
        running = asyncio.create_task(asyncio.to_thread(tasks.run, job["task"], job["args"]))
        while not (await asyncio.wait({running}, timeout=self.every))[0]:
            with contextlib.suppress(aiohttp.ClientError, TimeoutError):  # keep the lease alive
                _, reply = await self.call("/rigs/poll", running=[job["id"]], accept=False)
                if all(j["id"] != job["id"] for j in reply.get("jobs", [])):
                    log.warning("job %s went to another rig, dropping it", job["id"])
                    return
        try:
            answer: dict | None = running.result()
        except Exception as exc:
            log.warning("job %s failed: %s", job["id"], exc)
            answer = None
        for wait in (1, 2, 4, 8, 16, 0):  # the node may be restarting; a repeat is refused, not paid twice
            try:
                status, _ = await self.call("/rigs/result", job=job["id"], answer=answer)
            except (aiohttp.ClientError, TimeoutError):
                await asyncio.sleep(wait)
                continue
            log.info("job %s: %s", job["id"], "done" if status == 200 else f"not taken ({status})")
            return

    async def run(self) -> None:
        while not self.stopping:
            try:
                busy = await self.step()
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                log.warning("node unreachable (%s), trying again", exc.__class__.__name__)
                busy = False
            if not busy and not self.stopping:
                await asyncio.sleep(self.every)


async def _run(args: argparse.Namespace) -> int:
    signer = signing.load_key(args.key)
    async with aiohttp.ClientSession() as session:
        rig = Rig(session, args.url, args.id, signer, network=args.chain)
        main_task = asyncio.create_task(rig.run())
        while True:
            try:
                await asyncio.shield(main_task)
                return 0
            except Rejected as exc:
                print(f"node said no: {exc}", file=sys.stderr)
                return 1
            except asyncio.CancelledError:
                if rig.stopping:
                    return 0
                rig.stopping = True
                print("finishing the job at hand, Ctrl-C again to stop now", file=sys.stderr)


def _url(text: str) -> str:
    if not safe_url(text):
        raise ValueError
    return text


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="polybit rig", description="Earn PB by running jobs for other members.")
    parser.add_argument("--key", type=Path, default=DEFAULT_KEY, help=f"key file (default {DEFAULT_KEY})")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("keygen", help="make this rig's key")
    run = sub.add_parser("run", help="ask for jobs and run them")
    run.add_argument("--url", type=_url, required=True, help="https://node.example")
    run.add_argument("--id", type=int, required=True, help="from /rig add")
    run.add_argument("--chain", default="polybit", help="network name, PB_CHAIN_ID of the node")
    args = parser.parse_args(argv)
    if args.command == "keygen":
        if args.key.exists():
            print(f"{args.key} already exists. Not overwriting a key.", file=sys.stderr)
            return 1
        made = signing.new_key()
        signing.save_key(made, args.key)
        print(f"Saved to {args.key}. Public key, for /rig add:\n{signing.public_bytes(made).hex()}")
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 0
    except FileNotFoundError:
        print(f"No key at {args.key}. Run `polybit rig keygen` first.", file=sys.stderr)
        return 1
