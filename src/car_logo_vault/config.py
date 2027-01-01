"""Declarative YAML site configuration loader."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .automotive_guard import INDUSTRY_AUTOMOTIVE, NON_AUTOMOTIVE_MESSAGE
from .models import SiteConfig, default_user_agent


def load_site_config(path: Path) -> SiteConfig:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    required = ("slug", "name", "homepage", "allowed_domains")
    missing = [key for key in required if not data.get(key)]
    if missing:
        raise ValueError(f"{path.name}: missing required fields: {', '.join(missing)}")
    industry = str(data.get("industry") or INDUSTRY_AUTOMOTIVE)
    if industry != INDUSTRY_AUTOMOTIVE:
        raise ValueError(f"{path.name}: {NON_AUTOMOTIVE_MESSAGE}")
    return SiteConfig(
        industry=industry,
        slug=str(data["slug"]),
        name=str(data["name"]),
        name_en=str(data.get("name_en") or data["name"]),
        homepage=str(data["homepage"]),
        allowed_domains=[str(d).lower().lstrip(".") for d in data["allowed_domains"]],
        seed_urls=data.get("seed_urls") or [{"url": data["homepage"], "kind": "official_page", "priority": 10}],
        user_agent=str(data.get("user_agent") or default_user_agent()),
        crawl_delay=float(data.get("crawl_delay", 2.0)),
        max_pages=int(data.get("max_pages", 12)),
        brand_keywords=[str(k).lower() for k in data.get("brand_keywords", [])],
        exclude_patterns=[str(p).lower() for p in data.get("exclude_patterns", [])],
        config_path=str(path),
        parent_slug=(str(data["parent_slug"]) if data.get("parent_slug") else None),
        enabled=bool(data.get("enabled", True)),
    )


def load_all_sites(config_dir: Path) -> list[SiteConfig]:
    folder = config_dir / "sites"
    if not folder.exists():
        return []
    sites = [load_site_config(p) for p in sorted(folder.glob("*.yaml"))]
    return [s for s in sites if s.enabled]
