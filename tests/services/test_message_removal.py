"""People can remove Cave's messages; the person a reply was for takes its memory with it."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from services import message_removal
from utils.dialogue_manager import DialogueManager

BOT_ID, ASKER, STRANGER = 1, 10, 20


def setup(temp_db):
    return SimpleNamespace(db=temp_db, user=SimpleNamespace(id=BOT_ID), dialogue=DialogueManager())


def cave_message(message_id=500, guild=True, author=BOT_ID, **extra):
    return SimpleNamespace(id=message_id, author=SimpleNamespace(id=author), guild=SimpleNamespace(id=9) if guild else None,
                           delete=AsyncMock(), reference=None, interaction_metadata=None, **extra)


async def exchange(db, user=ASKER):
    asked = await db.add_ai_message(user, 9, "user", "what's my secret?")
    said = await db.add_ai_message(user, 9, "model", "Your secret is safe, test subject.")
    return asked, said


async def test_the_asker_removes_the_reply_and_the_memory_of_it(temp_db):
    bot = setup(temp_db)
    await temp_db.add_ai_message(ASKER, 9, "user", "hello")
    await temp_db.add_ai_message(ASKER, 9, "model", "Welcome!")
    ids = await exchange(temp_db)
    await temp_db.add_embeddings(ASKER, [(ids[0], "what's my secret?", b"\x00" * 8)])
    message = cave_message()
    await message_removal.remember(bot, message, ASKER, ids)

    assert await message_removal.remove(bot, message, SimpleNamespace(id=ASKER)) == "forgotten"
    message.delete.assert_awaited_once()
    assert [c for _, c in await temp_db.get_ai_history(ASKER, 9)] == ["hello", "Welcome!"]   # only that exchange went
    assert await temp_db.get_embeddings(ASKER) == []
    assert await temp_db.get_bot_message(500) is None


async def test_a_stranger_cannot_and_a_manager_deletes_without_touching_memory(temp_db):
    bot = setup(temp_db)
    ids = await exchange(temp_db)
    message = cave_message()
    await message_removal.remember(bot, message, ASKER, ids)

    assert await message_removal.remove(bot, message, SimpleNamespace(id=STRANGER)) == "denied"
    message.delete.assert_not_awaited()
    assert await message_removal.remove(bot, message, SimpleNamespace(id=STRANGER), can_manage=True) == "deleted"
    assert len(await temp_db.get_ai_history(ASKER, 9)) == 2          # the asker's memory is theirs to clear


async def test_only_caves_own_messages_and_older_ones_fall_back_to_who_was_replied_to(temp_db):
    bot = setup(temp_db)
    theirs = cave_message(author=STRANGER)
    assert await message_removal.remove(bot, theirs, SimpleNamespace(id=STRANGER), can_manage=True) == "not_mine"

    asked = SimpleNamespace(author=SimpleNamespace(id=ASKER))
    old = cave_message(message_id=501, channel=SimpleNamespace(fetch_message=AsyncMock(return_value=asked)))
    old.reference = SimpleNamespace(message_id=400, resolved=None, cached_message=None)
    assert await message_removal.remove(bot, old, SimpleNamespace(id=STRANGER)) == "denied"
    assert await message_removal.remove(bot, old, SimpleNamespace(id=ASKER)) == "deleted"

    slash = cave_message(message_id=502)
    slash.interaction_metadata = SimpleNamespace(user=SimpleNamespace(id=ASKER))
    assert await message_removal.remove(bot, slash, SimpleNamespace(id=ASKER)) == "deleted"

    in_dm = cave_message(message_id=503, guild=False)                # a DM holds only you and Cave
    assert await message_removal.remove(bot, in_dm, SimpleNamespace(id=ASKER)) == "deleted"


async def test_already_gone_and_undeletable_messages(temp_db):
    bot = setup(temp_db)
    response = SimpleNamespace(status=404, reason="gone")
    gone = cave_message(guild=False)
    gone.delete = AsyncMock(side_effect=discord.NotFound(response, "gone"))
    assert await message_removal.remove(bot, gone, SimpleNamespace(id=ASKER)) == "deleted"
    stuck = cave_message(guild=False)
    stuck.delete = AsyncMock(side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="x"), "x"))
    assert await message_removal.remove(bot, stuck, SimpleNamespace(id=ASKER)) == "failed"


async def test_the_click_is_answered_privately(temp_db):
    bot = setup(temp_db)
    message = cave_message()
    await message_removal.remember(bot, message, ASKER)
    click = SimpleNamespace(client=bot, user=SimpleNamespace(id=STRANGER), guild=SimpleNamespace(id=9),
                            permissions=discord.Permissions.none(),
                            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
    await message_removal.remove_for(click, message)
    click.response.defer.assert_awaited_once_with(ephemeral=True)
    assert "Only the person" in click.followup.send.await_args.args[0]
    assert click.followup.send.await_args.kwargs == {"ephemeral": True}
