import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Optional

from utils.image_edit import EditInputError, prepare_edit_image, read_attachment
from utils.image_gen import (DEFAULT_MODEL, MODELS, SHAPES, edit_image, free_comfy_memory, generate_image,
                             is_comfy_online)

logger = logging.getLogger(__name__)

USER_COOLDOWN = 60  # seconds between images per user


@dataclass
class ImageResult:
    status: str                      # ok | busy | cooldown | offline | refused | failed | bad_image | unchecked
    image: Optional[bytes] = None
    enhanced_prompt: Optional[str] = None
    reason: Optional[str] = None     # for bad_image: unreadable | too_big | too_small | shape


class ImageService:
    """ComfyUI image generation shared by /imagine and Cave's generate_image tool.

    One image at a time: ComfyUI and Ollama share the GPU, so parallel jobs just thrash it.
    """

    def __init__(self, ai_handler):
        self.ai = ai_handler
        self._lock = asyncio.Lock()
        self._last_by_user = {}
        self._tasks = set()  # strong refs so background jobs aren't garbage-collected

    def check_available(self, user_id: int) -> Optional[str]:
        """'busy' / 'cooldown' if a new job can't start right now, else None."""
        if self._lock.locked():
            return "busy"
        if time.monotonic() - self._last_by_user.get(user_id, -USER_COOLDOWN) < USER_COOLDOWN:
            return "cooldown"
        return None

    async def remember(self, image: Optional[bytes]):
        """Record a picture the bot made itself, so a later edit of it isn't treated as a real person's photo."""
        db = getattr(self.ai, "db", None)
        if db is not None and image:
            try:
                await db.add_generated_image(hashlib.sha256(image).hexdigest())
            except Exception as e:
                logger.warning(f"Couldn't record a generated image: {e!r}")

    async def made_here(self, image: bytes) -> bool:
        db = getattr(self.ai, "db", None)
        try:
            return db is not None and await db.is_generated_image(hashlib.sha256(image).hexdigest())
        except Exception as e:
            logger.warning(f"Couldn't look up a generated image: {e!r}")
            return False

    async def is_online(self) -> bool:
        """Whether ComfyUI answers right now (about a second at most)."""
        return await asyncio.to_thread(is_comfy_online)

    async def generate(self, user_id: int, prompt: str, fail_closed: bool = False, enhance: bool = True,
                       shape: str = "square", model: str = DEFAULT_MODEL) -> ImageResult:
        """enhance=False keeps a fixed template's wording (/portrait, /poster): safety check only."""
        width, height = SHAPES.get(shape, SHAPES["square"])
        model = model if model in MODELS else DEFAULT_MODEL
        blocked = self.check_available(user_id)
        if blocked:
            return ImageResult(blocked)
        async with self._lock:
            self._last_by_user[user_id] = time.monotonic()
            if not await asyncio.to_thread(is_comfy_online):
                return ImageResult("offline")

            enhanced = prompt
            if self.ai is not None and (self.ai.is_available() or fail_closed):
                enhanced = await self.ai.enhance_image_prompt(prompt, fail_closed=fail_closed, enhance=enhance)
            if enhanced == "SAFE_REFUSAL":
                logger.info(f"Image prompt refused for user {user_id}")
                return ImageResult("refused")

            # The GPU (10 GB) can't hold the chat model and the image model at once: hand it over, then back
            if self.ai is not None and self.ai.is_available():
                await self.ai.unload_models()
            try:
                image = await asyncio.to_thread(generate_image, enhanced, width, height, model)
            finally:
                await asyncio.to_thread(free_comfy_memory)
            if not image:
                return ImageResult("failed", enhanced_prompt=enhanced)
            await self.remember(image)
            return ImageResult("ok", image=image, enhanced_prompt=enhanced)

    async def edit(self, user_id: int, instruction: str, attachment) -> ImageResult:
        """Change an attached picture as instructed (same one-job lock and cooldown as generate).

        Extra statuses: 'bad_image' (with `reason`: unreadable/too_big/too_small/shape), 'unchecked' (the
        safety check couldn't look at the picture, so nothing was edited). The instruction goes to the edit
        model as written: it wants a plain instruction, not an enhanced description.
        """
        instruction = " ".join(str(instruction).split())[:500]
        blocked = self.check_available(user_id)
        if blocked:
            return ImageResult(blocked)
        async with self._lock:
            if not await asyncio.to_thread(is_comfy_online):
                return ImageResult("offline")
            try:
                original = await read_attachment(attachment)
                image = await asyncio.to_thread(prepare_edit_image, original)
            except EditInputError as e:
                return ImageResult("bad_image", reason=e.reason)   # no cooldown: they can try another picture

            ours = await self.made_here(original)   # byte-identical to something generated here: no real person
            verdict = (await self.ai.check_image_edit(instruction, image, generated=ours)
                       if self.ai is not None else "unchecked")
            if verdict != "ok":
                logger.info(f"Image edit {verdict} for user {user_id}")
                return ImageResult(verdict)

            self._last_by_user[user_id] = time.monotonic()
            await self.ai.unload_models()   # the check just loaded the chat model; the image model needs the GPU
            try:
                edited = await asyncio.to_thread(edit_image, instruction, image)
            finally:
                await asyncio.to_thread(free_comfy_memory)
            if not edited:
                return ImageResult("failed", enhanced_prompt=instruction)
            if ours:
                await self.remember(edited)   # an edit of a generated picture is still not a real photo
            return ImageResult("ok", image=edited, enhanced_prompt=instruction)

    def run_in_background(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task
