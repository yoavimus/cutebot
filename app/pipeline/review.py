"""Stage 2 — review & feedback loop.

Sends suggestions to the reviewer via a ``Notifier`` and records each decision as a
``Feedback`` row (the training signal). Approvals flow into the queue (stage 3).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import anchors, brands, learning, llm, prefs
from app.config import Settings
from app.models import SINGLE, TEXT_CAROUSEL, Brand, Decision, Feedback, Post, PostStatus
from app.notifier.base import Notifier
from app.pipeline import queue
from app.render import image_path

logger = logging.getLogger(__name__)


async def send_for_review(session: AsyncSession, posts: Sequence[Post], notifier: Notifier) -> None:
    """DM every suggestion to the reviewer with Approve/Reject controls; commits the card ids."""
    for post in posts:
        try:
            await notifier.send_suggestion(post)
        except Exception:
            logger.exception("Failed to send post %s for review.", post.id)
    await session.commit()


# EXPIRED is frozen too: a tap on an old card must not revive it (M12.0).
_TERMINAL = {
    PostStatus.PUBLISHING,
    PostStatus.PUBLISHED,
    PostStatus.FAILED,
    PostStatus.EXPIRED,
}


# verdict → (Feedback.decision, resulting status). 📚 Keep is an approval signal; its
# status is what keeps it off the queue. ponytail: no Decision.KEEP — learning wants
# "owner liked it", and status == kept already says "didn't post".
_VERDICTS = {
    "approve": (Decision.APPROVE, PostStatus.APPROVED),
    "keep": (Decision.APPROVE, PostStatus.KEPT),
    "reject": (Decision.REJECT, PostStatus.REJECTED),
    "almost": (Decision.ALMOST, PostStatus.REJECTED),
}


async def own_post(session: AsyncSession, brand_id: int, post_id: int) -> Post | None:
    """The post, or None when it doesn't exist or belongs to another brand."""
    post = await session.get(Post, post_id)
    return post if post is not None and post.brand_id == brand_id else None


async def handle_decision(
    session: AsyncSession,
    brand_id: int,
    post_id: int,
    decision: str,
    reason: str | None = None,
    edit: tuple[str, str, str] | None = None,
) -> Post | None:
    """Apply a verdict (``approve`` / ``keep`` / ``reject`` / ``almost``) to a pre-publish post.

    - SUGGESTED, APPROVED, KEPT, REJECTED → any verdict moves the post (reversals allowed);
      ``approve`` enqueues, everything else clears the queue position.
    - Verdict whose status the post already has → no-op (double-tap guard).
    - PUBLISHING/PUBLISHED/FAILED → never mutated (approval gate is load-bearing).
    Every real transition writes a Feedback row (``edit`` = (lang, before, after) when
    the owner corrected a caption on the way — see ``apply_edit``). Another brand's post
    is treated as unknown.
    """
    post = await own_post(session, brand_id, post_id)
    if post is None:
        logger.warning("Decision for unknown post %s ignored.", post_id)
        return None

    if post.status in _TERMINAL:
        logger.info("Post %s is %s — cannot reverse.", post_id, post.status)
        return post

    if decision == "approve" and await prefs.mode(session, brand_id) == prefs.LEARNING:
        decision = "keep"  # learning mode: ✅ never queues — the one gate stays one door
    dec, status = _VERDICTS[decision]
    if post.status == status:
        logger.info("Post %s already %s — no-op.", post_id, post.status)
        return post

    session.add(
        Feedback(
            brand_id=brand_id, post_id=post.id, decision=dec, reason=reason, **_edit_cols(edit)
        )
    )
    post.decided_at = datetime.now(UTC)

    if status is PostStatus.APPROVED:
        await queue.enqueue(session, post)
    else:
        post.status = status
        post.queue_position = None  # off the queue if reversing an approval

    await session.commit()
    await session.refresh(post)
    logger.info("Post %s -> %s.", post_id, post.status)
    return post


async def expire_suggestions(
    session: AsyncSession, brand_id: int, now: datetime | None = None
) -> int:
    """Set the brand's ``suggested`` posts older than its ``expire_days`` to ``expired``.

    Returns how many expired. ``never`` expires nothing. No Feedback row: an expiry is not
    the owner's verdict, so learning and the reject counts never see it.
    """
    days = await prefs.expire_days(session, brand_id)
    if days is None:
        return 0
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    result = await session.execute(
        update(Post)
        .where(
            Post.brand_id == brand_id,
            Post.status == PostStatus.SUGGESTED,
            Post.created_at < cutoff,
        )
        .values(status=PostStatus.EXPIRED)
    )
    await session.commit()
    n = int(getattr(result, "rowcount", 0) or 0)
    if n:
        logger.info("Expired %d unreviewed suggestion(s) for brand %s.", n, brand_id)
    return n


async def retry_child(session: AsyncSession, brand_id: int, post_id: int) -> Post | None:
    """The 🔁 retry already generated for ``post_id``, if any."""
    return await session.scalar(
        select(Post).where(Post.brand_id == brand_id, Post.retry_of == post_id).limit(1)
    )


async def retry(
    session: AsyncSession, brand: Brand, post_id: int, settings: Settings
) -> Post | None:
    """🔁 Retry a 🤏 Almost'd post: re-caption the **same image** as a new suggestion.

    Returns the new SUGGESTED post (``retry_of`` = ``post_id``), the existing one when the
    post was already retried, or None when ``post_id`` isn't an Almost'd rejected post.
    The caller sends the new post for review. Raises ``CaptionError`` if the model fails.
    """
    post = await own_post(session, brand.id, post_id)
    if post is None or post.status != PostStatus.REJECTED:
        return None
    last = await session.scalar(
        select(Feedback).where(Feedback.post_id == post_id).order_by(Feedback.id.desc()).limit(1)
    )
    if last is None or last.decision != Decision.ALMOST:
        return None
    if (existing := await retry_child(session, brand.id, post_id)) is not None:
        return existing

    context = await learning.build_context(session, brand.id, settings)
    context.retry_of = learning.NearMiss(caption_he=post.caption_he, reason=last.reason)
    subject = anchors.prompt_text(post.anchor) if post.anchor else None
    s = await llm.caption_image(
        brands.text(brand), image_path(post, settings), settings, context, anchor=subject
    )
    new = Post(
        brand_id=brand.id,
        image_ref=post.image_ref,
        caption_he=s.caption_he,
        caption_en=s.caption_en,
        visual_concept=s.visual_concept,
        rationale=s.rationale,
        status=PostStatus.SUGGESTED,
        batch_id=post.batch_id,
        retry_of=post.id,
        anchor_id=post.anchor_id,  # a 🔁 retry keeps the anchor
    )
    session.add(new)
    await session.commit()
    await session.refresh(new)
    logger.info("Post %s retried as #%s.", post_id, new.id)
    return new


def _edit_cols(edit: tuple[str, str, str] | None) -> dict[str, str]:
    if edit is None:
        return {}
    lang, before, after = edit
    return {"edit_lang": lang, "edit_before": before, "edit_after": after}


async def apply_edit(
    session: AsyncSession, brand_id: int, post_id: int, lang: str, text: str
) -> Post | None:
    """✏️ Fix: replace the ``he``/``en`` caption and approve (M8.2).

    - SUGGESTED → caption replaced, then approved via ``handle_decision`` (the one gate).
    - APPROVED → caption replaced, queue position untouched; a Feedback row records the delta.
    - Any other status (rejected/publishing/published/failed) → returned unchanged.
    An unchanged caption is a no-op. The returned post's status tells the caller what happened.
    """
    post = await own_post(session, brand_id, post_id)
    if post is None or post.status not in (PostStatus.SUGGESTED, PostStatus.APPROVED):
        return post
    field = "caption_he" if lang == "he" else "caption_en"
    before = getattr(post, field)
    if text == before:
        return post
    edit = (lang, before, text)
    setattr(post, field, text)
    _drop_ig_upload(post)
    if post.format == TEXT_CAROUSEL:  # slides/hooks were made from the old text; 📑 remakes them
        post.format, post.carousel = SINGLE, None
    if post.status == PostStatus.SUGGESTED:
        return await handle_decision(session, brand_id, post_id, "approve", edit=edit)
    session.add(
        Feedback(brand_id=brand_id, post_id=post.id, decision=Decision.APPROVE, **_edit_cols(edit))
    )
    await session.commit()
    await session.refresh(post)
    return post


def _drop_ig_upload(post: Post) -> None:
    # A requeued post can still hold a container built from its old caption/format;
    # publishing that would post the old content, so new content means a new upload.
    post.ig_container_id, post.ig_children = None, None


async def set_format(
    session: AsyncSession, brand_id: int, post_id: int, fmt: str, settings: Settings
) -> Post | None:
    """📑 / 🖼 (CUT-87): switch a suggested or approved post between ``single`` and
    ``text_carousel``. The slide text is made once, on the first switch (one paid text call),
    and kept; the captions are never touched, so switching back loses nothing.

    Returns the post (unchanged when its status is past review), None when unknown.
    Raises ``CaptionError`` if the model fails.
    """
    post = await own_post(session, brand_id, post_id)
    if post is None or post.status not in (PostStatus.SUGGESTED, PostStatus.APPROVED):
        return post
    if fmt == TEXT_CAROUSEL and post.carousel is None:
        post.carousel = (await llm.carousel_text(post, settings)).model_dump()
    new = TEXT_CAROUSEL if fmt == TEXT_CAROUSEL else SINGLE
    if new != post.format:
        post.format = new
        _drop_ig_upload(post)
    await session.commit()
    await session.refresh(post)
    return post

