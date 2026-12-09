"""Stage 1 — batch generation.

Image-first (PRODUCT_SPEC §3): pick images from the stock library, then caption each
one (vision, bilingual) — never the reverse. Persists ``Post`` rows in ``suggested``
status plus a ``Batch`` provenance row.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app import anchors, brands, learning, llm, stock
from app.config import Settings, get_settings
from app.llm import CaptionError
from app.models import Anchor, Batch, Brand, Post, PostStatus

logger = logging.getLogger(__name__)


async def _compose(
    session: AsyncSession,
    brand: Brand,
    size: int,
    settings: Settings,
    waiting: list[str] | None,
) -> list[tuple[Path, Anchor | None]]:
    """Anchored slots first (at most half the batch), then random photos (M12.2)."""
    today = datetime.now(ZoneInfo(settings.schedule_tz)).date()
    picks: list[tuple[Path, Anchor | None]] = []
    taken: set[str] = set()
    no_fit: set[int] = set()
    root = Path(settings.stock_images_dir)
    for anchor in await anchors.due(session, brand.id, today):
        if len(picks) >= math.ceil(size / 2):
            break
        if anchor.id in no_fit:
            continue
        photo = await stock.pick_for_anchor(session, brand, settings, anchor, taken)
        if photo is None:
            no_fit.add(anchor.id)
            if waiting is not None:
                waiting.append(anchor.text)
            continue
        picks.append((photo, anchor))
        taken.add(str(photo.relative_to(root)))
    # select_images samples from the same unused pool, so dropping the anchored photos
    # still leaves enough for the remaining slots.
    rest = [
        p
        for p in await stock.select_images(session, brand, size, settings)
        if (str(p.relative_to(root)) if p.is_relative_to(root) else str(p)) not in taken
    ]
    return picks + [(p, None) for p in rest[: size - len(picks)]]


async def generate_batch(
    session: AsyncSession,
    brand: Brand,
    *,
    n: int | None = None,
    waiting: list[str] | None = None,
) -> list[Post]:
    """Generate and store a batch of suggestions for ``brand``. Returns the created posts.

    Per-post tokens and cost come from the LiteLLM usage on each suggestion; the batch
    stores the sum (None when no post has a priced usage — never a guessed 0). ``waiting``
    collects the text of due anchors no photo fits (M12.2), for the owner DM.
    """
    settings = get_settings()
    size = n or settings.batch_size
    brand_text = brands.text(brand)

    context = await learning.build_context(session, brand.id, settings)
    picks = await _compose(session, brand, size, settings, waiting)
    images = [image for image, _ in picks]

    batch = Batch(
        brand_id=brand.id,
        model=settings.default_llm_model,
        size=len(images),
        brand_snapshot=brand_text,
    )
    session.add(batch)
    await session.flush()  # assign batch.id

    stock_dir = settings.stock_images_dir
    posts: list[Post] = []
    for image, anchor in picks:
        subject = anchors.prompt_text(anchor) if anchor else None
        try:
            s = await llm.caption_image(brand_text, image, settings, context, anchor=subject)
        except CaptionError as exc:
            logger.warning("Skipping image %s: %s", image.name, exc)
            continue
        ref = str(image.relative_to(stock_dir)) if image.is_relative_to(stock_dir) else str(image)
        cost = llm.cost_usd(settings.default_llm_model, s.tokens_in, s.tokens_out)
        post = Post(
            brand_id=brand.id,
            image_ref=ref,
            caption_he=s.caption_he,
            caption_en=s.caption_en,
            visual_concept=s.visual_concept,
            rationale=s.rationale,
            tokens_in=s.tokens_in,
            tokens_out=s.tokens_out,
            cost_usd=None if cost is None else Decimal(f"{cost:.6f}"),
            status=PostStatus.SUGGESTED,
            batch_id=batch.id,
            anchor_id=anchor.id if anchor else None,
        )
        session.add(post)
        posts.append(post)

    batch.size = len(posts)  # actual successes, not planned
    costs = [p.cost_usd for p in posts if p.cost_usd is not None]
    batch.cost_usd = sum(costs, Decimal(0)) if costs else None
    await session.commit()
    for post in posts:
        await session.refresh(post)
    logger.info("Generated batch %s with %d suggestions.", batch.id, len(posts))
    return posts
