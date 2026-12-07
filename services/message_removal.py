"""Letting people remove Cave's messages (a bot can always delete its own; members can't delete a bot's).

Who may: the person the message was for, anyone with Manage Messages, and in a DM the person in it. When
the person it was for removes a chat reply, that exchange is also deleted from Cave's memory of them
(`ai_history` and its recall embedding); an exchange already folded into the rolling summary stays there.
"""

import logging
from typing import Optional, Tuple

import discord

logger = logging.getLogger(__name__)

Record = Tuple[Optional[int], Optional[int], Optional[int]]   # owner id, user history row, model history row


async def remember(bot, message, user_id: int, history: Optional[Tuple[int, int]] = None) -> None:
    """Record who one of Cave's messages was for (and the memory rows behind a chat reply)."""
    db = getattr(bot, "db", None)
    message_id = getattr(message, "id", None)
    if db is None or not isinstance(message_id, int):
        return
    try:
        await db.add_bot_message(message_id, user_id, *(history or (None, None)))
    except Exception as e:
        logger.warning(f"Couldn't record a message owner: {e!r}")


async def owner_record(bot, message) -> Optional[Record]:
    """Who a message of Cave's was for: the stored record, else the slash-command user or the replied-to author."""
    row = await bot.db.get_bot_message(message.id)
    if row is not None:
        return row
    invoker = getattr(getattr(message, "interaction_metadata", None), "user", None)
    if invoker is not None:
        return (invoker.id, None, None)
    reference = getattr(message, "reference", None)
    if reference is not None and reference.message_id:
        asked = reference.resolved if isinstance(reference.resolved, discord.Message) else reference.cached_message
        if asked is None:
            try:
                asked = await message.channel.fetch_message(reference.message_id)
            except discord.HTTPException:
                asked = None
        if asked is not None:
            return (asked.author.id, None, None)
    return None


async def remove(bot, message, user, *, can_manage: bool = False) -> str:
    """Delete one of Cave's messages for `user`: 'forgotten' (deleted + memory), 'deleted', 'denied',
    'not_mine' or 'failed'."""
    if message.author.id != bot.user.id:
        return "not_mine"
    record = await owner_record(bot, message)
    owner = record[0] if record else None
    if not (owner == user.id or can_manage or message.guild is None):
        return "denied"
    try:
        await message.delete()
    except discord.NotFound:
        pass
    except discord.HTTPException as e:
        logger.warning(f"Couldn't delete message {message.id}: {e}")
        return "failed"
    forgot = False
    if record and owner == user.id and record[1]:
        forgot = await bot.db.forget_exchange(owner, record[1], record[2])
    await bot.db.delete_bot_message(message.id)
    return "forgotten" if forgot else "deleted"


FALLBACKS = {
    "forgotten": "🗑️ Removed, and I've forgotten that exchange.",
    "deleted": "🗑️ Removed.",
    "denied": "🚫 Only the person that was for, or someone who can manage messages, can remove it.",
    "not_mine": "🚫 I can only remove my own messages.",
    "failed": "⚠️ I couldn't remove that one.",
}


async def remove_for(interaction: discord.Interaction, message) -> None:
    """Run `remove` for whoever clicked and tell them privately how it went."""
    bot = interaction.client
    await interaction.response.defer(ephemeral=True)
    can_manage = bool(interaction.guild and interaction.permissions.manage_messages)
    outcome = await remove(bot, message, interaction.user, can_manage=can_manage)
    await interaction.followup.send(bot.dialogue.get("system", f"delete_{outcome}", fallback=FALLBACKS[outcome]),
                                    ephemeral=True)
