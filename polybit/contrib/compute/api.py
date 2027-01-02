"""HTTP for rigs. Every request is signed with the rig's key, so there's no token to leak.

    POST /rigs/poll     {"rig": 1, "at_ms": ..., "running": [ids], "accept": true}
                        -> {"jobs": [{"id", "task", "args"}], "lease_seconds": 120}
    POST /rigs/result   {"rig": 1, "at_ms": ..., "job": id, "answer": {...} or null}

X-Rig-Signature is the hex Ed25519 signature of market.signed_bytes(network, path, body).
"""

from __future__ import annotations

import json

from aiohttp import web

from polybit.contrib.compute.market import Market, Rig
from polybit.errors import NotFound
from polybit.workqueue import WorkQueueError

MAX_BODY = 16 * 1024
MARKET = web.AppKey("compute_market", Market)


def add_routes(app: web.Application, market: Market) -> None:
    app[MARKET] = market
    app.router.add_post("/rigs/poll", _poll)
    app.router.add_post("/rigs/result", _result)


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**63


async def _signed(request: web.Request) -> tuple[Rig, dict] | web.Response:
    raw = await request.content.read(MAX_BODY + 1)
    while len(raw) <= MAX_BODY and (more := await request.content.read(MAX_BODY + 1 - len(raw))):
        raw += more
    if len(raw) > MAX_BODY:
        return _error(413, "body too large")
    try:
        body = json.loads(raw)
        signature = bytes.fromhex(request.headers.get("X-Rig-Signature", ""))
    except ValueError:
        return _error(400, "bad request")
    if not isinstance(body, dict) or not _id(body.get("rig")) or not _id(body.get("at_ms")):
        return _error(400, "needs rig and at_ms")
    rig = await request.app[MARKET].authenticate(request.path, raw, signature, body["rig"], body["at_ms"])
    if rig is None:
        return _error(401, "bad signature, unknown rig, or the clock is off")
    return rig, body


async def _poll(request: web.Request) -> web.Response:
    signed = await _signed(request)
    if isinstance(signed, web.Response):
        return signed
    rig, body = signed
    running, accept = body.get("running", []), body.get("accept", True)
    if not isinstance(running, list) or len(running) > 8 or not all(map(_id, running)) or not isinstance(accept, bool):
        return _error(400, "bad running or accept")
    market = request.app[MARKET]
    jobs = await market.poll(rig, running, accept=accept)
    return web.json_response({
        "jobs": [{"id": j.id, "task": j.payload["task"], "args": j.payload["args"]} for j in jobs],
        "lease_seconds": market.cfg.lease_seconds,
    })


async def _result(request: web.Request) -> web.Response:
    signed = await _signed(request)
    if isinstance(signed, web.Response):
        return signed
    rig, body = signed
    answer = body.get("answer")
    if not _id(body.get("job")) or not (answer is None or isinstance(answer, dict)):
        return _error(400, "needs job and answer")
    try:
        await request.app[MARKET].report(rig, body["job"], answer)
    except NotFound:
        return _error(404, "not your job")
    except WorkQueueError as exc:
        return _error(409, exc.message)
    return web.json_response({"ok": True})
