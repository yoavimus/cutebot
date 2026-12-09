"""Stage 3 — the approved-post queue.

One ordered queue per brand: approved posts get a monotonically increasing
``queue_position``; publishing drains from the front (lowest position).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Anchor, Post, PostStatus

WINDOW_DAYS = 3  # a dated post publishes from its date minus this, up to the date itself


def today_local() -> date:
    """Today in ``SCHEDULE_TZ`` — every date comparison of the queue uses this."""
    return datetime.now(ZoneInfo(get_settings().schedule_tz)).date()


async def _max_position(session: AsyncSession, brand_id: int) -> int | None:
    return await session.scalar(
        select(func.max(Post.queue_position)).where(
            Post.brand_id == brand_id, Post.status == PostStatus.APPROVED
        )
    )


async def enqueue(session: AsyncSession, post: Post) -> None:
    """Mark a post approved and append it to the back of the queue.

    Does not commit — the caller owns the transaction boundary.
    """
    max_pos = await _max_position(session, post.brand_id)
    post.status = PostStatus.APPROVED
    post.queue_position = (max_pos or 0) + 1


async def peek_next(
    session: AsyncSession, brand_id: int, today: date | None = None
) -> Post | None:
    """The brand's front-of-queue approved post (lowest position), or None.

    A post whose anchor has a date waits until its window opens (M12.3) and is skipped
    after the date (``expire_past`` drops it); the posts behind it go first.
    """
    today = today or today_local()
    in_window = or_(
        Anchor.event_date.is_(None),
        and_(
            Anchor.event_date >= today,
            Anchor.event_date <= today + timedelta(days=WINDOW_DAYS),
        ),
    )
    return await session.scalar(
        select(Post)
        .outerjoin(Anchor, Post.anchor_id == Anchor.id)
        .where(Post.brand_id == brand_id, Post.status == PostStatus.APPROVED, in_window)
        .order_by(Post.queue_position.asc())
        .limit(1)
    )


async def expire_past(
    session: AsyncSession, brand_id: int, today: date | None = None
) -> list[Post]:
    """Expire queued or unreviewed posts whose anchor date has passed. Returns them; the
    caller DMs the owner."""
    today = today or today_local()
    stale = select(Anchor.id).where(Anchor.brand_id == brand_id, Anchor.event_date < today)
    posts = list(
        await session.scalars(
            select(Post).where(
                Post.brand_id == brand_id,
                Post.status.in_((PostStatus.APPROVED, PostStatus.SUGGESTED)),
                Post.anchor_id.in_(stale),
            )
        )
    )
    for post in posts:
        post.status = PostStatus.EXPIRED
        post.queue_position = None
    if posts:
        await session.commit()
    return posts


async def requeue(session: AsyncSession, post: Post) -> None:
    """Move a FAILED post to the back of the queue. Caller owns the commit."""
    if post.status != PostStatus.FAILED:
        return
    max_pos = await _max_position(session, post.brand_id)
    post.status = PostStatus.APPROVED
    post.queue_position = (max_pos or 0) + 1


async def queue_length(session: AsyncSession, brand_id: int) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(Post)
        .where(Post.brand_id == brand_id, Post.status == PostStatus.APPROVED)
    )
    return int(count or 0)
