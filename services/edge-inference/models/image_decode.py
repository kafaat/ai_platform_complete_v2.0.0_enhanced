# SAHOOL v9 — models/image_decode.py
"""فكّ صور الإدخال بسقف بكسلات قبل فكّ البيانات.

Pillow يقرأ الأبعاد من الترويسة عند ``Image.open`` ولا يفكّ البكسلات إلّا عند
``load``/``convert``. ملفّ PNG من ~٥٠٠ ك.ب يمكن أن يُعلن 13000×13000 فيُفكّ إلى ~١٫٣ غ.ب
على جهاز حافة. لذا نرفض ``width × height`` فوق السقف قبل أيّ فكّ، ونحوّل
``DecompressionBombWarning`` (التي يكتفي Pillow افتراضيّاً بالتحذير منها) إلى رفض.
"""

from __future__ import annotations

import io
import os
import warnings

from models.errors import ImageTooLarge, ImageWithoutContent
from PIL import Image

from shared.security.scout_photo import MAX_PHOTO_PIXELS

MAX_IMAGE_PIXELS_ENV = "EDGE_MAX_IMAGE_PIXELS"
DEFAULT_MAX_IMAGE_PIXELS = MAX_PHOTO_PIXELS  # ما لا يُحفَظ دليلاً لا يُشخَّص منه


# A frame whose every channel spans no more than this (of 255) shows one colour: a
# black or burnt-out frame. A technical floor, far below any photo of a plant. It does not judge
# blur, exposure or a covered lens that still lets light in: those need measured images.
ONE_COLOUR_SPAN = 8

# EXIF orientation -> what brings the pixels upright, as every viewer shows them.
_ORIENTATION_TAG = 0x0112
_UPRIGHT = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
# What stands behind a transparent pixel. Its stored colour is arbitrary and nobody saw it.
TRANSPARENT_AS = (255, 255, 255)


def _as_seen(image: Image.Image) -> Image.Image:
    """The picture a person sees, in RGB: upright, and with nothing hidden under transparency."""
    if image.mode.startswith(("I", "F")):  # 16 bits and more: convert("RGB") clips it to white
        raise ValueError(f"unsupported_pixel_depth:{image.mode}")
    image.load()  # Pillow turns a TIFF itself here and drops the tag: read before, it turns twice
    try:
        turn = _UPRIGHT.get(image.getexif().get(_ORIENTATION_TAG))
    except Exception:  # noqa: BLE001 - a damaged EXIF block is no reason to refuse the photo
        turn = None
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        rgba = image.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, TRANSPARENT_AS)
        rgb.paste(rgba, mask=rgba.getchannel("A"))
    else:
        rgb = image.convert("RGB")
    return rgb if turn is None else rgb.transpose(turn)


def max_image_pixels() -> int:
    """السقف من البيئة؛ قيمة غير صالحة أو غير موجبة ⇒ الافتراضيّ (لا سقف مفتوح)."""
    raw = os.getenv(MAX_IMAGE_PIXELS_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_IMAGE_PIXELS
    except ValueError:
        return DEFAULT_MAX_IMAGE_PIXELS
    return value if value > 0 else DEFAULT_MAX_IMAGE_PIXELS


def decode_rgb(image_bytes: bytes) -> Image.Image:
    """صورة RGB مفكوكة. ترفع ImageTooLarge قبل فكّ صورة فوق السقف، وImageWithoutContent للون واحد."""
    limit = max_image_pixels()
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            image = Image.open(io.BytesIO(image_bytes))
            width, height = image.size
            if width * height > limit:
                raise ImageTooLarge(f"image_too_large:{width}x{height}>{limit}px")
            rgb = _as_seen(image)
        except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
            raise ImageTooLarge("image_decompression_bomb") from exc
    if all(high - low <= ONE_COLOUR_SPAN for low, high in rgb.getextrema()):
        raise ImageWithoutContent("image_shows_one_colour")
    return rgb
