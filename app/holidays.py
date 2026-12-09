"""The calendar (M12.3): Israeli holidays from pyluach plus the brand's yearly dates.

Opt-in per brand (settings key ``calendar``). Once a day the bot asks about every event
exactly :data:`ASK_DAYS` days ahead; a ✅ becomes a ``holiday`` anchor. 🚫 stores
``calendar_never:<key>``; ``calendar_asked:<key>`` holds the year last asked, so an event is
never asked twice in a year.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from pyluach import dates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import prefs
from app.models import Anchor, AnchorKind

CALENDAR = "calendar"
NEVER_PREFIX = "calendar_never:"
ASKED_PREFIX = "calendar_asked:"
ASK_DAYS = 7


@dataclass
class Event:
    key: str  # "h:<pyluach English name>" or "d:<anchor id>"
    text: str
    when: date


def _festival(day: date) -> tuple[str, str] | None:
    """(English, Hebrew) name of the Israeli festival on ``day``; fast days excluded."""
    heb = dates.GregorianDate(day.year, day.month, day.day).to_heb()
    name = heb.festival(israel=True)
    return (name, heb.festival(israel=True, hebrew=True) or name) if name else None


def holidays_starting(day: date) -> list[Event]:
    """The holiday that starts on ``day`` (multi-day ones only on their first day)."""
    today, before = _festival(day), _festival(day - timedelta(days=1))
    if today is None or (before is not None and before[0] == today[0]):
        return []
    return [Event(key=f"h:{today[0]}", text=f"{today[0]} / {today[1]}", when=day)]


def holiday_text(key: str, when: date) -> str | None:
    """Re-derive a holiday's display text from its callback key (the card is stateless)."""
    name = _festival(when)
    return f"{name[0]} / {name[1]}" if name and f"h:{name[0]}" == key else None


async def brand_dates_on(session: AsyncSession, brand_id: int, day: date) -> list[Event]:
    """The brand's yearly ``date`` anchors that fall on ``day`` (any year).
    ponytail: a Feb 29 date is only asked about in leap years."""
    rows = await session.scalars(
        select(Anchor).where(
            Anchor.brand_id == brand_id,
            Anchor.kind == AnchorKind.DATE,
            Anchor.deleted_at.is_(None),
        )
    )
    return [
        Event(key=f"d:{a.id}", text=a.text, when=day)
        for a in rows
        if a.event_date and (a.event_date.month, a.event_date.day) == (day.month, day.day)
    ]


async def to_ask(session: AsyncSession, brand_id: int, today: date) -> list[Event]:
    """Events :data:`ASK_DAYS` ahead that the brand wants asked about; marks them asked."""
    if await prefs.get(session, brand_id, CALENDAR, "off") != "on":
        return []
    day = today + timedelta(days=ASK_DAYS)
    out = []
    for ev in holidays_starting(day) + await brand_dates_on(session, brand_id, day):
        if await prefs.get(session, brand_id, NEVER_PREFIX + ev.key) is not None:
            continue
        if await prefs.get(session, brand_id, ASKED_PREFIX + ev.key) == str(day.year):
            continue
        await prefs.set(session, brand_id, ASKED_PREFIX + ev.key, str(day.year))
        out.append(ev)
    return out
