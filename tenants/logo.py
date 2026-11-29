"""Account logos: any image upload becomes a small PNG stored as a data URI (no file serving needed)."""
import base64
import io

from django import forms

MAX_UPLOAD = 2 * 1024 * 1024
SIZE = (256, 256)


def to_data_uri(upload) -> str:
    from PIL import Image, UnidentifiedImageError

    if upload.size > MAX_UPLOAD:
        raise forms.ValidationError("The logo must be 2 MB or smaller.")
    try:
        image = Image.open(upload)
        image.load()
    except (UnidentifiedImageError, OSError):
        raise forms.ValidationError("Upload a PNG, JPG or WebP image.")
    image = image.convert("RGBA")
    image.thumbnail(SIZE)
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def demo_logo(color=(0, 61, 255)) -> str:
    """A simple generated logo for the demo account (a rounded square with a receipt-like mark)."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 4, 124, 124), radius=28, fill=(255, 122, 0, 255))
    draw.polygon([(34, 92), (64, 30), (94, 92)], fill=(255, 255, 255, 255))
    draw.ellipse((54, 64, 74, 84), fill=(255, 122, 0, 255))
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()
