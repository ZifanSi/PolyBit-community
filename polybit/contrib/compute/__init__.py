"""Rent compute from other members, without trusting any one of them.

    PB_EXTENSIONS=polybit.contrib.compute
    PB_API_PORT=9100            # rigs talk to /rigs/, put it behind https

Every rental runs on several rigs owned by different people. An answer counts only when
most of them agree on it. Rigs that agreed get paid from escrow, the rest of the money
goes back to the renter. No majority, full refund.

What that buys: one rig can't get paid for garbage, or make you accept it. What it doesn't:
people who control most of the copies together still can, and Discord accounts are cheap.
Gate who may add rigs if that matters to you.

Rigs run tasks from a fixed list (tasks.py), never code sent to them.
"""

from __future__ import annotations

MIGRATIONS = "polybit.contrib.compute.migrations"


async def setup(bot) -> None:
    from polybit.bot import ui
    from polybit.contrib.compute import api
    from polybit.contrib.compute.cog import ComputeCog
    from polybit.contrib.compute.market import Market, MarketSettings

    ui.KIND_LABELS["rent-settle"] = "Compute rental settled"
    market = Market(bot.economy, MarketSettings.from_env())
    api.add_routes(bot.http_app, market)
    await bot.add_cog(ComputeCog(bot, market))
