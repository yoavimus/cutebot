"""Bilingual + disclaimer caption composition — the single source of this guarantee.

Both the Telegram notifier and the publishers call ``render_full_caption`` so the
"every post is bilingual and carries the disclaimer" rule lives in exactly one place.
See PRODUCT_SPEC §3, §7.
"""

from __future__ import annotations

import io
from pathlib import Path

from bidi import get_display
from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.config import Settings
from app.models import TEXT_CAROUSEL, Post

_CAPTION_FIELDS = {"he": "caption_he", "en": "caption_en"}

# IG feed image spec: aspect 4:5–1.91, width ≤ 1440, height ≤ 1800.
# https://developers.facebook.com/docs/instagram-platform/content-publishing
_IG_MIN_ASPECT, _IG_MAX_ASPECT = 4 / 5, 1.91
_IG_MAX_W, _IG_MAX_H = 1440, 1800


def prepare_ig_image(img: Image.Image) -> Image.Image:
    """Make an image IG-feed-compliant: pad an off-spec aspect to the nearest valid
    ratio with white bars (whole image kept), then fit inside 1440×1800.

    Serving through this means posts never fail on width/aspect — the only thing left
    for the publisher to reject is an image so small it stays under 320px after fitting.
    """
    img = (ImageOps.exif_transpose(img) or img).convert("RGB")  # phone photos lie sideways
    w, h = img.size
    aspect = w / h
    target = min(max(aspect, _IG_MIN_ASPECT), _IG_MAX_ASPECT)
    if target > aspect:  # too tall — widen the canvas
        canvas_w, canvas_h = round(h * target), h
    elif target < aspect:  # too wide — heighten the canvas
        canvas_w, canvas_h = w, round(w / target)
    else:
        canvas_w, canvas_h = w, h
    if (canvas_w, canvas_h) != (w, h):
        canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        canvas.paste(img, ((canvas_w - w) // 2, (canvas_h - h) // 2))
        img = canvas
    img.thumbnail((_IG_MAX_W, _IG_MAX_H))  # shrinks only, preserves aspect
    return img


# Text carousel (CUT-87): every slide is the same photo, cropped to 4:5 (IG crops a carousel
# to its first image, so all slides share one size), with Hebrew lines over a dark band.
SLIDE_SIZE = (1080, 1350)
_FONT = Path(__file__).parent / "fonts" / "Heebo.ttf"
_MARGIN = 72
_MAX_LINES = 3


def _font(size: int, weight: bytes = b"Bold") -> ImageFont.FreeTypeFont:
    # BASIC layout + python-bidi: raqm needs libfribidi at runtime, which the Railway image
    # isn't guaranteed to have. Plain Hebrew (no niqqud) needs no shaping.
    font = ImageFont.truetype(str(_FONT), size, layout_engine=ImageFont.Layout.BASIC)
    font.set_variation_by_name(weight)
    return font


def wrap_rtl(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    """Greedy word wrap in logical order; each returned line is in visual (display) order."""
    lines: list[str] = []
    for word in text.split():
        trial = f"{lines[-1]} {word}" if lines else word
        if lines and font.getlength(get_display(trial)) <= width:
            lines[-1] = trial
        else:
            lines.append(word)
    return [get_display(line) for line in lines]


def render_slide(img: Image.Image, text: str, n: int, total: int) -> Image.Image:
    """One carousel slide: the photo at 1080×1350, ``text`` on a bottom gradient, ``n/N``."""
    w, h = SLIDE_SIZE
    upright = ImageOps.exif_transpose(img) or img
    base = ImageOps.fit(upright.convert("RGB"), SLIDE_SIZE)
    size = 64
    while True:  # shrink until the text fits in _MAX_LINES (a ≤70-char slide fits at ~56px)
        font = _font(size)
        lines = wrap_rtl(text, font, w - 2 * _MARGIN)
        if len(lines) <= _MAX_LINES or size <= 36:
            break
        size -= 4
    line_h = round(size * 1.35)
    block = line_h * len(lines)
    band = max(round(h * 0.42), block + 3 * _MARGIN)
    shade = Image.new("L", (1, band))
    for y in range(band):  # transparent → 85% black over the top 60%, then flat
        shade.putpixel((0, y), round(215 * min(1.0, y / (band * 0.6))))
    overlay = Image.new("RGBA", (w, band), (0, 0, 0, 0))
    overlay.putalpha(shade.resize((w, band)))
    base.paste(overlay, (0, h - band), overlay)

    draw = ImageDraw.Draw(base)
    y = h - _MARGIN - block
    for line in lines:
        draw.text(
            (w // 2, y + line_h // 2),
            line,
            font=font,
            fill="white",
            anchor="mm",
            stroke_width=2,
            stroke_fill=(0, 0, 0),
        )
        y += line_h
    marker = _font(34, b"Medium")
    draw.text(
        (_MARGIN // 2, _MARGIN // 2),
        f"{n}/{total}",
        font=marker,
        fill="white",
        stroke_width=3,
        stroke_fill=(0, 0, 0),
    )
    return base


def slide_jpeg(path: Path, text: str, n: int, total: int) -> bytes:
    with Image.open(path) as img:
        buf = io.BytesIO()
        render_slide(img, text, n, total).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def render_full_caption(post: Post, settings: Settings) -> str:
    """Compose the publishable caption: primary, then secondaries, then the disclaimer.

    A text carousel (CUT-87) carries only its two hook lines: the slides hold the text.
    """
    if post.format == TEXT_CAROUSEL and post.carousel:
        return "\n\n".join(
            [post.carousel["hook_he"], post.carousel["hook_en"], settings.post_disclaimer]
        )
    languages = [settings.primary_language, *settings.secondary_languages_list]
    captions = [
        getattr(post, _CAPTION_FIELDS[lang]) for lang in languages if lang in _CAPTION_FIELDS
    ]
    return "\n\n".join([*captions, settings.post_disclaimer])


def image_path(post: Post, settings: Settings) -> Path:
    """Resolve the post's ``image_ref`` against the configured stock directory."""
    return Path(settings.stock_images_dir) / post.image_ref


def resolve_media_path(image_ref: str, settings: Settings) -> Path | None:
    """Resolve ``image_ref`` under the stock directory for ``GET /media/{ref}``.

    Returns None if the ref escapes the stock directory (path traversal) or doesn't
    exist — callers should 404 either case without distinguishing them.
    """
    base = Path(settings.stock_images_dir).resolve()
    candidate = (base / image_ref).resolve()
    if not candidate.is_relative_to(base) or not candidate.is_file():
        return None
    return candidate
