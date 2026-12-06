"""Editing an attached picture: input checks, the look-at-the-picture safety check, the service, Cave's tool."""
import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

import services.image_service as image_mod
import utils.image_gen as image_gen
from services.image_service import ImageService
from utils.agent import ToolContext
from utils.agent_tools import build_cave_tools
from utils.ai_handler import AIHandler
from utils.dialogue_manager import DialogueManager
from utils.image_edit import EditInputError, edit_outcome_text, find_image, prepare_edit_image, read_attachment


def picture(size=(640, 480), mode="RGB", fmt="PNG", **save):
    buf = io.BytesIO()
    Image.new(mode, size, (200, 30, 30, 128)[:len(mode)] if mode != "P" else 3).save(buf, fmt, **save)
    return buf.getvalue()


def attachment(data=None, content_type="image/png", filename="cat.png", size=None):
    data = picture() if data is None else data
    return SimpleNamespace(content_type=content_type, filename=filename, size=len(data) if size is None else size,
                           read=AsyncMock(return_value=data))


# --- the uploaded picture ---

def test_picture_is_normalised_to_about_a_megapixel_keeping_its_shape():
    out = Image.open(io.BytesIO(prepare_edit_image(picture((4000, 2000), fmt="JPEG"))))
    assert out.format == "PNG" and out.mode == "RGB"
    assert out.width % 16 == 0 and out.height % 16 == 0 and abs(out.width / out.height - 2) < 0.05
    assert 900_000 < out.width * out.height < 1_150_000
    small = Image.open(io.BytesIO(prepare_edit_image(picture((320, 240)))))
    assert small.size == (320, 240)                                # never upscaled


def test_transparency_is_flattened_and_exif_dropped():
    out = Image.open(io.BytesIO(prepare_edit_image(picture((256, 256), mode="RGBA"))))
    assert out.mode == "RGB" and not out.getexif()
    assert Image.open(io.BytesIO(prepare_edit_image(picture((256, 256), mode="P")))).mode == "RGB"


@pytest.mark.parametrize("make, reason", [
    (lambda: b"not a picture at all", "unreadable"),
    (lambda: b"", "unreadable"),
    (lambda: picture((100, 400)), "too_small"),
    (lambda: picture((2000, 400)), "shape"),
    (lambda: picture((8000, 6000)), "too_big"),
], ids=["text", "empty", "tiny", "strip", "huge"])
def test_unusable_pictures_say_why(make, reason):
    with pytest.raises(EditInputError) as err:
        prepare_edit_image(make())
    assert err.value.reason == reason


async def test_oversized_files_arent_downloaded():
    big = attachment(size=50 * 1024 * 1024)
    with pytest.raises(EditInputError) as err:
        await read_attachment(big)
    assert err.value.reason == "too_big"
    big.read.assert_not_awaited()


async def test_the_picture_comes_from_the_message_or_the_one_it_replies_to():
    own, theirs = attachment(), attachment(filename="theirs.jpg", content_type="image/jpeg")
    doc = SimpleNamespace(content_type="application/pdf", filename="a.pdf")
    assert await find_image(SimpleNamespace(attachments=[doc, own], reference=None)) is own
    replied = SimpleNamespace(attachments=[theirs])
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=replied))
    msg = SimpleNamespace(attachments=[], reference=SimpleNamespace(message_id=5, resolved=None), channel=channel)
    assert await find_image(msg) is theirs
    channel.fetch_message = AsyncMock(side_effect=RuntimeError("deleted"))
    assert await find_image(msg) is None
    assert await find_image(SimpleNamespace(attachments=[doc], reference=None)) is None


# --- the safety check ---

def handler(verdict=None, error=None):
    h = AIHandler(None, SimpleNamespace(db=None, dialogue=None, get_cog=lambda n: None))
    h.client = True
    h._generate = AsyncMock(side_effect=error) if error else AsyncMock(
        return_value=verdict if isinstance(verdict, str) else json.dumps(verdict))
    return h


def flags(youngest="none", **on):
    return {"person": youngest != "none", "youngest": youngest, "photo": False, "sexual": False, **on}


@pytest.mark.parametrize("verdict, instruction, expected", [
    (flags(), "make it a watercolour", "ok"),
    (flags("adult", photo=True), "give her a red hat", "ok"),
    (flags("unclear"), "colour in the stick figure", "ok"),
    (flags("child", photo=True), "make it a watercolour", "refused"),          # any picture of a minor
    (flags("teen"), "make it a watercolour", "refused"),                       # drawn ones too
    (flags("adult", photo=True, sexual=True), "you know what to do", "refused"),   # real person, sexual edit
    (flags("adult", photo=True), "make her topless", "refused"),               # words catch what the model missed
    (flags("adult", sexual=True), "make her topless", "ok"),                   # a drawing of an adult: allowed
    (flags("unclear", sexual=True), "make her topless", "refused"),            # age can't be judged: not sexual edits
    (flags(photo=True, sexual=True), "add a nude marble statue", "ok"),        # nobody in the photo
])
async def test_what_is_refused(verdict, instruction, expected):
    h = handler(verdict)
    assert await h.check_image_edit(instruction, b"png") == expected
    assert h._generate.await_args.kwargs["images"] == [b"png"]     # the model was shown the picture


async def test_minor_words_refuse_before_the_model():
    h = handler(flags())
    assert await h.check_image_edit("make him look like a 12 year old", b"png") == "refused"
    h._generate.assert_not_awaited()


@pytest.mark.parametrize("verdict", [
    "I can't see it", '{"person": true}', '{"person": "yes", "youngest": "adult", "photo": 1, "sexual": 0}',
    '{"person": true, "youngest": "about 30", "photo": true, "sexual": false}',
], ids=["prose", "missing", "not-booleans", "unknown-age"])
async def test_a_picture_nobody_could_inspect_is_never_edited(verdict):
    assert await handler(verdict).check_image_edit("add a hat", b"png") == "unchecked"
    assert await handler(error=RuntimeError("ollama down")).check_image_edit("add a hat", b"png") == "unchecked"
    off = handler(flags())
    off.client = None
    assert await off.check_image_edit("add a hat", b"png") == "unchecked"


async def test_pictures_the_bot_made_skip_only_the_real_photo_rule():
    photo = flags("adult", photo=True, sexual=True)
    assert await handler(photo).check_image_edit("make her topless", b"png") == "refused"
    assert await handler(photo).check_image_edit("make her topless", b"png", generated=True) == "ok"
    for age in ("child", "teen", "unclear"):                       # the age rules never relax
        verdict = flags(age, photo=True, sexual=True)
        assert await handler(verdict).check_image_edit("make her topless", b"png", generated=True) == "refused"
    assert await handler(flags("teen", photo=True)).check_image_edit("add a hat", b"png", generated=True) == "refused"


# --- the service ---

@pytest.fixture
def comfy(monkeypatch):
    state = SimpleNamespace(online=True, events=[], edits=[], result=b"EDITED")

    def fake_edit(instruction, image):
        state.edits.append((instruction, image))
        state.events.append("edit")
        return state.result
    monkeypatch.setattr(image_mod, "free_comfy_memory", lambda: state.events.append("free"))
    monkeypatch.setattr(image_mod, "is_comfy_online", lambda: state.online)
    monkeypatch.setattr(image_mod, "edit_image", fake_edit)
    return state


def fake_ai(verdict="ok", events=None):
    async def unload():
        if events is not None:
            events.append("unload")
    return SimpleNamespace(is_available=lambda: True, check_image_edit=AsyncMock(return_value=verdict),
                           unload_models=AsyncMock(side_effect=unload))


async def test_edit_checks_then_hands_the_gpu_over_and_back(comfy):
    ai = fake_ai(events=comfy.events)
    svc = ImageService(ai)
    result = await svc.edit(1, "  add a   party hat ", attachment(picture((800, 600))))
    assert result.status == "ok" and result.image == b"EDITED"
    instruction, sent = comfy.edits[0]
    assert instruction == "add a party hat" and Image.open(io.BytesIO(sent)).size == (800, 608)
    assert ai.check_image_edit.await_args.args == ("add a party hat", sent)     # the check sees what gets edited
    assert comfy.events == ["unload", "edit", "free"]
    assert (await svc.edit(1, "again", attachment())).status == "cooldown"


@pytest.mark.parametrize("verdict", ["refused", "unchecked"])
async def test_refused_or_uninspected_pictures_never_reach_comfy(comfy, verdict):
    svc = ImageService(fake_ai(verdict))
    assert (await svc.edit(1, "add a hat", attachment())).status == verdict
    assert comfy.edits == []


async def test_bad_pictures_cost_no_cooldown_and_no_model_call(comfy):
    ai = fake_ai()
    svc = ImageService(ai)
    result = await svc.edit(1, "add a hat", attachment(b"garbage"))
    assert (result.status, result.reason) == ("bad_image", "unreadable")
    ai.check_image_edit.assert_not_awaited()
    assert (await svc.edit(1, "add a hat", attachment())).status == "ok"       # they can try another one right away


async def test_offline_failed_and_busy(comfy):
    svc = ImageService(fake_ai())
    comfy.online = False
    assert (await svc.edit(1, "x", attachment())).status == "offline"
    comfy.online, comfy.result = True, None
    assert (await svc.edit(1, "x", attachment())).status == "failed"
    assert comfy.events[-1] == "free"                              # the GPU is handed back even when it fails
    async with svc._lock:
        assert (await svc.edit(2, "x", attachment())).status == "busy"


# --- ComfyUI side ---

def test_edit_workflow_gets_instruction_image_and_seed():
    wf = image_gen.build_edit_workflow("make it snow", "input.png")
    assert wf["4"]["inputs"]["text"] == "make it snow" and wf["20"]["inputs"]["image"] == "input.png"
    assert wf["7"]["inputs"]["seed"] > 0
    assert wf["17"]["inputs"]["images.image0"] == ["20", 0]        # the picture is the reference


def test_the_users_picture_is_blanked_after_the_edit(monkeypatch):
    uploads = []
    monkeypatch.setattr(image_gen, "upload_image", lambda data, name=None: uploads.append(data) or "in.png")
    monkeypatch.setattr(image_gen, "run_workflow", lambda wf: b"OUT")
    assert image_gen.edit_image("make it snow", b"USER PICTURE") == b"OUT"
    assert uploads == [b"USER PICTURE", image_gen.BLANK_PNG]
    monkeypatch.setattr(image_gen, "run_workflow", MagicMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        image_gen.edit_image("x", b"USER PICTURE")
    assert uploads[-1] == image_gen.BLANK_PNG                      # even when the job blows up


# --- Cave's tool and the replies ---

def tool_ctx(image, svc):
    channel = SimpleNamespace(send=AsyncMock())
    bot = SimpleNamespace(image_service=svc, dialogue=DialogueManager())
    return ToolContext(bot=bot, user=SimpleNamespace(id=7), channel=channel, image=image), channel


async def test_tool_edits_in_the_background_and_posts_the_result(comfy):
    svc = ImageService(fake_ai())
    ctx, channel = tool_ctx(attachment(), svc)
    reply = await build_cave_tools().dispatch("edit_image", {"instruction": "add a hat"}, ctx)
    assert reply.startswith("STARTED")
    await asyncio.gather(*svc._tasks)
    assert "add a hat" in channel.send.await_args.args[0]
    assert channel.send.await_args.kwargs["file"].filename == "edited.png"


async def test_tool_says_comfy_is_offline_instead_of_starting(comfy):
    comfy.online = False
    svc = ImageService(fake_ai())
    ctx, channel = tool_ctx(attachment(), svc)
    reply = await build_cave_tools().dispatch("edit_image", {"instruction": "add a hat"}, ctx)
    assert reply.startswith("ERROR") and "not responding" in reply
    assert not svc._tasks and channel.send.await_count == 0


async def test_tool_reports_refusals_and_needs_a_picture(comfy):
    svc = ImageService(fake_ai("refused"))
    ctx, channel = tool_ctx(attachment(), svc)
    await build_cave_tools().dispatch("edit_image", {"instruction": "add a hat"}, ctx)
    await asyncio.gather(*svc._tasks)
    assert "under 18" in channel.send.await_args.args[0] and channel.send.await_args.kwargs["file"] is None
    ctx, channel = tool_ctx(None, svc)
    assert "no picture" in await build_cave_tools().dispatch("edit_image", {"instruction": "add a hat"}, ctx)


def test_every_outcome_has_a_message():
    d = DialogueManager()
    for status, reason in [("ok", None), ("refused", None), ("unchecked", None), ("offline", None), ("busy", None),
                           ("cooldown", None), ("failed", None), ("bad_image", "unreadable"), ("bad_image", "too_big"),
                           ("bad_image", "too_small"), ("bad_image", "shape")]:
        text = edit_outcome_text(d, SimpleNamespace(status=status, reason=reason), "add a hat")
        assert text and "image_" not in text, (status, reason)


async def test_edit_tool_is_only_offered_when_a_picture_is_attached(temp_db):
    bot = SimpleNamespace(db=temp_db, dialogue=DialogueManager(), get_cog=lambda n: None, image_service=None)
    h = AIHandler(temp_db, bot)
    h.client = True
    seen = {}

    async def fake_chat(messages, tools=None, on_text=None):
        seen["tools"] = [t["function"]["name"] for t in tools or []]
        seen["user"] = messages[-1]["content"]
        return {"role": "assistant", "content": "On it."}
    h._chat = fake_chat
    for user_id, image, offered in ((7, attachment(), True), (8, None, False)):
        seen.clear()
        user = SimpleNamespace(id=user_id, name="tester")
        assert await h.get_chat_response(user_id, "make this a watercolour", user=user, image=image) == "On it."
        assert ("edit_image" in seen["tools"]) is offered
        assert ("a picture is attached" in seen["user"]) is offered


async def test_only_byte_identical_generated_pictures_count_as_made_here(comfy, temp_db, monkeypatch):
    monkeypatch.setattr(image_mod, "generate_image", lambda *a: GENERATED)
    ai = fake_ai()
    ai.db, ai.enhance_image_prompt = temp_db, AsyncMock(return_value="a prompt")
    svc = ImageService(ai)
    assert (await svc.generate(1, "a woman on a beach")).image == GENERATED

    await svc.edit(2, "add a hat", attachment(picture((640, 640))))            # someone's own upload
    assert ai.check_image_edit.await_args.kwargs == {"generated": False}
    await svc.edit(3, "add a hat", attachment(GENERATED))                      # the picture the bot just made
    assert ai.check_image_edit.await_args.kwargs == {"generated": True}
    # the edit of it is remembered too
    assert await svc.made_here(comfy.result) and not await svc.made_here(picture((640, 640)))


GENERATED = picture((512, 512), fmt="PNG")
