"""M12 — expiring suggestions, anchors, anchor-steered photo pick, calendar, queue windows."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import anchors, brands, llm, prefs, stock
from app.config import Settings
from app.models import Anchor, AnchorKind, Post, PostStatus
from app.notifier.telegram import process_callback, process_message
from app.pipeline import generate, review
from app.schemas import PostSuggestion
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


# ─────────────────────────────── M12.1 anchors ───────────────────────────────

# sha256 of the pre-M12 prompts (app/llm.py at a41f743) for the inputs below
_UNANCHORED_SHA = "e070dcadb0e3ff17e9b6da51db5b6e4864dba526fa0dba48d3c987ef9c0ad13d"


def test_unanchored_prompt_is_unchanged() -> None:
    from hashlib import sha256

    from app import llm
    from app.learning import LearningContext

    ctx = LearningContext(recent=["פוסט"], reject_hints={"voice": 1})
    snap = sha256((llm._user_prompt("B", None) + llm._user_prompt("B", ctx)).encode()).hexdigest()
    assert snap == _UNANCHORED_SHA
    anchored = llm._user_prompt("B", None, "winter collection")
    assert "<anchor>\nThis post must be about: winter collection." in anchored


async def _idea(session: AsyncSession, text: str = "winter", **kw: object) -> Anchor:
    return await anchors.add(session, 1, AnchorKind.IDEA, text, **kw)  # type: ignore[arg-type]


async def test_anchor_spent_on_approve_returned_on_reject_kept_by_retry(
    session: AsyncSession,
) -> None:
    a = await _idea(session)
    today = _NOW.date()
    p = _post(anchor_id=a.id)
    session.add(p)
    await session.commit()
    assert [x.id for x in await anchors.due(session, 1, today)] == [a.id]  # suggested ≠ spent

    await review.handle_decision(session, 1, p.id, "approve")
    assert await anchors.due(session, 1, today) == []
    await review.handle_decision(session, 1, p.id, "almost")
    assert [x.id for x in await anchors.due(session, 1, today)] == [a.id]  # given back

    retry = _post(anchor_id=a.id, retry_of=p.id)  # what review.retry writes
    session.add(retry)
    await session.commit()
    assert await anchors.due(session, 1, today) == []  # the pending retry keeps it


async def test_retry_carries_anchor_into_prompt(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[object] = []

    async def caption(*a: object, anchor: object = None, **k: object) -> PostSuggestion:
        seen.append(anchor)
        return PostSuggestion(caption_he="ה", caption_en="e", visual_concept="v", rationale="r")

    monkeypatch.setattr(llm, "caption_image", caption)
    a = await _idea(session, "sale")
    p = _post(anchor_id=a.id)
    session.add(p)
    await session.commit()
    await review.handle_decision(session, 1, p.id, "almost")
    new = await review.retry(
        session, await brands.default(session), p.id, Settings(stock_images_dir=str(tmp_path))
    )
    assert new is not None and new.anchor_id == a.id and seen == ["sale"]


async def test_generate_attaches_due_anchor(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[object] = []

    async def caption(*a: object, anchor: object = None, **k: object) -> PostSuggestion:
        seen.append(anchor)
        return PostSuggestion(caption_he="ה", caption_en="e", visual_concept="v", rationale="r")

    async def select_images(*a: object, **k: object) -> list[Path]:
        return [Path("a.jpg"), Path("b.jpg")]

    monkeypatch.setattr(llm, "caption_image", caption)
    monkeypatch.setattr(stock, "select_images", select_images)
    a = await _idea(session, "launch")
    posts = await generate.generate_batch(session, await brands.default(session), n=2)
    assert sorted(seen, key=str) == [None, "launch"]
    assert sorted((p.anchor_id or 0) for p in posts) == [0, a.id]
    anchored = next(p for p in posts if p.anchor_id)
    assert anchored.anchor is not None and anchored.anchor.text == "launch"


async def test_idea_command_and_card_line(session: AsyncSession) -> None:
    n = _FakeNotifier()
    s = Settings()
    await _cmd(session, n, "/idea", s)
    assert n.messages[-1].startswith("No ideas yet")
    await _cmd(session, n, "/idea new winter collection", s)
    await _cmd(session, n, "/idea", s)
    assert "💡 new winter collection (1 left)" in n.messages[-1]

    from app.notifier.telegram import _card_body

    a = (await anchors.live(session, 1))[0][0]
    p = _post(anchor_id=a.id)
    session.add(p)
    await session.commit()
    await session.refresh(p)
    assert _card_body(p, s).startswith("💡 new winter collection\n\n")
    plain = _post()
    assert not _card_body(plain, s).startswith("💡")
    h = Anchor(kind=AnchorKind.HOLIDAY, text="Chanuka", event_date=date(2027, 12, 25))
    assert anchors.label(h) == "🕎 Chanuka · Dec 25"


async def test_stock_lists_anchors_and_trash_deletes(session: AsyncSession, tmp_path: Path) -> None:
    s = Settings(stock_images_dir=str(tmp_path))
    await _idea(session, "one")
    await anchors.add(session, 1, AnchorKind.DATE, "birthday", event_date=date(2027, 3, 2))
    n = _FakeNotifier()
    await _cmd(session, n, "/stock", s)
    assert "0 images · 1 ideas · 1 dates" in n.messages[-1]
    assert "1. 💡 one (1 left)" in n.messages[-1]
    assert "📅 birthday · Mar 02 (yearly)" in n.messages[-1]
    rows = n.keyboards[-1] or []
    trash = [b["callback_data"] for row in rows for b in row if b["text"].startswith("🗑")]
    assert len(trash) == 2
    await process_callback(session, n, _tap(trash[0]), s)
    assert n.toasts[-1][1] == "🗑 Removed"
    assert [a.text for a, _ in await anchors.live(session, 1)] == ["birthday"]
    await process_callback(session, n, _tap(trash[0]), s)
    assert n.toasts[-1][1] == "Already gone"


async def test_photo_caption_becomes_idea_tied_to_photo(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.notifier import telegram as tg

    async def download(*a: object) -> tuple[bytes, str]:
        return b"\xff\xd8\xffjpeg-bytes", "photos/file_1.jpg"

    monkeypatch.setattr(tg, "_download_telegram_file", download)
    s = Settings(stock_images_dir=str(tmp_path))
    n = _FakeNotifier()
    msg = {
        "chat": {"id": _OWNER},
        "photo": [{"file_id": "f1"}],
        "caption": "winter collection arrived",
    }
    await process_message(session, n, msg, s)
    live = await anchors.live(session, 1)
    assert [(a.text, a.image_ref) for a, _ in live] == [("winter collection arrived", "file_1.jpg")]
    assert "💡 Idea saved: winter collection arrived" in n.messages[-1]
