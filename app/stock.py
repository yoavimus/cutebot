"""The owner-provided stock image library — see PRODUCT_SPEC §3.

Generation is image-first: pick an image from here, then caption it (vision).
``image_ref`` on ``Post`` is always the path relative to ``settings.stock_images_dir``. Each
brand reads ``stock/<stock_prefix>/`` (empty prefix = the top folder, brand 1 today), so
its refs carry the prefix and ``/media`` serves them unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import random
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pillow_heif
from PIL import Image, ImageOps
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.anchors import prompt_text
from app.config import Settings
from app.models import Anchor, BannedImage, Brand, Post, PostStatus, StockImage

logger = logging.getLogger(__name__)

_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
_HEIC = {".heic", ".heif"}
IMPORTABLE = _EXTENSIONS | _HEIC  # what an upload may be; HEIC is converted on register
pillow_heif.register_heif_opener()


def brand_dir(settings: Settings, prefix: str) -> Path:
    return Path(settings.stock_images_dir) / prefix


def list_images(settings: Settings, prefix: str) -> list[Path]:
    """Enumerate one brand's stock images (sorted, deterministic). ``prefix`` = stock_prefix."""
    stock_dir = brand_dir(settings, prefix)
    if not stock_dir.is_dir():
        return []
    return sorted(p for p in stock_dir.iterdir() if p.suffix.lower() in _EXTENSIONS)


# KEPT holds its image too: a kept post can still be promoted to approved and published.
_COMMITTED = {PostStatus.APPROVED, PostStatus.KEPT, PostStatus.PUBLISHING, PostStatus.PUBLISHED}


async def _pools(
    session: AsyncSession, brand: Brand, settings: Settings
) -> tuple[list[Path], set[str], set[str]]:
    """The brand's images on disk + its refs that are committed (used) and banned."""
    images = list_images(settings, brand.stock_prefix)
    held = or_(
        Post.status.in_(_COMMITTED),
        # a pending 🔁 retry reuses its Almost'd parent's image — not back in the pool yet
        and_(Post.status == PostStatus.SUGGESTED, Post.retry_of.is_not(None)),
    )
    mine = Post.brand_id == brand.id
    committed = set((await session.scalars(select(Post.image_ref).where(mine, held))).all())
    banned = set(
        (
            await session.scalars(
                select(BannedImage.image_ref).where(BannedImage.brand_id == brand.id)
            )
        ).all()
    )
    return images, committed, banned


async def select_images(
    session: AsyncSession, brand: Brand, n: int, settings: Settings
) -> list[Path]:
    """Pick up to ``n`` random images that are neither used by a committed post nor banned.

    "Committed" = APPROVED/KEPT/PUBLISHING/PUBLISHED, plus a suggested 🔁 retry. Other
    rejected and suggested images are free to reuse. Never recycles a used image: when the
    pool runs dry it returns fewer than ``n`` and the caller tells the owner to upload more
    (see ``counts``).
    """
    stock_dir = Path(settings.stock_images_dir)
    images, committed, banned = await _pools(session, brand, settings)
    if not images:
        empty = brand_dir(settings, brand.stock_prefix)
        logger.warning("Stock library %s is empty — no images to select.", empty)
        return []
    unused = [p for p in images if str(p.relative_to(stock_dir)) not in committed | banned]
    if len(unused) < n:
        logger.warning("Stock library low: %d unused image(s), %d requested.", len(unused), n)
    return random.sample(unused, min(n, len(unused)))


async def counts(session: AsyncSession, brand: Brand, settings: Settings) -> dict[str, int]:
    """``{"unused", "used", "banned", "total"}`` for /status and /stock."""
    stock_dir = Path(settings.stock_images_dir)
    images, committed, banned = await _pools(session, brand, settings)
    refs = {str(p.relative_to(stock_dir)) for p in images}
    return {
        "unused": len(refs - committed - banned),
        "used": len(refs & committed),
        "banned": len(refs & banned),
        "total": len(refs),
    }


def summary_line(c: dict[str, int]) -> str:
    return (
        f"Stock: {c['unused']} unused / {c['used']} used / {c['banned']} banned "
        f"({c['total']} files)"
    )


async def low_stock_message(
    session: AsyncSession,
    brand: Brand,
    settings: Settings,
    got: int,
    wanted: int,
    waiting: list[str] | None = None,
) -> str | None:
    """Owner-facing text when a batch came back short because the unused pool ran dry, or
    when a due anchor found no fitting photo (M12.2)."""
    lines = [
        f"No photo fits '{text}' — send one with that caption."
        for text in dict.fromkeys(waiting or [])
    ]
    if got < wanted:
        c = await counts(session, brand, settings)
        lines[:0] = [
            f"Only {got} of {wanted} generated — {summary_line(c)}.",
            "Send photos to this chat to add them to the stock library "
            "(send as file for full quality).",
        ]
    return "\n".join(lines) or None


async def ban_image(session: AsyncSession, brand_id: int, image_ref: str) -> None:
    """Idempotent: a second ban of the same ref is a no-op."""
    if await session.get(BannedImage, (brand_id, image_ref)) is None:
        session.add(BannedImage(brand_id=brand_id, image_ref=image_ref))
        await session.flush()


async def unban_image(session: AsyncSession, brand_id: int, image_ref: str) -> bool:
    row = await session.get(BannedImage, (brand_id, image_ref))
    if row is None:
        return False
    await session.delete(row)
    await session.flush()
    return True


def load_image_b64(path: Path, max_edge: int = 1568) -> tuple[str, str]:
    """Return ``("image/jpeg", base64_str)`` for the vision call.

    Downscales to ``max_edge`` on the long side and re-encodes JPEG so the base64
    payload stays well under provider limits — Claude rejects base64 images >10MB, and
    real stock (4000px phone photos) blows past that. 1568px is Anthropic's recommended
    vision long-edge; larger just burns tokens without adding detail.
    """
    with Image.open(path) as img:
        img = (ImageOps.exif_transpose(img) or img).convert("RGB")
        img.thumbnail((max_edge, max_edge))  # shrinks only, preserves aspect
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
    return "image/jpeg", base64.b64encode(buf.getvalue()).decode("ascii")


def unique_path(directory: Path, name: str) -> Path:
    """``directory/name``, suffixed ``-2``, ``-3``… when taken (an upload never overwrites)."""
    base = Path(name).name
    dest, n = directory / base, 2
    while dest.exists():
        dest = directory / f"{Path(base).stem}-{n}{Path(base).suffix}"
        n += 1
    return dest


async def register(
    session: AsyncSession,
    brand: Brand,
    path: Path,
    source: str,
    source_id: str | None,
    settings: Settings | None = None,
) -> StockImage | None:
    """The one way a file enters the library (``path`` is already inside the brand's dir).

    Hashes the file as received; a hash the brand already has → the new file is removed and
    ``None`` returned. HEIC/HEIF is converted to JPEG in place. With ``settings`` the photo is
    also described (M12.2, one vision call). Caller commits.
    """
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    dup = await session.scalar(
        select(StockImage.image_ref).where(
            StockImage.brand_id == brand.id,
            StockImage.sha256 == sha,
            StockImage.deleted_at.is_(None),
        )
    )
    if dup is not None:
        path.unlink()
        return None
    if path.suffix.lower() in _HEIC:
        jpeg = unique_path(path.parent, path.stem + ".jpg")
        with Image.open(path) as img:
            upright = ImageOps.exif_transpose(img) or img
            upright.convert("RGB").save(jpeg, format="JPEG", quality=92)
        path.unlink()
        path = jpeg
    ref = path.name if not brand.stock_prefix else f"{brand.stock_prefix.rstrip('/')}/{path.name}"
    row = StockImage(
        brand_id=brand.id, image_ref=ref, source=source, source_id=source_id, sha256=sha
    )
    row = await session.merge(row)  # a deleted/re-imported ref replaces its old row
    await session.flush()
    if settings is not None:
        await describe(row, settings)
    return row


async def save_upload(
    session: AsyncSession,
    brand: Brand,
    settings: Settings,
    content: bytes,
    filename: str,
    source: str,
    source_id: str | None,
) -> tuple[StockImage | None, bool]:
    """An uploaded file (chat or mini app) → the library: written under a free name, then
    ``register`` (HEIC → JPEG, duplicate skip, description). Returns ``(row, failed)``;
    no row and not failed = a duplicate. Commits."""
    stock_dir = brand_dir(settings, brand.stock_prefix)
    stock_dir.mkdir(parents=True, exist_ok=True)
    dest = unique_path(stock_dir, filename)
    dest.write_bytes(content)
    try:
        row = await register(session, brand, dest, source, source_id, settings)
    except Exception:  # noqa: BLE001 — an unreadable HEIC must not lose the rest of an album
        logger.exception("Could not import %s", dest)
        dest.unlink(missing_ok=True)
        await session.commit()
        return None, True
    await session.commit()
    return row, False


def upload_summary(saved: int, dupes: int, failed: int = 0, idea: str = "") -> str:
    parts = [f"Saved {saved} photo{'s' if saved != 1 else ''}"]
    if dupes:
        parts.append(f"{dupes} duplicate{'s' if dupes != 1 else ''} skipped")
    if failed:
        parts.append(f"{failed} failed")
    text = ", ".join(parts)
    return f"{text}\n💡 Idea saved: {idea}" if idea else text


async def describe(row: StockImage, settings: Settings) -> bool:
    """Fill ``row.description`` with one vision sentence. False (row untouched) on failure,
    so the nightly fill retries it. Caller commits."""
    from app import llm  # circular: llm imports this module for load_image_b64

    try:
        row.description = await llm.describe_image(
            Path(settings.stock_images_dir) / row.image_ref, settings
        )
    except Exception:  # noqa: BLE001 — a description is a nice-to-have; never block an import
        logger.exception("Could not describe %s.", row.image_ref)
        return False
    row.described_at = datetime.now(UTC)
    return True


DESCRIBE_LIMIT = 50  # per nightly run; each is a paid vision call


async def describe_missing(
    session: AsyncSession, brand: Brand, settings: Settings, limit: int = DESCRIBE_LIMIT
) -> int:
    """Describe up to ``limit`` of the brand's on-disk photos that have no description yet.
    Commits after each one. Returns how many were described."""
    await backfill_manual(session, brand, settings)
    on_disk = set(brand_refs(settings, brand))
    rows = (
        await session.scalars(
            select(StockImage)
            .where(
                StockImage.brand_id == brand.id,
                StockImage.deleted_at.is_(None),
                StockImage.description.is_(None),
            )
            .order_by(StockImage.imported_at)
        )
    ).all()
    n = 0
    for row in [r for r in rows if r.image_ref in on_disk][:limit]:
        if await describe(row, settings):
            n += 1
        await session.commit()
    return n


async def unused_refs(session: AsyncSession, brand: Brand, settings: Settings) -> list[str]:
    """The brand's photos neither committed nor banned (the pool ``select_images`` draws from)."""
    stock_dir = Path(settings.stock_images_dir)
    images, committed, banned = await _pools(session, brand, settings)
    refs = [str(p.relative_to(stock_dir)) for p in images]
    return [r for r in refs if r not in committed | banned]


async def pick_for_anchor(
    session: AsyncSession,
    brand: Brand,
    settings: Settings,
    anchor: Anchor,
    taken: set[str],
) -> Path | None:
    """The photo for an anchored post (M12.2), or None when nothing fits (the anchor waits).

    1. The photo the idea came with, while it is unused, not banned and not in ``taken``.
    2. Else one text call over the unused photos' stored descriptions. Undescribed ones are
       described first, at most ``DESCRIBE_LIMIT`` per call.
    ponytail: every unused description goes into one prompt; past ~300 photos pre-filter by
    keywords from the anchor text before the call.
    """
    from app import llm  # circular: llm imports this module for load_image_b64

    root = Path(settings.stock_images_dir)
    pool = [r for r in await unused_refs(session, brand, settings) if r not in taken]
    if anchor.image_ref in pool:
        return root / anchor.image_ref
    if not pool:
        return None
    described = await _descriptions(session, brand.id, pool)
    if len(described) < len(pool):
        await describe_missing(session, brand, settings)
        described = await _descriptions(session, brand.id, pool)
    ref = await llm.pick_image(prompt_text(anchor), sorted(described.items()), settings)
    return root / ref if ref else None


async def _descriptions(session: AsyncSession, brand_id: int, refs: list[str]) -> dict[str, str]:
    rows = await session.execute(
        select(StockImage.image_ref, StockImage.description).where(
            StockImage.brand_id == brand_id,
            StockImage.image_ref.in_(refs),
            StockImage.description.is_not(None),
        )
    )
    return {r: d for r, d in rows.tuples() if d}


async def backfill_manual(session: AsyncSession, brand: Brand, settings: Settings) -> int:
    """Give every on-disk file with no row a ``manual`` row. Returns how many were added."""
    root = Path(settings.stock_images_dir)
    have = set(
        await session.scalars(select(StockImage.image_ref).where(StockImage.brand_id == brand.id))
    )
    added = 0
    for p in list_images(settings, brand.stock_prefix):
        ref = str(p.relative_to(root))
        if ref not in have:
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            session.add(StockImage(brand_id=brand.id, image_ref=ref, source="manual", sha256=sha))
            added += 1
    await session.flush()
    return added


# ─────────────────────────────── browser (M11.2) ───────────────────────────────

PAGE_SIZE = 10
TRASH_DAYS = 30
# A delete must not pull the file from under a post that still has to be sent or published.
_NEEDS_FILE = {PostStatus.SUGGESTED, PostStatus.APPROVED, PostStatus.PUBLISHING}


def ref_hash(ref: str) -> str:
    """Short stable id of a ref — fits Telegram's 64-byte callback data, unlike the ref."""
    return hashlib.sha1(ref.encode()).hexdigest()[:10]  # noqa: S324 — an id, not security


def brand_refs(settings: Settings, brand: Brand) -> list[str]:
    root = Path(settings.stock_images_dir)
    return [str(p.relative_to(root)) for p in list_images(settings, brand.stock_prefix)]


def ref_for_hash(settings: Settings, brand: Brand, h: str) -> str | None:
    """The brand's on-disk ref whose ``ref_hash`` is ``h`` (the browser's and the app's id)."""
    return next((r for r in brand_refs(settings, brand) if ref_hash(r) == h), None)


@dataclass
class PageItem:
    ref: str
    used: int
    last_used: datetime | None
    banned: bool


FILTERS = ("unused", "used", "banned", "drive")


async def page_items(
    session: AsyncSession,
    brand: Brand,
    settings: Settings,
    page: int,
    only: str | None = None,
    size: int = PAGE_SIZE,
) -> tuple[list[PageItem], int, int]:
    """``(items, page, pages)`` — ``page`` is clamped into range; empty library = ([], 0, 0).
    ``only`` (one of ``FILTERS``, the mini app's chips) narrows the refs before paging."""
    refs = brand_refs(settings, brand)
    if only == "drive":
        drive_refs = set(
            await session.scalars(
                select(StockImage.image_ref).where(
                    StockImage.brand_id == brand.id, StockImage.source == "drive"
                )
            )
        )
        refs = [r for r in refs if r in drive_refs]
    elif only is not None:
        _, committed, banned = await _pools(session, brand, settings)
        keep = {
            "unused": lambda r: r not in committed and r not in banned,
            "used": lambda r: r in committed,
            "banned": lambda r: r in banned,
        }[only]
        refs = [r for r in refs if keep(r)]
    pages = -(-len(refs) // size)
    page = max(0, min(page, pages - 1))
    window = refs[page * size : (page + 1) * size]
    if not window:
        return [], 0, 0
    when = func.coalesce(Post.published_at, Post.decided_at, Post.created_at)
    usage = {
        r: (n, last)
        for r, n, last in (
            await session.execute(
                select(Post.image_ref, func.count(), func.max(when))
                .where(
                    Post.brand_id == brand.id,
                    Post.image_ref.in_(window),
                    Post.status.in_(_COMMITTED),
                )
                .group_by(Post.image_ref)
            )
        ).all()
    }
    banned = set(
        (
            await session.scalars(
                select(BannedImage.image_ref).where(
                    BannedImage.brand_id == brand.id, BannedImage.image_ref.in_(window)
                )
            )
        ).all()
    )
    items = [PageItem(r, *usage.get(r, (0, None)), r in banned) for r in window]
    return items, page, pages


def thumbnail(path: Path, edge: int = 320) -> bytes:
    with Image.open(path) as img:
        img.draft("RGB", (edge, edge))  # JPEG: decode at 1/2–1/8 scale, ~10× faster
        img = (ImageOps.exif_transpose(img) or img).convert("RGB")  # phone photos lie sideways
        img.thumbnail((edge, edge))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def trash_dir(settings: Settings, brand: Brand) -> Path:
    return Path(settings.stock_images_dir) / ".trash" / str(brand.id)


async def delete_image(
    session: AsyncSession, brand: Brand, settings: Settings, ref: str
) -> str | None:
    """Move the file to ``.trash`` and mark its row deleted. Returns None on success, else
    a short reason ("missing" / "in use"). Caller commits."""
    path = Path(settings.stock_images_dir) / ref
    if ref not in brand_refs(settings, brand):
        return "missing"
    held = await session.scalar(
        select(func.count()).where(
            Post.brand_id == brand.id, Post.image_ref == ref, Post.status.in_(_NEEDS_FILE)
        )
    )
    if held:
        return "in use"
    await backfill_manual(session, brand, settings)  # a rowless file gets its row first
    dest_dir = trash_dir(settings, brand)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = unique_path(dest_dir, path.name)
    shutil.move(path, dest)
    os.utime(dest)  # the 30 days count from the delete, not from the photo's own mtime
    row = await session.get(StockImage, (brand.id, ref))
    assert row is not None
    row.deleted_at = datetime.now(UTC)
    await session.flush()
    return None


def purge_trash(settings: Settings, days: int = TRASH_DAYS) -> int:
    """Delete trash files older than ``days``. Returns how many were removed."""
    root = Path(settings.stock_images_dir) / ".trash"
    cutoff = time.time() - days * 86400
    n = 0
    for f in root.rglob("*") if root.is_dir() else []:
        if f.is_file() and f.stat().st_mtime < cutoff:
            f.unlink()
            n += 1
    return n


def disk_usage_pct(settings: Settings) -> int | None:
    """Percent used of the volume holding the stock dir; None if it can't be read."""
    p = Path(settings.stock_images_dir).resolve()
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        u = shutil.disk_usage(p)
    except OSError:
        return None
    return round(100 * u.used / u.total)
