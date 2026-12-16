"""CUT-92 Brand tab: brand text, distill, settings through the chat's setters, insight."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import holidays, llm, main, prefs
from app import scheduler as sched
from app.models import Brand, Decision, Feedback, Post, PostStatus
from app.schemas import BrandProposal
from tests.test_api import auth, client, settings  # noqa: F401 — fixtures


async def test_brand_text_keeps_previous(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
) -> None:
    assert (await client.get("/api/brand", headers=auth())).json()["text"] == "test brand"
    r = await client.put("/api/brand", json={"text": "new voice"}, headers=auth())
    assert r.json() == {"text": "new voice", "has_prev": True}
    brand = await session.get(Brand, 1)
    assert brand is not None and brand.brand_text_prev == "test brand"
    assert (await client.put("/api/brand", json={"text": "  "}, headers=auth())).status_code == 422


async def test_distill_propose_then_apply(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake(brand: str, evidence: str, s: object) -> BrandProposal:
        return BrandProposal(new_brand="test brand\nshorter", rationale="because")

    monkeypatch.setattr(llm, "distill_brand", fake)
    r = await client.post("/api/brand/distill", headers=auth())
    assert r.json() == {
        "message": "Nothing to learn from yet — no approvals, edits, or rejections in the window."
    }
    post = Post(
        brand_id=1,
        image_ref="a.jpg",
        caption_he="ש",
        caption_en="e",
        visual_concept="",
        status=PostStatus.APPROVED,
    )
    session.add(post)
    await session.flush()
    session.add(Feedback(brand_id=1, post_id=post.id, decision=Decision.APPROVE))
    await session.commit()

    body = (await client.post("/api/brand/distill", headers=auth())).json()
    assert body["proposal"] == "test brand\nshorter" and "+shorter" in body["diff"]
    r = await client.post(f"/api/brand/distill/{body['token']}/apply", headers=auth())
    assert r.json()["text"] == "test brand\nshorter"
    again = await client.post(f"/api/brand/distill/{body['token']}/apply", headers=auth())
    assert "expired" in again.json()["message"]


async def test_settings_validate_then_apply_through_the_scheduler(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    async def fake_slots(s: Any, sch: Any, b: int, slots: Any, st: Any) -> None:
        calls.append(("slots", slots))
        await prefs.set(s, b, prefs.POSTING_SLOTS, prefs.format_slots(slots))

    async def fake_mode(s: Any, sch: Any, b: int, mode: str) -> None:
        calls.append(("mode", mode))
        await prefs.set(s, b, prefs.MODE, mode)

    monkeypatch.setattr(sched, "set_slots", fake_slots)
    monkeypatch.setattr(sched, "set_mode", fake_mode)
    main.app.state.scheduler = None

    bad = await client.put(
        "/api/settings", json={"post_times": "25:00", "expire": "3"}, headers=auth()
    )
    assert bad.status_code == 422
    assert await prefs.get(session, 1, prefs.EXPIRE_DAYS) is None  # nothing half-written

    r = await client.put(
        "/api/settings",
        json={
            "post_times": "18:30, 09:00",
            "generate": "07:00",
            "expire": "never",
            "calendar": True,
            "mode": "learning",
        },
        headers=auth(),
    )
    body = r.json()
    assert body["post_times"] == "09:00,18:30" and body["generate"] == "0 7 * * *"
    assert body["expire"] == "never" and body["calendar"] and body["mode"] == "learning"
    assert calls == [("mode", "learning"), ("slots", [(9, 0), (18, 30)])]
    assert await prefs.get(session, 1, holidays.CALENDAR) == "on"
    assert (
        await client.put("/api/settings", json={"mode": "x"}, headers=auth())
    ).status_code == 422


async def test_insight_costs_rates_and_reasons(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
) -> None:
    now = datetime.now(UTC)

    async def decided(
        status: PostStatus,
        decision: Decision,
        reason: str | None = None,
        cost: str = "0.05",
        created: datetime = now,
    ) -> None:
        p = Post(
            brand_id=1,
            image_ref="a.jpg",
            caption_he="",
            caption_en="",
            visual_concept="",
            status=status,
            cost_usd=Decimal(cost),
            created_at=created,
        )
        session.add(p)
        await session.flush()
        session.add(
            Feedback(brand_id=1, post_id=p.id, decision=decision, reason=reason, created_at=created)
        )

    await decided(PostStatus.APPROVED, Decision.APPROVE)
    await decided(PostStatus.KEPT, Decision.APPROVE)
    await decided(PostStatus.REJECTED, Decision.REJECT, "voice")
    await decided(PostStatus.REJECTED, Decision.REJECT, "voice")
    await decided(PostStatus.REJECTED, Decision.ALMOST, "boring")
    await decided(
        PostStatus.REJECTED,
        Decision.REJECT,
        "ban_image",
        created=now - timedelta(days=62),
        cost="1",
    )
    await session.commit()

    body = (await client.get("/api/insight", headers=auth())).json()
    assert body["cost_this_month"] == 0.25  # the 62-day-old post is neither month
    assert body["counts"] == {"approve": 1, "keep": 1, "reject": 2, "almost": 1}
    assert body["rates"]["reject"] == 0.4
    assert body["top_reasons"][0] == {"reason": "voice", "label": "🗣 Voice", "n": 2}
