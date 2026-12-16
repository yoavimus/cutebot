"""Stage 4 — scheduled publishing.

At each posting slot, pull the front-of-queue approved post and broadcast it to every
configured publisher. Idempotent: the post is moved to ``publishing`` before any network
call, so a crash/retry can't double-post.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import drive, prefs
from app.config import Settings
from app.models import Post, PostStatus
from app.notifier.base import Notifier
from app.pipeline import queue
from app.publishers.base import Publisher, PublishResult, get_publishers

logger = logging.getLogger(__name__)


async def _recover_one(
    session: AsyncSession, notifier: Notifier, settings: Settings, post: Post
) -> None:
    """Resolve one orphaned PUBLISHING post without risking a double-post to Instagram.

    Stubs are idempotent; Instagram is not — a crash after ``media_publish`` succeeds
    but before we commit PUBLISHED must never be reset to APPROVED (that would
    re-post). See M7_PLAN.md § M7.3.
    """
    if post.ig_media_id:
        post.status = PostStatus.PUBLISHED  # it did publish; never re-post
        return
    if post.ig_container_id:
        from app.publishers.instagram import get_container_status

        try:
            status = await get_container_status(post.ig_container_id, settings)
        except Exception:
            logger.exception(
                "Recovery: could not query IG container %s for post %s.",
                post.ig_container_id,
                post.id,
            )
            status = "UNKNOWN"
        if status == "PUBLISHED":
            post.status = PostStatus.PUBLISHED
        elif status in {"FINISHED", "IN_PROGRESS", "UNKNOWN"}:
            # Ambiguous whether media_publish fired — do not auto-republish.
            post.status = PostStatus.FAILED
            await notifier.send_message(
                f"⚠️ Post #{post.id} publish status unclear after a restart "
                f"(Instagram container status: {status}). Check the account before "
                "requeueing."
            )
        else:  # ERROR / EXPIRED — nothing was published, safe to retry
            post.status = PostStatus.APPROVED
            post.ig_container_id = None
            post.ig_children = None  # a carousel's children expire with their parent
        return
    # No parent container: nothing was published. A carousel's ig_children stay, so the
    # retry reuses them instead of creating duplicates.
    post.status = PostStatus.APPROVED


async def recover_orphaned(
    session: AsyncSession, brand_id: int, notifier: Notifier, settings: Settings
) -> int:
    """Resolve the brand's PUBLISHING posts left over from a crash/restart.

    ``notifier`` is addressed to this brand. ponytail: startup sweep; add per-post leases
    only if v1 ever goes multi-worker.
    """
    posts = (
        await session.scalars(
            select(Post).where(Post.brand_id == brand_id, Post.status == PostStatus.PUBLISHING)
        )
    ).all()
    for post in posts:
        await _recover_one(session, notifier, settings, post)
    if posts:
        await session.commit()
        logger.info("Recovered %d orphaned publishing post(s).", len(posts))
    return len(posts)


async def _do_publish(
    session: AsyncSession,
    post: Post,
    publishers: list[Publisher] | None = None,
) -> Post:
    """Claim and publish post. Caller ensures post is APPROVED."""
    # ponytail: peek→claim not atomic; SELECT … FOR UPDATE SKIP LOCKED on Postgres if multi-worker
    post.status = PostStatus.PUBLISHING
    await session.commit()

    targets = publishers if publishers is not None else get_publishers()
    results = []
    for publisher in targets:
        try:
            results.append(await publisher.publish(session, post))
        except Exception as exc:  # noqa: BLE001 — record per-network failure, keep going
            logger.exception("Publisher %s failed for post %s.", publisher.name, post.id)
            results.append(PublishResult(network=publisher.name, ok=False, detail=str(exc)))

    if results and all(r.ok for r in results):
        post.status = PostStatus.PUBLISHED
        post.published_at = datetime.now(UTC)
        post.queue_position = None
    else:
        post.status = PostStatus.FAILED
        failures = "; ".join(f"{r.network}: {r.detail}" for r in results if not r.ok)
        logger.error("Post %s failed to publish — %s", post.id, failures or "no publishers ran")

    await session.commit()
    await session.refresh(post)
    if post.status == PostStatus.PUBLISHED:
        await drive.write_back(session, post.brand_id, post.image_ref, drive.POSTED)
    return post


async def publish_next(
    session: AsyncSession,
    brand_id: int,
    publishers: list[Publisher] | None = None,
) -> Post | None:
    """Publish the brand's next approved post to all networks. None if the queue is empty."""
    if await prefs.mode(session, brand_id) == prefs.LEARNING:
        logger.info("Learning mode — nothing publishes.")
        return None
    post = await queue.peek_next(session, brand_id)
    if post is None:
        logger.info("Posting slot fired but the queue is empty — nothing to publish.")
        return None
    return await _do_publish(session, post, publishers)


async def catch_up_missed_slot(
    session: AsyncSession,
    brand_id: int,
    settings: Settings,
    *,
    now: datetime | None = None,
    publishers: list[Publisher] | None = None,
) -> Post | None:
    """Publish once at startup if a posting slot was missed while the process was down.

    misfire_grace_time only covers delays while the scheduler is alive; the in-memory
    jobstore can't backfill runs missed across a restart/redeploy. So: if the most
    recent slot fired within ``CATCHUP_WINDOW_MIN`` and nothing was published since,
    drain one post now. ponytail: startup check, not a persistent jobstore.
    """
    slots = await prefs.posting_slots(session, brand_id, settings)
    if not slots:
        return None
    tz = ZoneInfo(settings.schedule_tz)
    now = (now or datetime.now(tz)).astimezone(tz)
    slot_times = []
    for hh, mm in slots:
        slot = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if slot > now:
            slot -= timedelta(days=1)
        slot_times.append(slot)
    last_slot = max(slot_times)
    if now - last_slot > timedelta(minutes=settings.catchup_window_min):
        return None

    last_published = await session.scalar(
        select(func.max(Post.published_at)).where(Post.brand_id == brand_id)
    )
    if last_published is not None:
        if last_published.tzinfo is None:  # SQLite returns naive datetimes; stored as UTC
            last_published = last_published.replace(tzinfo=UTC)
        if last_published >= last_slot:
            return None

    logger.info("Posting slot at %s was missed (restart?) — catching up.", last_slot)
    return await publish_next(session, brand_id, publishers)


async def publish_by_id(
    session: AsyncSession,
    brand_id: int,
    post_id: int,
    publishers: list[Publisher] | None = None,
) -> Post | None:
    """Publish a specific approved post by ID. Returns post unchanged (not None) if not
    APPROVED; None if it doesn't exist or belongs to another brand."""
    post = await session.get(Post, post_id)
    if post is None or post.brand_id != brand_id:
        return None
    if post.status != PostStatus.APPROVED:
        return post
    if await prefs.mode(session, brand_id) == prefs.LEARNING:
        logger.info("Learning mode — post %s not published.", post_id)
        return post
    return await _do_publish(session, post, publishers)
