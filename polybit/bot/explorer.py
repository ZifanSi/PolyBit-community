"""GET /chain/headers?from=1&limit=500: block headers for light nodes (polybit/light.py).

Headers only: hashes, counts, times, signatures. No transactions, names or amounts, so
this path is safe to put on the internet (behind HTTPS). Keep /metrics private.
"""

from __future__ import annotations

from aiohttp import web

from polybit import light
from polybit.bot.metrics import BOT


async def headers(request: web.Request) -> web.Response:
    pool = request.app[BOT].pool
    if pool is None:
        return web.json_response({"error": "starting"}, status=503)
    try:
        start = int(request.query.get("from", "1"))
        limit = int(request.query.get("limit", str(light.PAGE)))
    except ValueError:
        start = limit = 0
    if not (1 <= start < 2**63 and 1 <= limit <= light.PAGE):
        return web.json_response({"error": f"from must be 1 or more, limit 1-{light.PAGE}"}, status=400)
    blocks = await light.headers(pool, start, limit)
    return web.json_response({"headers": [light.header_json(b) for b in blocks]})
