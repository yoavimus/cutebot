"""CUT-87 text carousel: schema, rendering, the format toggle, the slide route, publishing."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app import llm, main, render
from app.config import Settings
from app.db import get_session
from app.models import SINGLE, TEXT_CAROUSEL, Post, PostStatus
from app.notifier.telegram import process_callback
from app.pipeline import publish, review
from app.publishers import instagram
from app.schemas import CarouselText
from tests.test_telegram import _FakeNotifier, _photo_cb

SLIDES = ["שורה ראשונה", "שורה שנייה", "שורה שלישית"]


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        stock_images_dir=str(tmp_path),
        instagram_access_token="tok",
        instagram_ig_user_id="ig-user",
        public_base_url="https://example.test",
        post_disclaimer="DISCLAIMER",
    )


async def _post(
    session: AsyncSession, tmp_path: Path, status: PostStatus = PostStatus.SUGGESTED
) -> Post:
    Image.new("RGB", (1200, 1600), "teal").save(tmp_path / "p.jpg")
    post = Post(
        brand_id=1,
        image_ref="p.jpg",
        caption_he="כיתוב ארוך בעברית " * 8,
        caption_en="a long english caption",
        visual_concept="v",
        status=status,
    )
    session.add(post)
    await session.commit()
    return post


def _carousel(post: Post) -> None:
    post.format = TEXT_CAROUSEL
    post.carousel = {"slides": SLIDES, "hook_he": "וו", "hook_en": "hook"}


# ─────────────────────────────── schema + render ───────────────────────────────


def test_carousel_text_bounds() -> None:
    ok = CarouselText(slides=SLIDES, hook_he="a", hook_en="b")
    assert ok.slides == SLIDES
    with pytest.raises(ValidationError):
        CarouselText(slides=SLIDES[:2], hook_he="a", hook_en="b")  # fewer than 3
    with pytest.raises(ValidationError):
        CarouselText(slides=[*SLIDES[:2], "א" * 71], hook_he="a", hook_en="b")  # over 70


def test_stub_carousel_packs_caption_into_valid_slides() -> None:
    post = Post(caption_he="מילה " * 100, caption_en="word\nmore")
    text = llm._stub_carousel(post)
    assert 3 <= len(text.slides) <= 6 and all(len(s) <= 70 for s in text.slides)
    assert text.hook_en == "word"


def test_wrap_rtl_lines_fit_and_read_right_to_left() -> None:
    font = render._font(56)
    lines = render.wrap_rtl("אחת שתיים שלוש ארבע חמש שש שבע שמונה תשע עשר " * 2, font, 400)
    assert len(lines) > 1
    assert all(font.getlength(line) <= 400 for line in lines)
    assert lines[0].endswith("תחא")  # visual order: the first word sits at the right end


def test_render_slide_is_4_5_and_marks_the_photo() -> None:
    src = Image.new("RGB", (4000, 1000), "white")
    out = render.render_slide(src, "שלום עולם", 2, 5)
    assert out.size == render.SLIDE_SIZE
    assert out.getpixel((540, 1340)) != (255, 255, 255)  # the dark band at the bottom


def test_caption_of_a_carousel_is_hooks_plus_disclaimer(tmp_path: Path) -> None:
    post = Post(caption_he="full he", caption_en="full en")
    _carousel(post)
    assert render.render_full_caption(post, _settings(tmp_path)) == "וו\n\nhook\n\nDISCLAIMER"
    post.format = SINGLE
    assert "full he" in render.render_full_caption(post, _settings(tmp_path))


# ─────────────────────────────── the toggle ───────────────────────────────


async def test_set_format_writes_slides_once_and_keeps_captions(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def counting(post: Post, settings: Settings) -> CarouselText:
        calls.append(post.id)
        return CarouselText(slides=SLIDES, hook_he="וו", hook_en="hook")

    monkeypatch.setattr(llm, "carousel_text", counting)
    post = await _post(session, tmp_path)
    before = post.caption_he
    s = _settings(tmp_path)
    p = await review.set_format(session, 1, post.id, TEXT_CAROUSEL, s)
    assert p is not None and p.format == TEXT_CAROUSEL and p.carousel["slides"] == SLIDES
    p = await review.set_format(session, 1, post.id, SINGLE, s)
    assert p is not None and p.format == SINGLE and p.caption_he == before
    await review.set_format(session, 1, post.id, TEXT_CAROUSEL, s)
    assert calls == [post.id]  # the second switch reuses the stored slides


async def test_set_format_refuses_published_and_other_brands(
    session: AsyncSession, tmp_path: Path
) -> None:
    post = await _post(session, tmp_path, PostStatus.PUBLISHED)
    p = await review.set_format(session, 1, post.id, TEXT_CAROUSEL, _settings(tmp_path))
    assert p is not None and p.format == SINGLE
    assert await review.set_format(session, 2, post.id, TEXT_CAROUSEL, _settings(tmp_path)) is None


class _CardNotifier(_FakeNotifier):
    def __init__(self) -> None:
        super().__init__()
        self.cards: list[Post] = []

    async def show_card(self, cb_message: dict, post: Post) -> None:
        self.cards.append(post)


async def test_card_toggle_sends_album_then_flips_back(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    monkeypatch.setattr("app.notifier.telegram.get_settings", lambda: s)
    post = await _post(session, tmp_path)
    notifier = _CardNotifier()
    await process_callback(session, notifier, _photo_cb(post.id, "car"), s)
    assert notifier.cards[-1].format == TEXT_CAROUSEL
    assert len(notifier.albums) == 1 and len(notifier.albums[0]) >= 3
    assert notifier.toasts == [("cq1", "📑 Writing the slides…")]
    await process_callback(session, notifier, _photo_cb(post.id, "car"), s)
    assert notifier.cards[-1].format == SINGLE
    assert len(notifier.albums) == 1  # switching back sends nothing
    assert notifier.toasts[-1][1] == "🖼 Single"


# ─────────────────────────────── slide route ───────────────────────────────


async def _get(session: AsyncSession, s: Settings, path: str) -> httpx.Response:
    async def override() -> AsyncIterator[AsyncSession]:
        yield session

    main.app.dependency_overrides[get_session] = override
    try:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.get(path)
    finally:
        main.app.dependency_overrides.clear()


async def test_slide_route_serves_only_publishing_carousels(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    monkeypatch.setattr(main, "get_settings", lambda: s)
    post = await _post(session, tmp_path)
    _carousel(post)
    await session.commit()
    assert (await _get(session, s, f"/media/slide/{post.id}/1")).status_code == 404
    post.status = PostStatus.APPROVED  # queued but unpublished: text stays private
    await session.commit()
    assert (await _get(session, s, f"/media/slide/{post.id}/1")).status_code == 404
    post.status = PostStatus.PUBLISHING
    await session.commit()
    ok = await _get(session, s, f"/media/slide/{post.id}/3")
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/jpeg"
    assert (await _get(session, s, f"/media/slide/{post.id}/4")).status_code == 404
    assert (await _get(session, s, f"/media/slide/{post.id}/0")).status_code == 404


# ─────────────────────────────── publishing ───────────────────────────────


def _fake_graph(
    monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, dict]], child_status: str = "FINISHED"
) -> None:
    n = iter(range(1, 100))

    async def post(path: str, data: dict[str, Any], s: Settings) -> dict[str, Any]:
        calls.append((path, data))
        if path.endswith("media_publish"):
            return {"id": "media-1"}
        if data.get("media_type") == "CAROUSEL":
            return {"id": "parent"}
        return {"id": f"child-{next(n)}"}

    async def get(path: str, params: dict[str, Any], s: Settings) -> dict[str, Any]:
        return {"status_code": child_status if path.startswith("child") else "FINISHED"}

    monkeypatch.setattr(instagram, "_graph_post", post)
    monkeypatch.setattr(instagram, "_graph_get", get)


async def test_carousel_publish_creates_children_then_parent(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    monkeypatch.setattr(instagram, "get_settings", lambda: s)
    post = await _post(session, tmp_path, PostStatus.PUBLISHING)
    _carousel(post)
    await session.commit()
    calls: list[tuple[str, dict]] = []
    _fake_graph(monkeypatch, calls)

    result = await instagram.InstagramPublisher().publish(session, post)

    assert result.ok and result.detail == "media-1"
    items = [d for _, d in calls if d.get("is_carousel_item") == "true"]
    assert [d["image_url"] for d in items] == [
        f"https://example.test/media/slide/{post.id}/{n}" for n in (1, 2, 3)
    ]
    assert all("caption" not in d for d in items)
    parent = next(d for _, d in calls if d.get("media_type") == "CAROUSEL")
    assert parent["children"] == "child-1,child-2,child-3"
    assert parent["caption"] == "וו\n\nhook\n\nDISCLAIMER"
    assert post.ig_children == ["child-1", "child-2", "child-3"]
    assert post.ig_container_id == "parent"


async def test_carousel_resume_reuses_committed_children(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    monkeypatch.setattr(instagram, "get_settings", lambda: s)
    post = await _post(session, tmp_path, PostStatus.PUBLISHING)
    _carousel(post)
    post.ig_children = ["child-a", "child-b"]  # a crash after two of three children
    await session.commit()
    calls: list[tuple[str, dict]] = []
    _fake_graph(monkeypatch, calls)

    assert (await instagram.InstagramPublisher().publish(session, post)).ok
    items = [d for _, d in calls if d.get("is_carousel_item") == "true"]
    assert [d["image_url"].rsplit("/", 1)[1] for d in items] == ["3"]
    parent = next(d for _, d in calls if d.get("media_type") == "CAROUSEL")
    assert parent["children"] == "child-a,child-b,child-1"


async def test_carousel_resume_from_parent_creates_nothing(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    monkeypatch.setattr(instagram, "get_settings", lambda: s)
    post = await _post(session, tmp_path, PostStatus.PUBLISHING)
    _carousel(post)
    post.ig_children, post.ig_container_id = ["c1", "c2", "c3"], "parent"
    await session.commit()
    calls: list[tuple[str, dict]] = []
    _fake_graph(monkeypatch, calls)

    assert (await instagram.InstagramPublisher().publish(session, post)).ok
    assert [p for p, _ in calls] == ["ig-user/media_publish"]


async def test_expired_child_fails_and_clears_children(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _settings(tmp_path)
    monkeypatch.setattr(instagram, "get_settings", lambda: s)
    post = await _post(session, tmp_path, PostStatus.PUBLISHING)
    _carousel(post)
    await session.commit()
    _fake_graph(monkeypatch, [], child_status="EXPIRED")

    result = await instagram.InstagramPublisher().publish(session, post)
    assert not result.ok and "EXPIRED" in result.detail
    assert post.ig_children is None and post.ig_container_id is None


class _Quiet:
    def for_brand(self, brand: object) -> _Quiet:
        return self

    async def send_message(self, text: str) -> None: ...


async def test_recover_keeps_children_when_no_parent(session: AsyncSession, tmp_path: Path) -> None:
    post = await _post(session, tmp_path, PostStatus.PUBLISHING)
    _carousel(post)
    post.ig_children = ["c1"]
    await session.commit()
    await publish.recover_orphaned(session, 1, _Quiet(), _settings(tmp_path))  # type: ignore[arg-type]
    await session.refresh(post)
    assert post.status == PostStatus.APPROVED and post.ig_children == ["c1"]


async def test_fix_on_a_carousel_drops_stale_slides(session: AsyncSession, tmp_path: Path) -> None:
    post = await _post(session, tmp_path, PostStatus.APPROVED)
    _carousel(post)
    await session.commit()
    out = await review.apply_edit(session, 1, post.id, "he", "תאריך מתוקן")
    assert out is not None and out.caption_he == "תאריך מתוקן"
    assert out.format == SINGLE and out.carousel is None  # 📑 again remakes slides from the fix


async def test_new_content_drops_a_requeued_posts_old_ig_upload(
    session: AsyncSession, tmp_path: Path
) -> None:
    post = await _post(session, tmp_path, PostStatus.APPROVED)
    _carousel(post)
    post.ig_container_id, post.ig_children = "old-parent", ["old-child"]
    await session.commit()
    out = await review.set_format(session, 1, post.id, SINGLE, _settings(tmp_path))
    assert out is not None and (out.ig_container_id, out.ig_children) == (None, None)

    post.ig_container_id = "old-single"
    await session.commit()
    out = await review.apply_edit(session, 1, post.id, "he", "כיתוב חדש")
    assert out is not None and out.ig_container_id is None
