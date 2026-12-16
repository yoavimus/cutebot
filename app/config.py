"""Application configuration (env-driven). See ``env.example``."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime config. Never hard-code secrets — they live in the environment."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # App
    app_env: str = "development"
    host: str = "127.0.0.1"
    port: int = 8002

    # Database (async SQLAlchemy URL)
    database_url: str = "sqlite+aiosqlite:///./cutebot.db"

    # AI — single agent via LiteLLM (model chosen by the eval; DEV_GUIDELINES)
    default_llm_model: str = "anthropic/claude-opus-5-5"
    # Reasoning effort for OpenAI reasoning models (none/low/medium/high/xhigh/max);
    # empty = provider default. Ignored for Anthropic (LiteLLM maps it to a thinking
    # budget, which Claude 5.5+ rejects).
    llm_reasoning_effort: str = ""
    anthropic_api_key: str = ""
    openai_api_key: str = ""

    # LLM reliability (passed to LiteLLM; see app/llm.py)
    llm_timeout_s: int = 60
    llm_num_retries: int = 2
    llm_max_tokens: int = 4000

    # Mini app desktop login (M13): signs the session cookie the Login Widget sets.
    # Required in production (check_prod_config); `python -c "import secrets;
    # print(secrets.token_hex(32))"` makes one.
    app_cookie_secret: str = ""

    # Telegram review channel
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_webhook_base: str = ""
    # Secret token echoed by Telegram on webhook calls — validated server-side.
    telegram_webhook_secret: str = "cutebot-webhook-secret"

    # Pipeline tuning
    batch_size: int = 5
    generation_cron: str = "0 9 * * *"
    posting_slots: str = "12:00,18:00"
    schedule_tz: str = "Asia/Jerusalem"
    # Startup catch-up: publish once if a posting slot fell in this window while the
    # process was down (deploys straddling a slot would otherwise skip it silently).
    catchup_window_min: int = 60
    brand_file: str = "brand.md"

    # Learning loop (M8): prompt context derived from the owner's past decisions.
    learning_enabled: bool = True
    learning_examples: int = 5  # approved posts shown as few-shot (edited ones first)
    learning_recent: int = 10  # published captions shown as "don't repeat"
    learning_window_days: int = 30  # reject reasons counted over this window

    # Image-first generation (stock library + bilingual captioning)
    stock_images_dir: str = "stock"
    primary_language: str = "he"
    secondary_languages: str = "en"
    post_disclaimer: str = "🤖 מאת CuteBot · by CuteBot"

    # Google Drive sync (M11.3): the service-account key JSON (the whole file, one line).
    # Blank = Drive off; /drive and /sync say so.
    google_service_account_json: str = ""

    # Publishers (Instagram real in M7 when configured; TikTok/X stay stubs)
    # Master kill-switch: set false to keep the full pipeline running but route every
    # network to the logging stub — approve/queue/publish work, nothing hits Instagram.
    publishing_enabled: bool = True
    instagram_access_token: str = ""
    instagram_ig_user_id: str = ""

    @property
    def publishing_live(self) -> bool:
        """Real Instagram posting; otherwise the publisher is a dry-run stub."""
        return self.publishing_enabled and bool(
            self.instagram_access_token and self.instagram_ig_user_id
        )
    instagram_graph_version: str = "v21.0"
    # Origin CuteBot serves GET /media/... from (Graph fetches the image over HTTPS).
    # Usually the same Railway URL as telegram_webhook_base, kept distinct in case
    # media hosting and the Telegram webhook ever diverge.
    public_base_url: str = ""
    tiktok_access_token: str = ""
    x_api_key: str = ""
    x_api_secret: str = ""

    @property
    def is_dev(self) -> bool:
        return self.app_env in {"development", "test"}

    @property
    def posting_slots_list(self) -> list[tuple[int, int]]:
        """Parse ``POSTING_SLOTS`` ("12:00,18:00") into [(12, 0), (18, 0)]."""
        slots: list[tuple[int, int]] = []
        for raw in self.posting_slots.split(","):
            raw = raw.strip()
            if not raw:
                continue
            hh, _, mm = raw.partition(":")
            slots.append((int(hh), int(mm or 0)))
        return slots

    @property
    def secondary_languages_list(self) -> list[str]:
        """Parse ``SECONDARY_LANGUAGES`` ("en" or "en,fr") into ["en"] / ["en", "fr"]."""
        return [lang.strip() for lang in self.secondary_languages.split(",") if lang.strip()]


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton."""
    return Settings()
