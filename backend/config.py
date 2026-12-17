"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Strongly-typed WorkPilot configuration loaded from .env and environment."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = Field(default="WorkPilot", alias="APP_NAME")
    app_version: str = Field(default="0.1.0", alias="APP_VERSION")
    app_env: str = Field(default="development", alias="APP_ENV")
    debug: bool = Field(default=False, alias="DEBUG")
    host: str = Field(default="127.0.0.1", alias="HOST")
    port: int = Field(default=8000, alias="PORT")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # Security & Sessions
    secret_key: str = Field(
        default="dev-insecure-secret-change-in-production",
        alias="SECRET_KEY",
    )
    session_cookie_name: str = Field(
        default="workpilot_session",
        alias="SESSION_COOKIE_NAME",
    )
    frontend_url: str = Field(default="http://127.0.0.1:8000", alias="FRONTEND_URL")
    cors_origins: str = Field(
        default="http://127.0.0.1:8000,http://localhost:8000",
        alias="CORS_ORIGINS",
    )

    # Database
    database_url: str = Field(
        default=f"sqlite:///{(BASE_DIR / 'workpilot.db').as_posix()}",
        alias="DATABASE_URL",
    )

    # Groq LLM Configuration
    groq_api_key: str = Field(default="", alias="GROQ_API_KEY")
    groq_model: str = Field(default="openai/gpt-oss-120b", alias="GROQ_MODEL")
    groq_timeout_seconds: float = Field(default=30.0, alias="GROQ_TIMEOUT_SECONDS")
    agent_max_iterations: int = Field(default=8, alias="AGENT_MAX_ITERATIONS")

    # Google OAuth 2.0
    google_client_id: str = Field(default="", alias="GOOGLE_CLIENT_ID")
    google_client_secret: str = Field(default="", alias="GOOGLE_CLIENT_SECRET")
    google_redirect_uri: str = Field(
        default="http://127.0.0.1:8000/auth/callback",
        alias="GOOGLE_REDIRECT_URI",
    )

    # Approval Settings
    approval_expiry_minutes: int = Field(default=30, alias="APPROVAL_EXPIRY_MINUTES")

    # Rate Limiting
    rate_limit_per_minute: int = Field(default=30, alias="RATE_LIMIT_PER_MINUTE")

    @field_validator("database_url")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        """Normalize provider postgres:// or postgresql:// URLs to SQLAlchemy psycopg driver."""
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://"):]
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value[len("postgresql://"):]
        return value

    @property
    def cors_origins_list(self) -> List[str]:
        """Parse comma-separated CORS origins into a clean list."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def is_groq_configured(self) -> bool:
        """Return True when a non-placeholder Groq API key and model are configured."""
        return bool(
            self.groq_api_key
            and self.groq_api_key != "your-groq-api-key"
            and self.groq_model
        )

    @property
    def is_google_oauth_configured(self) -> bool:
        """Return True when non-placeholder Google OAuth credentials are configured."""
        return bool(
            self.google_client_id
            and self.google_client_secret
            and not self.google_client_id.startswith("your-google-client-id")
            and self.google_client_secret != "your-google-client-secret"
        )


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()


def clear_settings_cache() -> None:
    """Clear the cached settings instance (useful for tests)."""
    get_settings.cache_clear()
