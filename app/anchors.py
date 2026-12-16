"""Anchors (M12): what the owner wants posts to be about — see PRODUCT_SPEC §3.

An ``idea`` (``/idea`` or a photo caption) or a ``holiday`` (a ✅ on a calendar card) is due
until ``uses_left`` of its posts are committed. ``date`` rows are yearly brand dates: the
calendar asks about them each year and a ✅ creates a ``holiday`` anchor for that year.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Anchor, AnchorKind, Post, PostStatus

# Same rule as stock._pools: committed posts plus a pending 🔁 retry hold their anchor.
_COMMITTED = (PostStatus.APPROVED, PostStatus.KEPT, PostStatus.PUBLISHING, PostStatus.PUBLISHED)
DUE_FROM, DUE_TO = 3, 10  # a dated anchor is due this many days before its date


async def add(
    session: AsyncSession,
    brand_id: int,
    kind: AnchorKind,
    text: str,
    *,
    event_date: date | None = None,
    image_ref: str | None = None,
    uses_left: int = 1,
) -> Anchor:
    row = Anchor(
        brand_id=brand_id,
        kind=kind,
        text=text,
        event_date=event_date,
        image_ref=image_ref,
        uses_left=uses_left,
    )
    session.add(row)
    await session.commit()
    return row


async def spent(session: AsyncSession, brand_id: int) -> dict[int, int]:
    """anchor id → how many of its posts hold it (committed, or a pending retry)."""
    held = or_(
        Post.status.in_(_COMMITTED),
        and_(Post.status == PostStatus.SUGGESTED, Post.retry_of.is_not(None)),
    )
    rows = await session.execute(
        select(Post.anchor_id, func.count())
        .where(Post.brand_id == brand_id, Post.anchor_id.is_not(None), held)
        .group_by(Post.anchor_id)
    )
    return {a: n for a, n in rows.tuples() if a is not None}


async def live(session: AsyncSession, brand_id: int) -> list[tuple[Anchor, int]]:
    """Every undeleted anchor with its remaining uses, oldest first. ``date`` rows are
    always listed (they recur); ideas and holidays drop out once spent."""
    rows = (
        await session.scalars(
            select(Anchor)
            .where(Anchor.brand_id == brand_id, Anchor.deleted_at.is_(None))
            .order_by(Anchor.id)
        )
    ).all()
    used = await spent(session, brand_id)
    out = []
    for a in rows:
        left = a.uses_left - used.get(a.id, 0)
        if a.kind == AnchorKind.DATE or left > 0:
            out.append((a, max(left, 0)))
    return out


async def due(session: AsyncSession, brand_id: int, today: date) -> list[Anchor]:
    """Anchors a batch should write about, one entry per remaining use: dated ones 3–10
    days ahead (earliest first), then ideas (oldest first)."""
    dated, ideas = [], []
    for a, left in await live(session, brand_id):
        if a.kind == AnchorKind.HOLIDAY and a.event_date is not None:
            if today + timedelta(DUE_FROM) <= a.event_date <= today + timedelta(DUE_TO):
                dated += [a] * left
        elif a.kind == AnchorKind.IDEA:
            ideas += [a] * left
    dated.sort(key=lambda a: a.event_date or today)
    return dated + ideas


async def delete(session: AsyncSession, brand_id: int, anchor_id: int) -> bool:
    row = await session.get(Anchor, anchor_id)
    if row is None or row.brand_id != brand_id or row.deleted_at is not None:
        return False
    row.deleted_at = datetime.now(UTC)
    await session.commit()
    return True


def prompt_text(a: Anchor) -> str:
    """The subject the caption prompt gets."""
    return f"{a.text} (date: {a.event_date.isoformat()})" if a.event_date else a.text


def label(a: Anchor) -> str:
    """One line for the review card and the /stock list."""
    if a.kind == AnchorKind.IDEA:
        return f"💡 {a.text}"
    icon = "🕎" if "chanuka" in a.text.lower() or "חנוכה" in a.text else "📅"
    return f"{icon} {a.text} · {a.event_date:%b %d}" if a.event_date else f"{icon} {a.text}"
