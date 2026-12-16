"""Render text-carousel slides for real posts into a folder, to judge them by eye (CUT-87).

Slides come from the post's stored carousel text; a post without one gets its Hebrew caption
packed into slides (free), or with ``--llm`` the real ``carousel_text`` call (paid, not saved).

    python -m scripts.render_slides 41 42 43 [--out /tmp/slides] [--llm]
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from app import llm, render
from app.config import get_settings
from app.db import make_engine, make_sessionmaker
from app.models import Post


async def _run(ids: list[int], out: Path, use_llm: bool) -> None:
    settings = get_settings()
    out.mkdir(parents=True, exist_ok=True)
    sessionmaker = make_sessionmaker(make_engine())
    async with sessionmaker() as session:
        for pid in ids:
            post = await session.get(Post, pid)
            if post is None:
                print(f"#{pid}: not found")
                continue
            if post.carousel:
                slides = post.carousel["slides"]
            elif use_llm:
                slides = (await llm.carousel_text(post, settings)).slides
            else:
                slides = llm._stub_carousel(post).slides
            src = render.image_path(post, settings)
            for n, text in enumerate(slides, 1):
                dest = out / f"{pid}-{n}.jpg"
                dest.write_bytes(render.slide_jpeg(src, text, n, len(slides)))
            print(f"#{pid}: {len(slides)} slides from {src.name}")
    print(f"→ {out}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("ids", nargs="+", type=int)
    p.add_argument("--out", type=Path, default=Path("slides"))
    p.add_argument("--llm", action="store_true", help="call carousel_text (paid)")
    a = p.parse_args()
    asyncio.run(_run(a.ids, a.out, a.llm))


if __name__ == "__main__":
    main()
