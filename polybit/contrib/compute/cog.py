"""/rent and /rig."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from polybit.bot import ui
from polybit.contrib.compute.market import Market, Rental, RentError
from polybit.contrib.compute.tasks import TASKS
from polybit.errors import SelfCustody
from polybit.money import format_amount

if TYPE_CHECKING:
    from polybit.bot.client import PolyBitBot

log = logging.getLogger(__name__)
ARG_RE = re.compile(r"([a-z_]{1,20})=(\d{1,15})")


def parse_args(text: str) -> dict[str, int]:
    args = {}
    for part in text.split():
        match = ARG_RE.fullmatch(part)
        if match is None or match[1] in args:
            raise RentError("Write arguments like `start=2 end=100000`.")
        args[match[1]] = int(match[2])
    return args


def rental_embed(r: Rental) -> discord.Embed:
    job = " ".join(f"{k}={v}" for k, v in r.args.items())
    embed = ui.info_embed(f"Rental #{r.id} · {r.status}", f"`{r.task} {job}` on {r.copies} rigs")
    embed.add_field(name="Held" if r.status == "open" else "Price", value=format_amount(r.total))
    if r.answer is not None:
        embed.add_field(name="Answer", value="\n".join(f"{k}: `{v}`" for k, v in r.answer.items())[:1000], inline=False)
    if r.status == "failed":
        embed.add_field(name="Refunded", value="The rigs didn't agree on an answer.", inline=False)
    return embed


class ComputeCog(commands.Cog):
    rent = app_commands.Group(name="rent", description="Rent compute from other members.")
    rig = app_commands.Group(name="rig", description="Earn PB with your own machine.")

    def __init__(self, bot: PolyBitBot, market: Market) -> None:
        self.bot = bot
        self.market = market

    async def cog_load(self) -> None:
        self.reaper.start()

    async def cog_unload(self) -> None:
        self.reaper.cancel()

    @tasks.loop(seconds=30)
    async def reaper(self) -> None:
        try:
            await self.market.reap()
        except Exception:
            log.exception("Reaping rentals failed")

    @rent.command(name="run", description="Run a job on several rigs. You pay for the ones that agree.")
    @app_commands.describe(
        task="What to run", args="e.g. start=2 end=100000",
        signed="Self-custody: the signed payment (leave empty first)",
    )
    @app_commands.choices(task=[app_commands.Choice(name=t, value=t) for t in TASKS])
    async def rent_run(
        self, interaction: discord.Interaction, task: app_commands.Choice[str], args: str, signed: str | None = None
    ) -> None:
        parsed = parse_args(args)
        try:
            rental = await self.market.rent(
                interaction.user.id, task.value, parsed, token=signed, key=f"rent:{interaction.id}"
            )
        except SelfCustody:
            total = self.market.quote(task.value, parsed)
            nonce = (await self.market.economy.wallet_key(interaction.user.id)).next_nonce
            command = (
                f"polybit wallet hold --from {interaction.user.id} --amount {format_amount(total, symbol=False)} "
                f"--for {self.market.ref(task.value, parsed)} --nonce {nonce}"
            )
            embed = ui.info_embed(
                "Sign the payment",
                f"```\n{command}\n```\nRun this, then the same `/rent run` with the result in `signed`.",
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        await interaction.response.send_message(embed=rental_embed(rental), ephemeral=True)

    @rent.command(name="show", description="How a rental is doing.")
    async def rent_show(self, interaction: discord.Interaction, rental: app_commands.Range[int, 1]) -> None:
        found = await self.market.rental(interaction.user.id, rental)
        await interaction.response.send_message(embed=rental_embed(found), ephemeral=True)

    @rent.command(name="cancel", description="Cancel a rental no rig has started. Full refund.")
    async def rent_cancel(self, interaction: discord.Interaction, rental: app_commands.Range[int, 1]) -> None:
        found = await self.market.cancel(interaction.user.id, rental)
        await interaction.response.send_message(embed=rental_embed(found), ephemeral=True)

    @rig.command(name="add", description="Add a machine. Make its key with `polybit rig keygen`.")
    @app_commands.describe(pubkey="The public key it printed", label="A name for it")
    async def rig_add(self, interaction: discord.Interaction, pubkey: str, label: str | None = None) -> None:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", pubkey.strip()):
            raise RentError("That isn't a public key. Run `polybit rig keygen`.")
        rig = await self.market.add_rig(interaction.user.id, bytes.fromhex(pubkey.strip()), label)
        embed = ui.ok_embed(f"Rig #{rig.id} added", f"Start it: `polybit rig run --url <node url> --id {rig.id}`")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @rig.command(name="list", description="Your machines.")
    async def rig_list(self, interaction: discord.Interaction) -> None:
        rigs = await self.market.rigs(interaction.user.id)
        lines = [f"`#{r.id}` {discord.utils.escape_markdown(r.label or 'unnamed')}: "
                 f"{r.agreed} agreed, {r.disagreed} disagreed" for r in rigs]
        await interaction.response.send_message(
            embed=ui.info_embed("Your rigs", "\n".join(lines) or "None yet."), ephemeral=True
        )

    @rig.command(name="remove", description="Remove a machine. Its key stops working.")
    async def rig_remove(self, interaction: discord.Interaction, rig: app_commands.Range[int, 1]) -> None:
        await self.market.remove_rig(interaction.user.id, rig)
        await interaction.response.send_message(embed=ui.ok_embed(f"Rig #{rig} removed"), ephemeral=True)
