"""Stage 3 — the approved-post queue.

One ordered queue per brand: approved posts get a monotonically increasing
``queue_position``; publishing drains from the front (lowest position).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Anchor, Post, PostStatus

WINDOW_DAYS = 3  # a dated post publishes from its date minus this, up to the date itself


def in_window(event_date: date | None, today: date) -> bool:
    """May a post with this anchor date publish ``today``? (Python twin of ``peek_next``'s
    SQL; ``test_projection_matches_peek_next`` holds them together.)"""
    return event_date is None or today <= event_date <= today + timedelta(days=WINDOW_DAYS)


def project(
    posts: list[Post], slots: list[tuple[int, int]], now: datetime, days: int = 14
) -> dict[int, datetime]:
    """Post id → the slot it should go out at, replaying what each posting tick does:
    ``expire_past`` drops a post whose date passed, then ``peek_next`` takes the lowest
    position in its window. ``posts`` = the approved queue in position order; ``now`` is
    tz-aware in ``SCHEDULE_TZ``. Posts that miss the horizon or expire are left out.
    """
    times = sorted(
        datetime.combine(now.date() + timedelta(days=d), time(hh, mm), now.tzinfo)
        for d in range(days + 1)
        for hh, mm in slots
    )
    waiting = list(posts)
    out: dict[int, datetime] = {}
    for t in (t for t in times if t > now and t < now + timedelta(days=days)):
        day = t.date()
        waiting = [p for p in waiting if not _past(p, day)]
        pick = next((p for p in waiting if in_window(_date(p), day)), None)
        if pick is not None:
            out[pick.id] = t
            waiting.remove(pick)
    return out


def _date(post: Post) -> date | None:
    return post.anchor.event_date if post.anchor is not None else None


def _past(post: Post, day: date) -> bool:
    d = _date(post)
    return d is not None and d < day


async def move(session: AsyncSession, post: Post, direction: str) -> bool:
    """Swap an approved post's ``queue_position`` with its neighbour (``up`` = sooner).
    False when it is already at that end. Commits."""
    if post.status != PostStatus.APPROVED or post.queue_position is None:
        return False
    sooner = direction == "up"
    pos = Post.queue_position
    neighbour = await session.scalar(
        select(Post)
        .where(
            Post.brand_id == post.brand_id,
            Post.status == PostStatus.APPROVED,
            pos < post.queue_position if sooner else pos > post.queue_position,
        )
        .order_by(pos.desc() if sooner else pos.asc())
        .limit(1)
    )
    if neighbour is None:
        return False
    post.queue_position, neighbour.queue_position = neighbour.queue_position, post.queue_position
    await session.commit()
    return True


async def approved(session: AsyncSession, brand_id: int) -> list[Post]:
    """The brand's queue in publish order (position), the one read /queue and the app share."""
    return list(
        await session.scalars(
            select(Post)
            .where(Post.brand_id == brand_id, Post.status == PostStatus.APPROVED)
            .order_by(Post.queue_position.asc())
        )
    )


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
