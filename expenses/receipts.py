"""
Receipt uploads (web and API): check what the file really is, convert phone photos,
shrink them, strip metadata, and optionally scan for malware.

    stored_file = process_receipt(uploaded_file)   # raises ValidationError
"""
import io
import logging
import os
import socket
import struct

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger("expenses")

try:  # iPhone photos (HEIC/HEIF)
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    logger.warning("pillow-heif not installed: HEIC receipts cannot be converted")

Image.MAX_IMAGE_PIXELS = 50_000_000      # refuse decompression bombs (~50 megapixels)
MAX_SIDE = 2000                          # px, longest side after resizing
JPEG_QUALITY = 85
CONVERT_TO_JPEG = {"HEIF", "HEIC", "WEBP", "MPO"}


def _base_name(name: str) -> str:
    base = os.path.splitext(os.path.basename(name or "receipt"))[0]
    return "".join(c if c.isalnum() or c in "-_ ." else "_" for c in base)[:80] or "receipt"


def scan_for_malware(data: bytes):
    """ClamAV (clamd) INSTREAM scan when CLAMAV_HOST is set. Raises ValidationError on a finding."""
    host = settings.CLAMAV_HOST
    if not host:
        return
    try:
        with socket.create_connection((host, settings.CLAMAV_PORT), timeout=30) as sock:
            sock.sendall(b"zINSTREAM\0")
            for i in range(0, len(data), 1 << 16):
                chunk = data[i:i + (1 << 16)]
                sock.sendall(struct.pack("!L", len(chunk)) + chunk)
            sock.sendall(struct.pack("!L", 0))
            reply = b""
            while not reply.endswith(b"\0"):
                part = sock.recv(4096)
                if not part:
                    break
                reply += part
    except OSError as exc:
        logger.error("Virus scanner unavailable: %s", exc)
        if settings.CLAMAV_FAIL_CLOSED:
            raise ValidationError("The receipt could not be checked for viruses right now. Please try again later.")
        return
    answer = reply.rstrip(b"\0").decode(errors="replace")
    if answer.endswith("FOUND"):
        logger.warning("Receipt rejected by virus scanner: %s", answer)
        raise ValidationError("This file was rejected by the virus scanner.")
    if not answer.endswith("OK"):
        logger.error("Unexpected virus scanner reply: %s", answer)
        if settings.CLAMAV_FAIL_CLOSED:
            raise ValidationError("The receipt could not be checked for viruses right now. Please try again later.")


def process_receipt(upload) -> ContentFile:
    limit = settings.MAX_RECEIPT_SIZE_MB * 1024 * 1024
    if upload.size > limit:
        raise ValidationError(f"Receipt must be smaller than {settings.MAX_RECEIPT_SIZE_MB} MB.")
    ext = os.path.splitext(upload.name or "")[1].lower().lstrip(".")
    if ext not in settings.ALLOWED_RECEIPT_EXTENSIONS:
        raise ValidationError(
            f"Unsupported file type. Allowed: {', '.join(settings.ALLOWED_RECEIPT_EXTENSIONS)}.")
    upload.seek(0)
    data = upload.read()
    name = _base_name(upload.name)

    if data[:5] == b"%PDF-":
        scan_for_malware(data)
        return ContentFile(data, name=f"{name}.pdf")

    try:
        with Image.open(io.BytesIO(data)) as probe:
            width, height = probe.size
            # Pillow only *raises* above 2x MAX_IMAGE_PIXELS; refuse everything above it, before decoding.
            if width * height > Image.MAX_IMAGE_PIXELS:
                raise Image.DecompressionBombError(f"{width}x{height}")
            probe.verify()  # structure check without decoding everything
        image = Image.open(io.BytesIO(data))
        image.load()
    except Image.DecompressionBombError:
        raise ValidationError("This image is too large. Please send a smaller photo.")
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        raise ValidationError("This file is not a valid PDF or image.")

    scan_for_malware(data)
    fmt = (image.format or "").upper()
    image = ImageOps.exif_transpose(image)   # keep the photo upright once orientation metadata is gone
    if max(image.size) > MAX_SIDE:
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)

    out = io.BytesIO()
    if fmt == "PNG" and not (fmt in CONVERT_TO_JPEG):
        image.save(out, "PNG", optimize=True)           # screenshots stay crisp; metadata not copied
        return ContentFile(out.getvalue(), name=f"{name}.png")
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    image.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True)   # no EXIF: GPS location etc. removed
    return ContentFile(out.getvalue(), name=f"{name}.jpg")
