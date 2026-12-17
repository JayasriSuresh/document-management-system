"""
Shared raster image validation and safe re-encoding utilities for company logos and user avatars.
"""

import io
from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException, status
from PIL import Image, ImageOps

RASTER_FORMAT_MAP: Dict[str, Tuple[str, str]] = {
    "PNG": (".png", "image/png"),
    "JPEG": (".jpg", "image/jpeg"),
    "WEBP": (".webp", "image/webp"),
}


def detect_raster_magic_format(contents: bytes) -> Optional[str]:
    """Detect PNG, JPEG, or WebP from leading magic bytes."""
    if contents.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if contents.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if len(contents) >= 12 and contents[:4] == b"RIFF" and contents[8:12] == b"WEBP":
        return "WEBP"
    return None


def validate_and_reencode_raster_image(
    contents: bytes,
    *,
    label: str = "Image",
    max_width: int = 8000,
    max_height: int = 8000,
    max_pixels: int = 25_000_000,
) -> Tuple[bytes, str, str]:
    """Validate raster image bytes with magic-byte + Pillow checks and re-encode cleanly."""
    head_lower = contents[:4096].lower()
    if b"<svg" in head_lower or b"<?xml" in head_lower:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"SVG format is not supported for {label.lower()}s. Upload PNG, JPEG, or WebP.",
        )

    expected_format = detect_raster_magic_format(contents)
    if not expected_format:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported image format. Allowed formats: PNG, JPEG, WEBP.",
        )

    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(contents)) as probe:
            if probe.format != expected_format:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Image content does not match a supported PNG, JPEG, or WebP format.",
                )
            width, height = probe.size
            if width <= 0 or height <= 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid image dimensions.",
                )
            if width > max_width or height > max_height or (width * height) > max_pixels:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{label} image dimensions exceed maximum allowed size.",
                )
            probe.verify()

        with Image.open(io.BytesIO(contents)) as img:
            try:
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass

            if expected_format == "JPEG" and img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif expected_format in ("PNG", "WEBP") and img.mode not in ("RGB", "RGBA", "L", "LA"):
                img = img.convert("RGBA")

            out_buf = io.BytesIO()
            save_kwargs: Dict[str, Any] = {}
            if expected_format == "JPEG":
                save_kwargs = {"quality": 92, "optimize": True}
            elif expected_format == "PNG":
                save_kwargs = {"optimize": True}
            elif expected_format == "WEBP":
                save_kwargs = {"quality": 90}
            img.save(out_buf, format=expected_format, **save_kwargs)
            clean_bytes = out_buf.getvalue()
    except HTTPException:
        raise
    except Image.DecompressionBombError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} image exceeds safe pixel limits.",
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or invalid image file.",
        )

    ext, canonical_mime = RASTER_FORMAT_MAP[expected_format]
    return clean_bytes, ext, canonical_mime
