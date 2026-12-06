"""Miscellaneous commands for the Discord bot"""

import discord
from discord import app_commands
from discord.ext import commands
import random
import logging
import qrcode
import io
from utils.layouts import fit_lines

logger = logging.getLogger(__name__)

class MiscCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.config = bot.config
        self.ai_handler = bot.ai_handler
    
    @app_commands.command(name='clearhistory', description="Clear your AI conversation history")
    async def clear_history(self, interaction: discord.Interaction):
        """Clear your AI conversation history"""
        await self.ai_handler.clear_user_history(interaction.user.id)
        msg = self.bot.dialogue.get('cave_johnson', 'ai_memory_wipe')
        await interaction.response.send_message(msg, ephemeral=True)
    
    @app_commands.command(name='memory', description="See what Cave remembers about you")
    async def memory(self, interaction: discord.Interaction):
        """Show the user's saved facts and how much chat history is stored"""
        facts = await self.bot.db.get_user_facts(interaction.user.id)
        history = await self.bot.db.get_ai_history(interaction.user.id, None, limit=1000)
        embed = discord.Embed(title="🗄️ Your Aperture Personnel File", color=0xf39c12)
        embed.add_field(
            name=f"Notes ({len(facts)}/{self.bot.db.MAX_USER_FACTS})",
            value="\n".join(f"• {f}" for f in facts)[:1024] if facts else "Nothing yet. Tell Cave something worth remembering.",
            inline=False)
        summary, _ = await self.bot.db.get_ai_summary(interaction.user.id)
        if summary:
            embed.add_field(name="Cave's summary of your older server chats", value=summary[:1024], inline=False)
        dm_summary, _ = await self.bot.db.get_ai_summary(interaction.user.id, dm=True)
        if dm_summary:
            embed.add_field(name="Summary of your DMs (only used in servers if you ask about your DMs)",
                            value=dm_summary[:1024], inline=False)
        persona_service = getattr(self.bot, "persona_service", None)
        persona = persona_service.for_channel(interaction.channel) if persona_service and interaction.guild else None
        if persona:
            # This channel is run by another character, who keeps a separate file
            p_facts = await self.bot.db.get_user_facts(interaction.user.id, persona=persona)
            p_summary, _ = await self.bot.db.get_ai_summary(interaction.user.id, persona=persona)
            p_text = "\n".join(f"• {f}" for f in p_facts) if p_facts else "No notes yet."
            if p_summary:
                p_text += f"\n\n{p_summary}"
            embed.add_field(name=f"{persona_service.label(persona)}'s own file (this channel)", value=p_text[:1024],
                            inline=False)
        embed.add_field(name="Chat history", value=f"{len(history)} stored messages (Cave reads the last 10 plus the summary)", inline=False)
        embed.set_footer(text="/clearhistory wipes all of it, for every character.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name='beer', description="Get a beer recommendation")
    async def beer_recommendation(self, interaction: discord.Interaction, preferences: str = None):
        """Get a beer recommendation, with AI power!"""
        await interaction.response.defer()
        
        # Try AI first
        if self.ai_handler.is_available():
            ai_response = await self.ai_handler.get_beer_recommendation(preferences)
            if ai_response:
                await interaction.followup.send(f"🍺 {ai_response}")
                return
        
        # Fallback beers
        fallback_beers = self.bot.dialogue.get_list('cave_johnson', 'beer_recommendations')
        
        await interaction.followup.send(f"🍺 **Beer Recommendation:** {random.choice(fallback_beers)}")
    
    @app_commands.command(name='keywords', description="Words that make Cave react with an emoji")
    async def list_keywords(self, interaction: discord.Interaction):
        reactions = self.config.KEYWORD_REACTIONS
        lines = [f"**{word}** {' '.join(emojis)}" for word, emojis in sorted(reactions.items())]
        await interaction.response.send_message(
            f"🎭 Say one of these and there's a {self.config.REACTION_CHANCE}% chance I react:\n"
            + fit_lines(lines, 1800), ephemeral=True)

    @app_commands.command(name="qr", description="Generates a QR code for text or a link")
    async def qr(self, interaction: discord.Interaction, content: str):
        """Generate a QR code"""
        # Generate QR in memory (no file saved to laptop)
        qr = qrcode.QRCode(box_size=10, border=4)
        qr.add_data(content)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        
        with io.BytesIO() as image_binary:
            img.save(image_binary, 'PNG')
            image_binary.seek(0)
            await interaction.response.send_message(
                f"Here is your QR code for: `{content}`",
                file=discord.File(fp=image_binary, filename='qrcode.png')
            )


async def setup(bot):
    await bot.add_cog(MiscCommands(bot))