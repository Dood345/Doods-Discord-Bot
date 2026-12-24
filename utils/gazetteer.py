"""Offline place names for /geoguess: turn "Munich", "NYC", "Paris, Texas" or "Brazil" into coordinates.

Data is GeoNames (CC BY 4.0) through the `geonamescache` package: every country, US state and city of 15,000+
people. Nothing typed by a player leaves the bot. Loading takes about a second, so `load()` runs in a thread.
"""

import difflib
import math
import re
import threading
import unicodedata
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

EARTH_KM = 6371.0
MAX_QUERY = 100

COUNTRY_ALIASES = {
    "usa": "US", "us": "US", "u s a": "US", "u s": "US", "america": "US", "united states of america": "US",
    "uk": "GB", "u k": "GB", "great britain": "GB", "britain": "GB", "holland": "NL", "the netherlands": "NL",
    "czech republic": "CZ", "czechia": "CZ", "turkey": "TR", "turkiye": "TR", "uae": "AE", "ivory coast": "CI",
    "burma": "MM", "swaziland": "SZ", "macedonia": "MK", "korea": "KR", "drc": "CD", "dr congo": "CD",
    "east timor": "TL", "cape verde": "CV", "bosnia": "BA", "the philippines": "PH", "the gambia": "GM",
}
# Names GeoNames also lists as an alias of a bigger place (Victoria is an old name of Hong Kong)
PREFERRED = {"victoria": "victoria, canada", "saint louis": "st louis, missouri"}
# Far too vague to pin, and otherwise an alias of some small town
TOO_VAGUE = {"africa", "europe", "asia", "north america", "south america", "antarctica", "oceania", "earth", "world"}
SHORT_ALIASES = {"la", "sf", "dc"}      # any other one- or two-letter alias is noise ("no" is Ho, Ghana)
# Not countries in GeoNames, but obvious things to type: (label, latitude, longitude)
UK_NATIONS = {
    "england": ("England", 52.5, -1.5), "scotland": ("Scotland", 56.2, -3.9),
    "wales": ("Wales", 52.1, -3.6), "northern ireland": ("Northern Ireland", 54.6, -6.6),
}


@dataclass(frozen=True)
class Place:
    label: str
    lat: float
    lon: float
    country: str        # ISO code
    population: int = 0


def normalize(value: str) -> str:
    """Lower case, no accents or punctuation: 'São Paulo' -> 'sao paulo'."""
    value = unicodedata.normalize("NFKD", str(value))
    value = "".join(c for c in value if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^\w\s]|_", " ", value).split())


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat, dlon = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(a)))


def _centre(places: Sequence[Place]) -> tuple:
    """Population-weighted middle, averaged on the sphere so it also works across the date line."""
    x = y = z = 0.0
    for p in places:
        lat, lon, weight = math.radians(p.lat), math.radians(p.lon), max(1, p.population)
        x += weight * math.cos(lat) * math.cos(lon)
        y += weight * math.cos(lat) * math.sin(lon)
        z += weight * math.sin(lat)
    return math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))


class Gazetteer:
    def __init__(self):
        self._lock = threading.Lock()
        self._loaded = False
        self.cities: List[Place] = []
        self.by_country: Dict[str, List[Place]] = {}
        self.country_names: Dict[str, str] = {}
        self._city_index: Dict[str, List[tuple]] = {}   # normalized name -> [(place, admin code, is main name)]
        self._countries: Dict[str, Place] = {}          # normalized name -> centre of the country
        self._country_codes: Dict[str, str] = {}        # normalized name or code -> ISO code
        self._states: Dict[str, Place] = {}             # normalized US state name -> centre of the state
        self._state_codes: Dict[str, str] = {}          # normalized state name or code -> state code
        self._main_names: List[str] = []

    def load(self) -> "Gazetteer":
        """Blocking (about a second the first time, then free); safe to call from several threads."""
        with self._lock:
            if not self._loaded:
                self._build()
                self._loaded = True
        return self

    def _build(self):
        import geonamescache
        cache = geonamescache.GeonamesCache(min_city_population=15000)
        self.country_names = {code: c["name"] for code, c in cache.get_countries().items()}
        by_state: Dict[str, List[Place]] = {}
        for c in cache.get_cities().values():
            code, admin = c["countrycode"], c["admin1code"]
            where = f"{admin}, USA" if code == "US" else self.country_names.get(code, code)
            place = Place(f"{c['name']}, {where}", c["latitude"], c["longitude"], code, c["population"])
            self.cities.append(place)
            self.by_country.setdefault(code, []).append(place)
            if code == "US":
                by_state.setdefault(admin, []).append(place)
            main = normalize(c["name"])
            for name in {main, *(normalize(a) for a in c["alternatenames"])} - {""}:
                self._city_index.setdefault(name, []).append((place, admin, name == main))
        self._main_names = sorted({normalize(p.label.rsplit(", ", 2 if p.country == "US" else 1)[0])
                                   for p in self.cities})

        for code, name in self.country_names.items():
            self._country_codes[normalize(name)] = code
            self._country_codes.setdefault(code.lower(), code)
        self._country_codes.update(COUNTRY_ALIASES)
        for name, code in self._country_codes.items():
            # A bare two-letter code is only a qualifier ("Paris, FR"): "IN" alone is more likely a typo
            if code in self.by_country and (len(name) > 2 or name in COUNTRY_ALIASES):
                self._countries[name] = Place(self.country_names[code], *_centre(self.by_country[code]), code)
        for code, state in cache.get_us_states().items():
            name = normalize(state["name"])
            self._state_codes[name] = self._state_codes[code.lower()] = code
            if code in by_state:
                self._states[name] = Place(f"{state['name']}, USA", *_centre(by_state[code]), "US")

    def resolve(self, query: str) -> Optional[Place]:
        """The place someone most likely meant, or None. `City, Country` and `City, State` pick a specific one."""
        self.load()
        query = str(query)[:MAX_QUERY]
        name = normalize(query)
        if not name or name in TOO_VAGUE:
            return None
        if name in PREFERRED and "," not in query:
            return self.resolve(PREFERRED[name])
        if "," in query:
            city, qualifier = (normalize(part) for part in query.rsplit(",", 1))
            found = self._qualified(city, qualifier)
            if found:
                return found
        if name in self._countries:
            return self._countries[name]
        if name in UK_NATIONS:
            label, lat, lon = UK_NATIONS[name]
            return Place(label, lat, lon, "GB")
        if name in self._states and name != "new york":   # "New York" means the city
            return self._states[name]
        rows = self._city_index.get(name, [])
        if len(name) <= 2 and name.isascii() and name not in SHORT_ALIASES:
            rows = [r for r in rows if r[2]]
        return self._best(rows)

    def _qualified(self, city: str, qualifier: str) -> Optional[Place]:
        rows = self._city_index.get(city, [])
        state = self._state_codes.get(qualifier)
        # State codes win over country codes: "Portland, ME" and "Los Angeles, CA" are the common cases
        found = self._best([r for r in rows if state and r[0].country == "US" and r[1] == state])
        if found:
            return found
        country = "GB" if qualifier in UK_NATIONS else self._country_codes.get(qualifier)
        if country == "US" and city in self._states and city != "new york":
            return self._states[city]
        return self._best([r for r in rows if country and r[0].country == country])

    @staticmethod
    def _best(rows: Sequence[tuple]) -> Optional[Place]:
        """The biggest city; one whose main name matches counts for more than one known by it as an alias."""
        return max(rows, key=lambda r: r[0].population * (3 if r[2] else 1))[0] if rows else None

    def suggest(self, query: str, limit: int = 3) -> List[str]:
        """Close spellings for a name that didn't resolve (labels that `resolve` accepts)."""
        self.load()
        name = normalize(str(query)[:MAX_QUERY].split(",")[0])
        if len(name) < 3:
            return []
        near = [n for n in [*self._countries, *self._states, *self._main_names]
                if n[0] == name[0] and abs(len(n) - len(name)) <= 3]
        labels = [self.resolve(match).label for match in difflib.get_close_matches(name, near, n=limit, cutoff=0.75)]
        return list(dict.fromkeys(labels))

    def nearest_city(self, lat: float, lon: float) -> Place:
        self.load()
        return min(self.cities, key=lambda p: distance_km(lat, lon, p.lat, p.lon))
