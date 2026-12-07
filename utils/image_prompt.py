"""Posting a generated picture: a one-line caption in the channel, the full prompt behind a button.

The enhanced prompt runs 60-150 words, which filled the channel. It's stored per message (`image_prompts`)
and the "Prompt" button shows it privately to whoever taps it; the button is persistent, so it keeps
working after restarts.
"""

import io
import logging

import discord
from discord import ui

from utils.layouts import clip

logger = logging.getLogger(__name__)

CAPTION_CHARS = 120
CAPTION_FALLBACK = "🖼️ *{prompt}*"
DETAILS_FALLBACK = "**Request:** {prompt}\n**Enhanced prompt:** {enhanced_prompt}"
GONE_FALLBACK = "🗃️ I don't have the prompt for that one any more."


class PromptButton(ui.DynamicItem[ui.Button], template=r"imgprompt"):
    def __init__(self):
        super().__init__(ui.Button(label="Prompt", emoji="📝", style=discord.ButtonStyle.secondary,
                                   custom_id="imgprompt"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        bot = interaction.client
        row = await bot.db.get_image_prompt(interaction.message.id)
        if row is None:
            text = bot.dialogue.get("system", "image_prompt_gone", fallback=GONE_FALLBACK)
        else:
            text = bot.dialogue.get("system", "image_prompt_details", fallback=DETAILS_FALLBACK,
                                    prompt=clip(row[0], 500), enhanced_prompt=clip(row[1] or row[0], 1300))
        await interaction.response.send_message(text[:2000], ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


def prompt_view() -> ui.View:
    view = ui.View(timeout=None)
    view.add_item(PromptButton())
    return view


async def post_image(bot, channel, image: bytes, prompt: str, enhanced: str = "", note: str = ""):
    """Send the picture with a short caption and the Prompt button, and remember the prompt for the button."""
    caption = bot.dialogue.get("system", "image_success", fallback=CAPTION_FALLBACK,
                               prompt=clip(prompt, CAPTION_CHARS)) + note
    message = await channel.send(caption[:2000], file=discord.File(io.BytesIO(image), filename="generated.png"),
                                 view=prompt_view(), allowed_mentions=discord.AllowedMentions.none())
    db = getattr(bot, "db", None)
    if db is not None:
        try:
            await db.add_image_prompt(message.id, prompt, enhanced or "")
        except Exception as e:
            logger.warning(f"Couldn't store an image prompt: {e!r}")
    return message
