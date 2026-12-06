from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ProviderName = Literal["demo", "openai", "anthropic"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    llm_provider: ProviderName = "demo"
    database_url: str = "sqlite:///./dealscreen.sqlite3"
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    openai_model: str | None = None
    anthropic_model: str | None = None
    openai_native_schema: bool = True
    anthropic_native_schema: bool = True
    openai_input_usd_per_million: float | None = Field(None, ge=0)
    openai_output_usd_per_million: float | None = Field(None, ge=0)
    anthropic_input_usd_per_million: float | None = Field(None, ge=0)
    anthropic_output_usd_per_million: float | None = Field(None, ge=0)
    max_pages_per_company: int = Field(5, ge=1, le=8)
    max_companies_per_batch: int = Field(50, ge=1, le=200)
    max_concurrent_companies: int = Field(3, ge=1, le=8)
    max_provider_requests: int = Field(500, ge=1)
    max_spend_usd: float | None = Field(None, gt=0)
    api_timeout_seconds: float = Field(45, gt=0, le=180)

    @field_validator(
        "max_spend_usd",
        "openai_input_usd_per_million",
        "openai_output_usd_per_million",
        "anthropic_input_usd_per_million",
        "anthropic_output_usd_per_million",
    )
    @classmethod
    def finite(cls, value):
        from math import isfinite

        if value is not None and not isfinite(value):
            raise ValueError("Amount must be finite")
        return value
