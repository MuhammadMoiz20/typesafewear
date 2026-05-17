"""Application configuration loaded from environment / .env file.

All required settings are validated at import time. Optional settings
(scraping, browser, drive) are surfaced as `None`/defaults so Phase 1 commands
work without a fully populated `.env`. Later phases should explicitly assert
the settings they depend on.
"""

from __future__ import annotations

from pathlib import Path

from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Anthropic
    anthropic_api_key: str | None = None
    claude_model: str = "claude-sonnet-4-5"

    # Apify
    apify_token: str | None = None
    apify_amazon_actor_id: str | None = None
    apify_etsy_actor_id: str | None = None

    # Gemini Gem
    gemini_gem_url: str | None = None

    # Browser
    browser_headless: bool = False
    browser_profile_dir: Path = Path("./data/browser_profiles")
    human_delay_min_seconds: int = 30
    human_delay_max_seconds: int = 180

    # Google Drive
    google_drive_credentials_path: Path = Path("./credentials/drive_service_account.json")
    google_drive_parent_folder_id: str | None = None

    # ntfy
    ntfy_topic: str | None = None

    # Workers
    gemini_accounts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["gemini_1", "gemini_2", "gemini_3"]
    )
    chatgpt_accounts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["chatgpt_1"]
    )
    nano_banana_accounts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["nano_banana_1"]
    )

    # Paths
    data_dir: Path = Path("./data")
    db_path: Path = Path("./data/pipeline.db")

    # Logging
    log_level: str = "INFO"
    log_dir: Path = Path("./data/logs")

    @field_validator(
        "gemini_accounts", "chatgpt_accounts", "nano_banana_accounts", mode="before"
    )
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return v

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.db_path}"


settings = Settings()
