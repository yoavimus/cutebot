"""M12 — expiring suggestions, anchors, anchor-steered photo pick, calendar, queue windows."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import anchors, brands, llm, prefs, stock
from app.config import Settings, get_settings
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

    async def pick_for_anchor(*a: object, **k: object) -> Path:
        # the real pick needs photos on disk; CI has no stock/ folder
        return Path(get_settings().stock_images_dir) / "c.jpg"

    monkeypatch.setattr(llm, "caption_image", caption)
    monkeypatch.setattr(stock, "select_images", select_images)
    monkeypatch.setattr(stock, "pick_for_anchor", pick_for_anchor)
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


# ─────────────────────────────── M12.2 photo pick + composition ──────────────


def _library(tmp_path: Path, *names: str) -> Settings:
    for name in names:
        (tmp_path / name).write_bytes(name.encode())  # distinct bytes → distinct sha256
    return Settings(stock_images_dir=str(tmp_path), batch_size=4)


async def _patch_generate(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> list[tuple[str, object]]:
    from app.pipeline import generate as gen

    seen: list[tuple[str, object]] = []

    async def caption(
        brand: str, image: Path, s: Settings, ctx: object = None, anchor: object = None
    ) -> PostSuggestion:
        seen.append((image.name, anchor))
        return PostSuggestion(caption_he="ה", caption_en="e", visual_concept="v", rationale="r")

    monkeypatch.setattr(llm, "caption_image", caption)
    monkeypatch.setattr(gen, "get_settings", lambda: settings)
    return seen


async def test_batch_anchors_at_most_half_oldest_first(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = _library(tmp_path, *(f"{c}.jpg" for c in "abcdefgh"))
    seen = await _patch_generate(monkeypatch, s)
    ideas = [await _idea(session, f"idea{i}") for i in range(5)]
    posts = await generate.generate_batch(session, await brands.default(session), n=4)
    assert len(posts) == 4
    assert sorted(p.anchor_id for p in posts if p.anchor_id) == [ideas[0].id, ideas[1].id]
    assert len({name for name, _ in seen}) == 4  # anchored photos never reused in the batch


async def test_dated_anchor_due_window_and_order(session: AsyncSession) -> None:
    today = date(2026, 12, 9)
    idea = await _idea(session, "old idea")
    far = await anchors.add(
        session, 1, AnchorKind.HOLIDAY, "far", event_date=today + timedelta(11)
    )
    soon = await anchors.add(
        session, 1, AnchorKind.HOLIDAY, "soon", event_date=today + timedelta(3), uses_left=2
    )
    mid = await anchors.add(session, 1, AnchorKind.HOLIDAY, "mid", event_date=today + timedelta(7))
    near = await anchors.add(
        session, 1, AnchorKind.HOLIDAY, "near", event_date=today + timedelta(2)
    )
    ids = [a.id for a in await anchors.due(session, 1, today)]
    assert ids == [soon.id, soon.id, mid.id, idea.id]
    assert far.id not in ids and near.id not in ids


async def test_photo_choice_own_photo_then_model_then_wait(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = _library(tmp_path, "own.jpg", "a.jpg", "b.jpg")
    brand = await brands.default(session)
    own = await _idea(session, "with photo", image_ref="own.jpg")
    assert await stock.pick_for_anchor(session, brand, s, own, set()) == tmp_path / "own.jpg"
    # its own photo is taken → falls back to the model's pick (the conftest stub: first one)
    assert await stock.pick_for_anchor(session, brand, s, own, {"own.jpg"}) == tmp_path / "a.jpg"

    calls: list[tuple[str, list[tuple[str, str]]]] = []
    answer: list[str | None] = ["b.jpg"]

    async def pick(subject: str, photos: list[tuple[str, str]], settings: Settings) -> str | None:
        calls.append((subject, photos))
        return answer[0]

    monkeypatch.setattr(llm, "pick_image", pick)
    text_only = await _idea(session, "snow")
    assert await stock.pick_for_anchor(session, brand, s, text_only, set()) == tmp_path / "b.jpg"
    subject, photos = calls[-1]
    assert subject == "snow"
    assert ("a.jpg", "desc a.jpg") in photos  # described on demand before the pick
    answer[0] = None
    assert await stock.pick_for_anchor(session, brand, s, text_only, set()) is None


async def test_unfit_idea_waits_and_dm_names_it(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = _library(tmp_path, "a.jpg", "b.jpg", "c.jpg", "d.jpg")
    await _patch_generate(monkeypatch, s)

    async def pick(subject: str, photos: list[tuple[str, str]], settings: Settings) -> None:
        return None

    monkeypatch.setattr(llm, "pick_image", pick)
    a = await _idea(session, "winter collection", uses_left=2)
    waiting: list[str] = []
    brand = await brands.default(session)
    posts = await generate.generate_batch(session, brand, n=4, waiting=waiting)
    assert len(posts) == 4 and all(p.anchor_id is None for p in posts)
    assert waiting == ["winter collection"]  # asked once, not once per use
    msg = await stock.low_stock_message(session, brand, s, 4, 4, waiting)
    assert msg == "No photo fits 'winter collection' — send one with that caption."
    assert [x.id for x, _ in await anchors.live(session, 1)] == [a.id]  # still waiting
    assert await stock.low_stock_message(session, brand, s, 4, 4) is None


async def test_describe_missing_fills_rows_and_register_describes(
    session: AsyncSession, tmp_path: Path
) -> None:
    from app.models import StockImage

    s = _library(tmp_path, "a.jpg", "b.jpg")
    brand = await brands.default(session)
    assert await stock.describe_missing(session, brand, s) == 2
    assert await stock.describe_missing(session, brand, s) == 0  # nothing left to fill
    row = await session.get(StockImage, (1, "a.jpg"))
    assert row is not None and row.description == "desc a.jpg" and row.described_at

    (tmp_path / "new.jpg").write_bytes(b"new")
    new = await stock.register(session, brand, tmp_path / "new.jpg", "telegram", "f", s)
    assert new is not None and new.description == "desc new.jpg"


# ─────────────────────────────── M12.3 calendar + queue windows ──────────────


def test_israeli_holidays_for_a_frozen_week() -> None:
    from app.holidays import holidays_starting

    week = [date(2027, 10, 9) + timedelta(d) for d in range(8)]  # Sat 9 … Sat 16 Oct 2027
    found = {d: [e.key for e in holidays_starting(d)] for d in week}
    assert found[date(2027, 10, 11)] == ["h:Yom Kippur"]
    assert found[date(2027, 10, 16)] == ["h:Succos"]
    assert sum(len(v) for v in found.values()) == 2  # fasts excluded, no 2nd-day repeats
    # Israel keeps one day of Shavuos (the diaspora's second day is not a holiday here)
    assert holidays_starting(date(2027, 6, 11))[0].key == "h:Shavuos"
    assert holidays_starting(date(2027, 6, 12)) == []
    assert [e.key for e in holidays_starting(date(2027, 12, 25))] == ["h:Chanuka"]
    assert holidays_starting(date(2027, 12, 26)) == []  # day 2 of Chanuka is not asked


async def test_calendar_asks_once_and_never_stops_next_year(session: AsyncSession) -> None:
    from app import holidays
    from app.scheduler import holidays_card

    today = date(2027, 12, 18)
    assert await holidays.to_ask(session, 1, today) == []  # calendar starts off
    await prefs.set(session, 1, holidays.CALENDAR, "on")
    [ev] = await holidays.to_ask(session, 1, today)
    assert (ev.key, ev.when, ev.text) == ("h:Chanuka", date(2027, 12, 25), "Chanuka / חנוכה")
    assert await holidays.to_ask(session, 1, today) == []  # asked already this year

    text, rows = holidays_card(ev)
    assert text.startswith("🕎 Chanuka / חנוכה in 7 days")
    data = [b["callback_data"] for b in rows[0]]
    assert data == [f"cal:{w}:h:Chanuka:20271225" for w in ("1", "2", "no", "never")]
    assert all(len(d.encode()) <= 64 for d in data)

    n = _FakeNotifier()
    await process_callback(session, n, _tap(data[3]), Settings())
    assert n.toasts[-1][1].startswith("🚫")
    assert n.controls[-1][1] == []  # buttons gone
    # Chanuka 2028 starts Dec 13: a week before, it stays silent
    assert await holidays.to_ask(session, 1, date(2028, 12, 6)) == []


async def test_calendar_yes_creates_holiday_anchor_once(session: AsyncSession) -> None:
    n = _FakeNotifier()
    for _ in range(2):  # a double tap must not add a second anchor
        await process_callback(session, n, _tap("cal:2:h:Chanuka:20271225"), Settings())
    live = await anchors.live(session, 1)
    assert [(a.kind, a.text, a.event_date, left) for a, left in live] == [
        ("holiday", "Chanuka / חנוכה", date(2027, 12, 25), 2)
    ]
    assert n.toasts[-1][1] == "✅ 2 posts coming"
    await process_callback(session, n, _tap("cal:1:h:Chanuka:20271201"), Settings())
    assert n.toasts[-1][1] == "Gone"  # a forged key/date pair is refused
    await process_callback(session, n, _tap("cal:no:h:Succos:20271016"), Settings())
    assert n.toasts[-1][1] == "❌ Skipped" and len(await anchors.live(session, 1)) == 1


async def test_date_command_repeats_yearly(session: AsyncSession) -> None:
    from app import holidays

    n = _FakeNotifier()
    s = Settings()
    await _cmd(session, n, "/date 2025-03-02 our 3rd birthday", s)
    assert "every year" in n.messages[-1] and "calendar is off" in n.messages[-1]
    await _cmd(session, n, "/date tomorrow party", s)
    assert n.messages[-1].startswith("Usage: /date")
    await prefs.set(session, 1, holidays.CALENDAR, "on")
    [ev] = await holidays.to_ask(session, 1, date(2027, 2, 23))
    assert ev.text == "our 3rd birthday" and ev.when == date(2027, 3, 2)
    await process_callback(session, n, _tap(f"cal:1:{ev.key}:20270302"), s)
    due = await anchors.due(session, 1, date(2027, 2, 23))
    assert [(a.kind, a.text, a.event_date) for a in due] == [
        ("holiday", "our 3rd birthday", date(2027, 3, 2))
    ]


async def test_schedule_calendar_toggle(session: AsyncSession) -> None:
    from app import holidays

    n = _FakeNotifier()
    await _cmd(session, n, "/schedule", Settings())
    assert "calendar: off" in n.messages[-1]
    flat = [b["callback_data"] for row in n.keyboards[-1] or [] for b in row]
    assert "sch:cal:on" in flat
    await process_callback(session, n, _tap("sch:cal:on"), Settings())
    assert await prefs.get(session, 1, holidays.CALENDAR) == "on"
    assert "calendar: on" in n.messages[-1]


async def test_queue_date_window_skip_publish_and_expire(session: AsyncSession) -> None:
    from app.pipeline import publish, queue
    from app.publishers.base import PublishResult

    class _Ok:
        name = "ok"

        async def publish(self, session: AsyncSession, post: Post) -> PublishResult:
            return PublishResult(network="ok", ok=True)

    today = date(2027, 12, 18)
    h = await anchors.add(
        session, 1, AnchorKind.HOLIDAY, "Chanuka", event_date=date(2027, 12, 25)
    )
    dated = _post(status=PostStatus.APPROVED, queue_position=1, anchor_id=h.id)
    plain = _post(status=PostStatus.APPROVED, queue_position=2)
    session.add_all([dated, plain])
    await session.commit()

    assert (await queue.peek_next(session, 1, today)) is plain  # window opens Dec 22
    assert (await queue.peek_next(session, 1, date(2027, 12, 22))) is dated
    assert (await queue.peek_next(session, 1, date(2027, 12, 25))) is dated
    assert (await queue.peek_next(session, 1, date(2027, 12, 26))) is plain

    assert await queue.expire_past(session, 1, date(2027, 12, 25)) == []
    gone = await queue.expire_past(session, 1, date(2027, 12, 26))
    assert gone == [dated] and dated.status == PostStatus.EXPIRED
    assert dated.queue_position is None

    # inside the window the slot publishes the dated post
    dated2 = _post(status=PostStatus.APPROVED, queue_position=0, anchor_id=h.id)
    session.add(dated2)
    await session.commit()
    monkey_today = date(2027, 12, 23)
    assert (await queue.peek_next(session, 1, monkey_today)) is dated2
    out = await publish._do_publish(session, dated2, [_Ok()])
    assert out.status == PostStatus.PUBLISHED


async def test_scheduler_registers_m12_jobs(session: AsyncSession) -> None:
    from app.scheduler import build_scheduler

    class _N:
        def for_brand(self, b: object) -> _N:
            return self

    s = build_scheduler(None, _N(), Settings())  # type: ignore[arg-type]
    ids = {j.id for j in s.get_jobs()}
    assert {"daily", "describe-stock", "trash-purge", "generation"} <= ids
