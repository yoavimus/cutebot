"""Test fixtures — an isolated in-memory SQLite DB per test. No network, no Postgres.

Every DB starts with brand 1 (the default tenant), owned by chat ``OWNER_CHAT``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app import llm
from app.config import Settings
from app.db import Base, make_engine, make_sessionmaker
from app.models import Brand

OWNER_CHAT = "42"


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = make_sessionmaker(engine)
    async with sessionmaker() as s:
        s.add(Brand(id=1, name="default", telegram_chat_id=OWNER_CHAT, brand_text="test brand"))
        await s.commit()
        yield s
    await engine.dispose()


@pytest.fixture(autouse=True)
def _offline_photo_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """M12.2 photo calls and the CUT-87 carousel call never reach a provider, even with a
    key in the local .env."""

    async def describe(path: Path, settings: Settings) -> str:
        return f"desc {path.name}"

    async def pick(subject: str, photos: list[tuple[str, str]], settings: Settings) -> str | None:
        return photos[0][0] if photos else None

    async def carousel(post: object, settings: Settings) -> object:
        return llm._stub_carousel(post)  # type: ignore[arg-type]

    monkeypatch.setattr(llm, "describe_image", describe)
    monkeypatch.setattr(llm, "carousel_text", carousel)
    monkeypatch.setattr(llm, "pick_image", pick)
