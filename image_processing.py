"""Validate and optimize uploaded artwork images for web delivery."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_DIMENSION = 2400
WEBP_QUALITY = 82

_FORMATS = {
    ".jpg": ("JPEG", "image/jpeg"),
    ".jpeg": ("JPEG", "image/jpeg"),
    ".png": ("PNG", "image/png"),
    ".webp": ("WEBP", "image/webp"),
    ".gif": ("GIF", "image/gif"),
}


class ImageProcessingError(ValueError):
    """The upload is not a supported, safely processable image."""


def optimize_image(filename: str, content: bytes) -> tuple[bytes, str, str]:
    """Return (optimized bytes, extension, MIME type) for an uploaded image.

    JPEG, PNG, and WebP files are normalized to WebP, EXIF orientation is
    applied, and very large dimensions are reduced without enlarging smaller
    images. GIF files are validated but kept as GIF so animations are not lost.
    """
    extension = Path(filename).suffix.lower()
    expected = _FORMATS.get(extension)
    if expected is None:
        raise ImageProcessingError("usa JPG, PNG, WEBP o GIF")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(content)) as image:
                if image.format != expected[0]:
                    raise ImageProcessingError("il contenuto del file non corrisponde al formato dichiarato")
                width, height = image.size
                if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                    raise ImageProcessingError("immagine troppo grande da elaborare")
                image.verify()

            # Keep animated GIFs intact: converting just the first frame would
            # silently discard the animation.
            if expected[0] == "GIF":
                return content, ".gif", "image/gif"

            with Image.open(BytesIO(content)) as source:
                image = ImageOps.exif_transpose(source)
                image.thumbnail(
                    (MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION),
                    Image.Resampling.LANCZOS,
                )
                has_alpha = "A" in image.getbands() or "transparency" in image.info
                image = image.convert("RGBA" if has_alpha else "RGB")
                output = BytesIO()
                image.save(output, format="WEBP", quality=WEBP_QUALITY, method=6)
                return output.getvalue(), ".webp", "image/webp"
    except ImageProcessingError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageProcessingError("il file immagine è danneggiato o non può essere elaborato") from exc
