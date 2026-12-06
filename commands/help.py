"""/help and /about. /help is built from the live command tree (utils/help_catalog.py), so it can't go stale."""

import logging
import math
import time
from typing import Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import help_catalog
from utils.auth import is_authorized
from utils.layouts import about_card, help_card

logger = logging.getLogger(__name__)

ID_CACHE_SECONDS = 300   # short, so a `!sync` shows up quickly
INTRO_FALLBACK = "**@mention me** and just ask. The commands below do the rest."


class HelpCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._ids: Dict[Optional[int], Dict[str, int]] = {}
        self._ids_at: Dict[Optional[int], float] = {}

    async def command_ids(self, guild: Optional[discord.abc.Snowflake]) -> Dict[str, int]:
        """Root command name -> ID, for tappable mentions: the global commands, with this server's own copies
        (what `!sync .` makes) taking precedence. Cached briefly; on failure /help shows plain names."""
        ids: Dict[str, int] = {}
        for key, target in ((None, None), (getattr(guild, "id", None), guild)):
            if target is None and key is not None:
                continue
            if key not in self._ids or time.monotonic() - self._ids_at[key] >= ID_CACHE_SECONDS:
                try:
                    fetched = await (self.bot.tree.fetch_commands(guild=target) if target
                                     else self.bot.tree.fetch_commands())
                except discord.HTTPException as e:
                    logger.warning(f"Couldn't fetch command IDs for /help: {e}")
                    return ids
                self._ids[key] = {c.name: c.id for c in fetched if c.type == discord.AppCommandType.chat_input}
                self._ids_at[key] = time.monotonic()
            ids.update(self._ids[key])
            if guild is None:
                break
        return ids

    def entries_for(self, interaction: discord.Interaction) -> List[help_catalog.Entry]:
        in_guild = interaction.guild is not None
        permissions = interaction.permissions.value if in_guild else 0
        return help_catalog.visible(help_catalog.collect(self.bot.tree.walk_commands()), permissions=permissions,
                                    in_guild=in_guild, authorized=is_authorized(interaction.user))

    @app_commands.command(name="help", description="What Cave can do and every command you can use")
    @app_commands.describe(topic="Explain one group of commands")
    @app_commands.choices(topic=[app_commands.Choice(name=c.title, value=c.key)
                                 for c in help_catalog.CATEGORIES + [help_catalog.MANAGERS]])
    async def help(self, interaction: discord.Interaction, topic: Optional[app_commands.Choice[str]] = None):
        await interaction.response.defer(ephemeral=True)
        ids = await self.command_ids(interaction.guild)
        groups = help_catalog.grouped(self.entries_for(interaction))
        chosen = [g for g in groups if topic is not None and g[0].key == topic.value]
        if topic is not None and not chosen:
            await interaction.followup.send("🚫 Nothing in that group for you here. `/help` shows what you can use.")
            return
        sections = [(category.title, category.blurb,
                     [(help_catalog.mention(e, ids), e.description) for e in entries])
                    for category, entries in (chosen or groups)]
        intro = self.bot.dialogue.get("system", "help_intro", fallback=INTRO_FALLBACK)
        await interaction.followup.send(view=help_card(sections, intro=intro, detail=bool(chosen)),
                                        allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="about", description="Bot status: latency, AI brain, servers")
    async def about(self, interaction: discord.Interaction):
        ai = self.bot.ai_handler
        stats = [
            ("AI brain", "🟢 online" if ai is not None and ai.is_available() else "🔴 offline"),
            ("Latency", f"{round(self.bot.latency * 1000)} ms" if math.isfinite(self.bot.latency) else "connecting"),
            ("Servers", str(len(self.bot.guilds))),
            ("Characters", str(len(self.bot.config.PERSONAS))),
            ("Commands", str(len(help_catalog.collect(self.bot.tree.walk_commands())))),
        ]
        await interaction.response.send_message(view=about_card(stats), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(HelpCommands(bot))
