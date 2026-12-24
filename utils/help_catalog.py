"""What /help shows, read from the live command tree so it can't drift from the real commands.

A command lands in a category through its cog (`Category.cogs`) or, for the few that sit in a cog with a
different theme, through `ROOT_OVERRIDES`. Anything that needs a permission by default goes under "Server
managers" and is only shown to people who have that permission; the homelab category is only shown to
authorized users. A command from a cog nobody listed still shows up, under "Other".
"""

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from discord import app_commands


@dataclass(frozen=True)
class Category:
    key: str
    title: str
    blurb: str
    cogs: Tuple[str, ...] = ()
    restricted: bool = False   # homelab: authorized users only


CATEGORIES: List[Category] = [
    Category("cave", "🧠 Cave", "Talking to Cave and what he remembers about you.", ("VoiceCave",)),
    Category("music", "🎵 Music", "Songs in your voice channel.", ("MusicCommands",)),
    Category("images", "🎨 Images", "Make a picture or change one you attach.", ("ImageCog",)),
    Category("games", "🎮 Games & points", "The game library, game night and Science Points.",
             ("GameCommands", "GameNight", "PointsCommands", "TestChamber", "GeoGuess")),
    Category("fun", "🎭 Characters", "Guest characters, debates, roasts and compliments.",
             ("CharacterCommands", "SocialCommands")),
    Category("gifts", "🎁 Wishlists", "Wishlists your friends can secretly claim from.", ("GiftCommands",)),
    Category("handy", "🧰 Handy", "Small tools.", ("MiscCommands", "HelpCommands", "Announcements", "Personas")),
    Category("homelab", "🏠 Homelab", "The facility's servers, media requests and the 3D printer.",
             ("HomeLabCommands",), restricted=True),
]
MANAGERS = Category("managers", "⚙️ Server managers", "Turn features on or off for this server.")
OTHER = Category("other", "🧩 Other", "")
ALL_CATEGORIES: List[Category] = CATEGORIES + [MANAGERS, OTHER]

# Root command name -> category key, for commands whose cog has a different theme
ROOT_OVERRIDES: Dict[str, str] = {"memory": "cave", "clearhistory": "cave", "beer": "fun"}

_BY_COG = {cog: category.key for category in CATEGORIES for cog in category.cogs}


@dataclass(frozen=True)
class Entry:
    name: str                 # qualified name, e.g. "game add"
    root: str                 # top-level command name (what a command ID belongs to)
    description: str
    category: str
    needs: int = 0            # default permission bits required (0 = everyone)
    guild_only: bool = False


def collect(tree_commands: Iterable) -> List[Entry]:
    """Every runnable slash command (subcommands, not their groups) from `tree.walk_commands()`."""
    entries = []
    for command in tree_commands:
        if isinstance(command, app_commands.Group):
            continue
        root = command.root_parent or command
        perms = root.default_permissions
        needs = perms.value if perms else 0
        cog = type(command.binding).__name__ if command.binding is not None else ""
        category = MANAGERS.key if needs else ROOT_OVERRIDES.get(root.name) or _BY_COG.get(cog, OTHER.key)
        entries.append(Entry(command.qualified_name, root.name, command.description, category, needs,
                             bool(root.guild_only)))
    return sorted(entries, key=lambda e: e.name)


def visible(entries: Sequence[Entry], *, permissions: int, in_guild: bool, authorized: bool) -> List[Entry]:
    """The entries this person can actually use here."""
    restricted = {c.key for c in CATEGORIES if c.restricted}
    return [e for e in entries
            if (in_guild or not e.guild_only)
            and (e.needs & permissions) == e.needs
            and (authorized or e.category not in restricted)]


def mention(entry: Entry, ids: Optional[Dict[str, int]] = None) -> str:
    """A tappable command mention when the command's ID is known, else the plain name."""
    command_id = (ids or {}).get(entry.root)
    return f"</{entry.name}:{command_id}>" if command_id else f"`/{entry.name}`"


def grouped(entries: Sequence[Entry]) -> List[Tuple[Category, List[Entry]]]:
    """Categories in display order, each with its entries; empty ones are left out."""
    return [(category, found) for category in ALL_CATEGORIES
            if (found := [e for e in entries if e.category == category.key])]
