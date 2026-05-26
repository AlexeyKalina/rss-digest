from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class FeedConfig(BaseModel):
    name: str
    url: str


class Caps(BaseModel):
    max_items_per_feed_to_llm: int = 30
    first_run_keep_recent: int = 5
    rss_content_truncate_chars: int = 1500
    send_empty_digest: bool = False


class LLMConfig(BaseModel):
    filter_model: str = "claude-haiku-4-5-20251001"
    topic_model: str = "claude-haiku-4-5-20251001"
    max_concurrent_feeds: int = 4


class AppConfig(BaseModel):
    interests: str
    schedule_hint: str | None = None
    caps: Caps = Field(default_factory=Caps)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    feeds: list[FeedConfig]

    @classmethod
    def load(cls, path: Path) -> "AppConfig":
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
        return cls.model_validate(raw)


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    anthropic_api_key: str
    gmail_user: str
    gmail_app_password: str
    digest_to: str | None = None

    rss_digest_config: Path = Path("config.yaml")
    rss_digest_db: Path = Path("state.db")

    @property
    def recipient(self) -> str:
        return self.digest_to or self.gmail_user
