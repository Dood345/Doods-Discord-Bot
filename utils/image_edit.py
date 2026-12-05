"""Input side of image editing: pick the picture off a Discord message and make it safe to hand to ComfyUI."""

import io
from typing import Optional

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_BYTES = 12 * 1024 * 1024      # what we're willing to download
MAX_PIXELS = 40_000_000           # decoded size cap (a small file can decode to something huge)
MIN_SIDE = 128
MAX_RATIO = 3.0                   # long side / short side; the model does badly on extreme strips
TARGET_PIXELS = 1024 * 1024       # the edit model works at ~1 MP
FORMATS = {"PNG", "JPEG", "WEBP", "GIF", "BMP", "MPO"}
CONTENT_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp")
EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")


class EditInputError(ValueError):
    """The attached picture can't be used; `reason` is a dialogue key suffix (image_edit_<reason>)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def is_image_attachment(attachment) -> bool:
    kind = (getattr(attachment, "content_type", None) or "").split(";")[0].strip().lower()
    if kind:
        return kind in CONTENT_TYPES
    return (getattr(attachment, "filename", "") or "").lower().endswith(EXTENSIONS)


def image_attachment(message) -> Optional[object]:
    """The first image attached to a message, or None."""
    return next((a for a in getattr(message, "attachments", None) or [] if is_image_attachment(a)), None)


async def find_image(message) -> Optional[object]:
    """The image a request is about: one attached to the message itself, else one on the message it replies to."""
    if found := image_attachment(message):
        return found
    ref = getattr(message, "reference", None)
    if not (ref and ref.message_id):
        return None
    replied = ref.resolved if getattr(ref.resolved, "attachments", None) is not None else None
    if replied is None:
        try:
            replied = await message.channel.fetch_message(ref.message_id)
        except Exception:
            return None  # deleted or inaccessible
    return image_attachment(replied)


async def read_attachment(attachment) -> bytes:
    """Download an attachment from Discord's CDN (never a user-supplied URL), refusing oversized files first."""
    if (getattr(attachment, "size", 0) or 0) > MAX_BYTES:
        raise EditInputError("too_big")
    try:
        data = await attachment.read()
    except Exception as e:
        raise EditInputError("unreadable") from e
    if len(data) > MAX_BYTES:
        raise EditInputError("too_big")
    return data


def prepare_edit_image(data: bytes) -> bytes:
    """Validate and normalise an uploaded picture: PNG bytes, upright, RGB, at most ~1 MP, sides multiples of 16.

    Re-encoding drops EXIF (location, device) and anything else riding along in the file.
    Raises EditInputError('unreadable' | 'too_big' | 'too_small' | 'shape').
    """
    try:
        img = Image.open(io.BytesIO(data))
        if img.format not in FORMATS:
            raise EditInputError("unreadable")
        if img.width * img.height > MAX_PIXELS:
            raise EditInputError("too_big")
        img.seek(0)                                   # animated files: the first frame
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):           # flatten transparency onto white
            rgba = img.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (255, 255, 255))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            img = flat
        else:
            img = img.convert("RGB")
    except EditInputError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise EditInputError("unreadable") from e

    w, h = img.size
    if min(w, h) < MIN_SIDE:
        raise EditInputError("too_small")
    if max(w, h) / min(w, h) > MAX_RATIO:
        raise EditInputError("shape")
    scale = min(1.0, (TARGET_PIXELS / (w * h)) ** 0.5)
    new_w, new_h = (max(MIN_SIDE, round(w * scale / 16) * 16), max(MIN_SIDE, round(h * scale / 16) * 16))
    if (new_w, new_h) != (w, h):
        img = img.resize((new_w, new_h), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def edit_outcome_text(dialogue, result, instruction: str) -> str:
    """What to tell the user about an ImageService.edit result (shared by /edit and Cave's edit_image tool)."""
    if result.status == "ok":
        return dialogue.get("system", "image_edit_success", instruction=instruction[:300])
    key = {"refused": "image_edit_refused", "unchecked": "image_edit_unchecked",
           "bad_image": f"image_edit_{result.reason}"}.get(result.status, f"image_{result.status}")
    return dialogue.get("system", key)
