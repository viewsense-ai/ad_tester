from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        extra="ignore",
    )

    app_host: str = "127.0.0.1"
    app_port: int = 8000
    cors_origins: str = "http://localhost:3000"
    minio_endpoint: str = "localhost:9000"
    minio_access_key: SecretStr = SecretStr("")
    minio_secret_key: SecretStr = SecretStr("")
    minio_bucket: str = "screenshots"
    minio_secure: bool = False
    storage_timeout_seconds: float = Field(default=5, ge=1, le=30)
    storage_retry_seconds: float = Field(default=20, ge=0, le=60)
    # Keep the previous setting working; BROWSER_CHANNEL takes precedence when set.
    screenshot_browser_channel: Literal["chrome", "chromium"] = "chrome"
    browser_channel: Literal["chrome", "chromium", "default"] | None = None
    browser_headless: bool = True
    browser_diagnostics: bool = False

    @property
    def selected_browser_channel(self):
        return self.browser_channel or self.screenshot_browser_channel

    screenshot_timeout_seconds: float = Field(default=45, ge=5, le=120)
    screenshot_render_delay_ms: int = Field(default=2000, ge=0, le=10000)
    screenshot_url_expiry_seconds: int = Field(default=3600, ge=60, le=86400)
    max_concurrent_captures: int = Field(default=1, ge=1, le=4)

    ad_search_timeout_seconds: float = Field(default=180, ge=5, le=300)
    ad_page_timeout_seconds: float = Field(default=30, ge=2, le=60)
    ad_max_articles: int = Field(default=3, ge=0, le=10)
    ad_max_categories: int = Field(default=2, ge=0, le=10)
    ad_max_scroll_steps: int = Field(default=12, ge=0, le=30)
    ad_scroll_pause_ms: int = Field(default=1000, ge=0, le=3000)
    ad_network_event_limit: int = Field(default=120, ge=10, le=300)

    # Optional link-ranking assistant. Never used by the plain screenshot endpoint.
    gemini_timeout_seconds: float = Field(default=10, ge=1, le=30)
    gemini_max_calls_per_search: int = Field(default=2, ge=0, le=2)
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_enabled: bool = True

    recovery_enabled: bool = True
    recovery_max_retries_per_page: int = Field(default=1, ge=0, le=2)
    recovery_max_automatic_seconds_per_page: float = Field(default=20, ge=0, le=60)
    recovery_max_automatic_seconds_per_search: float = Field(default=40, ge=0, le=120)
    recovery_max_ai_calls_per_search: int = Field(default=2, ge=0, le=4)
    recovery_ai_timeout_seconds: float = Field(default=8, ge=0.1, le=20)
