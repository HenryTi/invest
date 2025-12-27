from __future__ import annotations

from dataclasses import dataclass
import os


def _split_csv(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


@dataclass(frozen=True)
class Settings:
    database_url: str
    cors_origins: list[str]


def get_settings() -> Settings:
    database_url = os.getenv("DATABASE_URL", "").strip()
    cors_origins = _split_csv(os.getenv("CORS_ORIGINS", "http://localhost:5173"))
    return Settings(database_url=database_url, cors_origins=cors_origins)
