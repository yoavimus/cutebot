"""FastAPI app — HTTP surface (health, Telegram webhook, dev triggers) + scheduler host."""

from __future__ import annotations

import io
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import api, brands, render
from app.config import Settings, get_settings
from app.db import SessionLocal, get_session, init_db
from app.models import Post, PostStatus
from app.notifier.telegram import (
    TelegramNotifier,
    _set_webhook,
    process_callback,
    process_message,
    set_menu_button,
)
from app.pipeline import generate, publish, queue, review
from app.scheduler import build_scheduler, load_schedule

logger = logging.getLogger(__name__)


def check_prod_config(settings: Settings) -> None:
    """Refuse to boot in production with a guessable or missing secret."""
    if not settings.is_dev and settings.telegram_webhook_secret == "cutebot-webhook-secret":
        raise RuntimeError(
            "TELEGRAM_WEBHOOK_SECRET is still the default value — set a random secret "
            "before running in production (anyone could forge webhook callbacks)."
        )
    if not settings.is_dev and len(settings.app_cookie_secret) < 32:
        raise RuntimeError(
            "APP_COOKIE_SECRET is missing or shorter than 32 characters — set a random "
            "secret before running in production (it signs the mini app's login cookie)."
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    check_prod_config(settings)
    if settings.is_dev:
        await init_db()
    try:  # before load_schedule: it reads brand 1's prefs
        async with SessionLocal() as session:
            await brands.ensure_default(session, settings)
    except Exception:  # load_schedule then fails closed (learning mode + the DM below)
        logger.exception("Could not ensure the default brand.")
    # The process-wide notifier addresses the env chat — only for the boot warning below.
    notifier = TelegramNotifier(settings)
    # Fail closed: unreadable settings → learning mode (slots paused, no catch-up) + a DM.
    schedule = await load_schedule(SessionLocal, settings)
    async with SessionLocal() as session:
        tenants = await brands.all_brands(session)
        for brand in tenants:
            await publish.recover_orphaned(session, brand.id, notifier.for_brand(brand), settings)
            if not schedule.degraded:
                await publish.catch_up_missed_slot(session, brand.id, settings)
    scheduler = build_scheduler(SessionLocal, notifier, settings, schedule)
    notifier.scheduler = scheduler
    scheduler.start()
    if schedule.degraded:
        try:
            await notifier.send_message(
                "⚠️ Could not read settings at startup — running in LEARNING mode "
                "(nothing publishes). Fix the database, then /mode live."
            )
        except Exception:
            logger.exception("Could not DM the settings warning.")
    app.state.notifier = notifier
    app.state.scheduler = scheduler
    if not settings.is_dev and settings.telegram_webhook_base:
        await _set_webhook()
        for brand in tenants:
            await notifier.for_brand(brand).set_my_commands()
    if not settings.is_dev and settings.public_base_url and settings.telegram_bot_token:
        await set_menu_button(settings)  # the chat's menu button opens the mini app
    live = settings.publishing_live
    # warning-level so the publish mode is always visible in prod logs (root logger is
    # at WARNING there — app INFO is filtered). ponytail: elevate this one banner rather
    # than reconfigure global logging.
    logger.warning(
        "CuteBot started (env=%s, mode=%s%s) — publishing %s.",
        settings.app_env,
        schedule.mode,
        ", settings unreadable" if schedule.degraded else "",
        "LIVE (real Instagram)" if live else "DRY-RUN (stub, nothing posted)",
    )
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)


app = FastAPI(title="CuteBot", version="0.1.0", lifespan=lifespan)
app.include_router(api.router)

_STATIC = Path(__file__).parent / "static"
app.mount("/app/static", StaticFiles(directory=_STATIC), name="static")


@app.get("/app")
async def mini_app() -> FileResponse:
    """The mini app (M13): one static page; data comes from ``/api``."""
    return FileResponse(_STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


# Instagram fetches slides only while the post is PUBLISHING; unpublished text stays private.
_SLIDE_STATUSES = {PostStatus.PUBLISHING, PostStatus.PUBLISHED}


@app.get("/media/slide/{post_id}/{n}")
async def get_slide(
    post_id: int, n: int, session: AsyncSession = Depends(get_session)
) -> Response:
    """Slide ``n`` (1-based) of a text carousel, rendered on request (CUT-87): Instagram
    fetches one child image per slide. Only queued or published posts: suggestions stay
    private until the owner approves them."""
    settings = get_settings()
    post = await session.get(Post, post_id)
    slides = (post.carousel or {}).get("slides", []) if post is not None else []
    if post is None or post.status not in _SLIDE_STATUSES or not 1 <= n <= len(slides):
        raise HTTPException(status_code=404, detail="not found")
    path = render.resolve_media_path(post.image_ref, settings)
    if path is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(
        content=render.slide_jpeg(path, slides[n - 1], n, len(slides)), media_type="image/jpeg"
    )


@app.get("/media/{image_ref:path}")
async def get_media(image_ref: str) -> Response:
    """Serve a stock image as JPEG — the public URL Instagram Graph fetches (M7.2)."""
    path = render.resolve_media_path(image_ref, get_settings())
    if path is None:
        raise HTTPException(status_code=404, detail="not found")
    with Image.open(path) as img:
        buf = io.BytesIO()
        render.prepare_ig_image(img).save(buf, format="JPEG")
    return Response(content=buf.getvalue(), media_type="image/jpeg")


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """Receive Telegram callback queries (Approve/Reject) and apply the decision."""
    settings = get_settings()
    if x_telegram_bot_api_secret_token != settings.telegram_webhook_secret:
        raise HTTPException(status_code=403, detail="bad webhook secret")

    update = await request.json()
    notifier: TelegramNotifier = request.app.state.notifier
    cb = update.get("callback_query")
    msg = update.get("message")
    if cb:
        await process_callback(session, notifier, cb, settings)
    elif msg:
        await process_message(session, notifier, msg, settings)
    else:
        return {"ok": True, "ignored": "no callback_query or message"}
    return {"ok": True}


# --------------------------------------------------------------- dev-only triggers


def _post_summary(post: Post) -> dict[str, Any]:
    """Compact post dict for dev responses."""
    he = post.caption_he
    en = post.caption_en
    return {
        "id": post.id,
        "status": post.status,
        "queue_position": post.queue_position,
        "brand_id": post.brand_id,
        "batch_id": post.batch_id,
        "decided_at": post.decided_at.isoformat() if post.decided_at else None,
        "published_at": post.published_at.isoformat() if post.published_at else None,
        "image_ref": post.image_ref,
        "caption_he": (he[:80] + "…") if len(he) > 80 else he,
        "caption_en": (en[:80] + "…") if len(en) > 80 else en,
    }


@app.get("/dev/status")
async def dev_status(
    status: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_dev()
    q = select(Post).order_by(Post.id.desc()).limit(20)
    if status:
        try:
            q = q.where(Post.status == PostStatus(status))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"unknown status {status!r}") from None
    posts = (await session.scalars(q)).all()
    return {"posts": [_post_summary(p) for p in posts]}


@app.post("/dev/generate")
async def dev_generate(
    request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    _require_dev()
    brand = await brands.default(session)
    posts = await generate.generate_batch(session, brand)
    await review.send_for_review(session, posts, request.app.state.notifier.for_brand(brand))
    return {"generated": [_post_summary(p) for p in posts]}


@app.post("/dev/publish-next")
async def dev_publish_next(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    _require_dev()
    post = await publish.publish_next(session, (await brands.default(session)).id)
    return {"published": _post_summary(post) if post else None}


@app.post("/dev/run-cycle")
async def dev_run_cycle(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Generate → auto-approve → publish. One-shot dev cycle; never reachable in prod."""
    _require_dev()
    brand = await brands.default(session)
    posts = await generate.generate_batch(session, brand)
    generated = [_post_summary(p) for p in posts]
    for p in posts:
        await review.handle_decision(session, brand.id, p.id, "approve")
    published: list[dict[str, Any]] = []
    while True:
        post = await publish.publish_next(session, brand.id)
        if post is None:
            break
        published.append(_post_summary(post))
    return {"generated": generated, "published": published}


@app.post("/dev/requeue/{post_id}")
async def dev_requeue(post_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    _require_dev()
    post = await session.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="post not found")
    await queue.requeue(session, post)
    await session.commit()
    return {"requeued": post_id, "queue_position": post.queue_position}


def _require_dev() -> None:
    if not get_settings().is_dev:
        raise HTTPException(status_code=404, detail="not found")
