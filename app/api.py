"""The mini app's JSON API (M13): ``/api/*``, one brand per caller.

Every route resolves its brand through ``owner``: Telegram-signed launch data (see
``app/webauth.py``) mapped to the brand whose chat is that user. The routes are thin: the
logic lives in the modules the chat console already calls.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import anchors, brands, drive, holidays, prefs, stock, webauth
from app.config import get_settings
from app.db import get_session
from app.llm import CaptionError
from app.models import Anchor, AnchorKind, Brand, Post, PostStatus
from app.pipeline import publish, queue, review
from app.schemas import BAN_REASON, REJECT_REASONS

router = APIRouter(prefix="/api")


async def owner(
    session: AsyncSession = Depends(get_session),
    authorization: str | None = Header(default=None),
) -> Brand:
    """The caller's brand, or 401. ``Authorization: tma <initData>``."""
    user_id = None
    scheme, _, data = (authorization or "").partition(" ")
    if scheme.lower() == "tma":
        user_id = webauth.init_data_user(data, get_settings().telegram_bot_token)
    brand = await brands.by_chat_id(session, user_id) if user_id is not None else None
    if brand is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    return brand


def item(post: Post) -> dict[str, Any]:
    """One post as the app shows it."""
    return {
        "id": post.id,
        "status": post.status,
        "image_url": f"/media/{post.image_ref}",
        "thumb_url": f"/api/stock/thumb/{stock.ref_hash(post.image_ref)}",
        "caption_he": post.caption_he,
        "caption_en": post.caption_en,
        "anchor": anchors.label(post.anchor) if post.anchor else None,
        "format": post.format,
        "queue_position": post.queue_position,
    }


async def _own(session: AsyncSession, brand: Brand, post_id: int) -> Post:
    post = await review.own_post(session, brand.id, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="post not found")
    return post


@router.get("/stock/thumb/{ref_hash}")
async def thumb(ref_hash: str, brand: Brand = Depends(owner)) -> Response:
    settings = get_settings()
    ref = stock.ref_for_hash(settings, brand, ref_hash)
    if ref is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(
        stock.thumbnail(Path(settings.stock_images_dir) / ref),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/me")
async def me(brand: Brand = Depends(owner)) -> dict[str, Any]:
    return {
        "brand": brand.name,
        "reasons": REJECT_REASONS,
        "ban_reason": BAN_REASON,
    }


@router.get("/today")
async def today(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Open suggestions (newest first) and failed posts."""

    async def of(status: PostStatus) -> list[dict[str, Any]]:
        q = select(Post).where(Post.brand_id == brand.id, Post.status == status)
        return [item(p) for p in await session.scalars(q.order_by(Post.id.desc()))]

    return {"suggested": await of(PostStatus.SUGGESTED), "failed": await of(PostStatus.FAILED)}


class Verdict(BaseModel):
    decision: Literal["approve", "keep", "reject", "almost"]
    reason: str | None = None


@router.post("/posts/{post_id}/verdict")
async def verdict(
    post_id: int,
    body: Verdict,
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    allowed = set(REJECT_REASONS) | ({BAN_REASON} if body.decision == "reject" else set())
    if body.reason is not None and (
        body.decision not in ("reject", "almost") or body.reason not in allowed
    ):
        raise HTTPException(status_code=422, detail="bad reason")
    before = (await _own(session, brand, post_id)).status
    post = await review.handle_decision(session, brand.id, post_id, body.decision, body.reason)
    assert post is not None
    if body.reason == BAN_REASON and post.status == PostStatus.REJECTED:
        await drive.ban(session, brand.id, post.image_ref)
    return {"post": item(post), "changed": before != post.status}


class Edit(BaseModel):
    lang: Literal["he", "en"]
    text: str


@router.post("/posts/{post_id}/edit")
async def edit(
    post_id: int,
    body: Edit,
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if not body.text.strip():
        raise HTTPException(status_code=422, detail="empty caption")
    post = await _own(session, brand, post_id)
    if post.status not in (PostStatus.SUGGESTED, PostStatus.APPROVED):
        raise HTTPException(status_code=409, detail=f"post is {post.status}")
    edited = await review.apply_edit(session, brand.id, post_id, body.lang, body.text.strip())
    assert edited is not None
    return {"post": item(edited)}


@router.post("/posts/{post_id}/retry")
async def retry(
    post_id: int, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    await _own(session, brand, post_id)
    try:
        new = await review.retry(session, brand, post_id, get_settings())
    except CaptionError as exc:
        raise HTTPException(status_code=502, detail=f"retry failed: {exc}") from exc
    if new is None:
        raise HTTPException(status_code=409, detail="only an 🤏 Almost post can be retried")
    return {"post": item(new)}


@router.post("/posts/{post_id}/requeue")
async def requeue(
    post_id: int, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    post = await _own(session, brand, post_id)
    if post.status != PostStatus.FAILED:
        raise HTTPException(status_code=409, detail=f"post is {post.status}, not failed")
    await queue.requeue(session, post)
    await session.commit()
    return {"post": item(post)}


# ─────────────────────────────── Calendar (CUT-90) ───────────────────────────────

HORIZON_DAYS = 14
_KIND = {"d": "date", "h": "holiday"}  # holidays.Event keys: "d:<anchor id>" / "h:<name>"


@router.get("/calendar")
async def calendar(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """The next 14 days: the queue with each post's projected slot, dated anchors, holidays
    (when the calendar is on) and failed posts."""
    settings = get_settings()
    now = datetime.now(ZoneInfo(settings.schedule_tz))
    learning = await prefs.mode(session, brand.id) == prefs.LEARNING
    posts = await queue.approved(session, brand.id)
    slots = await prefs.posting_slots(session, brand.id, settings)
    when = {} if learning else queue.project(posts, slots, now, HORIZON_DAYS)
    queued = [
        {**item(p), "slot": when[p.id].isoformat() if p.id in when else None} for p in posts
    ]

    days = [now.date() + timedelta(days=d) for d in range(HORIZON_DAYS)]
    held = await session.scalars(  # spent ones too: the date is still on the calendar
        select(Anchor).where(
            Anchor.brand_id == brand.id,
            Anchor.kind == AnchorKind.HOLIDAY,
            Anchor.deleted_at.is_(None),
            Anchor.event_date.between(days[0], days[-1]),
        )
    )
    dated: list[dict[str, Any]] = [
        {"date": a.event_date.isoformat(), "label": anchors.label(a), "kind": a.kind}
        for a in held
        if a.event_date
    ]
    calendar_on = await prefs.get(session, brand.id, holidays.CALENDAR, "off") == "on"
    for day in days:
        events = await holidays.brand_dates_on(session, brand.id, day)
        if calendar_on:
            events += holidays.holidays_starting(day)
        dated += [
            {"date": day.isoformat(), "label": ev.text, "kind": _KIND[ev.key[0]]} for ev in events
        ]

    failed = await session.scalars(
        select(Post)
        .where(Post.brand_id == brand.id, Post.status == PostStatus.FAILED)
        .order_by(Post.id.desc())
    )
    return {
        "learning": learning,
        "calendar_on": calendar_on,
        "queue": queued,
        "dated": sorted(dated, key=lambda d: d["date"]),
        "failed": [item(p) for p in failed],
    }


class Move(BaseModel):
    direction: Literal["up", "down"]


@router.post("/posts/{post_id}/move")
async def move(
    post_id: int,
    body: Move,
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    post = await _own(session, brand, post_id)
    if post.status != PostStatus.APPROVED:
        raise HTTPException(status_code=409, detail=f"post is {post.status}, not queued")
    return {"moved": await queue.move(session, post, body.direction)}


@router.post("/posts/{post_id}/publish-now")
async def publish_now(
    post_id: int, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    await _own(session, brand, post_id)
    if await prefs.mode(session, brand.id) == prefs.LEARNING:
        raise HTTPException(status_code=409, detail="learning mode — nothing publishes")
    post = await publish.publish_by_id(session, brand.id, post_id)
    assert post is not None
    if post.status not in (PostStatus.PUBLISHED, PostStatus.FAILED):
        raise HTTPException(status_code=409, detail=f"post is {post.status}, not approved")
    return {"post": item(post)}


@router.post("/posts/{post_id}/unqueue")
async def unqueue(
    post_id: int, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Take a post off the queue the way the /queue row's ❌ Drop does: a reject."""
    post = await _own(session, brand, post_id)
    if post.status != PostStatus.APPROVED:
        raise HTTPException(status_code=409, detail=f"post is {post.status}, not queued")
    # ponytail: the ticket says "keep", but /queue's ❌ (drop:<id>) rejects; matched to the chat.
    dropped = await review.handle_decision(session, brand.id, post_id, "reject")
    assert dropped is not None
    return {"post": item(dropped)}
