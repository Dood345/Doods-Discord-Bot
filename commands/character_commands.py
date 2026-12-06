"""Character-based commands for the Discord bot.

Characters come from content/personas.json (bot.config.PERSONAS). /ask covers all of them.
"""

import discord
from discord import app_commands
from discord.ext import commands
import logging
from datetime import timedelta
from typing import List

from services.debate_service import DebateService

logger = logging.getLogger(__name__)

class CharacterCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.config = bot.config
        self.ai_handler = bot.ai_handler
        self.debates = DebateService(bot.ai_handler, bot.config.PERSONAS)

    async def _get_character_response(self, character: str, user_input: str = None):
        """Get a response from a character, AI first then fallback"""
        if user_input and self.ai_handler.is_available():
            ai_response = await self.ai_handler.get_character_response(character, user_input)
            if ai_response:
                return ai_response

        # Fallback to static JSON quotes organized by character
        return self.bot.dialogue.get(character, 'fallback', fallback="*character malfunctioned*")

    async def _respond(self, interaction: discord.Interaction, character: str, user_input: str = None):
        await interaction.response.defer()
        response = await self._get_character_response(character, user_input)
        await interaction.followup.send(f"{self.config.PERSONAS[character].label}: {response}")

    def find_persona(self, text: str):
        """Persona key for a key or display name typed by the user, or None."""
        text = text.strip().lower()
        if text in self.config.PERSONAS:
            return text
        return next((k for k, p in self.config.PERSONAS.items() if p.name.lower() == text), None)

    async def character_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        current = current.lower()
        return [app_commands.Choice(name=f"{p.emoji} {p.name}: {p.description}"[:100], value=key)
                for key, p in self.config.PERSONAS.items()
                if current in key or current in p.name.lower()][:25]

    @app_commands.command(name='ask', description="Ask one of the facility's guest characters something")
    @app_commands.describe(character="Who to ask", prompt="What to ask them")
    @app_commands.autocomplete(character=character_autocomplete)
    async def ask_command(self, interaction: discord.Interaction, character: str, prompt: str = None):
        key = self.find_persona(character)
        if key is None:
            names = ", ".join(p.name for p in self.config.PERSONAS.values())
            await interaction.response.send_message(f"❓ Never heard of them. Try one of: {names}", ephemeral=True)
            return
        await self._respond(interaction, key, prompt)

    @app_commands.command(name='debate', description="Two characters argue a topic for 3 rounds, then the server votes")
    @app_commands.describe(character="First debater", topic="What they argue about",
                           opponent="Second debater (random if left out)")
    @app_commands.autocomplete(character=character_autocomplete, opponent=character_autocomplete)
    async def debate_command(self, interaction: discord.Interaction, character: str, topic: str, opponent: str = None):
        a = self.find_persona(character)
        b = self.find_persona(opponent) if opponent else (self.debates.pick_opponent(a) if a else None)
        if a is None or b is None:
            await interaction.response.send_message("❓ I need two real characters. Pick them from the list.", ephemeral=True)
            return
        if a == b:
            await interaction.response.send_message("🪞 A debate against yourself is called a diary.", ephemeral=True)
            return
        if not self.debates.try_start(interaction.channel_id):
            await interaction.response.send_message("🎤 A debate is already running in this channel.", ephemeral=True)
            return
        try:
            await interaction.response.defer()
            first, second = self.config.PERSONAS[a], self.config.PERSONAS[b]
            topic = " ".join(topic.split())[:200]
            await interaction.followup.send(
                f"🎤 **FACILITY SHOWDOWN** 🎤\n{first.label} vs {second.label}\n**Topic:** {topic}")
            spoken = 0
            async for speaker, line in self.debates.run(a, b, topic):
                await interaction.followup.send(f"{speaker.label}: {line}")
                spoken += 1
            if spoken < 2:
                await interaction.followup.send("⚠️ The debate collapsed before it started. The lab boys blame the AI core.")
                return
            poll = discord.Poll(question=f"Who won? {topic}"[:300], duration=timedelta(hours=1))
            for p in (first, second):
                poll.add_answer(text=p.name[:55], emoji=p.emoji)
            await interaction.followup.send(poll=poll)
        finally:
            self.debates.finish(interaction.channel_id)


async def setup(bot):
    await bot.add_cog(CharacterCommands(bot))
