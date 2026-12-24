import asyncio

import aiosqlite
import logging
import os
from typing import List, Tuple, Optional, Dict

from utils import migrations

logger = logging.getLogger(__name__)

BUSY_TIMEOUT = 30  # seconds a connection waits for another one's lock

class DatabaseHandler:
    def __init__(self, db_path: str = 'data/doodlab.db'):
        self.db_path = db_path
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
    
    def get_connection(self):
        # Wait up to 30 s for a lock instead of sqlite3's 5 s: on the server's HDD a commit can stall
        # that long while the host swaps, and loops then failed with "database is locked".
        return aiosqlite.connect(self.db_path, timeout=BUSY_TIMEOUT)
    
    async def setup_tables(self):
        """Create missing tables in their current shape, then run pending migrations (utils/migrations.py)."""
        try:
            version, has_tables = await asyncio.to_thread(migrations.current_version_sync, self.db_path)
            if has_tables and version < migrations.LATEST:
                path = await asyncio.to_thread(migrations.backup, self.db_path)
                logger.info(f"Backed up the database before migrating: {path}")
            async with self.get_connection() as conn:
                # WAL (stored in the file): readers never wait on a writer's commit. Copy or restore
                # the live DB only through sqlite's backup API, never cp: commits may still be in -wal.
                if self.db_path != ":memory:":
                    await conn.execute("PRAGMA journal_mode=WAL")
                existed_before = await migrations.table_names(conn)
                # --- Existing Tables ---
                await conn.execute('''CREATE TABLE IF NOT EXISTS gifts
                            (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, guild_id INTEGER, item_name TEXT, link TEXT, claimed_by INTEGER)''')
                
                await conn.execute('''CREATE TABLE IF NOT EXISTS ai_history
                            (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                             user_id INTEGER, 
                             guild_id INTEGER,
                             role TEXT, 
                             content TEXT, 
                             timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                             persona TEXT)''')

                # Rolling summary of each user's older chat (everything up to last_id)
                await conn.execute('''CREATE TABLE IF NOT EXISTS ai_summaries
                            (user_id INTEGER PRIMARY KEY,
                             summary TEXT,
                             last_id INTEGER,
                             updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')

                # Embedded old chat exchanges for recall (history_id = the user message's ai_history id)
                await conn.execute('''CREATE TABLE IF NOT EXISTS ai_embeddings
                            (history_id INTEGER PRIMARY KEY,
                             user_id INTEGER,
                             text TEXT,
                             vector BLOB,
                             is_dm INTEGER DEFAULT 0,
                             persona TEXT)''')
                await conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_embeddings_user ON ai_embeddings (user_id)")

                # Science Points: append-only ledger per server; award_key makes each award idempotent
                await conn.execute('''CREATE TABLE IF NOT EXISTS science_points
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             guild_id INTEGER,
                             user_id INTEGER,
                             amount INTEGER,
                             reason TEXT,
                             award_key TEXT UNIQUE,
                             created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
                await conn.execute("CREATE INDEX IF NOT EXISTS idx_science_points_guild_user ON science_points (guild_id, user_id)")
                await conn.execute('''CREATE TABLE IF NOT EXISTS achievements
                            (guild_id INTEGER,
                             user_id INTEGER,
                             achievement_id TEXT,
                             earned_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                             PRIMARY KEY (guild_id, user_id, achievement_id))''')

                # Music that was playing, so a restart can pick it back up (services/music_sessions.py)
                await conn.execute('''CREATE TABLE IF NOT EXISTS music_sessions
                            (channel_id INTEGER PRIMARY KEY,
                             guild_id INTEGER,
                             text_channel_id INTEGER,
                             current TEXT,
                             position REAL,
                             queue TEXT,
                             paused INTEGER,
                             saved_at REAL)''')

                # Game nights from /gamenight, and who showed up (attendance points; services/game_night_service.py)
                await conn.execute('''CREATE TABLE IF NOT EXISTS game_nights
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             guild_id INTEGER,
                             voice_channel_id INTEGER,
                             text_channel_id INTEGER,
                             starts_at REAL,
                             ends_at REAL,
                             closed INTEGER DEFAULT 0)''')
                await conn.execute('''CREATE TABLE IF NOT EXISTS game_night_attendance
                            (night_id INTEGER,
                             user_id INTEGER,
                             checks INTEGER DEFAULT 0,
                             PRIMARY KEY (night_id, user_id))''')

                # /geoguess rounds and guesses (services/geoguess_service.py); one open round per channel
                await conn.execute('''CREATE TABLE IF NOT EXISTS geo_rounds
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             guild_id INTEGER,
                             channel_id INTEGER,
                             message_id INTEGER,
                             starter_id INTEGER,
                             lat REAL,
                             lon REAL,
                             country TEXT,
                             place TEXT,
                             image_id TEXT,
                             creator TEXT,
                             captured_at INTEGER,
                             photo_count INTEGER,
                             ends_at REAL,
                             closed INTEGER DEFAULT 0,
                             revealed INTEGER DEFAULT 0)''')
                await conn.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_geo_rounds_open
                            ON geo_rounds (channel_id) WHERE closed = 0''')
                await conn.execute('''CREATE TABLE IF NOT EXISTS geo_guesses
                            (round_id INTEGER,
                             user_id INTEGER,
                             label TEXT,
                             lat REAL,
                             lon REAL,
                             distance_km REAL,
                             score INTEGER,
                             guessed_at REAL,
                             PRIMARY KEY (round_id, user_id))''')

                # Mentions the model failed to answer, answered later in order (services/ai_backlog.py; IDs only)
                await conn.execute('''CREATE TABLE IF NOT EXISTS ai_backlog
                            (message_id INTEGER PRIMARY KEY,
                             channel_id INTEGER,
                             user_id INTEGER,
                             created_at REAL,
                             text_key TEXT,
                             attempts INTEGER DEFAULT 0)''')

                # Per-server opt-in settings (e.g. the Daily Test Chamber channel)
                await conn.execute('''CREATE TABLE IF NOT EXISTS guild_settings
                            (guild_id INTEGER,
                             key TEXT,
                             value TEXT,
                             PRIMARY KEY (guild_id, key))''')

                # Fingerprints of pictures the bot made itself (an edit of one isn't an edit of a real photo)
                await conn.execute('''CREATE TABLE IF NOT EXISTS generated_images
                            (sha256 TEXT PRIMARY KEY,
                             created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')

                # Who each removable message of Cave's was for, and the memory rows behind a chat reply
                await conn.execute('''CREATE TABLE IF NOT EXISTS bot_messages
                            (message_id INTEGER PRIMARY KEY,
                             user_id INTEGER,
                             user_history_id INTEGER,
                             model_history_id INTEGER,
                             created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')

                # The prompt behind each posted picture, for its "Prompt" button
                await conn.execute('''CREATE TABLE IF NOT EXISTS image_prompts
                            (message_id INTEGER PRIMARY KEY,
                             prompt TEXT,
                             enhanced TEXT,
                             created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')

                # Facility announcements: what's been announced (never repeat), and opt-in birthdays
                await conn.execute('''CREATE TABLE IF NOT EXISTS announced
                            (item_key TEXT PRIMARY KEY,
                             created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
                await conn.execute('''CREATE TABLE IF NOT EXISTS birthdays
                            (guild_id INTEGER,
                             user_id INTEGER,
                             month INTEGER,
                             day INTEGER,
                             PRIMARY KEY (guild_id, user_id))''')

                # Daily Test Chamber: one trivia question per server per local day
                await conn.execute('''CREATE TABLE IF NOT EXISTS trivia_questions
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             guild_id INTEGER,
                             local_date TEXT,
                             question TEXT,
                             choices TEXT,
                             correct_index INTEGER,
                             category TEXT,
                             channel_id INTEGER,
                             message_id INTEGER,
                             closes_at TEXT,
                             closed INTEGER DEFAULT 0,
                             UNIQUE (guild_id, local_date))''')
                await conn.execute('''CREATE TABLE IF NOT EXISTS trivia_answers
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             question_id INTEGER,
                             user_id INTEGER,
                             choice INTEGER,
                             correct INTEGER,
                             answered_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                             UNIQUE (question_id, user_id))''')

                # Long-term facts a user asked Cave to remember (global per user, like ai_history)
                await conn.execute('''CREATE TABLE IF NOT EXISTS user_facts
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             user_id INTEGER,
                             fact TEXT,
                             timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                             is_dm INTEGER DEFAULT 0,
                             persona TEXT)''')

                # Channel personas (persona column NULL = Cave): their own rolling summary per user
                await conn.execute('''CREATE TABLE IF NOT EXISTS ai_persona_summaries
                            (user_id INTEGER,
                             persona TEXT,
                             summary TEXT,
                             last_id INTEGER,
                             updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                             PRIMARY KEY (user_id, persona))''')

                # DM conversations get their own rolling summary, so server chats never see them
                await conn.execute('''CREATE TABLE IF NOT EXISTS ai_dm_summaries
                            (user_id INTEGER PRIMARY KEY,
                             summary TEXT,
                             last_id INTEGER,
                             updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
                
                # --- NEW: Games Repository ---
                # Status: 'seen', 'played', 'playing', 'wishlist'
                # Added: external_rating
                await conn.execute(migrations.GAMES_SQL.format(table="games"))

                # --- NEW: Ratings/Votes ---
                # One rating per user per game per server
                await conn.execute('''CREATE TABLE IF NOT EXISTS game_ratings
                            (game_id INTEGER,
                             user_id INTEGER,
                             guild_id INTEGER,
                             rating INTEGER CHECK(rating >= 1 AND rating <= 10),
                             PRIMARY KEY (game_id, user_id, guild_id),
                             FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE)''')

                # --- NEW: Tagging System (Normalized) ---
                # 1. Tags Table: Stores unique tag names
                await conn.execute(migrations.TAGS_SQL.format(table="tags"))

                # 2. Game_Tags Table: Links Games to Tags via IDs
                await conn.execute('''CREATE TABLE IF NOT EXISTS game_tags
                            (game_id INTEGER,
                             tag_id INTEGER,
                             PRIMARY KEY (game_id, tag_id),
                             FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE,
                             FOREIGN KEY(tag_id) REFERENCES tags(id) ON DELETE CASCADE)''')

                await conn.commit()
                applied = await migrations.run_migrations(conn, existed_before)
                if applied:
                    logger.info(f"Database migrations applied: {applied}")
            logger.info("Aperture Science Database Tables Initialized.")
        except Exception as e:
            logger.exception(f"Database Initialization Failed: {e}")

    # --- Game Methods ---

    async def add_game(self, title: str, added_by: int, guild_id: int, tags: Optional[List[str]] = None, **kwargs) -> int:
        """Add a new simulation to the roster. Returns the new Game ID."""
        try:
            async with self.get_connection() as conn:
                # Dynamic query building based on provided kwargs
                columns = ['title', 'added_by', 'guild_id']
                values = [title, added_by, guild_id]
                placeholders = ['?', '?', '?']
                
                for key, value in kwargs.items():
                    if value is not None:
                        columns.append(key)
                        values.append(value)
                        placeholders.append('?')
                
                query = f"INSERT INTO games ({', '.join(columns)}) VALUES ({', '.join(placeholders)})"
                cursor = await conn.execute(query, values)
                game_id = cursor.lastrowid
                await conn.commit()
            
            # Handle tags if provided
            if tags and game_id:
                await self.add_tags(game_id, tags, guild_id)
                
            return game_id
        except aiosqlite.IntegrityError:
            logger.warning(f"Game '{title}' already exists in the repository.")
            return -1
        except Exception as e:
            logger.error(f"Failed to add game: {e}")
            return -1

    async def rate_game(self, game_id: int, user_id: int, guild_id: int, rating: int):
        """Submit a mandatory performance review for a simulation."""
        try:
            async with self.get_connection() as conn:
                await conn.execute("INSERT OR REPLACE INTO game_ratings (game_id, user_id, guild_id, rating) VALUES (?, ?, ?, ?)",
                          (game_id, user_id, guild_id, rating))
                await conn.commit()
        except Exception as e:
            logger.error(f"Rating failed: {e}")

    async def add_tags(self, game_id: int, tags: List[str], guild_id: int):
        """Attach classifiction tags to a game using the new normalized schema."""
        if not tags:
            return
            
        try:
            async with self.get_connection() as conn:
                for tag in tags:
                    tag_clean = tag.strip() # maintain case for display, but search might be case-insensitive? 
                    # Let's keep it simple: Store as provided, UNIQUE constraint might fail if casing differs?
                    # Best practice: Store normalized or handle "INSERT OR IGNORE" carefully.
                    # For now, we'll strip.
                    
                    # 1. Ensure tag exists in 'tags' table and get its ID
                    # We use INSERT OR IGNORE then a SELECT to handle concurrency/duplicates
                    await conn.execute("INSERT OR IGNORE INTO tags (name, guild_id) VALUES (?, ?)", (tag_clean, guild_id))
                    
                    # If it was ignored, we still need the ID.
                    async with conn.execute("SELECT id FROM tags WHERE name = ? AND guild_id = ?", (tag_clean, guild_id)) as cursor:
                        result = await cursor.fetchone()
                    
                    if result:
                        tag_id = result[0]
                        # 2. Link game to tag
                        await conn.execute("INSERT OR IGNORE INTO game_tags (game_id, tag_id) VALUES (?, ?)", (game_id, tag_id))
                
                await conn.commit()
        except Exception as e:
            logger.error(f"Tagging failed: {e}")

    async def get_game_library(self, 
                         guild_id: int,
                         status_filter: Optional[str] = None, 
                         tag_filter: Optional[str] = None, 
                         player_count: Optional[int] = None,
                         release_state: Optional[str] = None) -> List[Dict]:
        """
        Retrieve the dossier of games with optional filtering.
        Returns a list of dictionaries containing game data + average rating.
        """
        try:
            async with self.get_connection() as conn:
                conn.row_factory = aiosqlite.Row # Allows accessing columns by name
                
                # Base games (guild_id 0) are shared, but ratings and tags are per server:
                # only count this server's ratings and show this server's (or base) tags.
                # Subqueries also avoid the ratings x tags join duplicating tag names.
                query = """
                    SELECT g.*,
                           (SELECT AVG(r.rating) FROM game_ratings r
                             WHERE r.game_id = g.id AND r.guild_id = ?) AS avg_rating,
                           (SELECT GROUP_CONCAT(t.name, ', ') FROM game_tags gt JOIN tags t ON gt.tag_id = t.id
                             WHERE gt.game_id = g.id AND t.guild_id IN (?, 0)) AS tags
                    FROM games g
                    WHERE g.guild_id IN (?, 0)
                """
                params = [guild_id, guild_id, guild_id]

                # Dynamic Filters
                if status_filter:
                    query += " AND LOWER(g.status) = ?"
                    params.append(status_filter.lower())
                    
                if release_state:
                    query += " AND LOWER(g.release_state) = ?"
                    params.append(release_state.lower())
                    
                if player_count is not None:
                    # Find games that support this number of players
                    query += " AND g.min_players <= ? AND g.max_players >= ?"
                    params.append(player_count)
                    params.append(player_count)
                
                if tag_filter:
                    # Subquery to find games linked to a tag with similar name (this server's or base tags)
                    query += """ AND g.id IN (
                        SELECT gt.game_id 
                        FROM game_tags gt 
                        JOIN tags t ON gt.tag_id = t.id 
                        WHERE t.name LIKE ? AND t.guild_id IN (?, 0)
                    )"""
                    params.extend([f"%{tag_filter}%", guild_id])
                
                query += " ORDER BY g.title ASC"
                
                async with conn.execute(query, params) as cursor:
                    rows = await cursor.fetchall()
                
                # Convert aiosqlite.Row objects to real dicts
                return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"Failed to fetch library: {e}")
            return []

    async def update_game(self, title: str, guild_id: int, **kwargs) -> bool:
        """
        Generic update method for game fields.
        Usage: db.update_game("Factorio", status="playing", min_players=10)
        """
        try:
            if not kwargs:
                return False
                
            async with self.get_connection() as conn:
                # Build the SET clause dynamically
                set_clauses = []
                values = []
                
                for key, value in kwargs.items():
                    if key == 'status':
                        value = value.lower()
                        
                    set_clauses.append(f"{key} = ?")
                    values.append(value)
                
                # Add the WHERE clause parameter
                values.extend([title, guild_id])
                
                query = f"UPDATE games SET {', '.join(set_clauses)} WHERE title = ? AND guild_id = ?"
                
                cursor = await conn.execute(query, values)
                success = cursor.rowcount > 0
                await conn.commit()
                
                return success
        except Exception as e:
            logger.error(f"Failed to update game {title}: {e}")
            return False

    async def search_game_titles(self, query: str, guild_id: int) -> List[str]:
        """Search game titles for autocomplete"""
        try:
            async with self.get_connection() as conn:
                async with conn.execute("SELECT title FROM games WHERE title LIKE ? AND guild_id IN (?, 0) LIMIT 25", (f'%{query}%', guild_id)) as cursor:
                    rows = await cursor.fetchall()
                return [r[0] for r in rows]
        except Exception as e:
            logger.error(f"Failed to search games: {e}")
            return []

    # --- AI History Methods (Kept from your original) ---
    async def add_ai_message(self, user_id: int, guild_id: int, role: str, content: str, persona: Optional[str] = None):
        try:
            async with self.get_connection() as conn:
                cursor = await conn.execute(
                    "INSERT INTO ai_history (user_id, guild_id, role, content, persona) VALUES (?, ?, ?, ?, ?)",
                    (user_id, guild_id, role, content, persona))
                await conn.commit()
                return cursor.lastrowid   # so a reply can be tied to its memory rows (see bot_messages)
        except Exception as e:
            logger.error(f"Failed to add AI message: {e}")

    async def get_ai_history(self, user_id: int, guild_id: Optional[int] = None, limit: int = 20,
                             include_dms: bool = True, persona: Optional[str] = None) -> List[Tuple[str, str]]:
        """One persona's chat only (None = Cave), like every other memory read."""
        try:
            async with self.get_connection() as conn:
                if guild_id is None:
                    # Global Context (All Servers, plus DMs unless include_dms=False)
                    dm_filter = "" if include_dms else " AND guild_id IS NOT NULL"
                    async with conn.execute(f"SELECT role, content FROM ai_history WHERE user_id = ?{dm_filter} "
                                            "AND persona IS ? ORDER BY id DESC LIMIT ?", (user_id, persona, limit)) as cursor:
                        rows = await cursor.fetchall()
                else:
                    # Local Context (Specific Server)
                    async with conn.execute("SELECT role, content FROM ai_history WHERE user_id = ? AND guild_id = ? "
                                            "AND persona IS ? ORDER BY id DESC LIMIT ?",
                                            (user_id, guild_id, persona, limit)) as cursor:
                        rows = await cursor.fetchall()
                
                return list(reversed(rows))
        except Exception as e:
            logger.error(f"Failed to get AI history: {e}")
            return []

    async def get_ai_history_with_scope(self, user_id: int, limit: int = 20, include_dms: bool = True,
                                        persona: Optional[str] = None) -> List[Tuple[str, str, bool]]:
        """Like get_ai_history(user_id, None) but each row also says whether it came from a DM.
        Only one persona's chat (None = Cave): personas never see each other's history."""
        dm_filter = "" if include_dms else " AND guild_id IS NOT NULL"
        try:
            async with self.get_connection() as conn:
                async with conn.execute(f"SELECT role, content, guild_id IS NULL FROM ai_history WHERE user_id = ?{dm_filter} "
                                        "AND persona IS ? ORDER BY id DESC LIMIT ?", (user_id, persona, limit)) as cursor:
                    rows = await cursor.fetchall()
            return [(role, content, bool(is_dm)) for role, content, is_dm in reversed(rows)]
        except Exception as e:
            logger.error(f"Failed to get AI history: {e}")
            return []

    async def clear_ai_history(self, user_id: int):
        try:
            async with self.get_connection() as conn:
                await conn.execute("DELETE FROM ai_history WHERE user_id = ?", (user_id,))
                await conn.execute("DELETE FROM ai_summaries WHERE user_id = ?", (user_id,))
                await conn.execute("DELETE FROM ai_dm_summaries WHERE user_id = ?", (user_id,))
                await conn.execute("DELETE FROM ai_persona_summaries WHERE user_id = ?", (user_id,))
                await conn.execute("DELETE FROM ai_embeddings WHERE user_id = ?", (user_id,))
                await conn.commit()
        except Exception as e:
            logger.error(f"Failed to clear AI history: {e}")

    # --- Embedded chat for recall ---
    async def get_last_embedded_id(self, user_id: int, persona: Optional[str] = None) -> int:
        try:
            async with self.get_connection() as conn:
                async with conn.execute("SELECT MAX(history_id) FROM ai_embeddings WHERE user_id = ? AND persona IS ?",
                                        (user_id, persona)) as cursor:
                    row = await cursor.fetchone()
            return row[0] or 0
        except Exception as e:
            logger.error(f"Failed to get last embedded id: {e}")
            return 0

    async def add_embeddings(self, user_id: int, items: List[Tuple[int, str, bytes]]):
        """Store (history_id, text, vector) rows for a user."""
        try:
            async with self.get_connection() as conn:
                # Skip rows whose history was wiped (/clearhistory) while they were being embedded
                # is_dm comes from where the exchange happened (DMs are stored with guild_id NULL)
                # ...and the persona from whoever the exchange was with
                await conn.executemany(
                    "INSERT OR REPLACE INTO ai_embeddings (history_id, user_id, text, vector, is_dm, persona) "
                    "SELECT ?, ?, ?, ?, guild_id IS NULL, persona FROM ai_history WHERE id = ?",
                    [(hid, user_id, text, vec, hid) for hid, text, vec in items])
                await conn.commit()
        except Exception as e:
            logger.error(f"Failed to store embeddings: {e}")

    async def get_embeddings(self, user_id: int, include_dms: bool = True,
                             persona: Optional[str] = None) -> List[Tuple[int, str, bytes]]:
        try:
            async with self.get_connection() as conn:
                dm_filter = "" if include_dms else " AND is_dm = 0"
                async with conn.execute(f"SELECT history_id, text, vector FROM ai_embeddings WHERE user_id = ?{dm_filter} "
                                        "AND persona IS ?", (user_id, persona)) as cursor:
                    return list(await cursor.fetchall())
        except Exception as e:
            logger.error(f"Failed to get embeddings: {e}")
            return []

    # --- Rolling chat summaries ---
    async def get_ai_summary(self, user_id: int, dm: bool = False, persona: Optional[str] = None) -> Tuple[Optional[str], int]:
        """(summary, last summarized ai_history id) for server chats, or DMs with dm=True; (None, 0) if none yet.
        A persona (server channels only) has its own summary table."""
        if persona:
            sql, args = "SELECT summary, last_id FROM ai_persona_summaries WHERE user_id = ? AND persona = ?", (user_id, persona)
        else:
            sql, args = f"SELECT summary, last_id FROM {'ai_dm_summaries' if dm else 'ai_summaries'} WHERE user_id = ?", (user_id,)
        try:
            async with self.get_connection() as conn:
                async with conn.execute(sql, args) as cursor:
                    row = await cursor.fetchone()
            return (row[0], row[1]) if row else (None, 0)
        except Exception as e:
            logger.error(f"Failed to get AI summary: {e}")
            return None, 0

    async def get_unsummarized_history(self, user_id: int, after_id: int, keep_recent: int,
                                       dm: Optional[bool] = None, persona: Optional[str] = None) -> List[Tuple[int, str, str]]:
        """(id, role, content) rows newer than after_id, excluding the newest keep_recent rows.
        dm=True: DM rows only; dm=False: server rows only; None: both."""
        scope = {None: "", True: " AND guild_id IS NULL", False: " AND guild_id IS NOT NULL"}[dm]
        try:
            async with self.get_connection() as conn:
                async with conn.execute(
                    f"SELECT id, role, content FROM ai_history WHERE user_id = ? AND id > ?{scope} AND persona IS ? "
                    "ORDER BY id DESC LIMIT -1 OFFSET ?", (user_id, after_id, persona, keep_recent)) as cursor:
                    rows = await cursor.fetchall()
            return list(reversed(rows))
        except Exception as e:
            logger.error(f"Failed to get unsummarized history: {e}")
            return []

    async def set_ai_summary(self, user_id: int, summary: str, last_id: int, dm: bool = False,
                             persona: Optional[str] = None):
        try:
            async with self.get_connection() as conn:
                if persona:
                    await conn.execute(
                        "INSERT OR REPLACE INTO ai_persona_summaries (user_id, persona, summary, last_id, updated_at) "
                        "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)", (user_id, persona, summary, last_id))
                else:
                    table = "ai_dm_summaries" if dm else "ai_summaries"
                    await conn.execute(
                        f"INSERT OR REPLACE INTO {table} (user_id, summary, last_id, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                        (user_id, summary, last_id))
                await conn.commit()
        except Exception as e:
            logger.error(f"Failed to save AI summary: {e}")

    # --- Science Points ---
    async def award_points(self, guild_id: int, user_id: int, amount: int, reason: str, award_key: str) -> bool:
        """Add a ledger row; False if this award_key was already used (or on error)."""
        try:
            async with self.get_connection() as conn:
                cursor = await conn.execute(
                    "INSERT OR IGNORE INTO science_points (guild_id, user_id, amount, reason, award_key) VALUES (?, ?, ?, ?, ?)",
                    (guild_id, user_id, amount, reason, award_key))
                await conn.commit()
                return cursor.rowcount == 1
        except Exception as e:
            logger.error(f"Failed to award points: {e}")
            return False

    async def get_points(self, guild_id: int, user_id: int) -> int:
        try:
            async with self.get_connection() as conn:
                async with conn.execute("SELECT COALESCE(SUM(amount), 0) FROM science_points WHERE guild_id = ? AND user_id = ?",
                                        (guild_id, user_id)) as cursor:
                    return (await cursor.fetchone())[0]
        except Exception as e:
            logger.error(f"Failed to get points: {e}")
            return 0

    async def count_awards(self, guild_id: int, user_id: int, reason_prefix: str) -> int:
        try:
            async with self.get_connection() as conn:
                async with conn.execute("SELECT COUNT(*) FROM science_points WHERE guild_id = ? AND user_id = ? AND reason LIKE ?",
                                        (guild_id, user_id, f"{reason_prefix}%")) as cursor:
                    return (await cursor.fetchone())[0]
        except Exception as e:
            logger.error(f"Failed to count awards: {e}")
            return 0

    async def get_leaderboard(self, guild_id: int, limit: int = 10) -> List[Tuple[int, int]]:
        """[(user_id, points)] for a server, highest first."""
        try:
            async with self.get_connection() as conn:
                async with conn.execute(
                    "SELECT user_id, SUM(amount) AS total FROM science_points WHERE guild_id = ? "
                    "GROUP BY user_id HAVING total > 0 ORDER BY total DESC, MIN(id) LIMIT ?", (guild_id, limit)) as cursor:
                    return [(r[0], r[1]) for r in await cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get leaderboard: {e}")
            return []

    async def get_rank(self, guild_id: int, user_id: int) -> Optional[int]:
        """1-based rank on the server's leaderboard, or None with no points."""
        points = await self.get_points(guild_id, user_id)
        if points <= 0:
            return None
        try:
            async with self.get_connection() as conn:
                async with conn.execute(
                    "SELECT COUNT(*) FROM (SELECT SUM(amount) AS total FROM science_points WHERE guild_id = ? "
                    "GROUP BY user_id HAVING total > ?)", (guild_id, points)) as cursor:
                    return (await cursor.fetchone())[0] + 1
        except Exception as e:
            logger.error(f"Failed to get rank: {e}")
            return None

    async def grant_achievement(self, guild_id: int, user_id: int, achievement_id: str) -> bool:
        """True if newly granted."""
        try:
            async with self.get_connection() as conn:
                cursor = await conn.execute(
                    "INSERT OR IGNORE INTO achievements (guild_id, user_id, achievement_id) VALUES (?, ?, ?)",
                    (guild_id, user_id, achievement_id))
                await conn.commit()
                return cursor.rowcount == 1
        except Exception as e:
            logger.error(f"Failed to grant achievement: {e}")
            return False

    async def get_achievements(self, guild_id: int, user_id: int) -> List[str]:
        try:
            async with self.get_connection() as conn:
                async with conn.execute("SELECT achievement_id FROM achievements WHERE guild_id = ? AND user_id = ? ORDER BY earned_at",
                                        (guild_id, user_id)) as cursor:
                    return [r[0] for r in await cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get achievements: {e}")
            return []

    # --- Long-term user facts ---
    MAX_USER_FACTS = 20
    MAX_FACT_LENGTH = 200

    async def add_user_fact(self, user_id: int, fact: str, is_dm: bool = False, persona: Optional[str] = None) -> str:
        """Store a fact for a user. Returns 'added', 'duplicate', 'full' or 'error'."""
        fact = " ".join(fact.split())[:self.MAX_FACT_LENGTH]
        if not fact:
            return "error"
        try:
            async with self.get_connection() as conn:
                # Each persona keeps its own notes (and its own 20-note cap)
                async with conn.execute("SELECT fact FROM user_facts WHERE user_id = ? AND persona IS ?",
                                        (user_id, persona)) as cursor:
                    existing = [r[0].lower() for r in await cursor.fetchall()]
                if fact.lower() in existing:
                    return "duplicate"
                if len(existing) >= self.MAX_USER_FACTS:
                    return "full"
                await conn.execute("INSERT INTO user_facts (user_id, fact, is_dm, persona) VALUES (?, ?, ?, ?)",
                                   (user_id, fact, int(is_dm), persona))
                await conn.commit()
                return "added"
        except Exception as e:
            logger.error(f"Failed to add user fact: {e}")
            return "error"

    async def get_user_facts(self, user_id: int, include_dms: bool = True, persona: Optional[str] = None) -> List[str]:
        try:
            async with self.get_connection() as conn:
                dm_filter = "" if include_dms else " AND is_dm = 0"
                async with conn.execute(f"SELECT fact FROM user_facts WHERE user_id = ?{dm_filter} AND persona IS ? ORDER BY id",
                                        (user_id, persona)) as cursor:
                    return [r[0] for r in await cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get user facts: {e}")
            return []

    async def clear_user_facts(self, user_id: int):
        try:
            async with self.get_connection() as conn:
                await conn.execute("DELETE FROM user_facts WHERE user_id = ?", (user_id,))
                await conn.commit()
        except Exception as e:
            logger.error(f"Failed to clear user facts: {e}")

    async def get_tags(self, guild_id: int) -> List[str]:
        try:
            async with self.get_connection() as conn:
                # Get tags across both scopes
                async with conn.execute("SELECT DISTINCT name FROM tags WHERE guild_id IN (?, 0) ORDER BY name ASC", (guild_id,)) as cursor:
                    rows = await cursor.fetchall()
                return [r[0] for r in rows]
        except Exception as e:
            logger.error(f"Failed to get tags: {e}")
            return []

    async def recommend_games(self, guild_id: int, min_players: int = 0, tag: Optional[str] = None, limit: int = 5) -> str:
        """
        Searches the DB and returns a formatted string for the AI to read.
        """
        try:
            async with self.get_connection() as conn:
                conn.row_factory = aiosqlite.Row
                
                query = "SELECT title, min_players, max_players, notes FROM games WHERE guild_id IN (?, 0)"
                params = [guild_id]
                
                if min_players > 0:
                    query += " AND max_players >= ?"
                    params.append(min_players)
                
                if tag:
                    # Sub-query to find games with specific tags
                    query += """ AND id IN (
                        SELECT gt.game_id 
                        FROM game_tags gt 
                        JOIN tags t ON gt.tag_id = t.id 
                        WHERE t.name LIKE ? AND t.guild_id IN (?, 0)
                    )"""
                    params.extend([f"%{tag}%", guild_id])
                
                query += " ORDER BY RANDOM() LIMIT ?"
                params.append(limit)
                
                async with conn.execute(query, params) as cursor:
                    rows = await cursor.fetchall()
                
                if not rows:
                    return "DATABASE QUERY RESULT: No simulations found matching those criteria."
                
                # Format this into a string the AI can read
                result_text = "DATABASE QUERY RESULT (Cave Johnson's Approved List):\n"
                for row in rows:
                    result_text += f"- {row['title']} (Players: {row['min_players']}-{row['max_players']}). Note: {row['notes']}\n"
                
                return result_text
                
        except Exception as e:
            logger.exception(f"Recommendation failed: {e}")
            return "DATABASE ERROR: The file cabinets are jammed."

    async def add_generated_image(self, sha256: str):
        async with self.get_connection() as conn:
            await conn.execute("INSERT OR IGNORE INTO generated_images (sha256) VALUES (?)", (sha256,))
            await conn.commit()

    async def is_generated_image(self, sha256: str) -> bool:
        async with self.get_connection() as conn:
            async with conn.execute("SELECT 1 FROM generated_images WHERE sha256 = ?", (sha256,)) as cursor:
                return await cursor.fetchone() is not None

    async def add_image_prompt(self, message_id: int, prompt: str, enhanced: str):
        async with self.get_connection() as conn:
            await conn.execute("INSERT OR REPLACE INTO image_prompts (message_id, prompt, enhanced) VALUES (?, ?, ?)",
                               (message_id, prompt, enhanced))
            await conn.commit()

    async def get_image_prompt(self, message_id: int):
        """(prompt, enhanced) for a posted picture, or None."""
        async with self.get_connection() as conn:
            async with conn.execute("SELECT prompt, enhanced FROM image_prompts WHERE message_id = ?",
                                    (message_id,)) as cursor:
                return await cursor.fetchone()

    async def add_bot_message(self, message_id: int, user_id: int, user_history_id: Optional[int] = None,
                              model_history_id: Optional[int] = None):
        async with self.get_connection() as conn:
            await conn.execute("INSERT OR REPLACE INTO bot_messages (message_id, user_id, user_history_id, "
                               "model_history_id) VALUES (?, ?, ?, ?)",
                               (message_id, user_id, user_history_id, model_history_id))
            await conn.commit()

    async def get_bot_message(self, message_id: int):
        """(user_id, user_history_id, model_history_id) for one of Cave's messages, or None."""
        async with self.get_connection() as conn:
            async with conn.execute("SELECT user_id, user_history_id, model_history_id FROM bot_messages "
                                    "WHERE message_id = ?", (message_id,)) as cursor:
                return await cursor.fetchone()

    async def delete_bot_message(self, message_id: int):
        async with self.get_connection() as conn:
            await conn.execute("DELETE FROM bot_messages WHERE message_id = ?", (message_id,))
            await conn.execute("DELETE FROM image_prompts WHERE message_id = ?", (message_id,))
            await conn.commit()

    async def forget_exchange(self, user_id: int, user_history_id: int, model_history_id: Optional[int]) -> bool:
        """Delete one chat exchange (and its recall embedding) from a user's memory; True if anything went."""
        ids = [i for i in (user_history_id, model_history_id) if i]
        async with self.get_connection() as conn:
            marks = ",".join("?" * len(ids))
            cursor = await conn.execute(f"DELETE FROM ai_history WHERE user_id = ? AND id IN ({marks})", (user_id, *ids))
            await conn.execute("DELETE FROM ai_embeddings WHERE user_id = ? AND history_id = ?",
                               (user_id, user_history_id))
            await conn.commit()
            return cursor.rowcount > 0
