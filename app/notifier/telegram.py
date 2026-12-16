"""Telegram review adapter — DMs suggestions with inline Approve/Reject buttons.

Callback data:
  ``approve:<post_id>``            → approve the post (also 📤 Publish after all on a kept card)
  ``keep:<post_id>``               → 📚 Keep: approved for learning only, never published
  ``reject:<post_id>``             → show reason-picker chips
  ``reason:<post_id>:<reason>``    → reject with the given reason (or "skip");
                                     ``ban_image`` also bans the photo from future batches
  ``almost:<post_id>``             → 🤏 Almost: show the "What's off?" chips (no ban chip)
  ``almostr:<post_id>:<reason>``   → apply Almost with the chip (or "skip")
  ``retry:<post_id>``              → 🔁 re-caption an Almost'd post's image as a new card
  ``distill:apply|discard:<token>`` → owner's answer to a /distill brand-text proposal
  ``car:<post_id>``                → 📑 Carousel / 🖼 Single: flip the post's format; the
                                     first flip writes the slides and sends them as an album
  ``fix:<post_id>``                → ForceReply prompt; the owner's reply (``#<id>`` in the
                                     prompt text — stateless) replaces the caption and approves

Run modes (CLI):
    python -m app.notifier.telegram poll           # long-poll (no public URL needed)
    python -m app.notifier.telegram set-webhook    # register the webhook
    python -m app.notifier.telegram delete-webhook
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import anchors, brands, distill, drive, holidays, learning, prefs, stock
from app import scheduler as sched
from app.config import Settings, get_settings
from app.llm import CaptionError
from app.models import (
    SINGLE,
    TEXT_CAROUSEL,
    Anchor,
    AnchorKind,
    BannedImage,
    Brand,
    Decision,
    Post,
    PostStatus,
    StockImage,
)
from app.pipeline import queue, review
from app.pipeline.review import apply_edit, handle_decision
from app.render import image_path, render_full_caption, slide_jpeg
from app.schemas import BAN_REASON, REJECT_REASONS

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"
# Telegram photo captions are capped at 1024 chars; longer captions go in a follow-up text.
_PHOTO_CAPTION_LIMIT = 1024

# Reject-reason chips shown after the first ❌ tap; shared with the mini app (app/schemas.py).
_REJECT_REASONS = REJECT_REASONS
_BAN_REASON = BAN_REASON

# The ✏️ Fix prompt. Stateless: the post id and the card's message id travel in the text, and
# process_message recognises the owner's reply by this marker + _EDIT_REF.
_EDIT_PROMPT = (
    "Reply to this message with the corrected Hebrew caption (post #{post_id} · card {card}). "
    'Start with "en:" to fix the English instead.'
)
_EDIT_MARKER = "Reply to this message with the corrected"
_EDIT_REF = re.compile(r"post #(\d+) · card (\d+)")

# One table drives Telegram's "/" menu (setMyCommands) and the grouped /help.
# (group, command, menu_label, usage). Row order = menu order (frequency, settings last).
# menu_label: one or two plain words, no emoji, ≤ 16 chars — Telegram lists it beside
# the command, so a sentence there is noise;
# "" keeps a command out of the menu (still typed, still in /help, most on the /console
# card). The menu only has to reach the card and the commands that take arguments.
# usage = args + detail, shown by /help only.
_MENU_LABEL_MAX = 16
_COMMANDS: list[tuple[str, str, str, str]] = [
    ("Pipeline", "console", "Console", "— pin a status card with buttons for everything below"),
    ("Pipeline", "status", "Status", "— counts, mode, verdicts"),
    ("Pipeline", "queue", "", "— approved posts; ▶ / ❌ per row"),
    ("Pipeline", "pending", "", "— resend the newest 5 open cards"),
    ("Pipeline", "generate", "Generate", "[n] — draft n posts now"),
    ("Pipeline", "postnow", "", "[id] — publish next, or post #id"),
    ("Pipeline", "requeue", "", "<id> — put a failed post back in the queue"),
    ("Library", "idea", "Idea", "[text] — a post will be about it; no text lists ideas"),
    ("Library", "date", "Date", "YYYY-MM-DD <text> — a yearly brand date to post about"),
    ("Library", "stock", "", "[unban <file>] — counts, anchors, banned list"),
    ("Library", "drive", "", "[folder link] — link a shared Google Drive folder"),
    ("Library", "sync", "", "— import new photos from the Drive folder now"),
    (
        "Settings",
        "schedule",
        "",
        "[post 12:00,18:00 | generate 09:00 | expire 7 | calendar on | reset]",
    ),
    ("Settings", "mode", "", "[learning|live] — learning: ✅ = Keep, nothing posts"),
    ("Settings", "distill", "", "— from recent feedback"),
    ("Settings", "brand", "", "— show the current brand text"),
    ("Settings", "help", "Help", ""),
]
_HELP_CARD = (
    "✅ Approve — publish · 📚 Keep — good, learning only, never posts · ✏️ Fix — reply with the "
    'corrected Hebrew caption ("en:" for English) · 🤏 Almost — right direction, pick what\'s '
    "off, then 🔁 Retry the same photo · ❌ Reject — pick a reason; 🚫 Ban image retires the photo"
)
_CALLBACK_DATA_MAX = 64  # bytes, Telegram's cap
# Output caps: a console tap must never flood the chat or blow Telegram's 4096-char message.
_PENDING_RESEND = 5  # /pending re-DMs only the newest cards; older ones stay open
_LIST_ROWS = 10  # /queue and /stock show this many rows, then "+N more"
_DISK_WARN_PCT = 80  # home card warns above this volume usage
_GENERATE_MAX = 10  # /generate n is clamped — each post is a paid vision call and a card
# The pinned console card: one tap = one command, output replaces the card text.
# /postnow is deliberately absent — publish from the ▶ button on a /queue row.
_CONSOLE_GRID = [
    ["Home", "Queue", "Pending"],
    ["Generate", "Stock", "Schedule"],
    ["Mode", "Status", "Help"],
]
_COUNTED = {"Queue": "queue", "Pending": "pending", "Stock": "stock"}  # label → counts key
_TOASTS = {"generate": "How many?", "home": "Home", "status": "Status…"}


class TelegramNotifier:
    """Concrete :class:`app.notifier.base.Notifier` backed by the Telegram Bot API."""

    # Set by the app lifespan; None in the polling CLI (prefs still save, jobs apply on boot).
    scheduler: sched.CuteScheduler | None = None

    def __init__(self, settings: Settings | None = None, chat_id: str | None = None) -> None:
        self._settings = settings or get_settings()
        # None = the env chat: only the process-wide instance, for boot warnings (M10).
        self._chat_id = self._settings.telegram_chat_id if chat_id is None else chat_id

    def for_brand(self, brand: Brand) -> TelegramNotifier:
        """A copy addressed to ``brand``'s owner chat (no chat on the row = sends skipped)."""
        bound = TelegramNotifier(self._settings, brand.telegram_chat_id or "")
        bound.scheduler = self.scheduler
        return bound

    def _url(self, method: str) -> str:
        return _API.format(token=self._settings.telegram_bot_token, method=method)

    async def send_suggestion(self, post: Post) -> None:
        if not self._settings.telegram_bot_token or not self._chat_id:
            logger.warning("Telegram not configured — skipping send for post %s.", post.id)
            return
        caption = _card_body(post, self._settings)
        photo_path = image_path(post, self._settings)
        keyboard = {"inline_keyboard": _card_keyboard(post)}
        async with httpx.AsyncClient(timeout=15) as client:
            if len(caption) <= _PHOTO_CAPTION_LIMIT:
                resp = await client.post(
                    self._url("sendPhoto"),
                    data={
                        "chat_id": self._chat_id,
                        "caption": caption,
                        "reply_markup": json.dumps(keyboard),
                    },
                    files={"photo": photo_path.read_bytes()},
                )
            else:
                # Caption too long for a photo caption — send the photo bare, then the full
                # text with the controls, so the buttons always sit with the full caption.
                await client.post(
                    self._url("sendPhoto"),
                    data={"chat_id": self._chat_id},
                    files={"photo": photo_path.read_bytes()},
                )
                resp = await client.post(
                    self._url("sendMessage"),
                    json={
                        "chat_id": self._chat_id,
                        "text": caption,
                        "reply_markup": keyboard,
                    },
                )
            if not resp.json().get("ok"):
                logger.warning(
                    "send_suggestion failed for post %s: %s",
                    post.id,
                    resp.json().get("description"),
                )

    async def send_message(
        self,
        text: str,
        *,
        html: bool = False,
        keyboard: list[list[dict[str, str]]] | None = None,
    ) -> None:
        """DM the owner. ``html=True`` sends ``parse_mode=HTML`` (caller escapes values);
        ``keyboard`` is inline-keyboard rows."""
        if not self._settings.telegram_bot_token or not self._chat_id:
            logger.warning("Telegram not configured — skipping send_message.")
            return
        body: dict[str, Any] = {"chat_id": self._chat_id, "text": text}
        if html:
            body["parse_mode"] = "HTML"
        if keyboard:
            body["reply_markup"] = {"inline_keyboard": keyboard}
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(self._url("sendMessage"), json=body)
        if html and not resp.json().get("ok"):
            # Malformed markup must not swallow the message: resend as plain text.
            logger.warning("HTML sendMessage rejected: %s", resp.json().get("description"))
            plain = html_lib.unescape(re.sub(r"<[^>]+>", "", text))
            await self.send_message(plain, keyboard=keyboard)

    async def send_console(self, text: str, rows: list[list[dict[str, str]]]) -> None:
        """Send the console card (HTML + button grid) and pin it, silently."""
        chat = self._chat_id
        body = {
            "chat_id": chat,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": rows},
        }
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(self._url("sendMessage"), json=body)
            mid = (resp.json().get("result") or {}).get("message_id")
            if mid:
                await client.post(
                    self._url("pinChatMessage"),
                    json={"chat_id": chat, "message_id": mid, "disable_notification": True},
                )

    async def send_media_group(self, items: list[tuple[bytes, str]]) -> None:
        """One album of JPEG ``(bytes, caption)`` thumbnails (Telegram: 2–10 items)."""
        if not self._settings.telegram_bot_token or not self._chat_id:
            return
        if len(items) == 1:  # sendMediaGroup needs 2–10 items
            async with httpx.AsyncClient(timeout=60) as client:
                await client.post(
                    self._url("sendPhoto"),
                    data={"chat_id": self._chat_id, "caption": items[0][1]},
                    files={"photo": items[0][0]},
                )
            return
        media = [
            {"type": "photo", "media": f"attach://p{i}", "caption": cap}
            for i, (_, cap) in enumerate(items)
        ]
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                self._url("sendMediaGroup"),
                data={"chat_id": self._chat_id, "media": json.dumps(media)},
                files={f"p{i}": data for i, (data, _) in enumerate(items)},
            )
        if not resp.json().get("ok"):
            logger.warning("sendMediaGroup rejected: %s", resp.json().get("description"))

    async def edit_control(self, cb_message: dict, text: str, rows: list[list[dict]]) -> None:
        """Rewrite one of our messages in place (text + inline keyboard)."""
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                self._url("editMessageText"),
                json={
                    "chat_id": cb_message["chat"]["id"],
                    "message_id": cb_message["message_id"],
                    "text": text,
                    "reply_markup": {"inline_keyboard": rows},
                },
            )

    async def set_my_commands(self) -> None:
        """Register the "/" menu for the owner's chat; fall back to the default scope."""
        if not self._settings.telegram_bot_token:
            return
        commands = [
            {"command": cmd, "description": label} for _, cmd, label, _ in _COMMANDS if label
        ]
        owner = self._chat_id
        attempts: list[dict[str, Any]] = []
        if owner:
            attempts.append({"scope": {"type": "chat", "chat_id": owner}})
        attempts.append({})  # default scope — the menu must never disappear
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                for extra in attempts:
                    resp = await client.post(
                        self._url("setMyCommands"), json={"commands": commands, **extra}
                    )
                    if resp.json().get("ok"):
                        return
                    logger.warning("setMyCommands rejected: %s", resp.json().get("description"))
        except Exception as exc:  # noqa: BLE001 — a menu glitch must never block startup
            logger.warning("setMyCommands failed: %s", exc)

    async def answer_callback(self, callback_query_id: str, text: str) -> None:
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                self._url("answerCallbackQuery"),
                json={"callback_query_id": callback_query_id, "text": text},
            )

    async def mark_decided(
        self, cb_message: dict, post: Post, reason: str | None = None, almost: bool = False
    ) -> None:
        """Edit the reviewed card; leave the reversal buttons while the verdict is reversible."""
        pid = post.id
        if post.status == PostStatus.APPROVED:
            label = "✅ Approved"
            row = [_btn("📚 Keep instead", f"keep:{pid}"), _btn("↩︎ Reject", f"reject:{pid}")]
        elif post.status == PostStatus.KEPT:
            label = "📚 Kept (learning only)"
            row = [
                _btn("📤 Publish after all", f"approve:{pid}"),
                _btn("↩︎ Reject", f"reject:{pid}"),
            ]
        elif post.status == PostStatus.REJECTED:
            label = ("🤏 Almost" if almost else "❌ Rejected") + (f" ({reason})" if reason else "")
            row = [_btn("↩︎ Approve", f"approve:{pid}")]
            if almost:
                row.insert(0, _btn("🔁 Retry", f"retry:{pid}"))
        else:
            label = {
                PostStatus.PUBLISHED: "✅ Published",
                PostStatus.EXPIRED: "⌛ Expired",
            }.get(post.status, f"[{post.status}]")
            row = []
        await self._edit_card(cb_message, label, [row] if row else [])

    async def mark_retried(self, cb_message: dict, new_id: int) -> None:
        """Replace the Almost card's 🔁 Retry with a pointer to the new card."""
        await self._edit_card(cb_message, f"🔁 retried → #{new_id}", [])

    async def _edit_card(self, cb_message: dict, suffix: str, rows: list[list[dict]]) -> None:
        """Append ``suffix`` to the card's caption/text and replace its buttons with ``rows``."""
        message_id = cb_message["message_id"]
        is_photo = "photo" in cb_message
        endpoint = "editMessageCaption" if is_photo else "editMessageText"
        body_key = "caption" if is_photo else "text"
        original = cb_message.get(body_key, "")
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    self._url(endpoint),
                    json={
                        "chat_id": cb_message["chat"]["id"],
                        "message_id": message_id,
                        body_key: f"{original}\n\n{suffix}",
                        "reply_markup": {"inline_keyboard": rows},
                    },
                )
            if not resp.json().get("ok"):
                logger.warning(
                    "card edit rejected: message=%s description=%s",
                    message_id,
                    resp.json().get("description"),
                )
        except Exception as exc:
            logger.warning("card edit failed: message=%s error=%s", message_id, exc)

    async def prompt_edit(self, cb_message: dict, post_id: int) -> None:
        """Ask the owner for the corrected caption (ForceReply; state lives in the text)."""
        text = _EDIT_PROMPT.format(post_id=post_id, card=cb_message["message_id"])
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                self._url("sendMessage"),
                json={
                    "chat_id": cb_message["chat"]["id"],
                    "text": text,
                    "reply_markup": {
                        "force_reply": True,
                        "input_field_placeholder": "he, or en: …",
                    },
                },
            )

    async def send_distill(self, proposal: distill.Proposal) -> None:
        """DM a brand-text proposal with ✅ Apply / ❌ Discard."""
        diff = proposal.diff
        if len(diff) > _DISTILL_DIFF_LIMIT:
            diff = diff[:_DISTILL_DIFF_LIMIT] + "\n… (diff truncated; Apply writes the full text)"
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ Apply", "callback_data": f"distill:apply:{proposal.token}"},
                    {"text": "❌ Discard", "callback_data": f"distill:discard:{proposal.token}"},
                ]
            ]
        }
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                self._url("sendMessage"),
                json={
                    "chat_id": self._chat_id,
                    "text": f"{proposal.rationale}\n\n{diff}",
                    "reply_markup": keyboard,
                },
            )

    async def mark_distilled(self, cb_message: dict, label: str) -> None:
        """Replace the proposal's buttons with the outcome."""
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                self._url("editMessageText"),
                json={
                    "chat_id": cb_message["chat"]["id"],
                    "message_id": cb_message["message_id"],
                    "text": f"{cb_message.get('text', '')}\n\n{label}",
                    "reply_markup": {"inline_keyboard": []},
                },
            )

    async def show_edited(self, chat_id: int, card_id: int, post: Post) -> None:
        """Re-render the review card with the final caption + ``✅ Approved (edited)``."""
        body = f"{_card_body(post, self._settings)}\n\n✅ Approved (edited)"
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "↩︎ Reject", "callback_data": f"reject:{post.id}"},
                    {"text": "✏️ Fix", "callback_data": f"fix:{post.id}"},
                ]
            ]
        }
        # The card is a photo (caption) or, for long captions, plain text — try both.
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                for endpoint, key in (
                    ("editMessageCaption", "caption"),
                    ("editMessageText", "text"),
                ):
                    resp = await client.post(
                        self._url(endpoint),
                        json={
                            "chat_id": chat_id,
                            "message_id": card_id,
                            key: body,
                            "reply_markup": keyboard,
                        },
                    )
                    if resp.json().get("ok"):
                        return
            logger.warning("show_edited rejected for card %s: %s", card_id, resp.json())
        except Exception as exc:
            logger.warning("show_edited failed: card=%s error=%s", card_id, exc)

    async def show_card(self, cb_message: dict, post: Post) -> None:
        """Redraw the suggestion card in place: fresh body and buttons (CUT-87 toggle)."""
        is_photo = "photo" in cb_message
        key = "caption" if is_photo else "text"
        body = _card_body(post, self._settings)
        if is_photo and len(body) > _PHOTO_CAPTION_LIMIT:
            body = body[: _PHOTO_CAPTION_LIMIT - 1] + "…"
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                self._url("editMessageCaption" if is_photo else "editMessageText"),
                json={
                    "chat_id": cb_message["chat"]["id"],
                    "message_id": cb_message["message_id"],
                    key: body,
                    "reply_markup": {"inline_keyboard": _card_keyboard(post)},
                },
            )
        if not resp.json().get("ok"):
            logger.warning("show_card rejected: %s", resp.json().get("description"))

    async def show_reason_picker(
        self, cb_message: dict, post_id: int, almost: bool = False
    ) -> None:
        """Edit the card in place to show the reason chips (❌ Reject or 🤏 Almost)."""
        prefix = "almostr" if almost else "reason"
        chips = [_btn(label, f"{prefix}:{post_id}:{r}") for r, label in _REJECT_REASONS.items()]
        last = [_btn("Skip", f"{prefix}:{post_id}:skip")]
        if not almost:  # the image was fine by definition on an Almost
            last.insert(0, _btn("🚫 Ban image", f"reason:{post_id}:{_BAN_REASON}"))
        await self._edit_card(cb_message, "What's off?" if almost else "Why reject?", [chips, last])


def _card_body(post: Post, settings: Settings) -> str:
    """The review card's text: the anchor line (M12), then the publishable caption (a text
    carousel's caption is its hook lines; the slides went out as an album)."""
    caption = render_full_caption(post, settings)
    if post.format == TEXT_CAROUSEL and post.carousel:
        caption = f"📑 Carousel · {len(post.carousel['slides'])} slides\n\n{caption}"
    return f"{anchors.label(post.anchor)}\n\n{caption}" if post.anchor else caption


def _card_keyboard(post: Post) -> list[list[dict[str, str]]]:
    """The suggestion card's buttons; the last row flips the post's format (CUT-87)."""
    pid = post.id
    flip = _btn("🖼 Single", f"car:{pid}") if post.format == TEXT_CAROUSEL else _btn(
        "📑 Carousel", f"car:{pid}"
    )
    return [
        [_btn("✅ Approve", f"approve:{pid}"), _btn("📚 Keep", f"keep:{pid}"),
         _btn("✏️ Fix", f"fix:{pid}")],
        [_btn("🤏 Almost", f"almost:{pid}"), _btn("❌ Reject", f"reject:{pid}")],
        [flip],
    ]


def slide_album(post: Post, settings: Settings) -> list[tuple[bytes, str]]:
    """The carousel's rendered slides as an album (Telegram allows 2–10; slides are 3–6)."""
    slides = (post.carousel or {}).get("slides", [])
    src = image_path(post, settings)
    return [(slide_jpeg(src, t, n, len(slides)), "") for n, t in enumerate(slides, 1)]


def _btn(text: str, data: str) -> dict[str, str]:
    return {"text": text, "callback_data": data}


async def _status_counts(session: AsyncSession, brand: Brand) -> dict[PostStatus, int]:
    rows = await session.execute(
        select(Post.status, func.count()).where(Post.brand_id == brand.id).group_by(Post.status)
    )
    return {r[0]: r[1] for r in rows.all()}


async def _console_counts(
    session: AsyncSession, brand: Brand, settings: Settings
) -> dict[str, int]:
    """The numbers the grid labels and the home card show: pending, queue, unused stock."""
    by = await _status_counts(session, brand)
    return {
        "pending": by.get(PostStatus.SUGGESTED, 0),
        "queue": by.get(PostStatus.APPROVED, 0) + by.get(PostStatus.PUBLISHING, 0),
        "stock": (await stock.counts(session, brand, settings))["unused"],
    }


def _console_rows(
    counts: dict[str, int] | None = None, back_only: bool = False
) -> list[list[dict[str, str]]]:
    if back_only:
        return [[_btn("‹ Menu", "con:home")]]

    def label(name: str) -> str:
        key = _COUNTED.get(name)
        return f"{name} {counts[key]}" if counts and key else name

    return [[_btn(label(name), f"con:{name.lower()}") for name in row] for row in _CONSOLE_GRID]


class _CardWriter(TelegramNotifier):
    """A notifier whose ``send_message`` edits the console card instead of sending.

    Output without buttons shows the full grid; output with buttons (``/mode`` confirm,
    ``/queue`` rows) shows only those plus "‹ Menu", which redraws the status card.

    Handlers stay untouched: a tap on the card runs the same handler as the typed
    command, and its output (plus any buttons it adds) replaces the card body, with
    the grid kept underneath. Everything else (cards, toasts) still goes out normally.
    """

    def __init__(
        self, base: TelegramNotifier, message_id: int, session: AsyncSession, brand: Brand
    ) -> None:
        super().__init__(base._settings, base._chat_id)
        self.scheduler = base.scheduler
        self._message_id = message_id
        self._session = session  # for the live counts on the grid labels
        self._brand = brand

    async def send_message(
        self,
        text: str,
        *,
        html: bool = False,
        keyboard: list[list[dict[str, str]]] | None = None,
    ) -> None:
        if keyboard:  # a command with its own buttons gets a sub-menu: its buttons + one way back
            rows = keyboard + _console_rows(back_only=True)
        else:
            rows = _console_rows(await _console_counts(self._session, self._brand, self._settings))
        body: dict[str, Any] = {
            "chat_id": self._chat_id,
            "message_id": self._message_id,
            "text": text,
            "reply_markup": {"inline_keyboard": rows},
        }
        if html:
            body["parse_mode"] = "HTML"
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(self._url("editMessageText"), json=body)
        if html and not resp.json().get("ok"):
            logger.warning("HTML editMessageText rejected: %s", resp.json().get("description"))
            plain = html_lib.unescape(re.sub(r"<[^>]+>", "", text))
            await self.send_message(plain, keyboard=keyboard)


def _card_or_chat(
    notifier: TelegramNotifier, cb: dict, session: AsyncSession, brand: Brand
) -> TelegramNotifier:
    """Taps on the console card edit the card; taps elsewhere (a /queue DM) reply as usual."""
    markup = json.dumps(cb["message"].get("reply_markup") or {})
    if '"con:' not in markup:
        return notifier
    return _CardWriter(notifier, cb["message"]["message_id"], session, brand)


_BRAND_SHOW_LIMIT = 3500  # inside Telegram's 4096-char cap, with the <pre> wrapper
_DISTILL_DIFF_LIMIT = 3000  # keeps rationale + diff inside Telegram's 4096-char message cap
_EDITABLE = (PostStatus.SUGGESTED, PostStatus.APPROVED)
_TERMINAL_CB = {PostStatus.PUBLISHING, PostStatus.PUBLISHED, PostStatus.FAILED}
_CARD_VERBS = {"approve", "keep", "reject", "almost", "reason", "almostr", "fix", "car"}


# ─────────────────────────────── status helper ───────────────────────────────


async def _build_status_summary(session: AsyncSession, brand: Brand, settings: Settings) -> str:
    """The detailed /status view — one function, so new lines (M10.3 cost) land here."""
    counts = await _status_counts(session, brand)
    recent = (
        await session.scalars(
            select(Post)
            .where(Post.brand_id == brand.id, Post.status == PostStatus.PUBLISHED)
            .order_by(Post.published_at.desc())
            .limit(5)
        )
    ).all()
    e = html_lib.escape
    lines = []
    if await prefs.mode(session, brand.id) == prefs.LEARNING:
        lines.append("🎓 <b>LEARNING MODE</b> — nothing publishes\n")
    lines.append("<b>Pipeline</b>")
    block = [f"{s:<10} {counts[s]}" for s in PostStatus if counts.get(s, 0)]
    queue_depth = counts.get(PostStatus.APPROVED, 0) + counts.get(PostStatus.PUBLISHING, 0)
    block.append(f"{'queue':<10} {queue_depth}")
    lines.append("<code>" + e("\n".join(block)) + "</code>")
    c = await stock.counts(session, brand, settings)
    lines.append("\n<b>Stock</b>\n" + e(stock.summary_line(c)))
    lines.append("\n<b>Learning</b>\n" + e(await _learning_line(session, brand, settings)))
    lines.append("\n<b>Cost</b>\n" + e(await _cost_line(session, brand)))
    if recent:
        pub = []
        for p in recent:
            ts = p.published_at.strftime("%Y-%m-%d %H:%M UTC") if p.published_at else "?"
            pub.append(f"#{p.id} — {ts}")
        lines.append("\n<b>Last published</b>\n<code>" + e("\n".join(pub)) + "</code>")
    return "\n".join(lines)


_COST_DAYS = 30


async def _cost_line(session: AsyncSession, brand: Brand) -> str:
    """LLM spend on this brand's captions over the last 30 days (posts with a priced usage)."""
    since = datetime.now(UTC) - timedelta(days=_COST_DAYS)
    total, n = (
        await session.execute(
            select(func.sum(Post.cost_usd), func.count(Post.cost_usd)).where(
                Post.brand_id == brand.id, Post.created_at >= since
            )
        )
    ).one()
    if not n:
        return f"cost: no priced posts in the last {_COST_DAYS}d"
    return f"cost: ${float(total):.2f} over {n} posts (last {_COST_DAYS}d)"


async def _learning_line(session: AsyncSession, brand: Brand, settings: Settings) -> str:
    """The /status learning line — the verdict counts that tell the owner when to go live."""
    if not settings.learning_enabled:
        return "learning: off"
    n = await learning.verdict_counts(session, brand.id, settings)
    ctx = await learning.build_context(session, brand.id, settings)
    return (
        f"learning: {n.get(Decision.APPROVE, 0)} ✅ · {n.get(Decision.ALMOST, 0)} 🤏 · "
        f"{n.get(Decision.REJECT, 0)} ❌ (last {settings.learning_window_days}d)\n"
        f"  prompt sees: {ctx.summary()}"
    )


# ─────────────────────────────── command handlers ────────────────────────────


async def _cmd_status(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    await notifier.send_message(await _build_status_summary(session, brand, settings), html=True)


async def _build_home(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, settings: Settings
) -> str:
    """The card's default body: what needs the owner, not the raw status dump."""
    c = await _console_counts(session, brand, settings)
    e = html_lib.escape
    learning = await prefs.mode(session, brand.id) == prefs.LEARNING
    lines = [
        "🎓 <b>Learning mode</b> — nothing publishes" if learning else "🚀 <b>Live</b>",
    ]
    if not settings.publishing_live:
        lines.append("🔴 <b>DRY-RUN</b> — publishing is off, nothing reaches Instagram")
    lines.append(f"🟡 {c['pending']} waiting for review")
    runs = sched.next_runs(notifier.scheduler) if notifier.scheduler is not None else {}
    nxt = min((t for k, t in runs.items() if k.startswith("posting-") and t), default=None)
    queued = f"📬 {c['queue']} queued"
    lines.append(f"{queued} · next post {_fmt_next(nxt)}" if nxt else queued)
    lines.append(f"📷 {c['stock']} unused photos")
    if (used := stock.disk_usage_pct(settings)) is not None and used > _DISK_WARN_PCT:
        lines.append(f"⚠️ Stock volume {used}% full")
    lines.append("📚 " + e((await _learning_line(session, brand, settings)).split("\n")[0]))
    now = datetime.now(ZoneInfo(settings.schedule_tz)).strftime("%H:%M")
    lines.append(f"<i>updated {now}</i>")
    return "\n".join(lines)


async def _cmd_console(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    text = await _build_home(session, notifier, brand, settings)
    await notifier.send_console(
        text, _console_rows(await _console_counts(session, brand, settings))
    )


async def _cmd_home(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    await notifier.send_message(await _build_home(session, notifier, brand, settings), html=True)


async def _cmd_help(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    e = html_lib.escape
    lines = ["<b>Review a card</b>", e(_HELP_CARD)]
    for group in dict.fromkeys(g for g, *_ in _COMMANDS):
        lines.append(f"\n<b>{group}</b>")
        lines += [f"/{c} {e(u)}".rstrip() for g, c, _, u in _COMMANDS if g == group]
    lines.append("\nSend photos to add them to the stock library — send as file for full quality.")
    await notifier.send_message("\n".join(lines), html=True)


async def _cmd_stock(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    sub, _, ref = args.partition(" ")
    if sub == "unban":
        if await stock.unban_image(session, brand.id, ref.strip()):
            await session.commit()
            await notifier.send_message(f"{ref.strip()} is back in the pool.")
        else:
            await notifier.send_message(
                f"{ref.strip() or '<file>'} is not banned. Usage: /stock unban <file>"
            )
        return
    c = await stock.counts(session, brand, settings)
    banned = (
        await session.scalars(
            select(BannedImage.image_ref)
            .where(BannedImage.brand_id == brand.id)
            .order_by(BannedImage.image_ref)
        )
    ).all()
    e = html_lib.escape
    lines = [e(stock.summary_line(c))]
    keyboard: list[list[dict[str, str]]] = [[_btn("🖼 Browse", "stk:p:0")]]
    if brand.drive_folder_id:
        keyboard[0].append(_btn("🔄 Sync Drive", "con:sync"))
    else:
        keyboard[0].append(_btn("📁 Link Drive", "con:drive"))
    live = await anchors.live(session, brand.id)
    n_ideas = sum(a.kind == AnchorKind.IDEA for a, _ in live)
    lines.append(f"{c['total']} images · {n_ideas} ideas · {len(live) - n_ideas} dates")
    if live:
        lines.append("<b>Anchors</b>")
        trash = []
        for i, (a, left) in enumerate(live[:_LIST_ROWS], 1):
            note = "yearly" if a.kind == AnchorKind.DATE else f"{left} left"
            lines.append(f"{i}. {e(anchors.label(a))} ({note})")
            trash.append(_btn(f"🗑 {i}", f"anc:del:{a.id}"))
        keyboard += [trash[j : j + 5] for j in range(0, len(trash), 5)]
        if len(live) > _LIST_ROWS:
            lines.append(f"… +{len(live) - _LIST_ROWS} more anchors")
    for ref in banned[:_LIST_ROWS]:
        data = f"unban:{ref}"
        if len(data.encode()) <= _CALLBACK_DATA_MAX:
            lines.append(f"🚫 <code>{e(ref)}</code>")
            keyboard.append([_btn(f"♻️ Unban {ref}", data)])
        else:  # too long for callback data — the typed command still works
            lines.append(f"🚫 <code>{e(ref)}</code> — /stock unban {e(ref)}")
    if len(banned) > _LIST_ROWS:
        more = len(banned) - _LIST_ROWS
        lines.append(f"… +{more} more banned — /stock unban &lt;file&gt; works for any of them")
    await notifier.send_message("\n".join(lines), html=True, keyboard=keyboard)


async def _cmd_generate(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    from app.pipeline import generate
    from app.pipeline import review as _rev

    n = int(args) if args.isdigit() else settings.batch_size
    if n > _GENERATE_MAX:
        await notifier.send_message(f"Capped at {_GENERATE_MAX} per /generate.")
        n = _GENERATE_MAX
    n = max(n, 1)
    waiting: list[str] = []
    posts = await generate.generate_batch(session, brand, n=n, waiting=waiting)
    await _rev.send_for_review(posts, notifier)
    await notifier.send_message(f"Generated {len(posts)} post(s) — check your review DMs.")
    if warning := await stock.low_stock_message(
        session, brand, settings, len(posts), n, waiting
    ):
        await notifier.send_message(warning)


async def _cmd_postnow(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    from app.pipeline import publish

    if await prefs.mode(session, brand.id) == prefs.LEARNING:
        await notifier.send_message("Learning mode — /mode live to publish.")
        return
    if args.isdigit():
        post = await publish.publish_by_id(session, brand.id, int(args))
        if post is None:
            await notifier.send_message(f"Post #{args} not found.")
        elif post.status == PostStatus.PUBLISHED:
            await notifier.send_message(f"Post #{post.id} published ✅")
        elif post.status == PostStatus.FAILED:
            await notifier.send_message(f"Post #{post.id} publish failed.")
        elif post.status == PostStatus.KEPT:
            await notifier.send_message(
                f"Post #{post.id} is kept (learning only) — tap 📤 on its card"
            )
        else:
            await notifier.send_message(f"Post #{post.id} is {post.status}, not approved.")
    else:
        post = await publish.publish_next(session, brand.id)
        if post is None:
            await notifier.send_message("Queue is empty — nothing to publish.")
        elif post.status == PostStatus.PUBLISHED:
            await notifier.send_message(f"Post #{post.id} published ✅")
        else:
            await notifier.send_message(f"Post #{post.id} publish failed.")


def _tick(on: bool) -> str:
    return " ✓" if on else ""


async def _cmd_mode(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    current = await prefs.mode(session, brand.id)
    want = args.lower().strip()
    if not want:  # confirmation keyboard: mode must not flip by accident
        await notifier.send_message(
            f"Mode: <b>{current}</b>\nSwitch to:",
            html=True,
            keyboard=[
                [
                    _btn(f"🎓 Learning{_tick(current == prefs.LEARNING)}", "mode:learning"),
                    _btn(f"🚀 Live{_tick(current == prefs.LIVE)}", "mode:live"),
                ]
            ],
        )
        return
    if want not in (prefs.LIVE, prefs.LEARNING):
        await notifier.send_message("Usage: /mode learning | /mode live")
        return
    await _set_mode(session, notifier, brand, want)


async def _set_mode(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, want: str
) -> None:
    await prefs.set(session, brand.id, prefs.MODE, want)
    scheduler = notifier.scheduler
    if scheduler is not None:
        sched.apply_mode(scheduler, want)
    if want == prefs.LEARNING:
        n = await queue.queue_length(session, brand.id)
        queued = f" {n} queued post(s) stay queued." if n else ""
        await notifier.send_message(
            "🎓 Learning mode — ✅ now means 📚 Keep, posting slots paused, "
            f"/postnow disabled.{queued}"
        )
    else:
        await notifier.send_message("🚀 Live — posting slots resumed, ✅ publishes again.")


_SCHEDULE_USAGE = (
    "Usage: /schedule · /schedule post 12:00,18:00 (1–6 HH:MM) · "
    '/schedule generate 09:00 | "0 9 * * 1-5" · /schedule expire 7|never · '
    "/schedule calendar on|off · /schedule reset"
)


def _fmt_next(when: Any) -> str:
    return when.strftime("%a %d %b %H:%M") if when is not None else "paused"


_PICK_HOURS = range(7, 23)  # the hour grid: 07…22, four per row
_SIMPLE_CRON = re.compile(r"^0 (\d{1,2}) \* \* \*$")


def _schedule_keyboard(
    slots: list[tuple[int, int]],
    cron: str,
    expire: int | None = prefs.EXPIRE_DEFAULT,
    calendar: bool = False,
) -> list[list[dict[str, str]]]:
    """Tap-to-edit: ✖ per slot, + Add slot, generation hour, expiry, reset.
    ponytail: buttons work in whole hours; minutes still go through the typed command."""
    rows = [
        [_btn(f"✖ {h:02d}:{m:02d}", f"sch:del:{h:02d}{m:02d}") for h, m in slots[i : i + 3]]
        for i in range(0, len(slots), 3)
    ]
    m = _SIMPLE_CRON.match(cron)
    gen = f"⏰ Generate {int(m[1]):02d}:00" if m else "⏰ Generate at…"
    rows.append([_btn("＋ Add slot", "sch:pick:add"), _btn(gen, "sch:pick:gen")])
    current = prefs.NEVER if expire is None else str(expire)
    rows.append(
        [
            _btn(f"⌛ {v}{_tick(v == current)}", f"sch:exp:{v}")
            for v in prefs.EXPIRE_CHOICES
        ]
    )
    state, flip = ("on", "off") if calendar else ("off", "on")
    rows.append([_btn(f"📅 Calendar: {state}", f"sch:cal:{flip}")])
    rows.append([_btn("↺ Reset to defaults", "sch:reset")])
    return rows


def _hour_grid(what: str) -> list[list[dict[str, str]]]:
    hours = [_btn(f"{h:02d}:00", f"sch:{what}:{h}") for h in _PICK_HOURS]
    rows = [hours[i : i + 4] for i in range(0, len(hours), 4)]
    rows.append([_btn("‹ Schedule", "sch:view")])
    return rows


async def _schedule_view(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, settings: Settings
) -> tuple[str, list[list[dict[str, str]]]]:
    cron = await prefs.generation_cron(session, brand.id, settings)
    slots = await prefs.posting_slots(session, brand.id, settings)
    lines = [f"Schedule ({settings.schedule_tz})", f"generate: {cron}"]
    runs = sched.next_runs(notifier.scheduler) if notifier.scheduler is not None else {}
    if "generation" in runs:
        lines.append(f"  next: {_fmt_next(runs['generation'])}")
    lines.append(f"post: {prefs.format_slots(slots)}")
    for hh, mm in slots:
        job_id = f"posting-{hh:02d}{mm:02d}"
        if job_id in runs:
            lines.append(f"  {hh:02d}:{mm:02d} next: {_fmt_next(runs[job_id])}")
    expire = await prefs.expire_days(session, brand.id)
    lines.append(f"expire unreviewed after: {'never' if expire is None else f'{expire} days'}")
    calendar = await prefs.get(session, brand.id, holidays.CALENDAR, "off") == "on"
    lines.append(
        "calendar: on — asks a week before holidays and /date dates"
        if calendar
        else "calendar: off"
    )
    if await prefs.mode(session, brand.id) == prefs.LEARNING:
        lines.append("🎓 learning mode — slots are paused")
    return "\n".join(lines), _schedule_keyboard(slots, cron, expire, calendar)


async def _cmd_schedule(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    sub, _, rest = args.partition(" ")
    sub, rest = sub.lower(), rest.strip()
    scheduler = notifier.scheduler
    tz = settings.schedule_tz
    paused = await prefs.mode(session, brand.id) == prefs.LEARNING

    if sub == "":
        text, keyboard = await _schedule_view(session, notifier, brand, settings)
        await notifier.send_message(text, keyboard=keyboard)
        return
    if sub == "post":
        try:
            slots = prefs.parse_slots(rest)
        except ValueError as exc:
            await notifier.send_message(f"{exc}\n{_SCHEDULE_USAGE}")
            return
        await prefs.set(session, brand.id, prefs.POSTING_SLOTS, prefs.format_slots(slots))
        if scheduler is not None:
            sched.apply_slots(scheduler, slots, tz, paused=paused)
    elif sub == "generate":
        try:
            cron = prefs.parse_generation(rest)
        except ValueError:
            await notifier.send_message(f"Bad time or cron.\n{_SCHEDULE_USAGE}")
            return
        await prefs.set(session, brand.id, prefs.GENERATION_CRON, cron)
        if scheduler is not None:
            sched.reschedule_generation(scheduler, cron, tz)
    elif sub == "expire":
        if rest.lower() not in prefs.EXPIRE_CHOICES and not (rest.isdigit() and int(rest) > 0):
            await notifier.send_message(_SCHEDULE_USAGE)
            return
        await prefs.set(session, brand.id, prefs.EXPIRE_DAYS, rest.lower())
    elif sub == "calendar":
        if rest.lower() not in ("on", "off"):
            await notifier.send_message(_SCHEDULE_USAGE)
            return
        await prefs.set(session, brand.id, holidays.CALENDAR, rest.lower())
    elif sub == "reset":
        await prefs.delete(session, brand.id, prefs.POSTING_SLOTS)
        await prefs.delete(session, brand.id, prefs.GENERATION_CRON)
        if scheduler is not None:
            sched.apply_slots(scheduler, settings.posting_slots_list, tz, paused=paused)
            sched.reschedule_generation(scheduler, settings.generation_cron, tz)
    else:
        await notifier.send_message(_SCHEDULE_USAGE)
        return
    text, keyboard = await _schedule_view(session, notifier, brand, settings)
    await notifier.send_message(text, keyboard=keyboard)


async def _schedule_callback(
    session: AsyncSession,
    notifier: TelegramNotifier,
    brand: Brand,
    cb: dict,
    arg: str,
    settings: Settings,
) -> None:
    """``sch:view`` / ``sch:pick:add|gen`` / ``sch:add:H`` / ``sch:del:HHMM`` / ``sch:gen:H`` /
    ``sch:exp:<3|7|14|never>`` / ``sch:cal:on|off`` / ``sch:reset`` — every edit is replayed through
    ``_cmd_schedule`` so one path applies it."""
    what, _, val = arg.partition(":")
    slots = await prefs.posting_slots(session, brand.id, settings)
    args, toast = "", ""
    if what == "pick" and val in ("add", "gen"):
        title = "Add a posting slot:" if val == "add" else "Generate daily at:"
        await notifier.send_message(title, keyboard=_hour_grid(val))
        return
    if what == "add" and val.isdigit():
        new = sorted(set(slots) | {(int(val), 0)})
        if len(new) > prefs.MAX_SLOTS:
            await notifier.answer_callback(cb["id"], f"Max {prefs.MAX_SLOTS} slots")
            return
        args, toast = f"post {prefs.format_slots(new)}", f"Added {int(val):02d}:00"
    elif what == "del" and len(val) == 4 and val.isdigit():
        gone = (int(val[:2]), int(val[2:]))
        keep = [x for x in slots if x != gone]
        if not keep:
            await notifier.answer_callback(cb["id"], "Keep at least one slot")
            return
        args, toast = f"post {prefs.format_slots(keep)}", f"Removed {val[:2]}:{val[2:]}"
    elif what == "gen" and val.isdigit():
        args, toast = f"generate {int(val):02d}:00", f"Generating daily at {int(val):02d}:00"
    elif what == "exp" and val in prefs.EXPIRE_CHOICES:
        args = f"expire {val}"
        toast = "Never expire" if val == prefs.NEVER else f"Expire after {val} days"
    elif what == "cal" and val in ("on", "off"):
        args, toast = f"calendar {val}", f"Calendar {val}"
    elif what == "reset":
        args, toast = "reset", "Back to env defaults"
    elif what != "view":
        return
    await notifier.answer_callback(cb["id"], toast)
    await _cmd_schedule(session, notifier, brand, args, settings)


async def _cmd_queue(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    posts = await queue.approved(session, brand.id)
    if not posts:
        await notifier.send_message("Queue is empty.")
        return
    e = html_lib.escape
    lines = [f"<b>Queue</b> ({len(posts)} post(s))"]
    keyboard = []
    for p in posts[:_LIST_ROWS]:
        preview = (p.caption_he[:60] + "…") if len(p.caption_he) > 60 else p.caption_he
        lines.append(f"#{p.id} · pos {p.queue_position} · {e(preview)}")
        keyboard.append(
            [_btn(f"▶ Post now #{p.id}", f"postnow:{p.id}"), _btn("❌ Drop", f"drop:{p.id}")]
        )
    if len(posts) > _LIST_ROWS:
        lines.append(f"… +{len(posts) - _LIST_ROWS} more, in order")
    await notifier.send_message("\n".join(lines), html=True, keyboard=keyboard)


async def _cmd_requeue(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    if not args.isdigit():
        await notifier.send_message("Usage: /requeue <id>")
        return
    post = await review.own_post(session, brand.id, int(args))
    if post is None:
        await notifier.send_message(f"Post #{args} not found.")
        return
    if post.status != PostStatus.FAILED:
        await notifier.send_message(f"Post #{post.id} is {post.status}, not failed.")
        return
    await queue.requeue(session, post)
    await session.commit()
    await notifier.send_message(f"Post #{post.id} requeued at position {post.queue_position}.")


async def _cmd_pending(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    """List what awaits review; resend only on request (``/pending resend`` or the button)."""
    if args.strip().lower() == "resend":
        await _resend_pending(session, notifier, brand)
        return
    posts = (
        await session.scalars(
            select(Post)
            .where(Post.brand_id == brand.id, Post.status == PostStatus.SUGGESTED)
            .order_by(Post.id.desc())
        )
    ).all()
    if not posts:
        await notifier.send_message("No pending posts.")
        return
    e = html_lib.escape
    lines = [f"<b>{len(posts)} pending</b> — newest first"]
    for p in posts[:_LIST_ROWS]:
        preview = (p.caption_he[:60] + "…") if len(p.caption_he) > 60 else p.caption_he
        lines.append(f"#{p.id} · {e(preview)}")
    if len(posts) > _LIST_ROWS:
        lines.append(f"… +{len(posts) - _LIST_ROWS} more")
    n = min(len(posts), _PENDING_RESEND)
    await notifier.send_message(
        "\n".join(lines), html=True, keyboard=[[_btn(f"🔁 Resend newest {n}", "pend:resend")]]
    )


async def _resend_pending(session: AsyncSession, notifier: TelegramNotifier, brand: Brand) -> None:
    from app.pipeline import review as _rev

    pending = (Post.brand_id == brand.id, Post.status == PostStatus.SUGGESTED)
    total = await session.scalar(select(func.count()).select_from(Post).where(*pending))
    if not total:
        await notifier.send_message("No pending posts.")
        return
    latest = (
        await session.scalars(
            select(Post).where(*pending).order_by(Post.id.desc()).limit(_PENDING_RESEND)
        )
    ).all()
    tail = f" — resending the latest {len(latest)}…" if total > len(latest) else " — resending…"
    await notifier.send_message(f"<b>{total} pending post(s)</b>{tail}", html=True)
    await _rev.send_for_review(list(reversed(latest)), notifier)  # oldest first, newest on top


async def _cmd_distill(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    try:
        result = await distill.propose(session, settings, brand)
    except CaptionError as exc:
        await notifier.send_message(f"Distill failed: {exc}")
        return
    if isinstance(result, str):
        await notifier.send_message(result)
    else:
        await notifier.send_distill(result)


async def _cmd_brand(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    text = brands.text(brand)
    if len(text) > _BRAND_SHOW_LIMIT:
        text = text[:_BRAND_SHOW_LIMIT] + "\n… (truncated; brand_sync.py pull gives the full text)"
    body = f"<b>Brand text</b>\n<pre>{html_lib.escape(text)}</pre>"
    await notifier.send_message(body, html=True)


async def _cmd_idea(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    """``/idea <text>`` adds an idea; bare ``/idea`` lists the active ones."""
    if args:
        await anchors.add(session, brand.id, AnchorKind.IDEA, args)
        await notifier.send_message(f"💡 Saved — an upcoming post will be about: {args}")
        return
    ideas = [(a, n) for a, n in await anchors.live(session, brand.id) if a.kind == "idea"]
    if not ideas:
        await notifier.send_message(
            "No ideas yet. /idea <text>, or send a photo with a caption, and a post will be "
            "about it."
        )
        return
    lines = [f"💡 {a.text} ({n} left)" for a, n in ideas]
    await notifier.send_message("Ideas waiting for a post:\n" + "\n".join(lines))


async def _cmd_date(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    """``/date YYYY-MM-DD <text>`` adds a yearly brand date the calendar asks about."""
    raw, _, text = args.partition(" ")
    try:
        when = date.fromisoformat(raw)
    except ValueError:
        await notifier.send_message("Usage: /date 2027-03-02 our 3rd birthday")
        return
    if not text.strip():
        await notifier.send_message("Usage: /date 2027-03-02 our 3rd birthday")
        return
    await anchors.add(session, brand.id, AnchorKind.DATE, text.strip(), event_date=when)
    reply = f"📅 Saved: {text.strip()} on {when:%d %b}, every year. I'll ask a week before."
    if await prefs.get(session, brand.id, holidays.CALENDAR, "off") != "on":
        reply += " The calendar is off — turn it on in /schedule."
    await notifier.send_message(reply)


async def _calendar_callback(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, cb: dict, arg: str
) -> None:
    """``cal:<1|2|no|never>:<key>:<yyyymmdd>`` — the answer to a calendar ask card."""
    what, _, rest = arg.partition(":")
    key, _, ymd = rest.rpartition(":")
    try:
        when = datetime.strptime(ymd, "%Y%m%d").date()
    except ValueError:
        return
    if what == "never":
        await prefs.set(session, brand.id, holidays.NEVER_PREFIX + key, "1")
        result = "🚫 Won't ask about this again"
    elif what in ("1", "2"):
        text = None
        if key.startswith("h:"):
            text = holidays.holiday_text(key, when)
        elif key.removeprefix("d:").isdigit():
            row = await session.get(Anchor, int(key.removeprefix("d:")))
            text = row.text if row is not None and row.brand_id == brand.id else None
        if text is None:
            await notifier.answer_callback(cb["id"], "Gone")
            return
        dup = await session.scalar(
            select(Anchor.id).where(
                Anchor.brand_id == brand.id,
                Anchor.kind == AnchorKind.HOLIDAY,
                Anchor.text == text,
                Anchor.event_date == when,
                Anchor.deleted_at.is_(None),
            )
        )
        if dup is None:
            await anchors.add(
                session, brand.id, AnchorKind.HOLIDAY, text, event_date=when, uses_left=int(what)
            )
        result = f"✅ {what} post{'s' if what == '2' else ''} coming"
    elif what == "no":
        result = "❌ Skipped"
    else:
        return
    await notifier.answer_callback(cb["id"], result)
    await notifier.edit_control(cb["message"], f"{cb['message'].get('text', '')}\n\n{result}", [])


_DRIVE_OFF = "Google Drive is not set up on this server (GOOGLE_SERVICE_ACCOUNT_JSON is blank)."


async def _cmd_drive(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    """``/drive`` = the address to share with; ``/drive <link|id>`` = verify and link."""
    client = drive.client(settings)
    if client is None:
        await notifier.send_message(_DRIVE_OFF)
        return
    share = (
        f"Share a Google Drive folder with {client.email} as Editor (the bot files posted "
        "and banned photos into sub-folders), then send /drive <folder link>."
    )
    if not args:
        lines = [share]
        if brand.drive_folder_id:
            when = brand.drive_synced_at
            last = f"{when:%d %b %H:%M} UTC" if when else "never"
            lines.append(f"Linked folder: {brand.drive_folder_id} · last sync {last} · /sync")
        await notifier.send_message("\n".join(lines))
        return
    folder_id = drive.parse_folder_id(args)
    if folder_id is None:
        await notifier.send_message("That is not a Drive folder link. " + share)
        return
    try:
        meta = await client.get(folder_id)
        if meta.get("mimeType") != drive.FOLDER_MIME:
            await notifier.send_message("That link is a file, not a folder.")
            return
        n = len(await client.list_images(folder_id))
    except drive.DriveError as exc:
        if exc.status in (403, 404):
            await notifier.send_message(f"I can't see that folder. {share}")
        else:
            await notifier.send_message(f"Drive error ({exc.status}): {exc}")
        return
    brand.drive_folder_id = folder_id
    await session.commit()
    await notifier.send_message(
        f"Linked “{meta.get('name', folder_id)}” — {n} photo(s) in it. "
        "/sync imports them now; new ones are pulled nightly."
    )


async def _cmd_sync(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, args: str, settings: Settings
) -> None:
    client = drive.client(settings)
    if client is None:
        await notifier.send_message(_DRIVE_OFF)
        return
    if not brand.drive_folder_id:
        await notifier.send_message("No Drive folder linked yet — /drive shows how.")
        return
    try:
        n = await drive.sync(session, brand, settings, client)
    except drive.DriveError as exc:
        await notifier.send_message(f"Drive sync failed ({exc.status}): {exc}")
        return
    await notifier.send_message(f"Drive sync: {n} new photo{'s' if n != 1 else ''} imported.")


_HANDLERS: dict[str, Any] = {
    "/console": _cmd_console,
    "/home": _cmd_home,
    "/status": _cmd_status,
    "/generate": _cmd_generate,
    "/postnow": _cmd_postnow,
    "/queue": _cmd_queue,
    "/requeue": _cmd_requeue,
    "/pending": _cmd_pending,
    "/stock": _cmd_stock,
    "/idea": _cmd_idea,
    "/date": _cmd_date,
    "/drive": _cmd_drive,
    "/sync": _cmd_sync,
    "/schedule": _cmd_schedule,
    "/mode": _cmd_mode,
    "/distill": _cmd_distill,
    "/brand": _cmd_brand,
    "/help": _cmd_help,
    "/start": _cmd_help,
}


# ─────────────────────────────── photo upload ────────────────────────────────


_BOT_DOWNLOAD_MAX = 20 * 1024 * 1024  # Telegram's bot getFile limit
_ALBUM_QUIET = 2.0  # seconds without a new file before the one reply per album
_IMAGE_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
}


@dataclass
class _Album:
    saved: int = 0
    dupes: int = 0
    failed: int = 0
    idea: str = ""
    timer: asyncio.Task[None] | None = None


# ponytail: in-process album state; a restart inside the 2 s window loses one reply, not files.
_albums: dict[str, _Album] = {}


def _upload_summary(saved: int, dupes: int, failed: int = 0, idea: str = "") -> str:
    parts = [f"Saved {saved} photo{'s' if saved != 1 else ''}"]
    if dupes:
        parts.append(f"{dupes} duplicate{'s' if dupes != 1 else ''} skipped")
    if failed:
        parts.append(f"{failed} failed")
    text = ", ".join(parts)
    return f"{text}\n💡 Idea saved: {idea}" if idea else text


async def _download_telegram_file(
    settings: Settings, notifier: TelegramNotifier, file_id: str
) -> tuple[bytes, str] | None:
    """``(bytes, file_path)`` of a Telegram file, or None when getFile refuses."""
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(notifier._url("getFile"), params={"file_id": file_id})
        data = resp.json()
        if not data.get("ok"):
            logger.warning("getFile failed: %s", data)
            return None
        file_path = data["result"]["file_path"]
        dl_url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}/{file_path}"
        return (await client.get(dl_url)).content, file_path


async def _flush_album(group: str, notifier: TelegramNotifier, delay: float) -> None:
    await asyncio.sleep(delay)
    album = _albums.pop(group, None)
    if album is not None:
        await notifier.send_message(
            _upload_summary(album.saved, album.dupes, album.failed, album.idea)
        )


async def _handle_upload(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, msg: dict, settings: Settings
) -> None:
    """A compressed ``photo`` or an image ``document`` (the original) → the stock library."""
    doc = msg.get("document")
    if doc is not None:
        file_id, size, name = doc["file_id"], doc.get("file_size") or 0, doc.get("file_name") or ""
        ext = _IMAGE_MIME_EXT.get((doc.get("mime_type") or "").lower()) or Path(name).suffix.lower()
        if size > _BOT_DOWNLOAD_MAX:
            await notifier.send_message("That file is too large for Telegram — use Drive.")
            return
    else:
        photo = msg["photo"][-1]  # largest size is last
        file_id, name, ext = photo["file_id"], "", ".jpg"
    group = msg.get("media_group_id")

    saved = dupe = failed = 0
    row: StockImage | None = None
    got = await _download_telegram_file(settings, notifier, file_id)
    if got is None:
        failed = 1
    else:
        content, file_path = got
        ext = ext if ext in stock.IMPORTABLE else Path(file_path).suffix.lower() or ".jpg"
        stock_dir = stock.brand_dir(settings, brand.stock_prefix)
        stock_dir.mkdir(parents=True, exist_ok=True)
        dest = stock.unique_path(stock_dir, (Path(name).stem or Path(file_path).stem) + ext)
        dest.write_bytes(content)
        try:
            row = await stock.register(session, brand, dest, "telegram", file_id, settings)
        except Exception:  # noqa: BLE001 — an unreadable HEIC must not lose the rest of an album
            logger.exception("Could not import %s", dest)
            dest.unlink(missing_ok=True)
            row, failed = None, 1
        await session.commit()
        saved, dupe = int(row is not None), int(row is None and not failed)

    # A caption makes the photo an idea (M12.1); an album carries it on one item.
    idea = (msg.get("caption") or "").strip()
    if idea:
        ref = row.image_ref if row is not None else None
        await anchors.add(session, brand.id, AnchorKind.IDEA, idea, image_ref=ref)

    if not group:
        if failed:
            await notifier.send_message("Failed to import that file.")
        else:
            await notifier.send_message(_upload_summary(saved, dupe, idea=idea))
        return
    album = _albums.setdefault(group, _Album())
    album.idea = album.idea or idea
    album.saved, album.dupes, album.failed = (
        album.saved + saved,
        album.dupes + dupe,
        album.failed + failed,
    )
    if album.timer is not None:
        album.timer.cancel()
    album.timer = asyncio.create_task(_flush_album(group, notifier, _ALBUM_QUIET))


# ─────────────────────────────── stock browser ───────────────────────────────


def _used_caption(n: int, item: stock.PageItem) -> str:
    use = "unused" if not item.used else f"used {item.used}×"
    if item.last_used:
        use += f", last {item.last_used:%d %b}"
    return f"{n} · {use}" + (" · 🚫 banned" if item.banned else "")


def _browse_rows(
    hashes: list[str | None], banned: set[int], page: int, pages: int
) -> list[list[dict[str, str]]]:
    """Ban row, delete row, nav row. ``hashes[i]`` None = deleted (inert ✖)."""
    ban_row, del_row = [], []
    for i, h in enumerate(hashes, 1):
        if h is None:
            ban_row.append(_btn("✖", "stk:n"))
            del_row.append(_btn("✖", "stk:n"))
        else:
            ban_row.append(_btn(f"🚫{i}✓" if i in banned else f"🚫 {i}", f"stk:b:{h}"))
            del_row.append(_btn(f"🗑 {i}", f"stk:d:{h}"))
    nav = []
    if page > 0:
        nav.append(_btn("‹ Prev", f"stk:p:{page - 1}"))
    if page < pages - 1:
        nav.append(_btn("Next ›", f"stk:p:{page + 1}"))
    nav.append(_btn("‹ Menu", "con:home"))
    return (
        [ban_row[:5], ban_row[5:], del_row[:5], del_row[5:], nav]
        if len(hashes) > 5
        else [
            ban_row,
            del_row,
            nav,
        ]
    )


async def _show_page(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, settings: Settings, page: int
) -> None:
    await stock.backfill_manual(session, brand, settings)
    await session.commit()
    items, page, pages = await stock.page_items(session, brand, settings, page)
    if not items:
        await notifier.send_message("No photos in the library yet — send some to this chat.")
        return
    root = Path(settings.stock_images_dir)
    thumbs = [
        (stock.thumbnail(root / it.ref), _used_caption(n, it)) for n, it in enumerate(items, 1)
    ]
    await notifier.send_media_group(thumbs)
    rows = _browse_rows(
        [stock.ref_hash(it.ref) for it in items],
        {n for n, it in enumerate(items, 1) if it.banned},
        page,
        pages,
    )
    await notifier.send_message(
        f"Page {page + 1}/{pages} — 🚫 bans the photo, 🗑 moves it to the trash", keyboard=rows
    )


async def _browse_callback(
    session: AsyncSession,
    notifier: TelegramNotifier,
    brand: Brand,
    cb: dict,
    arg: str,
    settings: Settings,
) -> None:
    """``stk:p:<page>`` · ``stk:b:<hash>`` · ``stk:d:<hash>`` · ``stk:n`` (inert)."""
    kind, _, val = arg.partition(":")
    if kind == "p" and val.isdigit():
        await notifier.answer_callback(cb["id"], "🖼 Loading…")
        await _show_page(session, notifier, brand, settings, int(val))
        return
    if kind not in ("b", "d"):
        await notifier.answer_callback(cb["id"], "Gone")
        return
    ref = next((r for r in stock.brand_refs(settings, brand) if stock.ref_hash(r) == val), None)
    if ref is None:
        await notifier.answer_callback(cb["id"], "Already gone")
        return
    if kind == "b":
        await stock.ban_image(session, brand.id, ref)
        await drive.write_back(session, brand.id, ref, drive.BANNED)
        toast = "🚫 Banned"
    else:
        problem = await stock.delete_image(session, brand, settings, ref)
        toast = "🗑 Moved to trash" if problem is None else f"Can't delete — {problem}"
    await session.commit()
    await notifier.answer_callback(cb["id"], toast)
    if toast.startswith("Can't"):
        return
    # Redraw from the keyboard the message already carries: the numbering stays that of the
    # thumbnails above it, with no server-side page state.
    msg = cb["message"]
    markup = msg.get("reply_markup", {}).get("inline_keyboard", [])
    item_btns = [
        b
        for row in markup
        for b in row
        if b["callback_data"].startswith(("stk:b:", "stk:d:", "stk:n"))
    ]
    ban_btns = item_btns[: len(item_btns) // 2]  # ban row first, then the same count of 🗑
    hashes: list[str | None] = []
    banned: set[int] = set()
    for i, b in enumerate(ban_btns, 1):
        h = b["callback_data"].removeprefix("stk:b:") if b["callback_data"] != "stk:n" else None
        if h == val and kind == "d":
            h = None
        if b["text"].endswith("✓") or (h == val and kind == "b"):
            banned.add(i)
        hashes.append(h)
    text = msg.get("text") or ""
    cur, _, tot = text.removeprefix("Page ").split(" ")[0].partition("/")
    rows = _browse_rows(hashes, banned, int(cur) - 1, int(tot))
    await notifier.edit_control(msg, text, rows)


# ─────────────────────────────── message dispatcher ──────────────────────────


async def _maybe_apply_edit(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, msg: dict, text: str
) -> bool:
    """If ``msg`` replies to our ✏️ Fix prompt, apply the edit. Returns True when handled."""
    prompt = msg.get("reply_to_message") or {}
    prompt_text = prompt.get("text") or ""  # a reply to a photo card has no "text" at all
    ref = _EDIT_REF.search(prompt_text)
    if not (prompt.get("from", {}).get("is_bot") and _EDIT_MARKER in prompt_text and ref):
        return False
    post_id, card_id = int(ref[1]), int(ref[2])
    lang = "he"
    if text[:3].lower() == "en:":
        lang, text = "en", text[3:].strip()
    if not text:
        await notifier.send_message("Empty caption — nothing changed.")
        return True
    pre = await review.own_post(session, brand.id, post_id)
    pre_state = (pre.status, pre.caption_he, pre.caption_en) if pre else None
    post = await apply_edit(session, brand.id, post_id, lang, text)
    if post is None:
        await notifier.send_message(f"Post #{post_id} not found.")
    elif pre_state == (post.status, post.caption_he, post.caption_en):
        # Nothing happened: either the text matched, or the status refuses edits.
        reason = "is unchanged" if post.status in _EDITABLE else f"is {post.status}, can't edit"
        await notifier.send_message(f"Post #{post_id} {reason}.")
    else:
        await notifier.show_edited(msg["chat"]["id"], card_id, post)
        await notifier.send_message(f"Post #{post_id} updated ({lang}) ✅")
    return True


async def process_message(
    session: AsyncSession, notifier: TelegramNotifier, msg: dict, settings: Settings
) -> None:
    """Route an incoming message from a brand's owner chat: ✏️ Fix replies, commands, photos.

    The chat resolves to its brand; any other chat is ignored.
    """
    chat_id = msg.get("chat", {}).get("id")
    brand = await brands.by_chat_id(session, chat_id)
    if brand is None:
        logger.warning("Ignoring message from unknown chat %s.", chat_id)
        return
    notifier = notifier.for_brand(brand)

    text = (msg.get("text") or "").strip()
    if text and await _maybe_apply_edit(session, notifier, brand, msg, text):
        return
    if text.startswith("/"):
        cmd, _, args = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        handler = _HANDLERS.get(cmd)
        if handler:
            await handler(session, notifier, brand, args.strip(), settings)
        return

    doc_mime = (msg.get("document") or {}).get("mime_type") or ""
    doc_ext = Path((msg.get("document") or {}).get("file_name") or "").suffix.lower()
    if msg.get("photo") or doc_mime.startswith("image/") or doc_ext in stock.IMPORTABLE:
        await _handle_upload(session, notifier, brand, msg, settings)


# ─────────────────────────────── callback handler ────────────────────────────


async def process_callback(
    session: AsyncSession,
    notifier: TelegramNotifier,
    cb: dict,
    settings: Settings | None = None,
) -> None:
    """Route a Telegram callback: approve/keep, two-step reject/almost, retry, fix, distill.

    The card's chat resolves to its brand; a tap from any other chat is ignored, and a post
    of another brand is "not found".
    """
    data = cb.get("data", "")
    settings = settings or get_settings()
    chat_id = (cb.get("message") or {}).get("chat", {}).get("id")
    brand = await brands.by_chat_id(session, chat_id)
    if brand is None:
        logger.warning("Ignoring callback from unknown chat %s.", chat_id)
        return
    notifier = notifier.for_brand(brand)

    # ── /distill proposal ──
    if data.startswith("distill:"):
        _, _, rest = data.partition(":")
        action, _, token = rest.partition(":")
        if action == "apply":
            label = await distill.apply(session, brand, token)
        elif action == "discard":
            label = distill.discard(token)
        else:
            return
        await notifier.mark_distilled(cb["message"], label)
        await notifier.answer_callback(cb["id"], label)
        return

    # ── console buttons (/queue, /stock, /mode): state-changing, so owner-gated ──
    if data.startswith(
        ("con:", "gen:", "pend:", "sch:", "postnow:", "drop:", "unban:", "mode:", "stk:")
        + ("anc:", "cal:")
    ):
        await _console_callback(session, notifier, brand, cb, settings)
        return

    # ── a tap on an expired card (M12.0) changes nothing ──
    verb, _, raw = data.partition(":")
    if verb in _CARD_VERBS and (pid := raw.split(":")[0]).isdigit():
        old = await review.own_post(session, brand.id, int(pid))
        if old is not None and old.status == PostStatus.EXPIRED:
            await notifier.answer_callback(cb["id"], "Expired")
            await notifier.mark_decided(cb["message"], old)
            return

    # ── Step 1: ❌ / 🤏 tap → show reason picker ─────────────────────────────
    if data.startswith(("reject:", "almost:")):
        verb, _, raw_id = data.partition(":")
        if not raw_id.isdigit():
            return
        post_id = int(raw_id)
        post = await review.own_post(session, brand.id, post_id)
        if post is None:
            await notifier.answer_callback(cb["id"], "Post not found")
            return
        if post.status in _TERMINAL_CB:
            await notifier.answer_callback(cb["id"], "Can't change — already published")
            await notifier.mark_decided(cb["message"], post)
            return
        almost = verb == "almost"
        await notifier.answer_callback(cb["id"], "What's off?" if almost else "Why reject?")
        await notifier.show_reason_picker(cb["message"], post_id, almost=almost)
        logger.info("callback post_id=%s action=%s -> showing reason picker", post_id, verb)
        return

    # ── Step 2: chip tap → reject / almost with (optional) reason ────────────
    if data.startswith(("reason:", "almostr:")):
        parts = data.split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            return
        almost = parts[0] == "almostr"
        post_id, reason_str = int(parts[1]), parts[2]
        reason: str | None = None if reason_str == "skip" else reason_str
        if almost and reason == _BAN_REASON:
            return  # never offered on Almost; a forged chip must not ban anything

        pre = await review.own_post(session, brand.id, post_id)
        pre_status = pre.status if pre is not None else None
        decision = "almost" if almost else "reject"
        post = await handle_decision(session, brand.id, post_id, decision, reason=reason)

        if post is None:
            await notifier.answer_callback(cb["id"], "Post not found")
            return
        if pre_status in _TERMINAL_CB and pre_status == post.status:
            toast = "Can't change — already published"
        elif pre_status == post.status:
            toast = f"Already {post.status}"
        else:
            toast = "🤏 Almost" if almost else "❌ Rejected"
            toast += f" ({reason_str})" if reason else ""
        if reason == _BAN_REASON and post.status == PostStatus.REJECTED:
            await review.ban_post_image(session, post)
            toast = "❌ Rejected · 🚫 image banned"

        changed = pre_status != post.status
        await notifier.mark_decided(cb["message"], post, reason=reason, almost=almost and changed)
        logger.info(
            "callback post_id=%s decision=%s reason=%s status=%s toast=%r",
            post_id,
            decision,
            reason_str,
            post.status,
            toast,
        )
        await notifier.answer_callback(cb["id"], toast)
        return

    # ── ✏️ Fix: ask for the corrected caption ────────────────────────────────
    if data.startswith("fix:"):
        raw_id = data.removeprefix("fix:")
        post = await review.own_post(session, brand.id, int(raw_id)) if raw_id.isdigit() else None
        if post is None:
            await notifier.answer_callback(cb["id"], "Post not found")
        elif post.status not in _EDITABLE:
            await notifier.answer_callback(cb["id"], f"Can't edit — {post.status}")
        else:
            await notifier.answer_callback(cb["id"], "✏️ Reply with the corrected caption")
            await notifier.prompt_edit(cb["message"], post.id)
        return

    # ── 📑 Carousel / 🖼 Single: flip the post's format (CUT-87) ─────────────────
    if data.startswith("car:"):
        raw_id = data.removeprefix("car:")
        post = await review.own_post(session, brand.id, int(raw_id)) if raw_id.isdigit() else None
        if post is None:
            await notifier.answer_callback(cb["id"], "Post not found")
            return
        want = SINGLE if post.format == TEXT_CAROUSEL else TEXT_CAROUSEL
        writing = post.status in _EDITABLE and want == TEXT_CAROUSEL and post.carousel is None
        if writing:  # a paid call of a few seconds: answer now, Telegram allows one answer
            await notifier.answer_callback(cb["id"], "📑 Writing the slides…")
        try:
            post = await review.set_format(session, brand.id, post.id, want, settings)
        except CaptionError as exc:
            await notifier.send_message(f"Carousel for #{raw_id} failed: {exc}")
            return
        assert post is not None
        if post.format != want:
            await notifier.answer_callback(cb["id"], f"Can't change — {post.status}")
            return
        if want == TEXT_CAROUSEL:
            await notifier.send_media_group(slide_album(post, settings))
        if not writing:
            toast = "📑 Carousel" if want == TEXT_CAROUSEL else "🖼 Single"
            await notifier.answer_callback(cb["id"], toast)
        await notifier.show_card(cb["message"], post)
        return

    # ── 🔁 Retry an Almost'd post: same image, new card ───────────────────────
    if data.startswith("retry:"):
        raw_id = data.removeprefix("retry:")
        if not raw_id.isdigit():
            return
        post_id = int(raw_id)
        if (done := await review.retry_child(session, brand.id, post_id)) is not None:
            await notifier.answer_callback(cb["id"], f"Already retried → #{done.id}")
            await notifier.mark_retried(cb["message"], done.id)
            return
        await notifier.answer_callback(cb["id"], "🔁 Generating a retry…")
        try:
            new = await review.retry(session, brand, post_id, settings)
        except CaptionError as exc:
            await notifier.send_message(f"Retry of #{post_id} failed: {exc}")
            return
        if new is None:
            await notifier.send_message(f"Post #{post_id} isn't an 🤏 Almost — nothing to retry.")
            return
        await review.send_for_review([new], notifier)
        # after the new card is out: a lost edit only leaves a stale button (answered above)
        await notifier.mark_retried(cb["message"], new.id)
        logger.info("callback post_id=%s action=retry -> #%s", post_id, new.id)
        return

    # ── Approve / 📚 Keep flow ────────────────────────────────────────────────
    parsed = parse_callback(data)
    if not parsed:
        return
    decision, post_id = parsed
    pre = await review.own_post(session, brand.id, post_id)
    pre_status = pre.status if pre is not None else None
    post = await handle_decision(session, brand.id, post_id, decision)

    if post is None:
        toast = "Post not found"
    elif pre_status in _TERMINAL_CB and pre_status == post.status:
        toast = "Can't change — already published"
    elif pre_status == post.status:
        toast = f"Already {post.status}"
    else:
        if post.status == PostStatus.KEPT:
            toast = "📚 Kept (learning only)"
            if decision == "approve":
                toast = "📚 Kept — learning mode"
        else:
            toast = "✅ Approved"

    if post is not None:
        await notifier.mark_decided(cb["message"], post)

    logger.info(
        "callback post_id=%s decision=%s status=%s toast=%r",
        post_id,
        decision,
        post.status if post else None,
        toast,
    )
    await notifier.answer_callback(cb["id"], toast)


async def _console_callback(
    session: AsyncSession, notifier: TelegramNotifier, brand: Brand, cb: dict, settings: Settings
) -> None:
    """``con:<cmd>`` / ``postnow:<id>`` / ``drop:<id>`` / ``unban:<ref>`` / ``mode:<…>`` /
    ``anc:del:<id>``."""
    action, _, arg = cb.get("data", "").partition(":")
    if action == "stk":  # the browser sends its own messages; never routed into the console card
        await _browse_callback(session, notifier, brand, cb, arg, settings)
        return
    if action == "cal":
        await _calendar_callback(session, notifier, brand, cb, arg)
        return
    notifier = _card_or_chat(notifier, cb, session, brand)
    if action == "sch":
        await _schedule_callback(session, notifier, brand, cb, arg, settings)
    elif action == "con" and arg == "generate":
        await notifier.answer_callback(cb["id"], _TOASTS["generate"])
        await notifier.send_message(
            "Draft how many?", keyboard=[[_btn(str(n), f"gen:{n}") for n in (1, 3, 5)]]
        )
    elif action == "con":
        handler = _HANDLERS.get(f"/{arg}") if arg != "console" else None
        if handler is not None:
            await notifier.answer_callback(cb["id"], _TOASTS.get(arg, f"{arg.capitalize()}…"))
            await handler(session, notifier, brand, "", settings)
    elif action == "gen" and arg.isdigit():
        await notifier.answer_callback(cb["id"], f"⏳ Drafting {arg}…")
        await notifier.send_message(f"⏳ Drafting {arg} post(s)… cards arrive below.")
        await _cmd_generate(session, notifier, brand, arg, settings)
    elif action == "pend" and arg == "resend":
        await notifier.answer_callback(cb["id"], "⏳ Resending…")
        await notifier.send_message("⏳ Resending the newest cards…")
        await _resend_pending(session, notifier, brand)
    elif action == "postnow" and arg.isdigit():
        await notifier.answer_callback(cb["id"], f"▶ Publishing #{arg}…")
        await _cmd_postnow(session, notifier, brand, arg, settings)
    elif action == "drop" and arg.isdigit():
        pre = await review.own_post(session, brand.id, int(arg))
        post = await handle_decision(session, brand.id, int(arg), "reject")
        if post is None:
            toast = "Post not found"
        elif pre is not None and pre.status in _TERMINAL_CB:
            toast = "Can't drop — already published"
        else:
            toast = f"❌ Dropped #{post.id}"
        await notifier.answer_callback(cb["id"], toast)
        await _cmd_queue(session, notifier, brand, "", settings)  # the list is stale now
    elif action == "unban" and arg:
        ok = await stock.unban_image(session, brand.id, arg)
        await session.commit()
        await notifier.answer_callback(cb["id"], "♻️ Back in the pool" if ok else "Not banned")
    elif action == "mode" and arg in (prefs.LEARNING, prefs.LIVE):
        await notifier.answer_callback(cb["id"], f"Mode → {arg}")
        await _set_mode(session, notifier, brand, arg)
    elif action == "anc":
        what, _, raw = arg.partition(":")
        ok = what == "del" and raw.isdigit() and await anchors.delete(session, brand.id, int(raw))
        await notifier.answer_callback(cb["id"], "🗑 Removed" if ok else "Already gone")
        await _cmd_stock(session, notifier, brand, "", settings)
    elif action == "mode" and arg == "cancel":
        await notifier.answer_callback(cb["id"], "Cancelled")


def parse_callback(data: str) -> tuple[str, int] | None:
    """Parse ``approve:<id>`` / ``keep:<id>`` into ``(decision, post_id)``; others route above."""
    action, _, raw_id = data.partition(":")
    if action not in ("approve", "keep") or not raw_id.isdigit():
        return None
    return action, int(raw_id)


# --------------------------------------------------------------------------- CLI


async def _set_webhook() -> None:
    settings = get_settings()
    url = f"{settings.telegram_webhook_base.rstrip('/')}/telegram/webhook"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            _API.format(token=settings.telegram_bot_token, method="setWebhook"),
            json={"url": url, "secret_token": settings.telegram_webhook_secret},
        )
    logger.info("setWebhook -> %s", resp.json())


async def set_menu_button(settings: Settings) -> None:
    """Point the bot's default menu button at the mini app (M13). Never blocks startup."""
    button = {
        "type": "web_app",
        "text": "CuteBot",
        "web_app": {"url": f"{settings.public_base_url.rstrip('/')}/app"},
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                _API.format(token=settings.telegram_bot_token, method="setChatMenuButton"),
                json={"menu_button": button},
            )
        if not resp.json().get("ok"):
            logger.warning("setChatMenuButton rejected: %s", resp.json().get("description"))
    except Exception as exc:  # noqa: BLE001 — a menu glitch must never block startup
        logger.warning("setChatMenuButton failed: %s", exc)


async def _delete_webhook() -> None:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            _API.format(token=settings.telegram_bot_token, method="deleteWebhook"),
        )
    logger.info("deleteWebhook -> %s", resp.json())


async def _poll() -> None:
    """Long-poll for updates and route callbacks (local dev; no public URL needed)."""
    from app.db import SessionLocal

    settings = get_settings()
    notifier = TelegramNotifier(settings)
    await notifier.set_my_commands()
    offset = 0
    logger.info("Polling Telegram for updates… (Ctrl-C to stop)")
    async with httpx.AsyncClient(timeout=40) as client:
        while True:
            resp = await client.get(
                _API.format(token=settings.telegram_bot_token, method="getUpdates"),
                params={"timeout": 30, "offset": offset},
            )
            for update in resp.json().get("result", []):
                offset = update["update_id"] + 1
                cb = update.get("callback_query")
                msg = update.get("message")
                if cb:
                    async with SessionLocal() as session:
                        await process_callback(session, notifier, cb)
                elif msg:
                    async with SessionLocal() as session:
                        await process_message(session, notifier, msg, settings)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "poll"
    runners = {
        "poll": _poll,
        "set-webhook": _set_webhook,
        "delete-webhook": _delete_webhook,
    }
    runner = runners.get(cmd)
    if runner is None:
        print(f"unknown command {cmd!r}; use: {', '.join(runners)}")
        raise SystemExit(2)
    asyncio.run(runner())


if __name__ == "__main__":
    main()
