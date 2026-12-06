"""/help is built from the live command tree: categories, who sees what, and the card."""

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from commands.gift_commands import GiftCommands
from commands.help import HelpCommands
from commands.homelab_commands import HomeLabCommands
from commands.personas import Personas
from config import BotConfig
from utils import help_catalog
from utils.help_catalog import Entry
from utils.layouts import MAX_TEXT, card_text, help_card

MANAGE_GUILD = discord.Permissions(manage_guild=True).value
FAKE_ID = "9" * 19   # as long as a real ID, without looking like one to the privacy guard


def gift_cog():
    return GiftCommands(SimpleNamespace(gift_service=None))


def homelab_cog():
    cog = HomeLabCommands(SimpleNamespace(homelab_service=SimpleNamespace(printer=None)))
    cog.update_printer_status.cancel()
    return cog


def test_every_cog_with_commands_has_a_category():
    listed = {cog for category in help_catalog.CATEGORIES for cog in category.cogs}
    for path in Path("commands").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "app_commands.command(" not in source and "app_commands.Group(" not in source:
            continue
        for name in re.findall(r"^class (\w+)\(commands\.Cog\)", source, re.M):
            assert name in listed, f"{name} ({path.name}) isn't in help_catalog.CATEGORIES"


def test_subcommands_are_listed_under_their_group_and_cog():
    entries = help_catalog.collect(gift_cog().walk_app_commands())
    assert [e.name for e in entries] == ["gift add", "gift claim", "gift remove", "gift unclaim", "gift view"]
    assert {e.category for e in entries} == {"gifts"} and {e.root for e in entries} == {"gift"}


def test_commands_that_need_a_permission_go_under_managers():
    cog = Personas(SimpleNamespace(persona_service=None, config=SimpleNamespace(PERSONAS={})))
    entries = help_catalog.collect(cog.walk_app_commands())
    assert entries and all(e.category == "managers" and e.needs and e.guild_only for e in entries)


def test_visible_hides_what_the_person_cannot_use():
    entries = [Entry("play", "play", "", "music"),
               Entry("testchamber off", "testchamber", "", "managers", needs=MANAGE_GUILD, guild_only=True),
               Entry("leaderboard", "leaderboard", "", "games", guild_only=True),
               Entry("printer", "printer", "", "homelab")]

    def names(**kwargs):
        return [e.name for e in help_catalog.visible(entries, **kwargs)]

    assert names(permissions=0, in_guild=True, authorized=False) == ["play", "leaderboard"]
    assert names(permissions=MANAGE_GUILD, in_guild=True, authorized=False) == ["play", "testchamber off", "leaderboard"]
    assert names(permissions=0, in_guild=False, authorized=True) == ["play", "printer"]


def test_mentions_are_tappable_when_the_id_is_known():
    entry = Entry("gift add", "gift", "", "gifts")
    assert help_catalog.mention(entry, {"gift": 123}) == "</gift add:123>"
    assert help_catalog.mention(entry, {}) == "`/gift add`"


def test_overview_and_detail_cards():
    sections = [("🎵 Music", "Songs.", [("`/play`", "Play a song"), ("`/skip`", "Skip it")]),
                ("🎁 Wishlists", "Gifts.", [("`/gift add`", "Add an item")])]
    overview = card_text(help_card(sections, intro="Mention me."))
    assert "Mention me." in overview and "`/play` `/skip`" in overview and "Play a song" not in overview
    detail = card_text(help_card(sections[:1], detail=True))
    assert "Play a song" in detail and "Skip it" in detail and "Field Manual" not in detail


def test_a_huge_command_list_still_fits_one_message():
    commands = [(f"</some-long-command-name sub{i}:1234567890123>", "d" * 100) for i in range(40)]
    sections = [(f"Category {i}", "A blurb for the category.", commands) for i in range(10)]
    assert len(card_text(help_card(sections, intro="x" * 900))) <= MAX_TEXT
    assert len(card_text(help_card(sections[:1], detail=True))) <= MAX_TEXT


def test_the_overview_never_cuts_a_mention_in_half():
    def section(i, count):
        return (f"Category {i}", "A blurb.", [(f"</testchamber channel{n}:{FAKE_ID}>", "") for n in range(count)])

    few = card_text(help_card([section(i, 3) for i in range(8)] + [section(8, 12)]))
    assert "more" not in few                       # it all fits: nothing is dropped
    many = card_text(help_card([section(i, 30) for i in range(9)]))
    assert "+" in many and " more" in many and many.count("</") == many.count(">")


def help_cog(*cogs, ids=None):
    tree = SimpleNamespace(walk_commands=lambda: [c for cog in cogs for c in cog.walk_app_commands()],
                           fetch_commands=AsyncMock(return_value=ids or []))
    bot = SimpleNamespace(tree=tree, dialogue=SimpleNamespace(get=lambda *a, **k: "Mention me."))
    return HelpCommands(bot)


def interaction(user_id=7, guild=True):
    return SimpleNamespace(user=SimpleNamespace(id=user_id, name="someone"),
                           guild=SimpleNamespace(id=99) if guild else None,
                           permissions=discord.Permissions.none(),
                           response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))


async def test_help_is_private_never_pings_and_hides_homelab_from_strangers(monkeypatch):
    monkeypatch.setattr(BotConfig, "OWNER_ID", 42)
    monkeypatch.setattr(BotConfig, "ALLOWED_USERS", [])
    cog = help_cog(gift_cog(), homelab_cog())

    i = interaction()
    await HelpCommands.help.callback(cog, i)
    i.response.defer.assert_awaited_once_with(ephemeral=True)
    kwargs = i.followup.send.call_args.kwargs
    assert kwargs["allowed_mentions"].everyone is False and "content" not in kwargs
    shown = card_text(kwargs["view"])
    assert "`/gift add`" in shown and "printer" not in shown and "Mention me." in shown

    owner = interaction(user_id=42)
    await HelpCommands.help.callback(cog, owner)
    assert "`/printer`" in card_text(owner.followup.send.call_args.kwargs["view"])


async def test_help_topic_shows_descriptions_and_uses_command_ids():
    ids = [SimpleNamespace(name="gift", id=555, type=discord.AppCommandType.chat_input)]
    cog = help_cog(gift_cog(), ids=ids)
    i = interaction()
    await HelpCommands.help.callback(cog, i, SimpleNamespace(value="gifts"))
    shown = card_text(i.followup.send.call_args.kwargs["view"])
    assert "</gift add:555>" in shown and "Add an item to your wishlist" in shown

    await HelpCommands.help.callback(cog, i, SimpleNamespace(value="gifts"))
    assert cog.bot.tree.fetch_commands.await_count == 2   # global + this server, then cached


async def test_help_topic_you_cannot_see_says_so_instead_of_listing_everything():
    cog = help_cog(gift_cog(), homelab_cog())
    i = interaction()
    await HelpCommands.help.callback(cog, i, SimpleNamespace(value="homelab"))
    assert "Nothing in that group" in i.followup.send.call_args.args[0]


async def test_a_servers_own_command_copies_win_over_global_ids():
    def command(command_id):
        return SimpleNamespace(name="gift", id=command_id, type=discord.AppCommandType.chat_input)

    cog = help_cog(gift_cog())
    cog.bot.tree.fetch_commands = AsyncMock(side_effect=lambda guild=None: [command(2 if guild else 1)])
    assert await cog.command_ids(SimpleNamespace(id=99)) == {"gift": 2}
    assert await cog.command_ids(None) == {"gift": 1}


async def test_help_survives_discord_refusing_the_id_lookup():
    cog = help_cog(gift_cog())
    cog.bot.tree.fetch_commands = AsyncMock(side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="x"), "x"))
    i = interaction()
    await HelpCommands.help.callback(cog, i)
    assert "`/gift add`" in card_text(i.followup.send.call_args.kwargs["view"])
