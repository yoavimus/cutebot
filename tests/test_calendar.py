"""CUT-90 Calendar: the slot projection against the queue's own rules, and the routes."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import holidays, prefs
from app.models import Anchor, AnchorKind, Post, PostStatus
from app.pipeline import publish, queue
from app.publishers.base import PublishResult
from tests.test_api import auth, client, settings  # noqa: F401 — fixtures

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2027, 3, 1, 9, 0, tzinfo=TZ)  # a Monday morning, before the 12:00 slot


async def _queued(session: AsyncSession, pos: int, on: date | None = None) -> Post:
    anchor = None
    if on is not None:
        anchor = Anchor(brand_id=1, kind=AnchorKind.HOLIDAY, text=f"day {on}", event_date=on)
        session.add(anchor)
        await session.flush()
    post = Post(
        brand_id=1,
        image_ref=f"{pos}.jpg",
        caption_he=f"שורה {pos}\nעוד",
        caption_en="en",
        visual_concept="v",
        status=PostStatus.APPROVED,
        queue_position=pos,
        anchor_id=anchor.id if anchor else None,
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def test_projection_fills_slots_in_queue_order(session: AsyncSession) -> None:
    a, b, c = [await _queued(session, i) for i in (1, 2, 3)]
    got = queue.project([a, b, c], [(12, 0), (18, 0)], NOW)
    assert [got[p.id].strftime("%d %H:%M") for p in (a, b, c)] == [
        "01 12:00",
        "01 18:00",
        "02 12:00",
    ]


async def test_dated_post_waits_for_its_window_and_past_ones_drop(session: AsyncSession) -> None:
    dated = await _queued(session, 1, NOW.date() + timedelta(days=5))  # window opens day 2
    plain = await _queued(session, 2)
    gone = await _queued(session, 3, NOW.date() - timedelta(days=1))
    got = queue.project([dated, plain, gone], [(12, 0)], NOW)
    assert got[plain.id].date() == NOW.date()
    assert got[dated.id].date() == NOW.date() + timedelta(days=2)
    assert gone.id not in got


async def test_projection_matches_peek_next(session: AsyncSession) -> None:
    """The first pick of every day equals what the posting tick would really take."""
    posts = [
        await _queued(session, 1, NOW.date() + timedelta(days=9)),
        await _queued(session, 2, NOW.date() + timedelta(days=2)),
        await _queued(session, 3),
    ]
    for d in range(12):
        day = NOW.date() + timedelta(days=d)
        start = datetime.combine(day, datetime.min.time(), TZ)
        live = [p for p in posts if not (p.anchor and p.anchor.event_date < day)]
        got = queue.project(live, [(12, 0)], start, days=1)
        real = await queue.peek_next(session, 1, today=day)
        assert (next(iter(got), None)) == (real.id if real else None), day


async def test_move_swaps_neighbours_and_stops_at_the_ends(session: AsyncSession) -> None:
    a, b = await _queued(session, 1), await _queued(session, 5)
    assert not await queue.move(session, a, "up")
    assert await queue.move(session, a, "down")
    assert [p.id for p in await queue.approved(session, 1)] == [b.id, a.id]
    assert not await queue.move(session, a, "down")


async def test_calendar_route(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = queue.today_local()
    await _queued(session, 1)
    await _queued(session, 2, today + timedelta(days=4))
    session.add(
        Anchor(
            brand_id=1,
            kind=AnchorKind.DATE,
            text="birthday",
            event_date=date(
                2001, (today + timedelta(days=3)).month, (today + timedelta(days=3)).day
            ),
        )
    )
    await session.commit()
    monkeypatch.setattr(
        holidays,
        "holidays_starting",
        lambda d: [holidays.Event("h:Purim", "Purim / פורים", d)]
        if d == today + timedelta(days=6)
        else [],
    )
    body = (await client.get("/api/calendar", headers=auth())).json()
    assert [p["slot"] is not None for p in body["queue"]] == [True, True]
    labels = {d["label"]: d["kind"] for d in body["dated"]}
    assert any(k == "holiday" and "day " in label for label, k in labels.items())  # spent anchor
    assert labels["birthday"] == "date" and "Purim / פורים" not in labels  # calendar off

    await prefs.set(session, 1, holidays.CALENDAR, "on")
    await prefs.set(session, 1, prefs.MODE, prefs.LEARNING)
    body = (await client.get("/api/calendar", headers=auth())).json()
    assert ("holiday", "Purim / פורים") in {(d["kind"], d["label"]) for d in body["dated"]}
    assert body["learning"] and all(p["slot"] is None for p in body["queue"])


async def test_publish_now_unqueue_and_move_routes(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Ok:
        name = "test"

        async def publish(self, session: AsyncSession, post: Post) -> PublishResult:
            return PublishResult(network="test", ok=True)

    monkeypatch.setattr(publish, "get_publishers", lambda: [Ok()])  # never the real Instagram
    a, b = await _queued(session, 1), await _queued(session, 2)
    r = await client.post(f"/api/posts/{b.id}/move", json={"direction": "up"}, headers=auth())
    assert r.json() == {"moved": True}

    await prefs.set(session, 1, prefs.MODE, prefs.LEARNING)
    assert (await client.post(f"/api/posts/{a.id}/publish-now", headers=auth())).status_code == 409
    await prefs.set(session, 1, prefs.MODE, prefs.LIVE)
    r = await client.post(f"/api/posts/{a.id}/publish-now", headers=auth())
    assert r.json()["post"]["status"] == "published"

    r = await client.post(f"/api/posts/{b.id}/unqueue", headers=auth())
    assert r.json()["post"]["status"] == "rejected"  # what /queue's ❌ Drop does
    assert (await client.post(f"/api/posts/{b.id}/unqueue", headers=auth())).status_code == 409
