"""The /geoguess reveal map, drawn with Pillow from the gazetteer's own cities (no tile server, no map key).

Every city is a faint dot, which draws the continents like city lights at night. The map is centred on the answer
and zoomed to fit the guesses, so nothing gets cut at the date line.
"""

import io
import math
import unicodedata
from typing import List, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

SIZE = (1200, 675)
SCALE = 2                 # drawn at twice the size, then shrunk, for smooth edges
SEA = (14, 18, 28)
LAND_DOT = (92, 108, 138)
LABEL = (150, 163, 188)
ORANGE = (255, 165, 0)
BLUE = (80, 170, 255)
WHITE = (245, 245, 245)
MIN_SPAN = 12.0           # degrees of longitude: closer than this there are too few dots to recognise anything
MAX_LABELS = 14


def _wrap(lon: float) -> float:
    return (lon + 180.0) % 360.0 - 180.0


def _ascii(value: str) -> str:
    """The built-in font has no accented or non-Latin glyphs."""
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()


def _view(answer: Tuple[float, float], guesses: Sequence[Tuple[float, float]]):
    """(centre x, centre y, degrees of longitude shown), x being the offset from the answer's longitude."""
    xs = [0.0] + [_wrap(lon - answer[1]) for _, lon in guesses]
    ys = [answer[0]] + [lat for lat, _ in guesses]
    aspect = SIZE[0] / SIZE[1]
    span = max((max(xs) - min(xs)) * 1.25, (max(ys) - min(ys)) * 1.35 * aspect, MIN_SPAN)
    span = min(span, 360.0)
    height = span / aspect
    cy = (max(ys) + min(ys)) / 2
    if height < 180:
        cy = max(-90 + height / 2, min(90 - height / 2, cy))
    return (max(xs) + min(xs)) / 2, cy, span


def draw_map(cities: Sequence, answer: Tuple[float, float], guesses: Sequence[Tuple[float, float]]) -> bytes:
    """PNG with the answer (orange) and the guesses (blue, numbered in the order given). Points are (lat, lon);
    `cities` are gazetteer Places."""
    width, height = SIZE[0] * SCALE, SIZE[1] * SCALE
    img = Image.new("RGB", (width, height), SEA)
    draw = ImageDraw.Draw(img)
    cx, cy, span = _view(answer, guesses)
    per_degree = width / span

    def at(lat: float, lon: float) -> Tuple[float, float]:
        x = _wrap(lon - answer[1] - cx) if span > 180 else _wrap(lon - answer[1]) - cx
        return width / 2 + x * per_degree, height / 2 - (lat - cy) * per_degree

    radius = max(1.5, min(6.0, 1.2 + per_degree / 40)) * SCALE / 2
    visible: List[tuple] = []
    for city in cities:
        x, y = at(city.lat, city.lon)
        if 0 <= x < width and 0 <= y < height:
            draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=LAND_DOT)
            visible.append((city.population, x, y, city.label))

    start = at(*answer)
    points = [at(*g) for g in guesses]
    font = ImageFont.load_default(size=17 * SCALE)
    taken = [(x - 30 * SCALE, y - 30 * SCALE, x + 30 * SCALE, y + 30 * SCALE) for x, y in [start, *points]]
    drawn = 0
    for _, x, y, label in sorted(visible, reverse=True)[:400]:
        name = _ascii(label.split(",")[0]).strip()
        if not name or drawn >= MAX_LABELS:
            continue
        box = draw.textbbox((x + 8 * SCALE, y - 10 * SCALE), name, font=font)
        padded = (box[0] - 24 * SCALE, box[1] - 16 * SCALE, box[2] + 24 * SCALE, box[3] + 16 * SCALE)
        if box[2] > width or box[1] < 0 or box[3] > height or any(
                padded[0] < t[2] and padded[2] > t[0] and padded[1] < t[3] and padded[3] > t[1] for t in taken):
            continue
        draw.text((x + 8 * SCALE, y - 10 * SCALE), name, font=font, fill=LABEL)
        taken.append(padded)
        drawn += 1

    for point in points:
        draw.line([start, point], fill=WHITE, width=2 * SCALE)
    number = ImageFont.load_default(size=18 * SCALE)
    for i, (x, y) in reversed(list(enumerate(points, 1))):   # best guess last, so it ends up on top
        r = 15 * SCALE
        draw.ellipse([x - r, y - r, x + r, y + r], fill=BLUE, outline=WHITE, width=2 * SCALE)
        draw.text((x, y), str(i), font=number, fill=SEA, anchor="mm")
    _star(draw, start, 21 * SCALE)

    out = io.BytesIO()
    img.resize(SIZE, Image.LANCZOS).save(out, format="PNG", optimize=True)
    return out.getvalue()


def _star(draw: ImageDraw.ImageDraw, centre: Tuple[float, float], radius: float):
    points = []
    for i in range(10):
        r = radius if i % 2 == 0 else radius * 0.45
        angle = math.radians(-90 + i * 36)
        points.append((centre[0] + r * math.cos(angle), centre[1] + r * math.sin(angle)))
    draw.polygon(points, fill=ORANGE, outline=WHITE, width=SCALE)
