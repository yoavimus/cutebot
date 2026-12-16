"""CUT-91 Library: photo grid with filters, actions, upload, Drive, ideas & dates."""

from __future__ import annotations

import io
from pathlib import Path

import httpx
import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app import drive, stock
from app.config import Settings
from app.models import Anchor, AnchorKind, BannedImage, Post, PostStatus, StockImage
from tests.test_api import auth, client, settings  # noqa: F401 — fixtures


def _jpeg(color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (400, 400), color).save(buf, format="JPEG")
    return buf.getvalue()


def _photos(root: Path, *names: str) -> None:
    for i, n in enumerate(names):
        (root / n).write_bytes(_jpeg(["red", "blue", "green", "white"][i % 4]))


async def test_grid_filters(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
    settings: Settings,  # noqa: F811
) -> None:
    root = Path(settings.stock_images_dir)
    _photos(root, "a.jpg", "b.jpg", "c.jpg", "d.jpg")
    session.add(
        Post(
            brand_id=1,
            image_ref="a.jpg",
            caption_he="",
            caption_en="",
            visual_concept="",
            status=PostStatus.PUBLISHED,
        )
    )
    session.add(BannedImage(brand_id=1, image_ref="b.jpg"))
    session.add(
        StockImage(
            brand_id=1, image_ref="c.jpg", source="drive", sha256="x", description="a green wall"
        )
    )
    await session.commit()

    async def names(f: str | None) -> list[str]:
        q = f"?filter={f}" if f else ""
        return [
            i["name"] for i in (await client.get("/api/stock" + q, headers=auth())).json()["items"]
        ]

    assert await names(None) == ["a.jpg", "b.jpg", "c.jpg", "d.jpg"]
    assert await names("used") == ["a.jpg"]
    assert await names("banned") == ["b.jpg"]
    assert await names("unused") == ["c.jpg", "d.jpg"]
    assert await names("drive") == ["c.jpg"]
    body = (await client.get("/api/stock?filter=drive", headers=auth())).json()
    assert body["items"][0]["description"] == "a green wall"
    assert (await client.get(body["items"][0]["thumb_url"], headers=auth())).status_code == 200
    assert (await client.get("/api/stock?filter=nope", headers=auth())).status_code == 422


async def test_bulk_ban_unban_delete(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
    settings: Settings,  # noqa: F811
) -> None:
    root = Path(settings.stock_images_dir)
    _photos(root, "a.jpg", "b.jpg", "c.jpg")
    session.add(
        Post(
            brand_id=1,
            image_ref="c.jpg",
            caption_he="",
            caption_en="",
            visual_concept="",
            status=PostStatus.APPROVED,
        )
    )
    await session.commit()
    ha, hb, hc = (stock.ref_hash(n) for n in ("a.jpg", "b.jpg", "c.jpg"))

    r = await client.post(
        "/api/stock/action", json={"action": "ban", "hashes": [ha, hb]}, headers=auth()
    )
    assert r.json()["results"] == {ha: "ok", hb: "ok"}
    assert await session.get(BannedImage, (1, "b.jpg")) is not None
    await client.post("/api/stock/action", json={"action": "unban", "hashes": [hb]}, headers=auth())
    assert await session.get(BannedImage, (1, "b.jpg")) is None

    r = await client.post(
        "/api/stock/action", json={"action": "delete", "hashes": [ha, hc, "nope"]}, headers=auth()
    )
    assert r.json()["results"] == {ha: "ok", hc: "in use", "nope": "missing"}
    assert not (root / "a.jpg").exists() and (root / ".trash" / "1" / "a.jpg").exists()


async def test_upload_saves_skips_duplicates_and_rejects_non_images(
    client: httpx.AsyncClient,  # noqa: F811
    settings: Settings,  # noqa: F811
) -> None:
    one, two = _jpeg("red"), _jpeg("blue")
    files = [
        ("files", ("x.jpg", one, "image/jpeg")),
        ("files", ("y.jpg", two, "image/jpeg")),
        ("files", ("x-again.jpg", one, "image/jpeg")),
        ("files", ("notes.txt", b"hi", "text/plain")),
    ]
    r = await client.post("/api/stock/upload", files=files, headers=auth())
    body = r.json()
    assert (body["saved"], body["dupes"], body["failed"]) == (2, 1, 1)
    assert body["summary"] == "Saved 2 photos, 1 duplicate skipped, 1 failed"
    assert sorted(p.name for p in Path(settings.stock_images_dir).iterdir()) == ["x.jpg", "y.jpg"]


async def test_drive_routes_say_what_the_chat_says(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (await client.get("/api/drive", headers=auth())).json()["enabled"] is False
    r = await client.post("/api/drive", json={"link": "x"}, headers=auth())
    assert r.json() == {"ok": False, "message": drive.OFF}

    class Fake:
        email = "bot@sa.test"

        async def get(self, folder_id: str) -> dict[str, str]:
            return {"mimeType": drive.FOLDER_MIME, "name": "Photos"}

        async def list_images(self, folder_id: str) -> list[dict[str, str]]:
            return [{"id": "1"}]

    monkeypatch.setattr(drive, "client", lambda s=None: Fake())
    link = "https://drive.google.com/drive/folders/abcdefghijkl"
    r = await client.post("/api/drive", json={"link": link}, headers=auth())
    assert r.json()["ok"] and "Photos" in r.json()["message"]
    status = (await client.get("/api/drive", headers=auth())).json()
    assert status["folder_id"] == "abcdefghijkl" and status["share_with"] == "bot@sa.test"

    async def fake_sync(session: AsyncSession, brand: object, s: object, c: object) -> int:
        return 3

    monkeypatch.setattr(drive, "sync", fake_sync)
    r = await client.post("/api/drive/sync", headers=auth())
    assert r.json() == {"ok": True, "message": "Drive sync: 3 new photos imported."}


async def test_anchors_add_list_delete(
    client: httpx.AsyncClient,  # noqa: F811
    session: AsyncSession,
) -> None:
    r = await client.post("/api/anchors", json={"text": "new shirt"}, headers=auth())
    idea = r.json()["id"]
    await client.post(
        "/api/anchors", json={"text": "birthday", "date": "2027-03-02"}, headers=auth()
    )
    assert (
        await client.post("/api/anchors", json={"text": " "}, headers=auth())
    ).status_code == 422
    session.add(
        Post(
            brand_id=1,
            image_ref="a.jpg",
            caption_he="",
            caption_en="",
            visual_concept="",
            status=PostStatus.KEPT,
            anchor_id=idea,
        )
    )
    await session.commit()

    rows = (await client.get("/api/anchors", headers=auth())).json()["anchors"]
    by_text = {a["text"]: a for a in rows}
    assert by_text["birthday"]["kind"] == "date" and by_text["birthday"]["date"] == "2027-03-02"
    assert "new shirt" not in by_text  # its one use is spent by the kept post

    a = await session.get(Anchor, idea)
    assert a is not None and a.kind == AnchorKind.IDEA
    a.uses_left = 2
    await session.commit()
    rows = (await client.get("/api/anchors", headers=auth())).json()["anchors"]
    shirt = next(r for r in rows if r["text"] == "new shirt")
    assert shirt["left"] == 1 and shirt["posts"][0]["status"] == "kept"

    bday = by_text["birthday"]["id"]
    assert (await client.delete(f"/api/anchors/{bday}", headers=auth())).status_code == 200
    assert (await client.delete(f"/api/anchors/{bday}", headers=auth())).status_code == 404
