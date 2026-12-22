"""Mini app API (M13): initData auth (the trust boundary) and the Today routes."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import api, llm, main, webauth
from app.config import Settings
from app.db import get_session
from app.models import BannedImage, Brand, Feedback, Post, PostStatus
from app.notifier.telegram import TelegramNotifier
from app.schemas import PostSuggestion

TOKEN = "123:test-token"
OWNER = 42  # conftest: brand 1's chat


def init_data(user_id: int = OWNER, token: str = TOKEN, auth_date: int | None = None) -> str:
    """A launch string signed the way Telegram signs it."""
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAH",
        "user": json.dumps({"id": user_id, "first_name": "Owner"}),
    }
    data = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def auth(user_id: int = OWNER, **kw: Any) -> dict[str, str]:
    return {"Authorization": "tma " + init_data(user_id, **kw)}


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    s = Settings(telegram_bot_token=TOKEN, stock_images_dir=str(tmp_path))
    monkeypatch.setattr(api, "get_settings", lambda: s)
    monkeypatch.setattr(main, "get_settings", lambda: s)
    return s


@pytest_asyncio.fixture
async def client(session: AsyncSession, settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async def override() -> AsyncIterator[AsyncSession]:
        yield session

    main.app.dependency_overrides[get_session] = override
    main.app.state.notifier = TelegramNotifier(settings)
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="https://t") as c:
        yield c
    main.app.dependency_overrides.clear()


async def _post(
    session: AsyncSession, status: PostStatus = PostStatus.SUGGESTED, brand_id: int = 1
) -> Post:
    post = Post(
        brand_id=brand_id,
        image_ref="a.jpg",
        caption_he="שלום",
        caption_en="hello",
        visual_concept="v",
        status=status,
    )
    session.add(post)
    await session.commit()
    return post


# ─────────────────────────────── initData ───────────────────────────────


def test_init_data_valid_tampered_expired_and_blank_token() -> None:
    now = time.time()
    assert webauth.init_data_user(init_data(), TOKEN, now) == OWNER
    tampered = init_data().replace("Owner", "Mallory")
    assert webauth.init_data_user(tampered, TOKEN, now) is None
    assert webauth.init_data_user(init_data(token="other:token"), TOKEN, now) is None
    old = init_data(auth_date=int(now) - webauth.MAX_AGE - 1)
    assert webauth.init_data_user(old, TOKEN, now) is None
    future = init_data(auth_date=int(now) + 3600)
    assert webauth.init_data_user(future, TOKEN, now) is None
    unsigned = init_data(token="")
    assert webauth.init_data_user(unsigned, "", now) is None  # a blank token signs nothing
    assert webauth.init_data_user("garbage", TOKEN, now) is None
    non_ascii = "auth_date=1&hash=%C3%A9"  # must be a 401, not a TypeError 500
    assert webauth.init_data_user(non_ascii, TOKEN, now) is None


async def test_api_rejects_missing_tampered_expired_and_unknown(
    client: httpx.AsyncClient,
) -> None:
    assert (await client.get("/api/today")).status_code == 401
    bad = {"Authorization": "tma " + init_data().replace("Owner", "X")}
    assert (await client.get("/api/today", headers=bad)).status_code == 401
    old = auth(auth_date=int(time.time()) - webauth.MAX_AGE - 60)
    assert (await client.get("/api/today", headers=old)).status_code == 401
    assert (await client.get("/api/today", headers=auth(user_id=7))).status_code == 401
    assert (await client.get("/api/today", headers=auth())).status_code == 200


# ─────────────────────────────── Today ───────────────────────────────


async def test_today_lists_open_and_failed_newest_first(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    a = await _post(session)
    b = await _post(session)
    f = await _post(session, PostStatus.FAILED)
    await _post(session, PostStatus.APPROVED)
    k = await _post(session, PostStatus.KEPT)
    session.add(Brand(id=2, name="other", telegram_chat_id="77"))
    await session.commit()
    await _post(session, brand_id=2)
    body = (await client.get("/api/today", headers=auth())).json()
    assert [p["id"] for p in body["suggested"]] == [b.id, a.id]
    assert [p["id"] for p in body["failed"]] == [f.id]
    assert body["suggested"][0]["image_url"] == "/media/a.jpg"
    assert [p["id"] for p in body["kept"]] == [k.id]
    assert body["learning"] is False


async def test_app_verdict_updates_the_telegram_card(
    client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    edits: list[tuple[dict, str]] = []

    async def fake_edit(self: TelegramNotifier, msg: dict, suffix: str, rows: list) -> None:
        edits.append((msg, suffix))

    monkeypatch.setattr(TelegramNotifier, "_edit_card", fake_edit)
    brand = await session.get(Brand, 1)
    assert brand is not None
    brand.telegram_chat_id = "42"
    a, b = await _post(session), await _post(session)
    a.tg_card = {"message_id": 555, "photo": True}
    await session.commit()

    await client.post(f"/api/posts/{a.id}/verdict", json={"decision": "approve"}, headers=auth())
    await client.post(f"/api/posts/{b.id}/verdict", json={"decision": "approve"}, headers=auth())
    assert len(edits) == 1  # b was never sent to the chat
    msg, suffix = edits[0]
    assert (msg["message_id"], msg["chat"]["id"], suffix) == (555, "42", "✅ Approved")
    assert a.caption_he in msg["caption"]


async def test_verdict_approve_and_reject_with_reason(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    a, b = await _post(session), await _post(session)
    r = await client.post(
        f"/api/posts/{a.id}/verdict", json={"decision": "approve"}, headers=auth()
    )
    assert r.json()["post"]["status"] == "approved" and r.json()["changed"]
    r = await client.post(
        f"/api/posts/{b.id}/verdict", json={"decision": "reject", "reason": "voice"}, headers=auth()
    )
    assert r.json()["post"]["status"] == "rejected"
    fb = await session.scalar(select(Feedback).where(Feedback.post_id == b.id))
    assert fb is not None and fb.reason == "voice"


async def test_verdict_ban_and_bad_reasons(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    post = await _post(session)
    url = f"/api/posts/{post.id}/verdict"
    almost_ban = {"decision": "almost", "reason": "ban_image"}
    assert (await client.post(url, json=almost_ban, headers=auth())).status_code == 422
    nonsense = {"decision": "reject", "reason": "x"}
    assert (await client.post(url, json=nonsense, headers=auth())).status_code == 422
    r = await client.post(url, json={"decision": "reject", "reason": "ban_image"}, headers=auth())
    assert r.status_code == 200
    assert await session.get(BannedImage, (1, "a.jpg")) is not None


async def test_other_brands_post_is_not_found(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    session.add(Brand(id=2, name="other", telegram_chat_id="77"))
    await session.commit()
    post = await _post(session, brand_id=2)
    r = await client.post(
        f"/api/posts/{post.id}/verdict", json={"decision": "approve"}, headers=auth()
    )
    assert r.status_code == 404
    assert (await session.get(Post, post.id)).status == PostStatus.SUGGESTED  # type: ignore[union-attr]


async def test_edit_approves_with_new_caption(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    post = await _post(session)
    url = f"/api/posts/{post.id}/edit"
    assert (
        await client.post(url, json={"lang": "he", "text": " "}, headers=auth())
    ).status_code == 422
    r = await client.post(url, json={"lang": "en", "text": "better"}, headers=auth())
    assert r.json()["post"]["caption_en"] == "better"
    assert r.json()["post"]["status"] == "approved"
    published = await _post(session, PostStatus.PUBLISHED)
    r = await client.post(
        f"/api/posts/{published.id}/edit", json={"lang": "he", "text": "x"}, headers=auth()
    )
    assert r.status_code == 409


async def test_almost_then_retry(
    client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_caption(*a: Any, **kw: Any) -> PostSuggestion:
        return PostSuggestion(caption_he="חדש", caption_en="new", visual_concept="v")

    sent: list[int] = []
    retried: list[tuple[int, int]] = []

    async def fake_send(self: TelegramNotifier, p: Post) -> None:
        sent.append(p.id)

    async def fake_retried(self: TelegramNotifier, msg: dict, new_id: int) -> None:
        retried.append((msg["message_id"], new_id))

    monkeypatch.setattr(llm, "caption_image", fake_caption)
    monkeypatch.setattr(TelegramNotifier, "send_suggestion", fake_send)
    monkeypatch.setattr(TelegramNotifier, "mark_retried", fake_retried)
    async def fake_edit(self: TelegramNotifier, msg: dict, suffix: str, rows: list) -> None:
        pass  # the 🤏 Almost card edit

    monkeypatch.setattr(TelegramNotifier, "_edit_card", fake_edit)
    brand = await session.get(Brand, 1)
    assert brand is not None
    brand.telegram_chat_id = "42"
    post = await _post(session)
    post.tg_card = {"message_id": 555, "photo": True}
    await session.commit()
    url = f"/api/posts/{post.id}/retry"
    assert (await client.post(url, headers=auth())).status_code == 409  # not an Almost yet
    await client.post(
        f"/api/posts/{post.id}/verdict",
        json={"decision": "almost", "reason": "voice"},
        headers=auth(),
    )
    r = await client.post(url, headers=auth())
    assert r.json()["post"]["caption_he"] == "חדש" and r.json()["post"]["status"] == "suggested"
    new_id = r.json()["post"]["id"]
    assert sent == [new_id]  # the new suggestion goes to the chat too
    assert retried == [(555, new_id)]  # and the old card points at it


async def test_requeue_only_failed(client: httpx.AsyncClient, session: AsyncSession) -> None:
    ok = await _post(session, PostStatus.FAILED)
    no = await _post(session)
    r = await client.post(f"/api/posts/{ok.id}/requeue", headers=auth())
    assert r.json()["post"]["status"] == "approved"
    assert (await client.post(f"/api/posts/{no.id}/requeue", headers=auth())).status_code == 409


async def test_app_page_is_served(client: httpx.AsyncClient) -> None:
    r = await client.get("/app")
    assert r.status_code == 200 and 'dir="rtl"' in r.text
    assert (await client.get("/app/static/app.js")).status_code == 200
