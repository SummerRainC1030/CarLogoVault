"""Shared data models and path helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


def utcnow() -> str:
    """ISO-8601 UTC timestamp with second precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Paths:
    root: Path
    data_dir: Path
    db_path: Path
    assets_dir: Path
    candidates_dir: Path
    cache_dir: Path
    config_dir: Path

    @classmethod
    def discover(cls, root: Path | None = None) -> "Paths":
        base = root or Path(__file__).resolve().parents[2]
        data_dir = Path(
            os.environ.get("CAR_LOGO_VAULT_DATA_DIR")
            or os.environ.get("LOGO_VAULT_DATA_DIR")
            or (base / "data")
        )
        db_path = data_dir / "car_logo_vault.db"
        legacy_db = data_dir / "logo_vault.db"
        if not db_path.exists() and legacy_db.exists():
            # Keep existing databases readable after the project rename.
            db_path = legacy_db
        return cls(
            root=base,
            data_dir=data_dir,
            db_path=db_path,
            assets_dir=data_dir / "assets",
            candidates_dir=data_dir / "candidates",
            cache_dir=data_dir / "cache",
            config_dir=base / "config",
        )

    def ensure(self) -> None:
        for directory in (
            self.data_dir,
            self.assets_dir,
            self.candidates_dir,
            self.cache_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


DEFAULT_USER_AGENT = (
    "CarLogoVault/0.1 (+https://github.com/SummerRainC1030/CarLogoVault; "
    "mailto:summerrainc1030@gmail.com)"
)


def default_user_agent() -> str:
    """Compliant contact UA, overridable via CAR_LOGO_VAULT_USER_AGENT."""
    return os.environ.get("CAR_LOGO_VAULT_USER_AGENT") or DEFAULT_USER_AGENT


@dataclass
class SiteConfig:
    slug: str
    name: str
    name_en: str
    homepage: str
    allowed_domains: list[str]
    seed_urls: list[dict] = field(default_factory=list)
    user_agent: str = field(default_factory=default_user_agent)
    crawl_delay: float = 2.0
    max_pages: int = 12
    brand_keywords: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    config_path: str | None = None
    industry: str = "automotive"
    parent_slug: str | None = None
    enabled: bool = True

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "industry": self.industry,
            "name": self.name,
            "name_en": self.name_en,
            "parent_slug": self.parent_slug,
            "homepage": self.homepage,
            "allowed_domains": self.allowed_domains,
            "seed_urls": self.seed_urls,
            "user_agent": self.user_agent,
            "crawl_delay": self.crawl_delay,
            "max_pages": self.max_pages,
            "brand_keywords": self.brand_keywords,
            "exclude_patterns": self.exclude_patterns,
            "config_path": self.config_path,
            "enabled": self.enabled,
        }


@dataclass
class Candidate:
    site_slug: str
    source_page: str
    image_url: str
    discovered_via: str
    run_id: int | None = None
    local_path: str | None = None
    sha256: str | None = None
    format: str | None = None
    width: int | None = None
    height: int | None = None
    byte_size: int | None = None
    dominant_color: str | None = None
    is_light_on_dark: int | None = None
    suggested_variant: str | None = None
    score: float = 0.0
    status: str = "pending"
    reason: str | None = None
