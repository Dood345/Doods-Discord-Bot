"""Cave shows as idle ("away") while the AI brain is unreachable, whatever activity text is showing.

Several cogs set the activity (music, the printer); `DoodsBot.change_presence` routes them all through here
so none of them resets the status to online while the brain is down.
"""

import logging

import discord

logger = logging.getLogger(__name__)


class AwayPresence:
    def __init__(self, send):
        self._send = send          # the real Client.change_presence
        self.away = False
        self.activity = None

    @property
    def status(self) -> discord.Status:
        return discord.Status.idle if self.away else discord.Status.online

    async def change(self, *, activity=None, status=None):
        """What cogs call (via bot.change_presence): the activity is theirs, the status is ours."""
        self.activity = activity
        await self._send(activity=activity, status=self.status)

    async def set_away(self, away: bool) -> bool:
        """Mark the brain down/up; returns True when that changed what Discord shows."""
        if away == self.away:
            return False
        self.away = away
        logger.info("AI brain unreachable: showing as idle" if away else "AI brain is back: showing as online")
        await self._send(activity=self.activity, status=self.status)
        return True
