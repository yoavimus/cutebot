"""M12 — expiring suggestions, anchors, anchor-steered photo pick, calendar, queue windows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app import brands, prefs, stock
from app.config import Settings
from app.models import Post, PostStatus
from app.notifier.telegram import process_callback, process_message
from app.pipeline import review
from tests.test_telegram import _FakeNotifier

_OWNER = 42
_NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


def _post(ref: str = "a.jpg", status: PostStatus = PostStatus.SUGGESTED, **kw: object) -> Post:
    return Post(
        brand_id=1,
        image_ref=ref,
        caption_he="ה",
        caption_en="e",
        visual_concept="v",
        status=status,
        **kw,
    )


def _tap(data: str, mid: int = 10) -> dict:
    return {
        "id": "cq",
        "data": data,
        "message": {"message_id": mid, "chat": {"id": _OWNER}, "text": "card"},
    }


async def _cmd(session: AsyncSession, n: _FakeNotifier, text: str, s: Settings) -> None:
    await process_message(session, n, {"chat": {"id": _OWNER}, "text": text}, s)


# ─────────────────────────────── M12.0 expiry ────────────────────────────────


async def test_expire_old_suggestions_keeps_young_and_others(session: AsyncSession) -> None:
    old = _post(created_at=_NOW - timedelta(days=8))
    young = _post(created_at=_NOW - timedelta(days=6))
    old_approved = _post(status=PostStatus.APPROVED, created_at=_NOW - timedelta(days=30))
    session.add_all([old, young, old_approved])
    await session.commit()

    assert await review.expire_suggestions(session, 1, now=_NOW) == 1
    for p in (old, young, old_approved):
        await session.refresh(p)
    assert old.status == PostStatus.EXPIRED
    assert young.status == PostStatus.SUGGESTED
    assert old_approved.status == PostStatus.APPROVED


async def test_expire_never_and_custom_days(session: AsyncSession) -> None:
    p = _post(created_at=_NOW - timedelta(days=100))
    session.add(p)
    await session.commit()
    await prefs.set(session, 1, prefs.EXPIRE_DAYS, "never")
    assert await review.expire_suggestions(session, 1, now=_NOW) == 0
    await prefs.set(session, 1, prefs.EXPIRE_DAYS, "3")
    assert await prefs.expire_days(session, 1) == 3
    await prefs.set(session, 1, prefs.EXPIRE_DAYS, "garbage")
    assert await prefs.expire_days(session, 1) == prefs.EXPIRE_DEFAULT


async def test_expired_retry_frees_its_photo(session: AsyncSession, tmp_path: Path) -> None:
    (tmp_path / "a.jpg").write_bytes(b"\xff\xd8\xff")
    settings = Settings(stock_images_dir=str(tmp_path))
    parent = _post(status=PostStatus.REJECTED)
    session.add(parent)
    await session.commit()
    session.add(_post(retry_of=parent.id, created_at=_NOW - timedelta(days=10)))
    await session.commit()
    brand = await brands.default(session)
    assert await stock.select_images(session, brand, 1, settings) == []  # held by the retry
    await review.expire_suggestions(session, 1, now=_NOW)
    assert len(await stock.select_images(session, brand, 1, settings)) == 1


async def test_tap_on_expired_card_is_a_noop(session: AsyncSession) -> None:
    p = _post(status=PostStatus.EXPIRED)
    session.add(p)
    await session.commit()
    n = _FakeNotifier()
    for verb in ("approve", "keep", "reject", "almost", "fix"):
        await process_callback(session, n, _tap(f"{verb}:{p.id}"), Settings())
    await process_callback(session, n, _tap(f"reason:{p.id}:voice"), Settings())
    await session.refresh(p)
    assert p.status == PostStatus.EXPIRED
    assert {t for _, t in n.toasts} == {"Expired"}
    # the domain door refuses too, whatever the caller
    assert (await review.handle_decision(session, 1, p.id, "approve")).status == "expired"  # type: ignore[union-attr]


async def test_schedule_expire_row(session: AsyncSession) -> None:
    n = _FakeNotifier()
    s = Settings()
    await _cmd(session, n, "/schedule", s)
    exp_row = next(r for r in n.keyboards[-1] if r[0]["callback_data"].startswith("sch:exp:"))
    assert [b["callback_data"] for b in exp_row] == [
        "sch:exp:3",
        "sch:exp:7",
        "sch:exp:14",
        "sch:exp:never",
    ]
    assert exp_row[1]["text"].endswith("✓")
    await process_callback(session, n, _tap("sch:exp:never"), s)
    assert await prefs.expire_days(session, 1) is None
    assert "expire unreviewed after: never" in n.messages[-1]
