"""Offline tests for process_callback, process_message, and mark_decided."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import brands, llm, stock
from app.config import Settings
from app.models import BannedImage, Brand, Feedback, Post, PostStatus
from app.notifier.telegram import process_callback, process_message
from app.pipeline import generate, review
from app.schemas import PostSuggestion


class _FakeNotifier:
    scheduler = None

    def for_brand(self, brand: object) -> _FakeNotifier:
        return self

    def __init__(self) -> None:
        self.marks: list[tuple[dict, Post]] = []
        self.toasts: list[tuple[str, str]] = []
        self.messages: list[str] = []
        self.keyboards: list[list | None] = []
        self.html: list[bool] = []
        self.suggestions: list[Post] = []
        self.reason_pickers: list[tuple[dict, int]] = []
        self.edit_prompts: list[tuple[dict, int]] = []
        self.edited: list[tuple[int, int, Post]] = []
        self.almost_marks: list[bool] = []
        self.retried: list[int] = []
        self.albums: list[list[tuple[bytes, str]]] = []
        self.controls: list[tuple[str, list]] = []

    async def send_media_group(self, items: list[tuple[bytes, str]]) -> None:
        self.albums.append(items)

    async def edit_control(self, cb_message: dict, text: str, rows: list) -> None:
        self.controls.append((text, rows))

    async def send_suggestion(self, post: Post) -> None:
        self.suggestions.append(post)

    async def mark_decided(
        self, cb_message: dict, post: Post, reason: str | None = None, almost: bool = False
    ) -> None:
        self.marks.append((cb_message, post))
        self.almost_marks.append(almost)

    async def mark_retried(self, cb_message: dict, new_id: int) -> None:
        self.retried.append(new_id)

    async def answer_callback(self, callback_query_id: str, text: str) -> None:
        self.toasts.append((callback_query_id, text))

    async def send_message(
        self, text: str, *, html: bool = False, keyboard: list | None = None
    ) -> None:
        self.messages.append(text)
        self.keyboards.append(keyboard)
        self.html.append(html)

    async def show_reason_picker(
        self, cb_message: dict, post_id: int, almost: bool = False
    ) -> None:
        self.reason_pickers.append((cb_message, post_id))
        self.almost_marks.append(almost)

    async def prompt_edit(self, cb_message: dict, post_id: int) -> None:
        self.edit_prompts.append((cb_message, post_id))

    async def show_edited(self, chat_id: int, card_id: int, post: Post) -> None:
        self.edited.append((chat_id, card_id, post))


def _photo_cb(post_id: int, decision: str) -> dict:
    return {
        "id": "cq1",
        "data": f"{decision}:{post_id}",
        "message": {
            "message_id": 10,
            "chat": {"id": 42},
            "photo": [{"file_id": "x"}],
            "caption": "original caption",
        },
    }


def _text_cb(post_id: int, decision: str) -> dict:
    return {
        "id": "cq2",
        "data": f"{decision}:{post_id}",
        "message": {
            "message_id": 11,
            "chat": {"id": 42},
            "text": "original text",
        },
    }


def _reason_cb(post_id: int, reason: str) -> dict:
    return {
        "id": "cq3",
        "data": f"reason:{post_id}:{reason}",
        "message": {
            "message_id": 11,
            "chat": {"id": 42},
            "text": "original text\n\nWhy reject?",
        },
    }


def _msg(chat_id: int, text: str) -> dict:
    return {"chat": {"id": chat_id}, "text": text}


_OWNER_ID = 42
_OWNER_SETTINGS = Settings(
    telegram_bot_token="tok",
    telegram_chat_id=str(_OWNER_ID),
    stock_images_dir="stock",
    brand_file="brand.md",
)


@pytest.fixture(autouse=True)
def _stub_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_caption(
        brand: str, image_path: Path, settings: Settings, context: object = None,
        anchor: object = None,
    ) -> PostSuggestion:
        return PostSuggestion(
            caption_he="כיתוב",
            caption_en="caption",
            visual_concept="vis",
            rationale="r",
        )

    monkeypatch.setattr(llm, "caption_image", fake_caption)


@pytest.fixture(autouse=True)
def _stub_stock(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_select(
        session: AsyncSession, brand: Brand, n: int, settings: Settings
    ) -> list[Path]:
        return [Path(f"{i}.jpg") for i in range(n)]

    monkeypatch.setattr(stock, "select_images", fake_select)


# ─────────────────────────────── approve tests ───────────────────────────────


async def test_fresh_approve(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "approve"))
    assert notifier.toasts[0][1] == "✅ Approved"
    assert len(notifier.marks) == 1
    assert notifier.marks[0][1].status == PostStatus.APPROVED


async def test_double_tap_already(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "approve"))
    await process_callback(session, notifier, _photo_cb(posts[0].id, "approve"))
    assert notifier.toasts[1][1].startswith("Already")
    # mark_decided still called (idempotent edit clears stale button)
    assert len(notifier.marks) == 2


async def test_publish_after_all_in_learning_mode_says_how(session: AsyncSession) -> None:
    from app import prefs

    await prefs.set(session, 1, prefs.MODE, prefs.LEARNING)
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "approve"))
    await process_callback(session, notifier, _photo_cb(posts[0].id, "approve"))
    assert notifier.toasts[1][1].startswith("🎓 Learning mode")
    assert posts[0].status == PostStatus.KEPT


async def test_unknown_post(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(9999, "approve"))
    assert notifier.toasts[0][1] == "Post not found"
    assert len(notifier.marks) == 0


async def test_mark_decided_uses_caption_for_photo(session: AsyncSession) -> None:
    """process_callback picks editMessageCaption path for photo messages."""
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    cb = _photo_cb(posts[0].id, "approve")
    await process_callback(session, notifier, cb)
    assert "photo" in notifier.marks[0][0]


# ─────────────────────────────── reject / reason tests ───────────────────────


async def test_reject_shows_reason_picker(session: AsyncSession) -> None:
    """❌ tap → reason picker, no DB change yet."""
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "reject"))
    assert notifier.toasts[0][1] == "Why reject?"
    assert len(notifier.reason_pickers) == 1
    assert len(notifier.marks) == 0  # no mark_decided until reason is chosen
    # Post still SUGGESTED
    await session.refresh(posts[0])
    assert posts[0].status == PostStatus.SUGGESTED


async def test_fresh_reject_with_reason(session: AsyncSession) -> None:
    """Two-step reject: ❌ → reason chip → REJECTED with reason."""
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "reject"))
    await process_callback(session, notifier, _reason_cb(posts[0].id, "voice"))
    assert notifier.toasts[1][1] == "❌ Rejected (voice)"
    assert len(notifier.marks) == 1
    assert notifier.marks[0][1].status == PostStatus.REJECTED


async def test_fresh_reject_skip(session: AsyncSession) -> None:
    """Skip reason → REJECTED, no reason suffix in toast."""
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _text_cb(posts[0].id, "reject"))
    await process_callback(session, notifier, _reason_cb(posts[0].id, "skip"))
    assert notifier.toasts[1][1] == "❌ Rejected"
    assert notifier.marks[0][1].status == PostStatus.REJECTED


async def test_mark_decided_uses_text_for_text_message(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _text_cb(posts[0].id, "reject"))
    await process_callback(session, notifier, _reason_cb(posts[0].id, "skip"))
    assert "text" in notifier.marks[0][0]
    assert "photo" not in notifier.marks[0][0]


async def test_flip_approve_to_reject_callback(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "approve"))
    await process_callback(session, notifier, _photo_cb(posts[0].id, "reject"))
    assert notifier.toasts[1][1] == "Why reject?"
    await process_callback(session, notifier, _reason_cb(posts[0].id, "image"))
    assert notifier.toasts[2][1] == "❌ Rejected (image)"
    assert notifier.marks[-1][1].status == PostStatus.REJECTED


async def test_flip_reject_to_approve_callback(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "reject"))
    await process_callback(session, notifier, _reason_cb(posts[0].id, "boring"))
    assert notifier.marks[0][1].status == PostStatus.REJECTED
    await process_callback(session, notifier, _photo_cb(posts[0].id, "approve"))
    assert notifier.toasts[-1][1] == "✅ Approved"
    assert notifier.marks[-1][1].status == PostStatus.APPROVED


async def test_published_post_cannot_be_flipped_callback(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    await session.refresh(posts[0])
    posts[0].status = PostStatus.PUBLISHED
    await session.commit()
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "reject"))
    assert "Can't change" in notifier.toasts[0][1]
    assert notifier.marks[0][1].status == PostStatus.PUBLISHED


async def test_ban_image_reason_bans_the_photo(session: AsyncSession) -> None:
    """🚫 Ban image chip → REJECTED with reason + the image is excluded from future picks."""
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _reason_cb(posts[0].id, "ban_image"))
    assert posts[0].status == PostStatus.REJECTED
    assert "banned" in notifier.toasts[0][1]
    assert await session.get(BannedImage, (1, posts[0].image_ref)) is not None


# ─────────────────────────────── /status command ─────────────────────────────


async def test_status_owner_gets_summary(session: AsyncSession) -> None:
    await generate.generate_batch(session, await brands.default(session), n=2)
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/status"), _OWNER_SETTINGS)
    assert len(notifier.messages) == 1
    assert "suggested" in notifier.messages[0]
    assert "2" in notifier.messages[0]


async def test_status_non_owner_refused(session: AsyncSession) -> None:
    await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(999, "/status"), _OWNER_SETTINGS)
    assert notifier.messages == []


async def test_non_command_ignored(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "hello"), _OWNER_SETTINGS)
    assert notifier.messages == []


async def test_help_lists_every_command(session: AsyncSession) -> None:
    from app.notifier.telegram import _COMMANDS

    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/help"), _OWNER_SETTINGS)
    assert notifier.html == [True]
    assert all(f"/{cmd}" in notifier.messages[0] for _, cmd, _, _ in _COMMANDS)
    assert "/requeue" in notifier.messages[0]
    for group in ("Review a card", "Pipeline", "Library", "Settings"):
        assert f"<b>{group}</b>" in notifier.messages[0]


def test_command_table_menu_labels() -> None:
    import re

    from app.notifier.telegram import _COMMANDS, _HANDLERS

    labelled = [(c, label) for _, c, label, _ in _COMMANDS if label]
    assert all(len(label) <= 16 for _, label in labelled)
    assert all(re.fullmatch(r"[A-Za-z0-9 ,./+-]+", label) for _, label in labelled)  # no emoji
    assert "requeue" not in [c for c, _ in labelled]
    assert {f"/{c}" for _, c, _, _ in _COMMANDS} <= set(_HANDLERS)


class _FakeHttp:
    """Stands in for httpx.AsyncClient; records posts, answers from ``replies``."""

    calls: list[tuple[str, dict]] = []
    replies: list[dict] = []

    def __init__(self, *a: object, **kw: object) -> None: ...
    async def __aenter__(self) -> _FakeHttp:
        return self

    async def __aexit__(self, *a: object) -> None: ...

    async def post(self, url: str, json: dict | None = None, **kw: object) -> object:
        _FakeHttp.calls.append((url.rsplit("/", 1)[-1], json or {}))
        reply = _FakeHttp.replies.pop(0) if _FakeHttp.replies else {"ok": True}

        class _R:
            def json(self) -> dict:
                return reply

        return _R()


@pytest.fixture
def fake_http(monkeypatch: pytest.MonkeyPatch) -> type[_FakeHttp]:
    from app.notifier import telegram

    _FakeHttp.calls, _FakeHttp.replies = [], []
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeHttp)
    return _FakeHttp


async def test_set_my_commands_owner_scope(fake_http: type[_FakeHttp]) -> None:
    from app.notifier.telegram import TelegramNotifier

    await TelegramNotifier(_OWNER_SETTINGS).set_my_commands()
    [(method, body)] = fake_http.calls
    assert method == "setMyCommands"
    assert body["scope"] == {"type": "chat", "chat_id": str(_OWNER_ID)}
    cmds = [c["command"] for c in body["commands"]]
    assert cmds == ["console", "status", "generate", "idea", "date", "help"]
    assert all(len(c["description"]) <= 32 for c in body["commands"])


async def test_set_my_commands_falls_back_to_default_scope(fake_http: type[_FakeHttp]) -> None:
    from app.notifier.telegram import TelegramNotifier

    fake_http.replies = [{"ok": False, "description": "chat not found"}]
    await TelegramNotifier(_OWNER_SETTINGS).set_my_commands()
    assert len(fake_http.calls) == 2
    assert "scope" in fake_http.calls[0][1] and "scope" not in fake_http.calls[1][1]


async def test_send_message_html_and_keyboard(fake_http: type[_FakeHttp]) -> None:
    from app.notifier.telegram import TelegramNotifier

    n = TelegramNotifier(_OWNER_SETTINGS)
    await n.send_message("plain")
    await n.send_message("<b>x</b>", html=True, keyboard=[[{"text": "a", "callback_data": "b"}]])
    assert "parse_mode" not in fake_http.calls[0][1]
    assert fake_http.calls[1][1]["parse_mode"] == "HTML"
    assert fake_http.calls[1][1]["reply_markup"] == {
        "inline_keyboard": [[{"text": "a", "callback_data": "b"}]]
    }


async def test_send_message_html_rejected_resends_plain(fake_http: type[_FakeHttp]) -> None:
    from app.notifier.telegram import TelegramNotifier

    fake_http.replies = [{"ok": False, "description": "can't parse entities"}]
    await TelegramNotifier(_OWNER_SETTINGS).send_message("<b>a &amp; b</b>", html=True)
    assert "parse_mode" not in fake_http.calls[1][1]
    assert fake_http.calls[1][1]["text"] == "a & b"


async def test_stock_command_and_unban(session: AsyncSession, tmp_path: Path) -> None:
    (tmp_path / "a.jpg").write_bytes(b"\xff\xd8\xff")
    settings = _OWNER_SETTINGS.model_copy(update={"stock_images_dir": str(tmp_path)})
    await stock.ban_image(session, 1, "a.jpg")
    await session.commit()

    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/stock"), settings)
    assert "1 banned" in notifier.messages[0] and "a.jpg" in notifier.messages[0]

    await process_message(session, notifier, _msg(_OWNER_ID, "/stock unban a.jpg"), settings)
    assert "back in the pool" in notifier.messages[1]
    await process_message(session, notifier, _msg(_OWNER_ID, "/stock unban a.jpg"), settings)
    assert "not banned" in notifier.messages[2]


# ─────────────────────────────── /generate command ───────────────────────────


async def test_cmd_generate_default_batch(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/generate"), _OWNER_SETTINGS)
    assert "Generated" in notifier.messages[0]
    assert len(notifier.suggestions) == _OWNER_SETTINGS.batch_size


async def test_cmd_generate_custom_n(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/generate 2"), _OWNER_SETTINGS)
    assert "2 post(s)" in notifier.messages[0]
    assert len(notifier.suggestions) == 2


# ─────────────────────────────── /queue command ──────────────────────────────


async def test_cmd_generate_is_capped(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/generate 50"), _OWNER_SETTINGS)
    assert notifier.messages[0] == "Capped at 10 per /generate."
    assert len(notifier.suggestions) <= 10


async def test_cmd_queue_shows_ten_rows_then_more(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=12)
    for p in posts:
        await review.handle_decision(session, 1, p.id, "approve")
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/queue"), _OWNER_SETTINGS)
    assert "(12 post(s))" in notifier.messages[0] and "+2 more" in notifier.messages[0]
    assert len(notifier.keyboards[0] or []) == 10


async def test_cmd_queue_empty(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/queue"), _OWNER_SETTINGS)
    assert notifier.messages[0] == "Queue is empty."


async def test_cmd_queue_with_posts(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    await review.handle_decision(session, 1, posts[0].id, "approve")
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/queue"), _OWNER_SETTINGS)
    assert f"#{posts[0].id}" in notifier.messages[0]
    assert "1 post(s)" in notifier.messages[0]
    assert notifier.html == [True]
    row = notifier.keyboards[0][0]
    assert [b["callback_data"] for b in row] == [f"postnow:{posts[0].id}", f"drop:{posts[0].id}"]


async def test_cmd_queue_escapes_caption_html(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    posts[0].caption_he = "a <b> & c"
    await session.commit()
    await review.handle_decision(session, 1, posts[0].id, "approve")
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/queue"), _OWNER_SETTINGS)
    assert "a &lt;b&gt; &amp; c" in notifier.messages[0]
    assert "<b> &" not in notifier.messages[0]


def _owner_cb(data: str) -> dict:
    return {"id": "cq9", "data": data, "message": {"message_id": 5, "chat": {"id": _OWNER_ID}}}


async def test_drop_callback_rejects_queued_post(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    await review.handle_decision(session, 1, posts[0].id, "approve")
    n = _FakeNotifier()
    await process_callback(session, n, _owner_cb(f"drop:{posts[0].id}"), _OWNER_SETTINGS)
    await session.refresh(posts[0])
    assert posts[0].status == PostStatus.REJECTED
    assert n.toasts == [("cq9", f"❌ Dropped #{posts[0].id}")]
    assert n.messages[-1] == "Queue is empty."  # the list is refreshed after a drop


async def test_postnow_callback_routes_to_publish(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.pipeline import publish

    seen: list[int] = []

    async def fake_publish(session: AsyncSession, post_id: int, publishers: object = None) -> Post:
        seen.append(post_id)
        post = await session.get(Post, post_id)
        assert post is not None
        post.status = PostStatus.PUBLISHED
        return post

    monkeypatch.setattr(publish, "publish_by_id", fake_publish)
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    await review.handle_decision(session, 1, posts[0].id, "approve")
    n = _FakeNotifier()
    await process_callback(session, n, _owner_cb(f"postnow:{posts[0].id}"), _OWNER_SETTINGS)
    assert seen == [posts[0].id]
    assert "published" in n.messages[0]


async def test_unban_callback_and_long_ref_falls_back_to_text(session: AsyncSession) -> None:
    await stock.ban_image(session, 1, "a.jpg")
    long_ref = "x" * 70 + ".jpg"
    await stock.ban_image(session, 1, long_ref)
    await session.commit()
    n = _FakeNotifier()
    await process_message(session, n, _msg(_OWNER_ID, "/stock"), _OWNER_SETTINGS)
    assert [b["callback_data"] for row in n.keyboards[0] for b in row] == [
        "stk:p:0",
        "con:drive",
        "unban:a.jpg",
    ]
    assert f"/stock unban {long_ref}" in n.messages[0]

    await process_callback(session, n, _owner_cb("unban:a.jpg"), _OWNER_SETTINGS)
    assert n.toasts[-1][1] == "♻️ Back in the pool"
    assert await session.get(BannedImage, (1, "a.jpg")) is None


async def test_mode_callbacks_confirm_and_cancel(session: AsyncSession) -> None:
    from app import prefs

    n = _FakeNotifier()
    await process_callback(session, n, _owner_cb("mode:cancel"), _OWNER_SETTINGS)
    assert await prefs.mode(session, 1) == prefs.LIVE
    await process_callback(session, n, _owner_cb("mode:learning"), _OWNER_SETTINGS)
    assert await prefs.mode(session, 1) == prefs.LEARNING
    assert "Learning mode" in n.messages[-1]


async def test_console_callbacks_ignore_non_owner(session: AsyncSession) -> None:
    from app import prefs

    n = _FakeNotifier()
    cb = {"id": "c", "data": "mode:learning", "message": {"message_id": 1, "chat": {"id": 999}}}
    await process_callback(session, n, cb, _OWNER_SETTINGS)
    assert await prefs.mode(session, 1) == prefs.LIVE and n.toasts == []


async def test_console_card_sends_pins_and_edits_in_place(
    session: AsyncSession, fake_http: type[_FakeHttp]
) -> None:
    from app.notifier.telegram import TelegramNotifier, process_callback, process_message

    n = TelegramNotifier(_OWNER_SETTINGS)
    fake_http.replies = [{"ok": True, "result": {"message_id": 77}}]
    msg = {"chat": {"id": _OWNER_ID}, "text": "/console"}
    await process_message(session, n, msg, _OWNER_SETTINGS)
    (m1, b1), (m2, b2) = fake_http.calls
    grid = b1["reply_markup"]["inline_keyboard"]
    assert m1 == "sendMessage" and grid[0][0]["callback_data"] == "con:home"
    assert grid[0][1]["text"] == "Queue 0" and grid[0][2]["text"] == "Pending 0"
    assert "DRY-RUN" in b1["text"] and "0 waiting for review" in b1["text"]
    assert m2 == "pinChatMessage" and b2["message_id"] == 77 and b2["disable_notification"]

    fake_http.calls.clear()
    card = {"message_id": 77, "chat": {"id": _OWNER_ID}, "reply_markup": b1["reply_markup"]}
    tap = {"id": "c", "data": "con:help", "message": card}
    await process_callback(session, n, tap, _OWNER_SETTINGS)
    assert [m for m, _ in fake_http.calls] == ["answerCallbackQuery", "editMessageText"]
    body = fake_http.calls[1][1]
    assert body["message_id"] == 77 and "/status" in body["text"]
    assert body["reply_markup"]["inline_keyboard"][-len(grid) :] == grid

    # a command with its own buttons becomes a sub-menu: its buttons + one "‹ Menu" row
    fake_http.calls.clear()
    tap = {"id": "c", "data": "con:mode", "message": card}
    await process_callback(session, n, tap, _OWNER_SETTINGS)
    rows = fake_http.calls[1][1]["reply_markup"]["inline_keyboard"]
    assert [b["callback_data"] for b in rows[0]] == ["mode:learning", "mode:live"]
    assert rows[0][1]["text"] == "🚀 Live ✓"
    assert rows[1:] == [[{"text": "‹ Menu", "callback_data": "con:home"}]]

    # Generate asks how many; the pick drafts with a progress line first
    fake_http.calls.clear()
    tap = {"id": "c", "data": "con:generate", "message": card}
    await process_callback(session, n, tap, _OWNER_SETTINGS)
    rows = fake_http.calls[1][1]["reply_markup"]["inline_keyboard"]
    assert [b["callback_data"] for b in rows[0]] == ["gen:1", "gen:3", "gen:5"]

    # a tap on a plain /queue DM (no grid) still replies with a new message
    fake_http.calls.clear()
    plain = {"message_id": 5, "chat": {"id": _OWNER_ID}}
    tap = {"id": "c", "data": "con:help", "message": plain}
    await process_callback(session, n, tap, _OWNER_SETTINGS)
    assert [m for m, _ in fake_http.calls] == ["answerCallbackQuery", "sendMessage"]


# ─────────────────────────────── /requeue command ────────────────────────────


async def test_cmd_requeue(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    posts[0].status = PostStatus.FAILED
    await session.commit()
    notifier = _FakeNotifier()
    cmd = _msg(_OWNER_ID, f"/requeue {posts[0].id}")
    await process_message(session, notifier, cmd, _OWNER_SETTINGS)
    assert "requeued" in notifier.messages[0]
    await session.refresh(posts[0])
    assert posts[0].status == PostStatus.APPROVED


async def test_cmd_requeue_not_failed(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    cmd = _msg(_OWNER_ID, f"/requeue {posts[0].id}")
    await process_message(session, notifier, cmd, _OWNER_SETTINGS)
    assert "not failed" in notifier.messages[0]


# ─────────────────────────────── /pending command ────────────────────────────


async def test_cmd_pending_no_pending(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/pending"), _OWNER_SETTINGS)
    assert notifier.messages[0] == "No pending posts."


async def test_cmd_pending_lists_and_offers_resend(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=2)
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/pending"), _OWNER_SETTINGS)
    assert "2 pending" in notifier.messages[0] and f"#{posts[-1].id}" in notifier.messages[0]
    [[btn]] = notifier.keyboards[0] or [[]]
    assert btn == {"text": "🔁 Resend newest 2", "callback_data": "pend:resend"}
    assert notifier.suggestions == []  # listing never resends


async def test_pending_resend_button_sends_only_latest_five(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=7)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _owner_cb("pend:resend"), _OWNER_SETTINGS)
    assert notifier.messages[0].startswith("⏳ Resending")
    assert "7 pending" in notifier.messages[1] and "latest 5" in notifier.messages[1]
    assert [p.id for p in notifier.suggestions] == [p.id for p in posts[-5:]]


async def test_gen_callback_drafts_with_progress_line(session: AsyncSession) -> None:
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _owner_cb("gen:3"), _OWNER_SETTINGS)
    assert notifier.messages[0].startswith("⏳ Drafting 3")
    assert len(notifier.suggestions) == 3 and "Generated 3" in notifier.messages[1]


async def test_home_has_no_dry_run_line_when_live(session: AsyncSession) -> None:
    from app.notifier.telegram import _build_home

    live = _OWNER_SETTINGS.model_copy(
        update={
            "publishing_enabled": True,
            "instagram_access_token": "t",
            "instagram_ig_user_id": "1",
        }
    )
    text = await _build_home(session, _FakeNotifier(), await brands.default(session), live)  # type: ignore[arg-type]
    assert "DRY-RUN" not in text and "🚀" in text and "updated" in text


# ── ✏️ Fix (M8.2) ────────────────────────────────────────────────────────────


def _fix_reply(post_id: int, text: str, *, chat_id: int = _OWNER_ID, is_bot: bool = True) -> dict:
    prompt = (
        "Reply to this message with the corrected Hebrew caption "
        f'(post #{post_id} · card 77). Start with "en:" to fix the English instead.'
    )
    return {
        "chat": {"id": chat_id},
        "text": text,
        "reply_to_message": {"from": {"is_bot": is_bot}, "text": prompt},
    }


async def _feedback(session: AsyncSession, post_id: int) -> list[Feedback]:
    rows = await session.scalars(select(Feedback).where(Feedback.post_id == post_id))
    return list(rows)


async def test_fix_button_prompts_for_edit(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "fix"))
    assert notifier.edit_prompts == [(_photo_cb(0, "x")["message"], posts[0].id)]
    assert await _feedback(session, posts[0].id) == []  # asking changes nothing


async def test_fix_button_refused_when_published(session: AsyncSession) -> None:
    posts = await generate.generate_batch(session, await brands.default(session), n=1)
    posts[0].status = PostStatus.PUBLISHED
    await session.commit()
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(posts[0].id, "fix"))
    assert notifier.edit_prompts == []
    assert "Can't edit" in notifier.toasts[0][1]


async def test_he_reply_approves_suggested_with_delta(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    old_he, old_en = post.caption_he, post.caption_en
    notifier = _FakeNotifier()
    await process_message(session, notifier, _fix_reply(post.id, "כיתוב מתוקן"), _OWNER_SETTINGS)
    await session.refresh(post)
    assert post.status == PostStatus.APPROVED and post.queue_position is not None
    assert (post.caption_he, post.caption_en) == ("כיתוב מתוקן", old_en)
    (fb,) = await _feedback(session, post.id)
    assert (fb.decision, fb.edit_lang, fb.edit_before, fb.edit_after) == (
        "approve",
        "he",
        old_he,
        "כיתוב מתוקן",
    )
    assert [(c, m) for c, m, _ in notifier.edited] == [(_OWNER_ID, 77)]


async def test_en_prefix_fixes_english(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    old_he = post.caption_he
    await process_message(
        session, _FakeNotifier(), _fix_reply(post.id, "EN: better caption"), _OWNER_SETTINGS
    )
    await session.refresh(post)
    assert (post.caption_he, post.caption_en) == (old_he, "better caption")
    (fb,) = await _feedback(session, post.id)
    assert (fb.edit_lang, fb.edit_after) == ("en", "better caption")


async def test_edit_of_approved_keeps_queue_position(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    await review.handle_decision(session, 1, post.id, "approve")
    await session.refresh(post)
    pos = post.queue_position
    await process_message(session, _FakeNotifier(), _fix_reply(post.id, "תיקון"), _OWNER_SETTINGS)
    await session.refresh(post)
    assert post.status == PostStatus.APPROVED and post.queue_position == pos
    assert post.caption_he == "תיקון"
    assert len(await _feedback(session, post.id)) == 2  # the approve + the edit


async def test_edit_refused_for_published_and_rejected(session: AsyncSession) -> None:
    for status in (PostStatus.PUBLISHED, PostStatus.REJECTED):
        post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
        old = post.caption_he
        post.status = status
        await session.commit()
        notifier = _FakeNotifier()
        await process_message(session, notifier, _fix_reply(post.id, "nope"), _OWNER_SETTINGS)
        await session.refresh(post)
        assert post.caption_he == old and post.status == status
        assert notifier.edited == [] and "can't edit" in notifier.messages[0]
        assert await _feedback(session, post.id) == []


async def test_unchanged_and_empty_edit_are_noops(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    notifier = _FakeNotifier()
    await process_message(session, notifier, _fix_reply(post.id, post.caption_he), _OWNER_SETTINGS)
    await process_message(session, notifier, _fix_reply(post.id, "en:"), _OWNER_SETTINGS)
    await session.refresh(post)
    assert post.status == PostStatus.SUGGESTED
    assert "unchanged" in notifier.messages[0] and "Empty" in notifier.messages[1]


async def test_edit_from_non_owner_or_non_bot_prompt_ignored(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    notifier = _FakeNotifier()
    await process_message(session, notifier, _fix_reply(post.id, "x", chat_id=999), _OWNER_SETTINGS)
    await process_message(
        session, notifier, _fix_reply(post.id, "x", is_bot=False), _OWNER_SETTINGS
    )
    await session.refresh(post)
    assert post.status == PostStatus.SUGGESTED and post.caption_he != "x"
    assert notifier.messages == [] and notifier.edited == []


async def test_status_shows_learning_counts(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    await process_message(session, _FakeNotifier(), _fix_reply(post.id, "תיקון"), _OWNER_SETTINGS)
    notifier = _FakeNotifier()
    await process_message(session, notifier, _msg(_OWNER_ID, "/status"), _OWNER_SETTINGS)
    assert "learning: 1 ✅ · 0 🤏 · 0 ❌ (last 30d)" in notifier.messages[0]
    assert (
        "1 examples · 1 edits · 0 recent · 0 reject hints · 0 near-misses" in notifier.messages[0]
    )


async def test_reply_to_photo_card_is_not_an_edit(session: AsyncSession) -> None:
    """Replying to the bot's photo card (no "text" key) must not crash the dispatcher."""
    notifier = _FakeNotifier()
    msg = {
        "chat": {"id": _OWNER_ID},
        "text": "nice one",
        "reply_to_message": {"from": {"is_bot": True}, "photo": [{"file_id": "x"}]},
    }
    await process_message(session, notifier, msg, _OWNER_SETTINGS)
    assert notifier.messages == []


# ─────────────────────────────── M9.1 verdicts ───────────────────────────────


async def test_keep_callback_keeps_and_stays_off_queue(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(post.id, "keep"), _OWNER_SETTINGS)
    assert notifier.toasts[-1][1] == "📚 Kept (learning only)"
    assert notifier.marks[-1][1].status == PostStatus.KEPT
    await process_message(session, notifier, _msg(_OWNER_ID, "/queue"), _OWNER_SETTINGS)
    assert notifier.messages[-1] == "Queue is empty."
    await process_message(
        session, notifier, _msg(_OWNER_ID, f"/postnow {post.id}"), _OWNER_SETTINGS
    )
    assert notifier.messages[-1] == f"Post #{post.id} is kept (learning only) — tap 📤 on its card"
    # 📤 Publish after all = approve:<id>
    await process_callback(session, notifier, _photo_cb(post.id, "approve"), _OWNER_SETTINGS)
    assert notifier.marks[-1][1].status == PostStatus.APPROVED


async def test_almost_picker_then_chip_then_retry(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(post.id, "almost"), _OWNER_SETTINGS)
    assert notifier.toasts[-1][1] == "What's off?" and notifier.almost_marks[-1] is True

    await process_callback(session, notifier, _photo_cb(post.id, "almostr"), _OWNER_SETTINGS)
    assert notifier.marks == []  # malformed (no chip) → ignored
    cb = _photo_cb(post.id, "almostr")
    cb["data"] = f"almostr:{post.id}:hebrew"
    await process_callback(session, notifier, cb, _OWNER_SETTINGS)
    assert notifier.toasts[-1][1] == "🤏 Almost (hebrew)"
    assert notifier.marks[-1][1].status == PostStatus.REJECTED and notifier.almost_marks[-1]
    fb = await _feedback(session, post.id)
    assert [(f.decision, f.reason) for f in fb] == [("almost", "hebrew")]

    await process_callback(session, notifier, _photo_cb(post.id, "retry"), _OWNER_SETTINGS)
    assert notifier.toasts[-1][1] == "🔁 Generating a retry…"
    new = notifier.suggestions[-1]
    assert new.retry_of == post.id and new.image_ref == post.image_ref
    assert notifier.retried == [new.id]
    # stale Retry button: no second post, answered with the existing one
    await process_callback(session, notifier, _photo_cb(post.id, "retry"), _OWNER_SETTINGS)
    assert notifier.toasts[-1][1] == f"Already retried → #{new.id}"
    assert len(notifier.suggestions) == 1


async def test_almost_ban_chip_is_refused(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    cb = _photo_cb(post.id, "almostr")
    cb["data"] = f"almostr:{post.id}:ban_image"
    await process_callback(session, _FakeNotifier(), cb, _OWNER_SETTINGS)
    await session.refresh(post)
    assert post.status == PostStatus.SUGGESTED
    assert (await session.scalars(select(BannedImage))).all() == []


async def test_retry_of_non_almost_is_refused(session: AsyncSession) -> None:
    post = (await generate.generate_batch(session, await brands.default(session), n=1))[0]
    notifier = _FakeNotifier()
    await process_callback(session, notifier, _photo_cb(post.id, "retry"), _OWNER_SETTINGS)
    assert notifier.suggestions == [] and "nothing to retry" in notifier.messages[-1]


# ─────────────────────────────── uploads (M11.1) ─────────────────────────────


def _jpeg(color: str = "red") -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="JPEG")
    return buf.getvalue()


def _heic() -> bytes:
    import io

    import pillow_heif
    from PIL import Image

    buf = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (8, 8), "blue")).save(buf, format="HEIF")
    return buf.getvalue()


@pytest.fixture
def uploads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    """Fake Telegram downloads: ``files[file_id] = (bytes, file_path)``."""
    from app.notifier import telegram

    files: dict[str, tuple[bytes, str]] = {}

    async def fake_download(settings: Settings, notifier: object, file_id: str) -> object:
        return files.get(file_id)

    monkeypatch.setattr(telegram, "_download_telegram_file", fake_download)
    monkeypatch.setattr(telegram, "_ALBUM_QUIET", 0.01)
    return {
        "files": files,
        "settings": _OWNER_SETTINGS.model_copy(update={"stock_images_dir": str(tmp_path)}),
        "dir": tmp_path,
    }


def _upload_msg(**extra: object) -> dict:
    return {"chat": {"id": _OWNER_ID}, **extra}


async def test_document_upload_keeps_original(session: AsyncSession, uploads: dict) -> None:
    uploads["files"]["d1"] = (_jpeg(), "documents/file_1.jpg")
    n = _FakeNotifier()
    doc = {"file_id": "d1", "file_name": "IMG_1.jpg", "mime_type": "image/jpeg", "file_size": 10}
    await process_message(session, n, _upload_msg(document=doc), uploads["settings"])
    assert (uploads["dir"] / "IMG_1.jpg").read_bytes() == _jpeg()
    assert n.messages == ["Saved 1 photo"]
    row = await session.get(stock.StockImage, (1, "IMG_1.jpg"))
    assert row is not None and row.source == "telegram" and row.source_id == "d1"


async def test_document_over_20mb_points_to_drive(session: AsyncSession, uploads: dict) -> None:
    n = _FakeNotifier()
    doc = {"file_id": "big", "mime_type": "image/jpeg", "file_size": 21 * 1024 * 1024}
    await process_message(session, n, _upload_msg(document=doc), uploads["settings"])
    assert "too large for Telegram" in n.messages[0] and "Drive" in n.messages[0]
    assert not list(uploads["dir"].iterdir())


async def test_non_image_document_is_ignored(session: AsyncSession, uploads: dict) -> None:
    n = _FakeNotifier()
    doc = {"file_id": "p", "file_name": "a.pdf", "mime_type": "application/pdf"}
    await process_message(session, n, _upload_msg(document=doc), uploads["settings"])
    assert n.messages == []


async def test_photo_upload_and_duplicate(session: AsyncSession, uploads: dict) -> None:
    uploads["files"]["p1"] = (_jpeg(), "photos/file_5.jpg")
    uploads["files"]["p2"] = (_jpeg(), "photos/file_6.jpg")  # same bytes, new file id
    n = _FakeNotifier()
    for fid in ("p1", "p2"):
        await process_message(
            session, n, _upload_msg(photo=[{"file_id": "s"}, {"file_id": fid}]), uploads["settings"]
        )
    assert n.messages == ["Saved 1 photo", "Saved 0 photos, 1 duplicate skipped"]
    assert [p.name for p in uploads["dir"].iterdir()] == ["file_5.jpg"]


async def test_album_of_three_replies_once(session: AsyncSession, uploads: dict) -> None:
    import asyncio

    n = _FakeNotifier()
    for i, data in enumerate((_jpeg("red"), _jpeg("green"), _jpeg("red"))):
        uploads["files"][f"a{i}"] = (data, f"photos/file_{i}.jpg")
        await process_message(
            session,
            n,
            _upload_msg(media_group_id="g1", photo=[{"file_id": f"a{i}"}]),
            uploads["settings"],
        )
    assert n.messages == []  # still inside the quiet period
    await asyncio.sleep(0.1)
    assert n.messages == ["Saved 2 photos, 1 duplicate skipped"]


async def test_heic_document_becomes_jpeg(session: AsyncSession, uploads: dict) -> None:
    from PIL import Image

    uploads["files"]["h"] = (_heic(), "documents/file_9.heic")
    n = _FakeNotifier()
    doc = {"file_id": "h", "file_name": "IMG_2.HEIC", "mime_type": "image/heic", "file_size": 5}
    await process_message(session, n, _upload_msg(document=doc), uploads["settings"])
    assert [p.name for p in uploads["dir"].iterdir()] == ["IMG_2.jpg"]
    with Image.open(uploads["dir"] / "IMG_2.jpg") as img:
        assert img.format == "JPEG"
    assert await session.get(stock.StockImage, (1, "IMG_2.jpg")) is not None


# ─────────────────────────────── stock browser (M11.2) ───────────────────────


def _fill(directory: Path, n: int) -> list[str]:
    from PIL import Image

    names = [f"img{i:02d}.jpg" for i in range(n)]
    for name in names:
        Image.new("RGB", (40, 30), "gray").save(directory / name)
    return names


def _stk(data: str, message: dict | None = None) -> dict:
    msg = message or {"message_id": 7, "chat": {"id": _OWNER_ID}, "text": "x"}
    return {"id": "c", "data": data, "message": msg}


def _flat(rows: list) -> list[dict]:
    return [b for row in rows for b in row]


async def test_browse_pages_25_images_into_3(session: AsyncSession, uploads: dict) -> None:
    _fill(uploads["dir"], 25)
    n = _FakeNotifier()
    for page, size in ((0, 10), (1, 10), (2, 5)):
        await process_callback(session, n, _stk(f"stk:p:{page}"), uploads["settings"])
        assert len(n.albums[-1]) == size
        text, rows = n.keyboards and (n.messages[-1], n.keyboards[-1])
        assert text.startswith(f"Page {page + 1}/3")
        cbs = [b["callback_data"] for b in _flat(rows)]
        assert (f"stk:p:{page - 1}" in cbs) == (page > 0)
        assert (f"stk:p:{page + 1}" in cbs) == (page < 2)
        assert "con:home" in cbs
        assert sum(c.startswith("stk:b:") for c in cbs) == size
        assert sum(c.startswith("stk:d:") for c in cbs) == size


async def test_browse_empty_library(session: AsyncSession, uploads: dict) -> None:
    n = _FakeNotifier()
    await process_callback(session, n, _stk("stk:p:0"), uploads["settings"])
    assert n.albums == [] and "No photos" in n.messages[0]


async def test_browse_caption_has_usage(session: AsyncSession, uploads: dict) -> None:
    _fill(uploads["dir"], 2)
    session.add(
        Post(
            brand_id=1,
            image_ref="img00.jpg",
            caption_he="x",
            caption_en="x",
            visual_concept="x",
            status=PostStatus.PUBLISHED,
        )
    )
    await session.commit()
    n = _FakeNotifier()
    await process_callback(session, n, _stk("stk:p:0"), uploads["settings"])
    caps = [c for _, c in n.albums[0]]
    assert caps[0].startswith("1 · used 1×, last ") and caps[1] == "2 · unused"


async def _open_page(session: AsyncSession, n: _FakeNotifier, uploads: dict) -> dict:
    await process_callback(session, n, _stk("stk:p:0"), uploads["settings"])
    return {
        "message_id": 9,
        "chat": {"id": _OWNER_ID},
        "text": n.messages[-1],
        "reply_markup": {"inline_keyboard": n.keyboards[-1]},
    }


async def test_browse_ban_and_delete_redraw(session: AsyncSession, uploads: dict) -> None:
    names = _fill(uploads["dir"], 3)
    n = _FakeNotifier()
    ctl = await _open_page(session, n, uploads)
    ban = _flat(ctl["reply_markup"]["inline_keyboard"])[0]["callback_data"]  # item 1
    dele = next(
        b["callback_data"]
        for b in _flat(ctl["reply_markup"]["inline_keyboard"])
        if b["text"] == "🗑 2"
    )

    await process_callback(session, n, _stk(ban, ctl), uploads["settings"])
    assert n.toasts[-1][1] == "🚫 Banned"
    assert await session.get(BannedImage, (1, names[0])) is not None
    _, rows = n.controls[-1]
    assert _flat(rows)[0]["text"] == "🚫1✓"

    ctl["reply_markup"] = {"inline_keyboard": rows}
    await process_callback(session, n, _stk(dele, ctl), uploads["settings"])
    assert n.toasts[-1][1] == "🗑 Moved to trash"
    assert not (uploads["dir"] / names[1]).exists()
    assert (uploads["dir"] / ".trash" / "1" / names[1]).exists()
    row = await session.get(stock.StockImage, (1, names[1]))
    assert row is not None and row.deleted_at is not None
    _, rows = n.controls[-1]
    texts = [b["text"] for b in _flat(rows)]
    assert texts.count("✖") == 2 and "🚫1✓" in texts and "🗑 3" in texts  # numbering kept

    await process_callback(session, n, _stk(dele, ctl), uploads["settings"])  # stale tap
    assert n.toasts[-1][1] == "Already gone"


async def test_delete_blocked_while_a_queued_post_needs_it(
    session: AsyncSession, uploads: dict
) -> None:
    names = _fill(uploads["dir"], 2)
    session.add(
        Post(
            brand_id=1,
            image_ref=names[0],
            caption_he="x",
            caption_en="x",
            visual_concept="x",
            status=PostStatus.APPROVED,
        )
    )
    await session.commit()
    n = _FakeNotifier()
    ctl = await _open_page(session, n, uploads)
    dele = next(
        b["callback_data"]
        for b in _flat(ctl["reply_markup"]["inline_keyboard"])
        if b["text"] == "🗑 1"
    )
    await process_callback(session, n, _stk(dele, ctl), uploads["settings"])
    assert "in use" in n.toasts[-1][1] and (uploads["dir"] / names[0]).exists()
    assert n.controls == []


def test_purge_trash_expires_after_30_days(tmp_path: Path) -> None:
    import os
    import time

    trash = tmp_path / ".trash" / "1"
    trash.mkdir(parents=True)
    (trash / "old.jpg").write_bytes(b"x")
    (trash / "new.jpg").write_bytes(b"x")
    old = time.time() - 31 * 86400
    os.utime(trash / "old.jpg", (old, old))
    assert stock.purge_trash(Settings(stock_images_dir=str(tmp_path))) == 1
    assert [p.name for p in trash.iterdir()] == ["new.jpg"]


async def test_stock_menu_has_browse_and_home_warns_when_full(
    session: AsyncSession, uploads: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    n = _FakeNotifier()
    await process_message(session, n, _msg(_OWNER_ID, "/stock"), uploads["settings"])
    assert n.keyboards[-1][0][0] == {"text": "🖼 Browse", "callback_data": "stk:p:0"}
    await process_message(session, n, _msg(_OWNER_ID, "/home"), uploads["settings"])
    assert "Stock volume" not in n.messages[-1]
    monkeypatch.setattr(stock, "disk_usage_pct", lambda settings: 83)
    await process_message(session, n, _msg(_OWNER_ID, "/home"), uploads["settings"])
    assert "⚠️ Stock volume 83% full" in n.messages[-1]
