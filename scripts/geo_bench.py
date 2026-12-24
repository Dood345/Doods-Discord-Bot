"""How well Cave guesses /geoguess photos, against the REAL model (Ollama on the dev PC).

    python -m uv run python scripts/geo_bench.py <folder>

The folder holds photos and a spots.json: [{"lat", "lon", "place", "country" (ISO code), "photos": [file names]}].
Re-run after changing the model or the prompt in AIHandler.guess_location.
"""

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
os.environ.setdefault("OLLAMA_URL", "http://localhost:11434")

from services.geoguess_service import score_for  # noqa: E402
from utils.ai_handler import AIHandler  # noqa: E402
from utils.gazetteer import Gazetteer, distance_km  # noqa: E402


async def main(args):
    folder = Path(args.folder)
    spots = json.loads((folder / "spots.json").read_text(encoding="utf-8"))
    gazetteer, handler = Gazetteer().load(), AIHandler(None)
    if args.model:
        handler.model_name = args.model
    print(f"model: {handler.model_name}")
    misses, right, seconds = [], 0, []
    for spot in spots:
        start = time.time()
        found = await handler.guess_location([(folder / name).read_bytes() for name in spot["photos"]])
        seconds.append(time.time() - start)
        place = next((p for p in map(gazetteer.resolve, found[0] if found else []) if p), None)
        if place is None:
            print(f"NO GUESS | {spot['place']} | {found}")
            continue
        km = distance_km(spot["lat"], spot["lon"], place.lat, place.lon)
        misses.append(km)
        right += place.country == spot["country"]
        print(f"{'OK  ' if place.country == spot['country'] else 'miss'} {km:6,.0f} km | {spot['place']} | "
              f"{place.label} | {found[1]}")
    if misses:
        print(f"right country {right}/{len(spots)} | median {statistics.median(misses):,.0f} km | "
              f"mean score {sum(map(score_for, misses)) / len(spots):,.0f} | "
              f"{statistics.mean(seconds):.1f} s each, slowest {max(seconds):.1f} s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Score Cave's /geoguess guesses with the real model")
    parser.add_argument("folder")
    parser.add_argument("--model", help="another Ollama model with vision")
    asyncio.run(main(parser.parse_args()))
