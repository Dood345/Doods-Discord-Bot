"""/geoguess rounds: a street-level photo from Mapillary, typed guesses, scored by distance.

Rounds and guesses live in the DB (`geo_rounds`, `geo_guesses`), so a restart mid-round loses nothing. Photos are
re-encoded and uploaded to Discord as attachments: a Mapillary link in the message would give the answer away.

Mapillary's photos are CC BY-SA 4.0. Its developer terms ask for the logo and a link back: a round links the
homepage, the reveal links the photo itself and names the photographer. content/mapillary_logo.png, stamped on every photo,
is the unmodified file from its press kit (if it's ever missing, the word "Mapillary" is stamped instead).
"""

import asyncio
import io
import logging
import math
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp
import aiosqlite
from PIL import Image, ImageDraw, ImageFont, ImageOps

from config import BotConfig
from utils.gazetteer import Gazetteer, Place, distance_km

logger = logging.getLogger(__name__)

API_URL = "https://graph.mapillary.com/images"
FIELDS = "id,computed_geometry,geometry,captured_at,quality_score,width,height,creator,thumb_1024_url,thumb_2048_url"
HOMEPAGE = "https://www.mapillary.com"
LOGO_FILE = Path(__file__).resolve().parent.parent / "content" / "mapillary_logo.png"

MAX_POINTS = 5000
REVEAL_MAX_AGE = 24 * 3600      # a reveal cut off by a restart is still posted within this many seconds
WIN_POINTS = 5                  # Science Points, once per person per server per day
CAVE_ID = 0                     # Cave's own guess in geo_guesses (no Discord user has this ID)

SEARCH_HALF_DEG = 0.02          # a box of about 4 km
MIN_QUALITY = 0.5
OLDEST_MS = 1388534400000       # 2014: older photos are mostly tiny phone shots
SEARCHES = 8                    # tries, each of PARALLEL places at once
PARALLEL = 3
SEARCH_BUDGET = 45.0            # seconds for finding a photo
MAX_PHOTO_BYTES = 12 * 1024 * 1024
EXTRA_PHOTOS = 2


class PhotoError(Exception):
    """No photo could be found; the message is safe to show to users."""


@dataclass
class Spot:
    image_id: str
    lat: float
    lon: float
    creator: str
    captured_at: int            # ms since 1970
    photos: List[bytes]         # the photo to place first, then other views nearby


@dataclass
class Round:
    id: int
    guild_id: Optional[int]     # None in a DM
    channel_id: int
    message_id: Optional[int]
    starter_id: int
    lat: float
    lon: float
    country: str
    place: str
    image_id: str
    creator: str
    captured_at: int
    photo_count: int
    ends_at: Optional[float]
    closed: int


@dataclass
class Guess:
    user_id: int
    label: str
    lat: float
    lon: float
    distance_km: float
    score: int


@dataclass
class Result:
    round: Round
    guesses: List[Guess]        # closest first
    paid: Optional[int] = None  # user who was paid Science Points
    achievements: tuple = ()
    cave_line: str = ""         # Cave's reasoning, when he played
    cave_missed: bool = False   # he meant to play but couldn't

    @property
    def players(self) -> List[Guess]:
        """The people's guesses, closest first (Cave's left out)."""
        return [g for g in self.guesses if g.user_id != CAVE_ID]


def score_for(km: float) -> int:
    """5000 on the spot, about 3000 at 1000 km and 400 at 5000 km. Distance only, so the closest always wins."""
    return round(MAX_POINTS * math.exp(-max(0.0, km - 25) / 2000))


def photo_url(image_id: str) -> str:
    return f"{HOMEPAGE}/app/?pKey={image_id}&focus=photo"


def _position(image: Dict) -> Optional[Tuple[float, float]]:
    point = (image.get("computed_geometry") or image.get("geometry") or {}).get("coordinates")
    return (point[1], point[0]) if point and len(point) >= 2 else None


def usable(image: Dict) -> bool:
    """A sharp enough landscape photo that isn't ancient."""
    quality = image.get("quality_score")
    width, height = image.get("width") or 0, image.get("height") or 0
    return bool(image.get("id") and _position(image) and (image.get("thumb_2048_url") or image.get("thumb_1024_url"))
                and (quality is None or quality >= MIN_QUALITY)
                and width >= 1024 and 1.2 <= width / max(1, height) <= 2.4
                and (image.get("captured_at") or 0) >= OLDEST_MS)


def pick_views(images: List[Dict], rng=random) -> List[Dict]:
    """One photo to place, plus up to EXTRA_PHOTOS taken 40 m to 1 km away from it and each other."""
    images = [i for i in images if usable(i)]
    if not images:
        return []
    chosen = [rng.choice(images)]
    for image in rng.sample(images, len(images)):
        if len(chosen) > EXTRA_PHOTOS:
            break
        if all(0.04 <= distance_km(*_position(image), *_position(c)) <= 1.0 for c in chosen):
            chosen.append(image)
    return chosen


def prepare_photo(data: bytes, logo: Path = LOGO_FILE) -> bytes:
    """Re-encode (which drops EXIF, so no GPS tag leaks the answer) and stamp the Mapillary mark."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    img.thumbnail((1600, 1600))
    margin = img.width // 60
    if logo.exists():
        with Image.open(logo) as source:
            mark = source.convert("RGBA")
        mark.thumbnail((img.width // 5, img.height // 10))
        img.paste(mark, (img.width - mark.width - margin, img.height - mark.height - margin), mark)
    else:
        ImageDraw.Draw(img).text((img.width - margin, img.height - margin), "Mapillary", anchor="rs", fill="white",
                                 font=ImageFont.load_default(size=img.width // 40), stroke_width=2,
                                 stroke_fill="black")
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=88)
    return out.getvalue()


class MapillaryClient:
    def __init__(self, token: Optional[str] = None):
        self.token = token if token is not None else BotConfig.MAPILLARY_TOKEN

    async def search(self, session: aiohttp.ClientSession, lat: float, lon: float) -> List[Dict]:
        """Photos around a point; [] when there are none or the request failed."""
        box = (lon - SEARCH_HALF_DEG, lat - SEARCH_HALF_DEG, lon + SEARCH_HALF_DEG, lat + SEARCH_HALF_DEG)
        params = {"fields": FIELDS, "bbox": ",".join(f"{v:.5f}" for v in box), "is_pano": "false", "limit": "60"}
        try:
            async with session.get(API_URL, params=params, headers={"Authorization": f"OAuth {self.token}"}) as resp:
                if resp.status in (401, 403):
                    raise PhotoError("Mapillary turned down my access token. Tell my owner to check `MAPILLARY_TOKEN`.")
                if resp.status != 200:
                    logger.info(f"Mapillary search returned {resp.status}")
                    return []
                return (await resp.json()).get("data") or []
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            logger.info(f"Mapillary search failed: {type(e).__name__}")
            return []

    async def download(self, session: aiohttp.ClientSession, image: Dict) -> Optional[bytes]:
        url = image.get("thumb_2048_url") or image.get("thumb_1024_url")
        if urlparse(url).scheme != "https":
            return None
        try:
            async with session.get(url) as resp:
                if resp.status != 200 or (resp.content_length or 0) > MAX_PHOTO_BYTES:
                    return None
                data = await resp.content.read(MAX_PHOTO_BYTES + 1)
                while len(data) <= MAX_PHOTO_BYTES and (more := await resp.content.read(MAX_PHOTO_BYTES)):
                    data += more
            return await asyncio.to_thread(prepare_photo, data) if len(data) <= MAX_PHOTO_BYTES else None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            logger.info(f"Mapillary photo download failed: {type(e).__name__}")
            return None


class GeoGuessService:
    def __init__(self, db, points, client: Optional[MapillaryClient] = None, gazetteer: Optional[Gazetteer] = None,
                 rng=random, clock: Callable[[], float] = time.time):
        self.db = db
        self.points = points
        self.client = client or MapillaryClient()
        self.gazetteer = gazetteer or Gazetteer()
        self.rng = rng
        self.clock = clock
        self._cave_lines: Dict[int, str] = {}   # round id -> why Cave guessed what he did (gone after a restart)

    @property
    def configured(self) -> bool:
        return bool(self.client.token)

    # --- Finding a photo ---

    def _random_point(self) -> Tuple[float, float]:
        """Near a random city: country first (weighted by the root of its city count, so it isn't always China or
        India), then a city, then up to ~15 km away so it isn't always downtown."""
        countries = list(self.gazetteer.by_country)
        weights = [math.sqrt(len(self.gazetteer.by_country[c])) for c in countries]
        city: Place = self.rng.choice(self.gazetteer.by_country[self.rng.choices(countries, weights)[0]])
        return city.lat + self.rng.uniform(-0.12, 0.12), city.lon + self.rng.uniform(-0.12, 0.12)

    async def find_spot(self) -> Spot:
        await asyncio.to_thread(self.gazetteer.load)
        try:
            async with asyncio.timeout(SEARCH_BUDGET):
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                    for _ in range(SEARCHES):
                        found = await asyncio.gather(
                            *(self.client.search(session, *self._random_point()) for _ in range(PARALLEL)))
                        for images in found:
                            spot = await self._load_spot(session, pick_views(images, self.rng))
                            if spot:
                                return spot
        except TimeoutError:
            logger.warning("Ran out of time looking for a Mapillary photo")
        raise PhotoError("I couldn't find a decent photo this time. Try again in a minute.")

    async def _load_spot(self, session, views: List[Dict]) -> Optional[Spot]:
        if not views:
            return None
        photos = await asyncio.gather(*(self.client.download(session, v) for v in views))
        if not photos[0]:
            return None
        main = views[0]
        lat, lon = _position(main)
        return Spot(str(main["id"]), lat, lon, (main.get("creator") or {}).get("username") or "unknown",
                    main["captured_at"], [p for p in photos if p])

    # --- Rounds ---

    async def create(self, guild_id: Optional[int], channel_id: int, starter_id: int, spot: Spot) -> Optional[Round]:
        """A round that starts counting down once `mark_posted` is called; None if the channel already has one."""
        near = await asyncio.to_thread(self.gazetteer.nearest_city, spot.lat, spot.lon)
        async with self.db.get_connection() as conn:
            try:
                cur = await conn.execute(
                    "INSERT INTO geo_rounds (guild_id, channel_id, starter_id, lat, lon, country, place, image_id, "
                    "creator, captured_at, photo_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (guild_id, channel_id, starter_id, spot.lat, spot.lon, near.country, near.label, spot.image_id,
                     spot.creator, spot.captured_at, len(spot.photos)))
            except aiosqlite.IntegrityError:   # the one-open-round-per-channel index
                return None
            await conn.commit()
        return await self.get(cur.lastrowid)

    async def _rounds(self, where: str, args: tuple = ()) -> List[Round]:
        async with self.db.get_connection() as conn:
            async with conn.execute(
                    "SELECT id, guild_id, channel_id, message_id, starter_id, lat, lon, country, place, image_id, "
                    f"creator, captured_at, photo_count, ends_at, closed FROM geo_rounds WHERE {where}", args) as cur:
                return [Round(*row) for row in await cur.fetchall()]

    async def get(self, round_id: int) -> Optional[Round]:
        rows = await self._rounds("id = ?", (round_id,))
        return rows[0] if rows else None

    async def open_round(self, channel_id: int) -> Optional[Round]:
        rows = await self._rounds("channel_id = ? AND closed = 0", (channel_id,))
        return rows[0] if rows else None

    async def open_rounds(self) -> List[Round]:
        """Posted rounds still waiting for their reveal (after a restart)."""
        return await self._rounds("closed = 0 AND message_id IS NOT NULL")

    async def mark_posted(self, round_id: int, message_id: int, ends_at: float):
        async with self.db.get_connection() as conn:
            await conn.execute("UPDATE geo_rounds SET message_id = ?, ends_at = ? WHERE id = ?",
                               (message_id, ends_at, round_id))
            await conn.commit()

    async def discard(self, round_id: Optional[int] = None):
        """Forget a round that never got posted (all of them when no id is given: a restart cut them off)."""
        async with self.db.get_connection() as conn:
            await conn.execute("DELETE FROM geo_rounds WHERE message_id IS NULL AND closed = 0"
                               + (" AND id = ?" if round_id is not None else ""),
                               (round_id,) if round_id is not None else ())
            await conn.commit()

    # --- Guessing ---

    async def guess(self, round_id: int, user_id: int, text: str) -> Tuple[str, object]:
        """('ok', Place), ('unknown', [suggestions]) or ('closed', None). A later guess replaces the earlier one."""
        place = await asyncio.to_thread(self.gazetteer.resolve, text)
        if place is None:
            return "unknown", await asyncio.to_thread(self.gazetteer.suggest, text)
        round_ = await self.get(round_id)
        if round_ is None or round_.closed or (round_.ends_at and round_.ends_at <= self.clock()):
            return "closed", None
        km = distance_km(round_.lat, round_.lon, place.lat, place.lon)
        async with self.db.get_connection() as conn:
            # Only while the round is open, in the same statement: a reveal may be running right now
            cur = await conn.execute(
                "INSERT OR REPLACE INTO geo_guesses (round_id, user_id, label, lat, lon, distance_km, score, guessed_at) "
                "SELECT id, ?, ?, ?, ?, ?, ?, ? FROM geo_rounds WHERE id = ? AND closed = 0",
                (user_id, place.label, place.lat, place.lon, km, score_for(km),
                 self.clock(), round_id))
            await conn.commit()
            return ("ok", place) if cur.rowcount == 1 else ("closed", None)

    async def cave_guess(self, round_id: int, names: List[str], line: str = "") -> bool:
        """Lock in Cave's own guess: the first of `names` the gazetteer knows. False if none, or it's too late."""
        for name in names:
            status, _ = await self.guess(round_id, CAVE_ID, name)
            if status == "ok":
                self._cave_lines[round_id] = line
                return True
            if status == "closed":
                return False
        return False

    # --- Reveal ---

    async def close(self, round_id: int) -> Optional[Result]:
        """End the round and pay the winner; None if it was already closed (so only one caller announces it)."""
        async with self.db.get_connection() as conn:
            cur = await conn.execute("UPDATE geo_rounds SET closed = 1 WHERE id = ? AND closed = 0", (round_id,))
            await conn.commit()
            if cur.rowcount != 1:
                return None
        return await self._settle(round_id)

    async def unrevealed(self) -> List[Result]:
        """Rounds that ended but whose reveal never went out (the bot restarted in between)."""
        rows = await self._rounds("closed = 1 AND revealed = 0 AND ends_at > ?", (self.clock() - REVEAL_MAX_AGE,))
        return [await self._settle(r.id) for r in rows]

    async def mark_revealed(self, round_id: int):
        async with self.db.get_connection() as conn:
            await conn.execute("UPDATE geo_rounds SET revealed = 1 WHERE id = ?", (round_id,))
            await conn.commit()

    async def _settle(self, round_id: int) -> Result:
        """The ranking, with the winner paid. Safe to repeat: an award key only ever pays once."""
        async with self.db.get_connection() as conn:
            async with conn.execute("SELECT user_id, label, lat, lon, distance_km, score FROM geo_guesses "
                                    "WHERE round_id = ? ORDER BY distance_km, user_id = ?, guessed_at",
                                    (round_id, CAVE_ID)) as rows:   # a tie goes to the human
                guesses = [Guess(*row) for row in await rows.fetchall()]
        result = Result(await self.get(round_id), guesses, cave_line=self._cave_lines.pop(round_id, ""))
        try:
            await self._pay(result)
        except Exception:   # points must never cost the players their reveal
            logger.exception("Couldn't pay the geoguess winner")
        return result

    async def _pay(self, result: Result):
        guesses = result.players   # Cave plays for glory only: he's never paid and never counts as the opponent
        # A win needs an opponent, and pays once a day: otherwise solo rounds would print points
        guild_id = result.round.guild_id
        if guild_id and len(guesses) >= 2 and await self.points.is_enabled(guild_id):
            winner = guesses[0].user_id
            paid, earned = await self.points.award(guild_id, winner, WIN_POINTS, "geoguess",
                                                   f"geoguess:{guild_id}:{self.points.local_date()}:{winner}")
            if paid:
                result.paid, result.achievements = winner, tuple(earned)
