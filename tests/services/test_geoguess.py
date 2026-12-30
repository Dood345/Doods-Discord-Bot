"""/geoguess: place names, photo picking, rounds and scoring, the cards and the command. Never touches Mapillary."""

import asyncio
import io
import random
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

import services.geoguess_service as geo
from commands.geoguess import NOT_SET_UP, GeoButton, GeoGuess, GuessModal
from services.geoguess_service import (GeoGuessService, MapillaryClient, PhotoError, Spot, pick_views, prepare_photo,
                                       score_for, usable)
from services.points_service import PointsService
from utils.agent import ToolContext
from utils.agent_tools import build_cave_tools
from utils.ai_handler import AIHandler
from utils.gazetteer import Gazetteer, distance_km, normalize
from utils.geo_map import SIZE, draw_map
from utils.layouts import card_text, geo_result_card

PARIS = (48.8566, 2.3522)


@pytest.fixture(scope="module")
def gazetteer():
    return Gazetteer().load()


def jpeg(size=(1600, 900), exif=None):
    out = io.BytesIO()
    Image.new("RGB", size, (90, 120, 90)).save(out, format="JPEG", **({"exif": exif} if exif else {}))
    return out.getvalue()


def image(id="1", lat=PARIS[0], lon=PARIS[1], **changes):
    return {"id": id, "computed_geometry": {"type": "Point", "coordinates": [lon, lat]}, "captured_at": 1650000000000,
            "quality_score": 0.8, "width": 4000, "height": 3000, "creator": {"username": "mapper"},
            "thumb_1024_url": "https://example.com/1.jpg", "thumb_2048_url": "https://example.com/2.jpg", **changes}


def spot():
    return Spot("123", *PARIS, "mapper", 1650000000000, [b"one", b"two"])


@pytest.fixture
def service(temp_db, gazetteer):
    return GeoGuessService(temp_db, PointsService(temp_db), client=MapillaryClient("token"), gazetteer=gazetteer,
                           rng=random.Random(1))


async def running_round(service, channel=10, ends_in=60):
    round_ = await service.create(1, channel, 42, spot())
    await service.mark_posted(round_.id, 555, time.time() + ends_in)
    return await service.get(round_.id)


# --- Place names ---

@pytest.mark.parametrize("query,label", [
    ("paris", "Paris, France"), ("Paris, Texas", "Paris, TX, USA"), ("paris, tx", "Paris, TX, USA"),
    ("München", "Munich, Germany"), ("NYC", "New York City, NY, USA"), ("new york", "New York City, NY, USA"),
    ("Bombay", "Mumbai, India"), ("USA", "United States"), ("U.S.A.", "United States"), ("the netherlands", None),
    ("Scotland", "Scotland"), ("texas", "Texas, USA"), ("Texas, USA", "Texas, USA"), ("Georgia", "Georgia"),
    ("Victoria", "Victoria, Canada"), ("Saint Louis", "St. Louis, MO, USA"), ("LA", "Los Angeles, CA, USA"),
    ("London, Ontario, Canada", None), ("Portland, ME", "Portland, ME, USA"), ("São Paulo", "São Paulo, Brazil"),
])
def test_names_people_type_resolve(gazetteer, query, label):
    place = gazetteer.resolve(query)
    if label is None:
        assert place is None or place.country in ("NL", "CA")
    else:
        assert place.label == label


@pytest.mark.parametrize("query", ["", "   ", "!!!", "no", "Africa", "asdfghjkl", ",", "x" * 5000])
def test_nonsense_does_not_resolve(gazetteer, query):
    assert gazetteer.resolve(query) is None


def test_typos_get_suggestions_that_resolve(gazetteer):
    labels = gazetteer.suggest("Barcelna")
    assert "Barcelona, Spain" in labels
    assert "Germany" in gazetteer.suggest("Germny")
    assert all(gazetteer.resolve(label) for label in labels)


def test_countries_sit_inside_themselves_even_across_the_date_line(gazetteer):
    for code, name in (("FJ", "Fiji"), ("NZ", "New Zealand"), ("RU", "Russia"), ("FR", "France")):
        place = gazetteer.resolve(name)
        assert place.country == code
        assert min(distance_km(place.lat, place.lon, c.lat, c.lon) for c in gazetteer.by_country[code]) < 700


def test_normalize_and_distance():
    assert normalize("  Saint-Étienne ") == "saint etienne"
    assert distance_km(*PARIS, 51.5074, -0.1278) == pytest.approx(344, abs=3)
    assert distance_km(0, 179.5, 0, -179.5) == pytest.approx(111, abs=1)


# --- Photos ---

def test_only_decent_landscape_photos_are_used():
    assert usable(image()) and usable(image(quality_score=None))
    for bad in (dict(quality_score=0.2), dict(width=800, height=600), dict(width=3000, height=4000),
                dict(captured_at=1300000000000), dict(computed_geometry=None),
                dict(thumb_1024_url=None, thumb_2048_url=None)):
        assert not usable(image(**bad)), bad


def test_extra_views_are_nearby_but_not_the_same_spot():
    images = [image("a"), image("same", lat=PARIS[0] + 0.0001), image("near", lat=PARIS[0] + 0.003),
              image("far", lat=PARIS[0] + 0.2)]
    for seed in range(20):
        views = pick_views(images, random.Random(seed))
        for i, a in enumerate(views):
            for b in views[i + 1:]:
                assert 0.04 <= distance_km(*geo._position(a), *geo._position(b)) <= 1.0
    assert pick_views([image(quality_score=0.1)]) == []


def test_photos_lose_their_gps_tag_and_get_the_mapillary_mark(tmp_path):
    exif = Image.Exif()
    exif.get_ifd(0x8825)[2] = (48.0, 51.0, 24.0)
    exif[0x010E] = "secret place"
    original = jpeg(exif=exif.tobytes())
    assert Image.open(io.BytesIO(original)).getexif()
    no_logo = Image.open(io.BytesIO(prepare_photo(original, logo=tmp_path / "none.png")))
    assert not no_logo.getexif() and no_logo.size == (1600, 900)
    corner = no_logo.crop((1300, 800, 1600, 900))
    assert max(high for _, high in corner.getextrema()) > 200          # the word is drawn there

    Image.new("RGBA", (400, 100), (255, 0, 0, 255)).save(tmp_path / "logo.png")
    stamped = Image.open(io.BytesIO(prepare_photo(original, logo=tmp_path / "logo.png")))
    r, g, _ = stamped.getpixel((1500, 850))
    assert r > 200 and g < 60


def test_the_shipped_logo_is_stamped_undistorted():
    with Image.open(geo.LOGO_FILE) as logo:
        assert logo.size == (720, 240)
    stamped = Image.open(io.BytesIO(prepare_photo(jpeg())))
    assert min(stamped.getpixel((1310, 800))) > 240       # its white plate, in the bottom right corner
    assert max(stamped.getpixel((1000, 800))) < 150       # and nothing beside it


async def test_search_sends_the_token_in_a_header_and_survives_errors(monkeypatch):
    seen, status = [], {"code": 200}

    async def handler(request):
        seen.append(request)
        return web.json_response({"data": [image()]}, status=status["code"])
    app = web.Application()
    app.router.add_get("/images", handler)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(geo, "API_URL", str(server.make_url("/images")))
        client = MapillaryClient("s3cret")
        assert [i["id"] for i in await client.search(session, *PARIS)] == ["1"]
        assert seen[0].headers["Authorization"] == "OAuth s3cret" and "s3cret" not in str(seen[0].url)
        west, south, east, north = map(float, seen[0].query["bbox"].split(","))
        assert west < PARIS[1] < east and south < PARIS[0] < north and (east - west) * (north - south) < 0.01
        status["code"] = 500
        assert await client.search(session, *PARIS) == []
        status["code"] = 401
        with pytest.raises(PhotoError) as error:
            await client.search(session, *PARIS)
        assert "s3cret" not in str(error.value)


async def test_find_spot_keeps_looking_until_a_photo_downloads(service):
    service.client.search = AsyncMock(side_effect=[[], [], []] + [[image("bad")], [image("good")], []])
    service.client.download = AsyncMock(side_effect=[None, b"jpg"])
    found = await service.find_spot()
    assert found.image_id == "good" and found.photos == [b"jpg"] and found.creator == "mapper"
    assert (found.lat, found.lon) == PARIS


async def test_find_spot_gives_up_politely(service):
    service.client.search = AsyncMock(return_value=[])
    with pytest.raises(PhotoError):
        await service.find_spot()
    assert service.client.search.await_count == geo.SEARCHES * geo.PARALLEL


# --- Rounds ---

def test_scores():
    assert score_for(0) == score_for(20) == 5000 > score_for(1000) > score_for(5000) > score_for(15000)


async def test_the_closest_guess_wins_even_from_another_country(service):
    moscow = Spot("9", 55.75, 37.62, "mapper", 1650000000000, [b"one"])
    round_ = await service.create(1, 10, 42, moscow)
    await service.mark_posted(round_.id, 555, time.time() + 60)
    await service.guess(round_.id, 1, "Vladivostok")
    await service.guess(round_.id, 2, "Paris")
    assert [g.user_id for g in (await service.close(round_.id)).guesses] == [2, 1]


async def test_a_points_failure_does_not_cost_the_reveal(service):
    await service.points.set_enabled(1, True)
    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Paris")
    await service.guess(round_.id, 2, "Tokyo")
    service.points.award = AsyncMock(side_effect=RuntimeError("database is locked"))
    result = await service.close(round_.id)
    assert len(result.guesses) == 2 and result.paid is None


async def test_a_round_from_start_to_reveal(service):
    round_ = await running_round(service)
    assert (round_.country, round_.photo_count) == ("FR", 2)
    assert await service.create(1, 10, 43, spot()) is None               # one per channel...
    assert await service.create(1, 11, 43, spot()) is not None           # ...but other channels are free

    status, place = await service.guess(round_.id, 1, "Tokyo")
    assert (status, place.label) == ("ok", "Tokyo, Japan")
    await service.guess(round_.id, 2, "London")
    await service.guess(round_.id, 1, "Lyon")                            # changed their mind
    status, suggestions = await service.guess(round_.id, 3, "Lisbonn")
    assert status == "unknown" and "Lisbon, Portugal" in suggestions

    result = await service.close(round_.id)
    assert [(g.user_id, g.label) for g in result.guesses] == [(2, "London, United Kingdom"), (1, "Lyon, France")]
    assert result.paid is None                                           # Science Points are off here
    assert await service.close(round_.id) is None                        # only one reveal
    assert (await service.guess(round_.id, 4, "Paris"))[0] == "closed"
    assert await service.create(1, 10, 43, spot()) is not None           # the channel is free again


async def test_guesses_after_time_is_up_do_not_count(service):
    round_ = await running_round(service, ends_in=-1)
    assert (await service.guess(round_.id, 1, "Paris"))[0] == "closed"
    assert (await service.guess(999, 1, "Paris"))[0] == "closed"


async def test_wins_pay_once_a_day_and_never_solo(service):
    await service.points.set_enabled(1, True)
    paid = []
    for players in ([7], [7, 8], [7, 8]):
        round_ = await running_round(service)
        for user in players:
            await service.guess(round_.id, user, "Paris" if user == 7 else "Tokyo")
        paid.append((await service.close(round_.id)).paid)
    assert paid == [None, 7, None]
    assert await service.db.get_points(1, 7) == geo.WIN_POINTS


async def test_restart_resumes_posted_rounds_and_drops_the_rest(service):
    posted = await running_round(service)
    await service.create(1, 11, 42, spot())
    await service.discard()
    assert [r.id for r in await service.open_rounds()] == [posted.id]
    assert await service.open_round(11) is None


# --- Map and cards ---

@pytest.mark.parametrize("answer,guesses", [
    (PARIS, []), (PARIS, [PARIS]), ((-17.7, 178.0), [(21.3, -157.8), (35.7, 139.7)]),
    ((70.0, 25.0), [(-54.8, -68.3), (-41.3, 174.8), (1.3, 103.8)]),
])
def test_the_map_renders_wherever_the_points_are(gazetteer, answer, guesses):
    img = Image.open(io.BytesIO(draw_map(gazetteer.cities, answer, guesses)))
    assert img.size == SIZE and img.format == "PNG"


def test_result_card_survives_long_and_hostile_names():
    rows = [("[free nitro](https://evil.example) **x** " * 5, "Some Very Long Place Name, Country " * 4, 12345.6, 10)] * 10
    card = geo_result_card(place="Paris, France", comment="c" * 5000, map_name="map.png", photo_link="https://x/1",
                           creator="[a](b)" * 50, year=2020, rows=rows, more=90, notes=["n" * 900])
    content = card_text(card)
    assert "](https://evil" not in content and "more" in content and len(content) < 4000


# --- Command, button and modal ---

@pytest.fixture
def bot(service):
    channel = SimpleNamespace(send=AsyncMock(), fetch_message=AsyncMock(
        return_value=SimpleNamespace(attachments=["kept"], edit=AsyncMock())))
    members = {1: SimpleNamespace(display_name="Chell"), 2: SimpleNamespace(display_name="Wheatley")}
    return SimpleNamespace(
        geoguess=service, channel=channel, get_channel=lambda _: channel, errors=SimpleNamespace(report=AsyncMock()),
        get_guild=lambda _: SimpleNamespace(get_member=members.get, fetch_member=AsyncMock()),
        wait_until_ready=AsyncMock(), is_ready=lambda: False, add_dynamic_items=MagicMock(), remove_dynamic_items=MagicMock(),
        dialogue=SimpleNamespace(get=lambda *_, fallback, **kw: fallback.format(**kw)),
        image_service=SimpleNamespace(check_available=lambda _: None),
        ai_handler=SimpleNamespace(complete=AsyncMock(return_value=None), guess_location=AsyncMock(return_value=None),
                                   _get_persona_system_prompt=lambda: "Cave"))


def interaction(bot, user_id=42, **perms):
    allowed = {"view_channel": True, "send_messages": True, "attach_files": True, **perms}
    return SimpleNamespace(
        client=bot, user=SimpleNamespace(id=user_id), guild_id=1, channel_id=10, channel=object(),
        app_permissions=discord.Permissions(**allowed), permissions=discord.Permissions.none(),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=555))))


async def test_command_posts_the_photos_without_giving_the_answer_away(bot, service):
    service.find_spot = AsyncMock(return_value=spot())
    cog, i = GeoGuess(bot), interaction(bot)
    await GeoGuess.geoguess.callback(cog, i, 2)
    sent = i.followup.send.call_args.kwargs
    content = card_text(sent["view"])
    assert [f.filename for f in sent["files"]] == ["photo1.jpg", "photo2.jpg"]
    assert "Mapillary" in content and not any(s in content for s in ("123", "Paris", "France", "mapper"))
    round_ = await service.open_round(10)
    assert round_.message_id == 555 and 110 < round_.ends_at - time.time() <= 120 and list(cog._timers) == [round_.id]

    again = interaction(bot)
    await GeoGuess.geoguess.callback(cog, again, 2)
    assert "already a round" in again.followup.send.call_args.args[0]
    await cog.cog_unload()


async def test_command_explains_what_is_missing(bot, service):
    cog = GeoGuess(bot)
    no_perms = interaction(bot, attach_files=False)
    await GeoGuess.geoguess.callback(cog, no_perms, 2)
    assert "attach files" in no_perms.response.send_message.call_args.args[0]
    service.client.token = None
    i = interaction(bot)
    await GeoGuess.geoguess.callback(cog, i, 2)
    assert i.response.send_message.call_args.args[0] == NOT_SET_UP


async def test_a_failed_post_frees_the_channel(bot, service):
    service.find_spot = AsyncMock(return_value=spot())
    i = interaction(bot)
    i.followup.send.side_effect = RuntimeError("discord fell over")
    with pytest.raises(RuntimeError):
        await GeoGuess.geoguess.callback(GeoGuess(bot), i, 2)
    assert await service.open_round(10) is None


async def test_countdown_reveals_once_with_map_and_ranking(bot, service):
    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Lyon")
    await service.guess(round_.id, 2, "Tokyo")
    cog = GeoGuess(bot)
    cog._schedule(round_.id, time.time())
    timer = cog._timers[round_.id]
    await asyncio.wait_for(timer, 20)
    await cog.reveal(round_.id)
    bot.errors.report.assert_not_awaited()
    bot.channel.send.assert_awaited_once()
    sent = bot.channel.send.call_args.kwargs
    content = card_text(sent["view"])
    assert "France" in content and content.index("Chell") < content.index("Tokyo")
    assert "pKey=123" in content and "mapper" in content and sent["file"].filename == "map.png"
    assert sent["allowed_mentions"].everyone is False
    edit = bot.channel.fetch_message.return_value.edit.call_args.kwargs
    assert "attachments" not in edit and "over" in card_text(edit["view"])


async def test_reveal_with_no_guesses_or_a_slow_model(bot, service, monkeypatch):
    monkeypatch.setattr("commands.geoguess.ROAST_SECONDS", 0.01)

    async def slow(_):
        await asyncio.sleep(5)
    bot.ai_handler.complete = slow
    cog = GeoGuess(bot)
    empty = await running_round(service)
    await cog.reveal(empty.id)
    assert "Nobody guessed" in card_text(bot.channel.send.call_args.kwargs["view"])
    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Lyon")
    await cog.reveal(round_.id)
    assert "Chell missed by 393 km" in card_text(bot.channel.send.call_args.kwargs["view"])
    bot.errors.report.assert_not_awaited()


async def test_restart_reveals_overdue_rounds(bot, service):
    round_ = await running_round(service, ends_in=-5)
    cog = GeoGuess(bot)
    await cog.resume_rounds()
    await asyncio.wait_for(cog._timers[round_.id], 20)
    bot.channel.send.assert_awaited_once()


async def test_a_reveal_cut_off_by_a_restart_is_posted_at_the_next_start(bot, service):
    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Lyon")
    bot.channel.send.side_effect = RuntimeError("restarted mid-reveal")
    await GeoGuess(bot).reveal(round_.id)
    bot.channel.send.side_effect = None
    bot.channel.send.reset_mock()
    bot.channel.fetch_message.assert_not_awaited()                       # the photo isn't marked over before the reveal
    await GeoGuess(bot).resume_rounds(reveals=False)                     # a !reload leaves it alone
    bot.channel.send.assert_not_awaited()
    for _ in range(2):                                                   # the second start has nothing left to do
        await GeoGuess(bot).resume_rounds()
    bot.channel.send.assert_awaited_once()
    assert "Chell" in card_text(bot.channel.send.call_args.kwargs["view"])


async def test_reload_keeps_a_round_that_is_being_posted(bot, service):
    round_ = await service.create(1, 10, 42, spot())
    bot.is_ready = lambda: True
    cog = GeoGuess(bot)
    await cog.cog_load()
    await cog._resume
    assert await service.get(round_.id)
    await cog.cog_unload()
    bot.is_ready = lambda: False
    await cog.cog_load()
    assert await service.get(round_.id) is None
    await cog.cog_unload()


async def test_a_nickname_cannot_put_a_link_in_the_reveal(bot, service):
    bot.get_guild = lambda _: SimpleNamespace(get_member=lambda _: SimpleNamespace(display_name="[nitro](https://x.example)"))
    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Lyon")
    await GeoGuess(bot).reveal(round_.id)
    assert "](https://x.example" not in card_text(bot.channel.send.call_args.kwargs["view"])


async def test_guess_button_opens_the_modal_and_the_reply_is_private(bot, service):
    round_ = await running_round(service)
    i = interaction(bot, user_id=1)
    await GeoButton("guess", round_.id).callback(i)
    modal = i.response.send_modal.call_args.args[0]
    assert isinstance(modal, GuessModal)
    modal.answer._value = "Lyon"
    await modal.on_submit(i)
    assert "Lyon, France" in i.followup.send.call_args.args[0] and i.followup.send.call_args.kwargs["ephemeral"]


async def test_only_the_starter_or_a_moderator_can_end_early(bot, service):
    round_ = await running_round(service)
    cog = SimpleNamespace(reveal=AsyncMock())
    bot.get_cog = lambda _: cog
    await GeoButton("end", round_.id).callback(interaction(bot, user_id=7))
    cog.reveal.assert_not_awaited()
    await GeoButton("end", round_.id).callback(interaction(bot, user_id=42))
    moderator = interaction(bot, user_id=7)
    moderator.permissions = discord.Permissions(manage_messages=True)
    await GeoButton("end", round_.id).callback(moderator)
    assert cog.reveal.await_count == 2


# --- Cave plays, and starts rounds from chat ---

async def test_cave_never_costs_a_human_the_points_or_counts_as_an_opponent(bot, service):
    await service.points.set_enabled(1, True)
    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Lyon")
    assert await service.cave_guess(round_.id, ["Atlantis, France", "France"], "Baguettes.")   # falls back to the country
    assert (await service.close(round_.id)).paid is None                                      # one human: no opponent

    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Lyon")
    await service.guess(round_.id, 2, "Tokyo")
    await service.cave_guess(round_.id, ["Paris, France"], "A very large tower. [Subtle](https://x.example).")
    await GeoGuess(bot).reveal(round_.id)
    content = card_text(bot.channel.send.call_args.kwargs["view"])
    assert content.index("Cave Johnson** · Paris") < content.index("Chell** · Lyon")
    assert "I win" in content and "🧪 Chell earns" in content                                  # best human is paid
    assert "Cave's reasoning" not in content                                                   # it held a link
    bot.errors.report.assert_not_awaited()


async def test_caves_reasoning_is_shown_and_he_can_win_alone(bot, service):
    round_ = await running_round(service)
    await service.cave_guess(round_.id, ["Paris, France"], "A very large tower.")
    await GeoGuess(bot).reveal(round_.id)
    content = card_text(bot.channel.send.call_args.kwargs["view"])
    assert "Nobody else guessed" in content and "Cave's reasoning: A very large tower." in content


async def test_a_tie_with_cave_goes_to_the_human(bot, service):
    round_ = await running_round(service)
    await service.cave_guess(round_.id, ["Lyon, France"])          # he usually answers first
    await service.guess(round_.id, 1, "Lyon")
    await GeoGuess(bot).reveal(round_.id)
    content = card_text(bot.channel.send.call_args.kwargs["view"])
    assert content.index("Chell** · Lyon") < content.index("Cave Johnson** · Lyon") and "I win" not in content
    assert "dead heat with Chell" in bot.ai_handler.complete.call_args.args[0]


async def test_ending_early_stops_cave_thinking(bot, service):
    service.find_spot = AsyncMock(return_value=spot())

    async def slow(_):
        await asyncio.sleep(30)
    bot.ai_handler.guess_location = slow
    cog = GeoGuess(bot)
    await GeoGuess.geoguess.callback(cog, interaction(bot), 2)
    round_ = await service.open_round(10)
    thinking = cog._thinking[round_.id]
    await asyncio.sleep(0)
    await cog.reveal(round_.id)
    await asyncio.wait([thinking], timeout=1)
    assert thinking.done() and not cog._thinking
    bot.channel.send.assert_awaited_once()


async def test_caves_comment_gets_his_own_result(bot, service):
    round_ = await running_round(service)
    await service.guess(round_.id, 1, "Paris")
    await service.cave_guess(round_.id, ["Tokyo, Japan"])
    await GeoGuess(bot).reveal(round_.id)
    prompt = bot.ai_handler.complete.call_args.args[0]
    assert "you guessed Tokyo, Japan" in prompt and "Chell beat you" in prompt


async def test_cave_waits_for_a_picture_then_guesses_from_the_photos_only(bot, service, monkeypatch):
    round_ = await running_round(service)
    real_sleep = asyncio.sleep
    monkeypatch.setattr("commands.geoguess.asyncio.sleep", lambda _: real_sleep(0))
    bot.image_service.check_available = MagicMock(side_effect=["busy", None])
    bot.ai_handler.guess_location = AsyncMock(return_value=(["Lyon, France", "France"], "Baguettes."))
    await GeoGuess(bot)._cave_plays(round_.id, [b"one"], round_.ends_at)
    bot.ai_handler.guess_location.assert_awaited_once_with([b"one"])
    result = await service.close(round_.id)
    assert [g.label for g in result.guesses] == ["Lyon, France"] and result.players == []


async def test_cave_sits_out_when_his_brain_is_down_slow_or_broken(bot, service, monkeypatch):
    round_ = await running_round(service)
    cog = GeoGuess(bot)
    monkeypatch.setattr("commands.geoguess.THINK_SECONDS", 0.01)

    async def slow(_):
        await asyncio.sleep(5)
    for brain in (AsyncMock(return_value=None), slow, AsyncMock(side_effect=RuntimeError("boom"))):
        bot.ai_handler.guess_location = brain
        await cog._cave_plays(round_.id, [b"one"], round_.ends_at)
    assert (await service.close(round_.id)).guesses == []
    assert not await service.cave_guess(round_.id, ["Paris"])          # too late


def chat_context(bot, cog, **perms):
    allowed = {"view_channel": True, "send_messages": True, "attach_files": True, **perms}
    channel = SimpleNamespace(id=10, send=AsyncMock(return_value=SimpleNamespace(id=555)),
                              permissions_for=lambda _: discord.Permissions(**allowed))
    bot.get_cog = lambda _: cog
    return ToolContext(bot=bot, user=SimpleNamespace(id=42), guild=SimpleNamespace(id=1, me=None), channel=channel)


async def test_cave_starts_a_round_from_chat(bot, service):
    service.find_spot = AsyncMock(return_value=spot())
    cog = GeoGuess(bot)
    ctx, tools = chat_context(bot, cog), build_cave_tools()
    assert (await tools.dispatch("start_geoguess", {"minutes": 99}, ctx)).startswith("STARTED: a 10-minute")
    assert "already starting" in await tools.dispatch("start_geoguess", {}, ctx)
    await asyncio.gather(*list(cog._jobs))
    round_ = await service.open_round(10)
    assert round_.starter_id == 42 and round_.message_id == 555 and list(cog._timers) == [round_.id]
    assert len(ctx.channel.send.call_args.kwargs["files"]) == 2
    assert "already a round" in await tools.dispatch("start_geoguess", {"minutes": "soon"}, ctx)
    ctx.channel.send.assert_awaited_once()
    await cog.cog_unload()


async def test_a_round_that_cannot_start_from_chat_says_why(bot, service):
    cog = GeoGuess(bot)
    tools = build_cave_tools()
    ctx = chat_context(bot, cog, attach_files=False)
    assert "attach files" in await tools.dispatch("start_geoguess", {}, ctx)
    service.find_spot = AsyncMock(side_effect=PhotoError("no luck"))
    ctx = chat_context(bot, cog)
    assert "STARTED" in await tools.dispatch("start_geoguess", {}, ctx)
    await asyncio.gather(*list(cog._jobs))
    assert "no luck" in ctx.channel.send.call_args.args[0]
    assert not cog._starting and await service.open_round(10) is None
    service.find_spot = AsyncMock(return_value=spot())
    ctx.channel.send = AsyncMock(side_effect=[RuntimeError("upload failed"), None])
    await tools.dispatch("start_geoguess", {}, ctx)
    await asyncio.gather(*list(cog._jobs))
    assert "couldn't post" in ctx.channel.send.call_args.args[0]
    bot.errors.report.assert_awaited_once()
    assert await service.open_round(10) is None
    service.client.token = None
    assert "isn't set up" in await tools.dispatch("start_geoguess", {}, ctx)


# --- In a DM: against Cave, or solo ---

def dm_interaction(bot):
    i = interaction(bot)
    i.guild_id, i.app_permissions = None, discord.Permissions.none()   # DMs have no permissions to check
    return i


@pytest.fixture
def dm_bot(bot, service):
    service.find_spot = AsyncMock(return_value=spot())
    bot.get_guild = MagicMock(side_effect=AssertionError("a DM has no server"))
    bot.get_user = lambda uid: None
    bot.fetch_user = AsyncMock(return_value=SimpleNamespace(display_name="Chell"))
    return bot


async def test_a_dm_round_against_cave(dm_bot, service, monkeypatch):
    thinking = asyncio.Event()

    async def guess_location(_):
        await thinking.wait()
        return ["Tokyo, Japan"], "Neon."
    dm_bot.ai_handler.guess_location = guess_location
    cog, i = GeoGuess(dm_bot), dm_interaction(dm_bot)
    dm_bot.get_cog = lambda _: cog
    await GeoGuess.geoguess.callback(cog, i, 2)
    assert "You against me" in card_text(i.followup.send.call_args.kwargs["view"])
    round_ = await service.open_round(10)
    assert round_.guild_id is None

    modal, answer = GuessModal(round_.id), dm_interaction(dm_bot)
    modal.answer = SimpleNamespace(value="Lyon")
    await modal.on_submit(answer)
    assert "Reveal now" in answer.followup.send.call_args.args[0]

    tap = asyncio.create_task(GeoButton("end", round_.id).callback(dm_interaction(dm_bot)))
    await asyncio.sleep(0.05)
    dm_bot.channel.send.assert_not_awaited()                             # Cave is still looking at the photos
    thinking.set()
    await tap
    content = card_text(dm_bot.channel.send.call_args.kwargs["view"])
    assert "Chell beats me: 393 km off" in content and "Tokyo" in content and "couldn't play" not in content
    assert "The only player: Chell" in dm_bot.ai_handler.complete.call_args.args[0]
    assert not cog._thinking and not cog._sat_out
    await cog.cog_unload()


async def test_a_dm_reveal_says_when_cave_could_not_play(dm_bot, service, monkeypatch):
    monkeypatch.setattr("commands.geoguess.LAST_CHANCE", 0.01)

    async def slow(_):
        await asyncio.sleep(5)
    for brain in (AsyncMock(return_value=None), slow):                   # down, and too slow
        dm_bot.ai_handler.guess_location = brain
        cog = GeoGuess(dm_bot)
        dm_bot.get_cog = lambda _, cog=cog: cog
        await GeoGuess.geoguess.callback(cog, dm_interaction(dm_bot), 2)
        await asyncio.sleep(0.01)
        round_ = await service.open_round(10)
        await GeoButton("end", round_.id).callback(dm_interaction(dm_bot))
        assert "couldn't play" in card_text(dm_bot.channel.send.call_args.kwargs["view"])
        await asyncio.sleep(0)
        assert not cog._sat_out


async def test_a_solo_round_leaves_cave_out(dm_bot, service):
    cog, tools = GeoGuess(dm_bot), build_cave_tools()
    channel = SimpleNamespace(id=10, send=AsyncMock(return_value=SimpleNamespace(id=555)))
    dm_bot.get_cog = lambda _: cog
    ctx = ToolContext(bot=dm_bot, user=SimpleNamespace(id=42), guild=None, channel=channel)
    assert "NOT playing" in await tools.dispatch("start_geoguess", {"cave_plays": "false"}, ctx)
    await asyncio.gather(*list(cog._jobs))
    assert "Solo round" in card_text(channel.send.call_args.kwargs["view"])
    dm_bot.ai_handler.guess_location.assert_not_awaited()
    round_ = await service.open_round(10)
    await service.guess(round_.id, 42, "Lyon")
    await cog.reveal(round_.id)
    content = card_text(dm_bot.channel.send.call_args.kwargs["view"])
    assert "Chell missed by 393 km" in content and "couldn't play" not in content


async def test_guess_location_reads_the_models_answer(temp_db, mocker):
    handler = AIHandler(temp_db)
    handler.client = True
    ask = mocker.patch.object(handler, "_generate", AsyncMock(
        return_value='{"clues": "x", "country": "France", "city": "Lyon", "line": "Bread.\\nEverywhere."}'))
    assert await handler.guess_location([b"one"]) == (["Lyon, France", "France"], "Bread. Everywhere.")
    assert ask.call_args.kwargs["images"] == [b"one"]
    for bad in ('{"city": "", "country": null}', "not json", "[]"):
        ask.return_value = bad
        assert await handler.guess_location([b"one"]) is None
