"""Pydantic schemas — the structured contract for LLM output and API responses.

Structured data over parsing: the generation agent returns ``PostSuggestion`` objects,
never free text. See DEV_GUIDELINES.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class PostSuggestion(BaseModel):
    """One generated post idea, grounded in a specific image. Exactly what the LLM must return."""

    caption_he: str = Field(description="The Hebrew (primary) caption, in the brand's voice.")
    caption_en: str = Field(description="The English caption, in the brand's voice.")
    visual_concept: str = Field(description="A short description of the image the caption matches.")
    rationale: str = Field(default="", description="Why this fits the brand (for the reviewer).")

    # Filled by app.llm from the provider's usage report, not by the model (excluded from
    # dumps). Used by scripts.eval_models for the cost column.
    tokens_in: int | None = Field(default=None, exclude=True)
    tokens_out: int | None = Field(default=None, exclude=True)


class BrandProposal(BaseModel):
    """``/distill`` output: the complete revised brand file + why (the diff is computed in code)."""

    new_brand: str
    rationale: str


class PhotoDescription(BaseModel):
    """M12.2: one sentence about a stock photo, stored once and matched against anchors."""

    description: str


class PhotoPick(BaseModel):
    """M12.2: the stock photo that best fits an anchor, or None when none fits."""

    image_ref: str | None = None


# Reject / Almost reason chips — the chat card and the mini app offer the same ones.
REJECT_REASONS: dict[str, str] = {
    "voice": "🗣 Voice",
    "hebrew": "🇮🇱 Hebrew",
    "image": "🖼 Image",
    "boring": "😴 Boring",
}
# Rejecting with this reason also bans the image from future suggestions (never on Almost).
BAN_REASON = "ban_image"

SLIDE_MAX = 70


class CarouselText(BaseModel):
    """CUT-87: a post's text as 3–6 Hebrew slides plus a one-line hook per language."""

    slides: list[str] = Field(min_length=3, max_length=6)
    hook_he: str
    hook_en: str

    @field_validator("slides")
    @classmethod
    def _short(cls, slides: list[str]) -> list[str]:
        slides = [s.strip() for s in slides]
        if any(not s or len(s) > SLIDE_MAX for s in slides):
            raise ValueError(f"every slide must be 1–{SLIDE_MAX} characters")
        return slides


class PostOut(BaseModel):
    """API representation of a stored post."""

    id: int
    image_ref: str
    caption_he: str
    caption_en: str
    visual_concept: str
    rationale: str
    status: str
    queue_position: int | None

    model_config = {"from_attributes": True}
