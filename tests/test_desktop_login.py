"""CUT-93 desktop login: the Login Widget check (trust boundary) and the session cookie."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import api, webauth
from app.config import Settings
from tests.test_api import OWNER, TOKEN, client, settings  # noqa: F401 — fixtures

SECRET = "s" * 32


def widget(
    user_id: int = OWNER, token: str = TOKEN, auth_date: int | None = None
) -> dict[str, Any]:
    """A Login Widget payload signed the way Telegram signs it."""
    fields: dict[str, Any] = {
        "id": user_id,
        "first_name": "Owner",
        "username": "owner",
        "auth_date": auth_date if auth_date is not None else int(time.time()),
    }
    data = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hashlib.sha256(token.encode()).digest()
    fields["hash"] = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
    return fields


@pytest.fixture(autouse=True)
def _secret(settings: Settings) -> None:  # noqa: F811
    settings.app_cookie_secret = SECRET


def test_login_widget_valid_tampered_expired() -> None:
    now = time.time()
    assert webauth.login_widget_user(widget(), TOKEN, now) == OWNER
    assert webauth.login_widget_user({**widget(), "id": 7}, TOKEN, now) is None
    old = widget(auth_date=int(now) - webauth.MAX_AGE - 1)
    assert webauth.login_widget_user(old, TOKEN, now) is None
    assert webauth.login_widget_user(widget(), "", now) is None
    # the Mini App key does not open the widget door, nor the other way round
    assert webauth.init_data_user("&".join(f"{k}={v}" for k, v in widget().items()), TOKEN) is None


def test_session_cookie_tampered_and_expired() -> None:
    now = time.time()
    cookie = webauth.sign_session(OWNER, SECRET, now)
    assert webauth.session_user(cookie, SECRET, now) == OWNER
    uid, exp, sig = cookie.split(".")
    assert webauth.session_user(f"7.{exp}.{sig}", SECRET, now) is None
    assert webauth.session_user(f"{uid}.{int(exp) + 9999}.{sig}", SECRET, now) is None
    assert webauth.session_user(cookie, "another" * 8, now) is None
    assert webauth.session_user(cookie, "", now) is None
    later = now + webauth.SESSION_DAYS * 86400 + 1
    assert webauth.session_user(cookie, SECRET, later) is None
    assert webauth.session_user("garbage", SECRET, now) is None


async def test_login_sets_cookie_that_opens_the_api(client: httpx.AsyncClient) -> None:  # noqa: F811
    r = await client.post("/api/login", json=widget())
    assert r.status_code == 200
    header = r.headers["set-cookie"].lower()
    assert all(f in header for f in ("httponly", "secure", "samesite=lax", "max-age=2592000"))
    assert (await client.get("/api/today")).status_code == 200  # the client kept the cookie

    assert (await client.post("/api/logout")).status_code == 200
    assert (await client.get("/api/today")).status_code == 401


async def test_login_refuses_tampered_expired_and_strangers(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
) -> None:
    assert (
        await client.post("/api/login", json={**widget(), "first_name": "X"})
    ).status_code == 401
    old = widget(auth_date=int(time.time()) - webauth.MAX_AGE - 60)
    assert (await client.post("/api/login", json=old)).status_code == 401
    assert (await client.post("/api/login", json=widget(user_id=7))).status_code == 401
    assert "set-cookie" not in (await client.post("/api/login", json=widget(user_id=7))).headers


async def test_tampered_cookie_is_refused(client: httpx.AsyncClient) -> None:  # noqa: F811
    good = webauth.sign_session(OWNER, SECRET)
    client.cookies.set(webauth.COOKIE, good)
    assert (await client.get("/api/today")).status_code == 200
    uid, exp, sig = good.split(".")
    client.cookies.set(webauth.COOKIE, f"{uid}.{exp}.{'0' * len(sig)}")
    assert (await client.get("/api/today")).status_code == 401


async def test_login_config_names_the_bot(
    client: httpx.AsyncClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake(s: Settings) -> str:
        return "cutebot_test_bot"

    monkeypatch.setattr(api, "bot_username", fake)
    assert (await client.get("/api/login")).json() == {"bot": "cutebot_test_bot"}
