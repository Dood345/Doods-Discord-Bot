"""Cave shows as idle while the AI brain is unreachable."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from commands.maintenance import Maintenance
from utils.presence import AwayPresence


async def test_idle_while_the_brain_is_down_and_activity_updates_keep_it():
    send = AsyncMock()
    presence = AwayPresence(send)
    music = discord.Game(name="a song")

    await presence.change(activity=music)
    assert send.await_args.kwargs == {"activity": music, "status": discord.Status.online}

    assert await presence.set_away(True)
    assert send.await_args.kwargs == {"activity": music, "status": discord.Status.idle}   # activity is kept
    assert not await presence.set_away(True) and send.await_count == 2                    # no repeat sends

    printer = discord.Game(name="a print")
    await presence.change(activity=printer)                      # a cog's update must not flip him back online
    assert send.await_args.kwargs == {"activity": printer, "status": discord.Status.idle}

    assert await presence.set_away(False)
    assert send.await_args.kwargs == {"activity": printer, "status": discord.Status.online}


async def test_the_loop_follows_ollama_and_ignores_a_bot_without_ai():
    presence = SimpleNamespace(set_away=AsyncMock())
    backlog = SimpleNamespace(ollama_up=AsyncMock(return_value=False))
    bot = SimpleNamespace(ai_handler=SimpleNamespace(is_available=lambda: True), ai_backlog=backlog, presence=presence)
    cog = Maintenance(bot)

    await Maintenance.ai_presence.coro(cog)
    presence.set_away.assert_awaited_with(True)
    backlog.ollama_up.return_value = True
    await Maintenance.ai_presence.coro(cog)
    presence.set_away.assert_awaited_with(False)

    bot.ai_handler = SimpleNamespace(is_available=lambda: False)   # AI not configured: never "away"
    await Maintenance.ai_presence.coro(cog)
    assert presence.set_away.await_count == 2
