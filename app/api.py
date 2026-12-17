"""The mini app's JSON API (M13): ``/api/*``, one brand per caller.

Every route resolves its brand through ``owner``: Telegram-signed launch data (see
``app/webauth.py``) mapped to the brand whose chat is that user. The routes are thin: the
logic lives in the modules the chat console already calls.
"""

from __future__ import annotations

import datetime as dt
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    File,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import anchors, brands, distill, drive, holidays, prefs, stock, webauth
from app import scheduler as sched
from app.config import get_settings
from app.db import get_session
from app.llm import CaptionError
from app.models import (
    Anchor,
    AnchorKind,
    Brand,
    Decision,
    Feedback,
    Post,
    PostStatus,
    StockImage,
)
from app.notifier.telegram import bot_username
from app.pipeline import publish, queue, review
from app.schemas import BAN_REASON, REJECT_REASONS

router = APIRouter(prefix="/api")


async def owner(
    session: AsyncSession = Depends(get_session),
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=webauth.COOKIE),
) -> Brand:
    """The caller's brand, or 401: ``Authorization: tma <initData>`` inside Telegram, or the
    desktop session cookie ``POST /api/login`` set."""
    settings = get_settings()
    user_id = None
    scheme, _, data = (authorization or "").partition(" ")
    if scheme.lower() == "tma":
        user_id = webauth.init_data_user(data, settings.telegram_bot_token)
    elif session_cookie:
        user_id = webauth.session_user(session_cookie, settings.app_cookie_secret)
    brand = await brands.by_chat_id(session, user_id) if user_id is not None else None
    if brand is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    return brand


@router.get("/login")
async def login_config() -> dict[str, Any]:
    """What the desktop login page needs: the bot's username for the Login Widget."""
    return {"bot": await bot_username(get_settings())}


@router.post("/login")
async def login(
    payload: dict[str, Any], response: Response, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Telegram Login Widget payload → a 30-day session cookie for the brand's owner."""
    settings = get_settings()
    user_id = webauth.login_widget_user(payload, settings.telegram_bot_token)
    brand = await brands.by_chat_id(session, user_id) if user_id is not None else None
    if user_id is None or brand is None or not settings.app_cookie_secret:
        raise HTTPException(status_code=401, detail="unauthorized")
    response.set_cookie(
        webauth.COOKIE,
        webauth.sign_session(user_id, settings.app_cookie_secret),
        max_age=webauth.SESSION_DAYS * 86400,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return {"brand": brand.name}


@router.post("/logout")
async def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(webauth.COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return {"ok": True}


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


KEPT_SHOWN = 20  # ponytail: newest only; page it if the owner wants the whole archive


@router.get("/today")
async def today(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Open suggestions, failed posts and the last kept ones (newest first)."""

    async def of(status: PostStatus, limit: int | None = None) -> list[dict[str, Any]]:
        q = select(Post).where(Post.brand_id == brand.id, Post.status == status)
        return [item(p) for p in await session.scalars(q.order_by(Post.id.desc()).limit(limit))]

    return {
        "learning": await prefs.mode(session, brand.id) == prefs.LEARNING,
        "suggested": await of(PostStatus.SUGGESTED),
        "failed": await of(PostStatus.FAILED),
        "kept": await of(PostStatus.KEPT, KEPT_SHOWN),
    }


class Verdict(BaseModel):
    decision: Literal["approve", "keep", "reject", "almost"]
    reason: str | None = None


async def _sync_card(request: Request, brand: Brand, post: Post, **kw: Any) -> None:
    await request.app.state.notifier.for_brand(brand).sync_card(post, **kw)


@router.post("/posts/{post_id}/verdict")
async def verdict(
    post_id: int,
    body: Verdict,
    request: Request,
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
    if before != post.status:
        await _sync_card(request, brand, post, reason=body.reason, almost=body.decision == "almost")
    return {"post": item(post), "changed": before != post.status}


class Edit(BaseModel):
    lang: Literal["he", "en"]
    text: str


@router.post("/posts/{post_id}/edit")
async def edit(
    post_id: int,
    body: Edit,
    request: Request,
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
    await _sync_card(request, brand, edited)
    return {"post": item(edited)}


@router.post("/posts/{post_id}/retry")
async def retry(
    post_id: int,
    request: Request,
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    old = await _own(session, brand, post_id)
    try:
        new = await review.retry(session, brand, post_id, get_settings())
    except CaptionError as exc:
        raise HTTPException(status_code=502, detail=f"retry failed: {exc}") from exc
    if new is None:
        raise HTTPException(status_code=409, detail="only an 🤏 Almost post can be retried")
    notifier = request.app.state.notifier.for_brand(brand)
    await review.send_for_review(session, [new], notifier)
    await notifier.sync_retried(old, new.id)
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
    queued = [{**item(p), "slot": when[p.id].isoformat() if p.id in when else None} for p in posts]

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
    if (await _own(session, brand, post_id)).status != PostStatus.APPROVED:
        raise HTTPException(status_code=409, detail="post is not queued")
    if await prefs.mode(session, brand.id) == prefs.LEARNING:
        raise HTTPException(status_code=409, detail="learning mode — nothing publishes")
    post = await publish.publish_by_id(session, brand.id, post_id)
    assert post is not None
    if post.status not in (PostStatus.PUBLISHED, PostStatus.FAILED):
        raise HTTPException(status_code=409, detail=f"post is {post.status}, not approved")
    return {"post": item(post)}


@router.post("/posts/{post_id}/unqueue")
async def unqueue(
    post_id: int,
    request: Request,
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Take a post off the queue the way the /queue row's ❌ Drop does: a reject."""
    post = await _own(session, brand, post_id)
    if post.status != PostStatus.APPROVED:
        raise HTTPException(status_code=409, detail=f"post is {post.status}, not queued")
    # ponytail: the ticket says "keep", but /queue's ❌ (drop:<id>) rejects; matched to the chat.
    dropped = await review.handle_decision(session, brand.id, post_id, "reject")
    assert dropped is not None
    await _sync_card(request, brand, dropped)
    return {"post": item(dropped)}


# ─────────────────────────────── Library (CUT-91) ───────────────────────────────

GRID_PAGE = 30
UPLOAD_MAX = 30 * 1024 * 1024  # bytes per file; phone originals are well under this


@router.get("/stock")
async def stock_page(
    filter: Literal["unused", "used", "banned", "drive"] | None = None,  # noqa: A002 — the query name
    page: int = 0,
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    settings = get_settings()
    await stock.backfill_manual(session, brand, settings)
    await session.commit()
    items, page, pages = await stock.page_items(
        session, brand, settings, page, only=filter, size=GRID_PAGE
    )
    rows = {
        r.image_ref: r
        for r in await session.scalars(
            select(StockImage).where(
                StockImage.brand_id == brand.id,
                StockImage.image_ref.in_([it.ref for it in items]),
            )
        )
    }
    return {
        "counts": await stock.counts(session, brand, settings),
        "page": page,
        "pages": pages,
        "items": [
            {
                "hash": stock.ref_hash(it.ref),
                "name": Path(it.ref).name,
                "thumb_url": f"/api/stock/thumb/{stock.ref_hash(it.ref)}",
                "image_url": f"/media/{it.ref}",
                "used": it.used,
                "last_used": it.last_used.isoformat() if it.last_used else None,
                "banned": it.banned,
                "description": rows[it.ref].description if it.ref in rows else None,
                "source": rows[it.ref].source if it.ref in rows else "manual",
            }
            for it in items
        ],
    }


class StockAction(BaseModel):
    action: Literal["ban", "unban", "delete"]
    hashes: list[str]


@router.post("/stock/action")
async def stock_action(
    body: StockAction, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Ban / unban / delete one or more photos (the grid's multi-select). Per photo: ``ok``,
    or why not (``missing`` / ``in use``)."""
    settings = get_settings()
    results: dict[str, str] = {}
    for h in body.hashes:
        ref = stock.ref_for_hash(settings, brand, h)
        if ref is None:
            results[h] = "missing"
        elif body.action == "ban":
            await drive.ban(session, brand.id, ref)
            results[h] = "ok"
        elif body.action == "unban":
            await stock.unban_image(session, brand.id, ref)
            await session.commit()
            results[h] = "ok"
        else:
            problem = await stock.delete_image(session, brand, settings, ref)
            await session.commit()
            results[h] = problem or "ok"
    return {"results": results}


@router.post("/stock/upload")
async def upload(
    files: list[UploadFile] = File(...),
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Photos from the phone, through the same path as a chat upload."""
    settings = get_settings()
    saved = dupes = failed = 0
    for f in files:
        name = Path(f.filename or "photo.jpg").name
        content = await f.read(UPLOAD_MAX + 1)
        if Path(name).suffix.lower() not in stock.IMPORTABLE or len(content) > UPLOAD_MAX:
            failed += 1
            continue
        row, bad = await stock.save_upload(session, brand, settings, content, name, "app", None)
        saved += row is not None
        failed += bad
        dupes += row is None and not bad
    summary = stock.upload_summary(saved, dupes, failed)
    return {"saved": saved, "dupes": dupes, "failed": failed, "summary": summary}


@router.get("/drive")
async def drive_status(brand: Brand = Depends(owner)) -> dict[str, Any]:
    client = drive.client(get_settings())
    return {
        "enabled": client is not None,
        "share_with": client.email if client else None,
        "folder_id": brand.drive_folder_id,
        "synced_at": brand.drive_synced_at.isoformat() if brand.drive_synced_at else None,
    }


class DriveLink(BaseModel):
    link: str


@router.post("/drive")
async def drive_link(
    body: DriveLink, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    client = drive.client(get_settings())
    if client is None:
        return {"ok": False, "message": drive.OFF}
    ok, message = await drive.link_folder(session, brand, client, body.link)
    return {"ok": ok, "message": message}


@router.post("/drive/sync")
async def drive_sync(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    ok, message = await drive.sync_now(session, brand, get_settings())
    return {"ok": ok, "message": message}


@router.get("/anchors")
async def anchor_list(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Live ideas, yearly brand dates and accepted holidays, each with the posts it holds."""
    live = await anchors.live(session, brand.id)
    made: dict[int, list[dict[str, Any]]] = {}
    for p in await session.scalars(
        select(Post)
        .where(Post.anchor_id.in_([a.id for a, _ in live]), Post.status.in_(anchors.COMMITTED))
        .order_by(Post.id)
    ):
        made.setdefault(p.anchor_id or 0, []).append({"id": p.id, "status": p.status})
    return {
        "anchors": [
            {
                "id": a.id,
                "kind": a.kind,
                "text": a.text,
                "label": anchors.label(a),
                "date": a.event_date.isoformat() if a.event_date else None,
                "left": left,
                "posts": made.get(a.id, []),
            }
            for a, left in live
        ]
    }


class NewAnchor(BaseModel):
    text: str
    date: dt.date | None = None  # dt.: a field named ``date`` shadows the type in the class


@router.post("/anchors")
async def anchor_add(
    body: NewAnchor, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """No date = an idea (``/idea``); a date = a yearly brand date (``/date``)."""
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="empty text")
    kind = AnchorKind.DATE if body.date else AnchorKind.IDEA
    row = await anchors.add(session, brand.id, kind, text, event_date=body.date)
    return {"id": row.id, "label": anchors.label(row)}


@router.delete("/anchors/{anchor_id}")
async def anchor_delete(
    anchor_id: int, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    if not await anchors.delete(session, brand.id, anchor_id):
        raise HTTPException(status_code=404, detail="anchor not found")
    return {"deleted": anchor_id}


# ─────────────────────────────── Brand (CUT-92) ───────────────────────────────


@router.get("/brand")
async def brand_get(brand: Brand = Depends(owner)) -> dict[str, Any]:
    return {"text": brands.text(brand), "has_prev": brand.brand_text_prev is not None}


class BrandText(BaseModel):
    text: str


@router.put("/brand")
async def brand_put(
    body: BrandText, brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    if not body.text.strip():
        raise HTTPException(status_code=422, detail="empty brand text")
    if body.text != brand.brand_text:
        await brands.set_text(session, brand, body.text)
    return {"text": brand.brand_text, "has_prev": brand.brand_text_prev is not None}


@router.post("/brand/distill")
async def brand_distill(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """``/distill``'s proposal (one paid call). Nothing is written until ``…/apply``."""
    try:
        result = await distill.propose(session, get_settings(), brand)
    except CaptionError as exc:
        raise HTTPException(status_code=502, detail=f"distill failed: {exc}") from exc
    if isinstance(result, str):
        return {"message": result}
    return {
        "token": result.token,
        "proposal": result.new,
        "diff": result.diff,
        "rationale": result.rationale,
    }


@router.post("/brand/distill/{token}/{action}")
async def brand_distill_answer(
    token: str,
    action: Literal["apply", "discard"],
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if action == "discard":
        return {"message": distill.discard(token), "text": brands.text(brand)}
    return {"message": await distill.apply(session, brand, token), "text": brands.text(brand)}


async def _settings_view(session: AsyncSession, brand: Brand) -> dict[str, Any]:
    settings = get_settings()
    expire = await prefs.expire_days(session, brand.id)
    return {
        "post_times": prefs.format_slots(await prefs.posting_slots(session, brand.id, settings)),
        "generate": await prefs.generation_cron(session, brand.id, settings),
        "expire": prefs.NEVER if expire is None else str(expire),
        "calendar": await prefs.get(session, brand.id, holidays.CALENDAR, "off") == "on",
        "mode": await prefs.mode(session, brand.id),
        "tz": settings.schedule_tz,
        "publishing_live": settings.publishing_live,
    }


@router.get("/settings")
async def settings_get(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    return await _settings_view(session, brand)


class SettingsIn(BaseModel):
    """Any subset; each field goes through the validator ``/schedule`` / ``/mode`` uses."""

    post_times: str | None = None
    generate: str | None = None
    expire: str | None = None
    calendar: bool | None = None
    mode: Literal["live", "learning"] | None = None


@router.put("/settings")
async def settings_put(
    body: SettingsIn,
    request: Request,
    brand: Brand = Depends(owner),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    settings = get_settings()
    scheduler = getattr(request.app.state, "scheduler", None)
    try:  # validate everything before writing anything
        slots = prefs.parse_slots(body.post_times) if body.post_times is not None else None
        cron = prefs.parse_generation(body.generate) if body.generate is not None else None
        expire = prefs.parse_expire(body.expire) if body.expire is not None else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.mode is not None and body.mode != await prefs.mode(session, brand.id):
        await sched.set_mode(session, scheduler, brand.id, body.mode)
    if slots is not None:
        await sched.set_slots(session, scheduler, brand.id, slots, settings)
    if cron is not None:
        await sched.set_generation(session, scheduler, brand.id, cron, settings)
    if expire is not None:
        await prefs.set(session, brand.id, prefs.EXPIRE_DAYS, expire)
    if body.calendar is not None:
        await prefs.set(session, brand.id, holidays.CALENDAR, "on" if body.calendar else "off")
    return await _settings_view(session, brand)


INSIGHT_DAYS = 30
_REASON_LABELS = {**REJECT_REASONS, BAN_REASON: "🚫 Ban image"}


@router.get("/insight")
async def insight(
    brand: Brand = Depends(owner), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Cost this and last month, verdict rates and the top reasons over 30 days."""
    now = datetime.now(ZoneInfo(get_settings().schedule_tz))
    this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month = (this_month - timedelta(days=1)).replace(day=1)

    async def cost(start: datetime, end: datetime) -> float:
        # ponytail: posts only — a batch's cost_usd is the sum of its posts, adding both
        # would count every caption twice.
        total = await session.scalar(
            select(func.sum(Post.cost_usd)).where(
                Post.brand_id == brand.id,
                Post.created_at >= start.astimezone(UTC),
                Post.created_at < end.astimezone(UTC),
            )
        )
        return round(float(total or 0), 2)

    since = (now - timedelta(days=INSIGHT_DAYS)).astimezone(UTC)
    rows = await session.execute(
        select(Feedback.decision, Post.status, func.count(func.distinct(Feedback.post_id)))
        .join(Post, Post.id == Feedback.post_id)
        .where(Feedback.brand_id == brand.id, Feedback.created_at >= since)
        .group_by(Feedback.decision, Post.status)
    )
    counts = {"approve": 0, "keep": 0, "reject": 0, "almost": 0}
    for decision, status, n in rows.tuples():
        if decision == Decision.APPROVE:
            counts["keep" if status == PostStatus.KEPT else "approve"] += n
        else:
            counts[str(decision)] += n
    total = sum(counts.values())
    reasons = await session.execute(
        select(Feedback.reason, func.count())
        .where(
            Feedback.brand_id == brand.id,
            Feedback.created_at >= since,
            Feedback.decision.in_((Decision.REJECT, Decision.ALMOST)),
            Feedback.reason.is_not(None),
        )
        .group_by(Feedback.reason)
        .order_by(func.count().desc(), Feedback.reason)
        .limit(3)
    )
    return {
        "cost_this_month": await cost(this_month, now + timedelta(seconds=1)),
        "cost_last_month": await cost(last_month, this_month),
        "days": INSIGHT_DAYS,
        "counts": counts,
        "rates": {k: round(v / total, 2) if total else 0 for k, v in counts.items()},
        "top_reasons": [
            {"reason": r, "label": _REASON_LABELS.get(r or "", r), "n": n}
            for r, n in reasons.tuples()
        ],
    }
