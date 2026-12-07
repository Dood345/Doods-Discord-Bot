"""A posted picture gets a one-line caption; the full prompt sits behind a private button."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from utils.dialogue_manager import DialogueManager
from utils.image_prompt import PromptButton, post_image

LONG = "A massive mountain of plastic " * 20
ENHANCED = "A wide shot of a glossy laboratory with neon tubes. " * 10


async def test_the_channel_gets_a_short_caption_and_the_button_shows_the_rest_privately(temp_db):
    bot = SimpleNamespace(db=temp_db, dialogue=DialogueManager())
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=77)))

    await post_image(bot, channel, b"PNG", LONG, ENHANCED)
    caption, kwargs = channel.send.await_args.args[0], channel.send.await_args.kwargs
    assert len(caption) < 140 and "Enhanced" not in caption and "\n" not in caption
    assert kwargs["file"].filename == "generated.png" and kwargs["allowed_mentions"].everyone is False
    assert [item.custom_id for item in kwargs["view"].children] == ["imgprompt", "botdel"]
    assert kwargs["view"].timeout is None                          # survives restarts

    click = SimpleNamespace(client=bot, message=SimpleNamespace(id=77),
                            response=SimpleNamespace(send_message=AsyncMock()))
    await PromptButton().callback(click)
    shown, how = click.response.send_message.await_args.args[0], click.response.send_message.await_args.kwargs
    assert how["ephemeral"] is True and "A wide shot of a glossy laboratory" in shown and len(shown) <= 2000

    click.message = SimpleNamespace(id=78)                         # a picture from before the button existed
    await PromptButton().callback(click)
    assert "any more" in click.response.send_message.await_args.args[0]


async def test_a_model_note_is_kept_and_a_bot_without_a_database_still_posts():
    bot = SimpleNamespace(dialogue=DialogueManager())
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=1)))
    await post_image(bot, channel, b"PNG", "a cat", "", note="\n-# 🧪 FLUX")
    assert channel.send.await_args.args[0].endswith("-# 🧪 FLUX")
