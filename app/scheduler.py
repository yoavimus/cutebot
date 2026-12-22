"""In-process APScheduler wiring — generation + posting-slot jobs. No Redis/worker (v1).

Cron and slots come from ``app.prefs`` (DB row, else env) so the owner can change them
from the bot; ``apply_slots`` / ``apply_mode`` / ``reschedule_generation`` mutate the
running scheduler in place — no restart. ponytail: one process-wide schedule (brand 1's
prefs) until M13; each tick loops over every brand, and each brand's own mode still gates
its publishing at the doors (``publish_next``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import brands, drive, holidays, prefs, stock
from app.config import Settings
from app.models import Brand
from app.notifier.base import Notifier
from app.pipeline import generate, publish, queue, review

logger = logging.getLogger(__name__)

_POSTING_PREFIX = "posting-"


class CuteScheduler(AsyncIOScheduler):
    """AsyncIOScheduler that remembers the posting-slot job body so slots can be re-applied."""

    posting_tick: Callable[[], Awaitable[None]]


@dataclass
class Schedule:
    """What the scheduler should run at boot. ``degraded`` = settings were unreadable."""

    mode: str
    generation_cron: str
    slots: list[tuple[int, int]]
    degraded: bool = False


async def load_schedule(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
) -> Schedule:
    """Read mode/cron/slots from prefs. **Fails closed**: any error → learning mode + env."""
    try:
        async with sessionmaker() as session:
            brand_id = (await brands.default(session)).id
            return Schedule(
                mode=await prefs.mode(session, brand_id),
                generation_cron=await prefs.generation_cron(session, brand_id, settings),
                slots=await prefs.posting_slots(session, brand_id, settings),
            )
    except Exception:
        logger.exception("Could not read settings — starting in LEARNING mode (fail closed).")
        return Schedule(
            mode=prefs.LEARNING,
            generation_cron=settings.generation_cron,
            slots=settings.posting_slots_list,
            degraded=True,
        )


def apply_slots(
    scheduler: CuteScheduler,
    slots: list[tuple[int, int]],
    tz: str,
    *,
    paused: bool = False,
) -> None:
    """Make the ``posting-HHMM`` jobs exactly ``slots`` (add new, drop stale)."""
    wanted = {f"{_POSTING_PREFIX}{h:02d}{m:02d}": (h, m) for h, m in slots}
    for job in scheduler.get_jobs():
        if job.id.startswith(_POSTING_PREFIX) and job.id not in wanted:
            scheduler.remove_job(job.id)
    for job_id, (hh, mm) in wanted.items():
        extra = {"next_run_time": None} if paused else {}  # None = added paused
        scheduler.add_job(
            scheduler.posting_tick,
            CronTrigger(hour=hh, minute=mm, timezone=tz),
            id=job_id,
            replace_existing=True,
            misfire_grace_time=3600,
            **extra,
        )


def apply_mode(scheduler: CuteScheduler, mode: str) -> None:
    """learning → pause every posting-slot job (kept, not removed); live → resume them."""
    for job in scheduler.get_jobs():
        if job.id.startswith(_POSTING_PREFIX):
            if mode == prefs.LEARNING:
                job.pause()
            else:
                job.resume()


def reschedule_generation(scheduler: CuteScheduler, cron: str, tz: str) -> None:
    scheduler.reschedule_job("generation", trigger=CronTrigger.from_crontab(cron, timezone=tz))


# ─── owner edits (chat /schedule · /mode and the mini app's settings form share these) ───


async def set_slots(
    session: AsyncSession,
    scheduler: CuteScheduler | None,
    brand_id: int,
    slots: list[tuple[int, int]],
    settings: Settings,
) -> None:
    await prefs.set(session, brand_id, prefs.POSTING_SLOTS, prefs.format_slots(slots))
    if scheduler is not None:
        paused = await prefs.mode(session, brand_id) == prefs.LEARNING
        apply_slots(scheduler, slots, settings.schedule_tz, paused=paused)


async def set_generation(
    session: AsyncSession,
    scheduler: CuteScheduler | None,
    brand_id: int,
    cron: str,
    settings: Settings,
) -> None:
    await prefs.set(session, brand_id, prefs.GENERATION_CRON, cron)
    if scheduler is not None:
        reschedule_generation(scheduler, cron, settings.schedule_tz)


async def reset_schedule(
    session: AsyncSession, scheduler: CuteScheduler | None, brand_id: int, settings: Settings
) -> None:
    """Back to the env slots and generation time."""
    await prefs.delete(session, brand_id, prefs.POSTING_SLOTS)
    await prefs.delete(session, brand_id, prefs.GENERATION_CRON)
    if scheduler is not None:
        paused = await prefs.mode(session, brand_id) == prefs.LEARNING
        apply_slots(scheduler, settings.posting_slots_list, settings.schedule_tz, paused=paused)
        reschedule_generation(scheduler, settings.generation_cron, settings.schedule_tz)


async def set_mode(
    session: AsyncSession, scheduler: CuteScheduler | None, brand_id: int, mode: str
) -> None:
    """learning pauses the posting slots, live resumes them."""
    await prefs.set(session, brand_id, prefs.MODE, mode)
    if scheduler is not None:
        apply_mode(scheduler, mode)


def next_runs(scheduler: CuteScheduler) -> dict[str, datetime | None]:
    """job id → next fire time (None = paused)."""
    return {job.id: getattr(job, "next_run_time", None) for job in scheduler.get_jobs()}


def holidays_card(ev: holidays.Event) -> tuple[str, list[list[dict[str, str]]]]:
    """The calendar ask (M12.3): ``cal:<1|2|no|never>:<key>:<yyyymmdd>`` — stateless, the
    key and date ride in the callback data."""
    icon = "🕎" if ev.key == "h:Chanuka" else "📅"
    tail = f"{ev.key}:{ev.when:%Y%m%d}"

    def btn(label: str, what: str) -> dict[str, str]:
        return {"text": label, "callback_data": f"cal:{what}:{tail}"}

    text = f"{icon} {ev.text} in {holidays.ASK_DAYS} days ({ev.when:%a %d %b}) — post about it?"
    return text, [[btn("✅ 1", "1"), btn("✅ 2", "2"), btn("❌", "no"), btn("🚫 never", "never")]]


def build_scheduler(
    sessionmaker: async_sessionmaker[AsyncSession],
    notifier: Notifier,
    settings: Settings,
    schedule: Schedule | None = None,
) -> CuteScheduler:
    """Create a scheduler with the generation cron and one job per posting slot.

    ``schedule`` (from :func:`load_schedule`) overrides the env defaults; learning mode
    adds the slot jobs paused so nothing can fire between ``start()`` and the first read.
    """
    schedule = schedule or Schedule(
        mode=prefs.LIVE,
        generation_cron=settings.generation_cron,
        slots=settings.posting_slots_list,
    )
    tz = settings.schedule_tz
    scheduler = CuteScheduler(timezone=tz)

    async def generation_tick() -> None:
        async with sessionmaker() as session:
            tenants = await brands.all_brands(session)
        for brand in tenants:  # a session per brand: one failure must not starve the others
            try:
                async with sessionmaker() as session:
                    to_owner = notifier.for_brand(brand)
                    waiting: list[str] = []
                    posts = await generate.generate_batch(session, brand, waiting=waiting)
                    await review.send_for_review(session, posts, to_owner)
                    warning = await stock.low_stock_message(
                        session, brand, settings, len(posts), settings.batch_size, waiting
                    )
                    if warning:
                        await to_owner.send_message(warning)
            except Exception:
                logger.exception("Generation failed for brand %s.", brand.id)
            if brand.drive_folder_id and (client := drive.client(settings)) is not None:
                try:  # after generation, as planned: new photos feed tomorrow's batch
                    async with sessionmaker() as session:
                        await drive.sync(session, brand, settings, client)
                except Exception:
                    logger.exception("Drive sync failed for brand %s.", brand.id)

    async def posting_tick() -> None:
        async with sessionmaker() as session:
            tenants = await brands.all_brands(session)
        for brand in tenants:
            try:
                async with sessionmaker() as session:
                    await _drop_past(session, brand)
                    await publish.publish_next(session, brand.id)
            except Exception:
                logger.exception("Publishing failed for brand %s.", brand.id)

    async def trash_tick() -> None:
        logger.info("Stock trash purge: %d file(s) removed.", stock.purge_trash(settings))

    async def describe_tick() -> None:
        """Nightly: describe photos that have no description yet (M12.2)."""
        async with sessionmaker() as session:
            tenants = await brands.all_brands(session)
        for brand in tenants:
            try:
                async with sessionmaker() as session:
                    n = await stock.describe_missing(session, brand, settings)
                logger.info("Described %d photo(s) for brand %s.", n, brand.id)
            except Exception:
                logger.exception("Describing photos failed for brand %s.", brand.id)

    async def _drop_past(session: AsyncSession, brand: Brand) -> None:
        for post in await queue.expire_past(session, brand.id):
            text = post.anchor.text if post.anchor else f"#{post.id}"
            await notifier.for_brand(brand).send_message(f"⌛ {text} post expired, dropped.")

    async def daily_tick() -> None:
        """Owner-facing daily job (M12): expire stale suggestions and past-dated posts, then
        ask about the calendar events a week ahead."""
        async with sessionmaker() as session:
            tenants = await brands.all_brands(session)
        for brand in tenants:
            try:
                async with sessionmaker() as session:
                    n = await review.expire_suggestions(session, brand.id)
                    await _drop_past(session, brand)
                    events = await holidays.to_ask(session, brand.id, queue.today_local())
                to_owner = notifier.for_brand(brand)
                if n:
                    await to_owner.send_message(
                        f"⌛ Expired {n} unreviewed suggestion{'s' if n != 1 else ''} "
                        "(older than the limit in /schedule)."
                    )
                for ev in events:
                    text, keyboard = holidays_card(ev)
                    await to_owner.send_message(text, keyboard=keyboard)
            except Exception:
                logger.exception("Daily job failed for brand %s.", brand.id)

    scheduler.posting_tick = posting_tick
    scheduler.add_job(
        describe_tick,
        CronTrigger(hour=3, minute=45, timezone=tz),
        id="describe-stock",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        daily_tick,
        # a waking hour, not next to the 03:30 purge: this one DMs the owner
        CronTrigger(hour=8, minute=0, timezone=tz),
        id="daily",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        trash_tick,
        CronTrigger(hour=3, minute=30, timezone=tz),
        id="trash-purge",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        generation_tick,
        CronTrigger.from_crontab(schedule.generation_cron, timezone=tz),
        id="generation",
        replace_existing=True,
        misfire_grace_time=300,
    )
    apply_slots(scheduler, schedule.slots, tz, paused=schedule.mode == prefs.LEARNING)

    logger.info(
        "Scheduler built: mode=%s generation=%r, posting_slots=%s",
        schedule.mode,
        schedule.generation_cron,
        schedule.slots,
    )
    return scheduler
