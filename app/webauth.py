"""Who is calling ``/api`` (M13): Telegram-signed launch data, checked with the bot token.

Two proofs, both HMAC-SHA256 over the same "data-check string" (the received fields minus
``hash``, sorted, one ``key=value`` per line), with different keys:

- Mini App ``initData``: key = HMAC_SHA256(key="WebAppData", msg=bot_token).
- Login Widget payload (desktop): key = SHA256(bot_token).

Both carry ``auth_date``; anything older than ``MAX_AGE`` is refused. A blank bot token
refuses everything: an empty HMAC key would let anyone sign.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from urllib.parse import parse_qsl

MAX_AGE = 24 * 3600
_SKEW = 300  # a phone clock a few minutes ahead of the server is not an attack


def _check(fields: Mapping[str, str], key: bytes, now: float | None) -> bool:
    fields = dict(fields)
    got = fields.pop("hash", "")
    data = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    want = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
    if not got or not hmac.compare_digest(want, got):
        return False
    try:
        age = (now if now is not None else time.time()) - int(fields["auth_date"])
    except (KeyError, ValueError):
        return False
    return -_SKEW <= age <= MAX_AGE


def init_data_user(init_data: str, bot_token: str, now: float | None = None) -> int | None:
    """The Telegram user id from a valid Mini App ``initData`` string, else None."""
    if not bot_token:
        return None
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    if not _check(fields, key, now):
        return None
    try:
        return int(json.loads(fields["user"])["id"])
    except (KeyError, ValueError, TypeError):
        return None


def login_widget_user(
    payload: Mapping[str, object], bot_token: str, now: float | None = None
) -> int | None:
    """The Telegram user id from a valid Login Widget payload, else None."""
    if not bot_token:
        return None
    fields = {k: str(v) for k, v in payload.items() if v is not None}
    if not _check(fields, hashlib.sha256(bot_token.encode()).digest(), now):
        return None
    return int(fields["id"]) if fields.get("id", "").isdigit() else None
