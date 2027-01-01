"""End-to-end brand onboarding: name -> official site -> crawl -> auto-approve."""

from __future__ import annotations

import sqlite3

import yaml

from .auto_approve import auto_approve_candidates
from .automotive_guard import INDUSTRY_AUTOMOTIVE, NON_AUTOMOTIVE_MESSAGE, verify_automotive
from .brand_resolver import _fetch_page_evidence, resolve_official_site
from .config import load_site_config
from .crawl import crawl_site
from .db import get_automotive_registry, get_site, log_audit, register_automotive_brand, upsert_site
from .models import Paths, default_user_agent


def write_site_config(paths: Paths, resolved: dict, *, max_pages: int = 4) -> str:
    """Create a declarative YAML config for a resolved official brand site."""
    slug = resolved["slug"]
    name = resolved["name"]
    name_en = resolved.get("name_en") or name
    keywords = [str(k).lower() for k in (name, name_en) + tuple(resolved.get("aliases") or []) if k]
    keywords = list(dict.fromkeys(keywords))
    data = {
        "slug": slug,
        "name": name,
        "name_en": name_en,
        "industry": INDUSTRY_AUTOMOTIVE,
        "parent_slug": resolved.get("parent_slug"),
        "region": resolved.get("region", "cn"),
        "homepage": resolved["homepage"],
        "allowed_domains": resolved["allowed_domains"],
        "user_agent": default_user_agent(),
        "crawl_delay": 2.0,
        "max_pages": max_pages,
        "seed_urls": [{"url": resolved["homepage"], "kind": "official_page", "priority": 10}],
        "brand_keywords": keywords,
        "exclude_patterns": ["avatar", "placeholder"],
    }
    cfg_path = paths.config_dir / "sites" / f"{slug}.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return str(cfg_path)


def onboard_brand(
    query: str,
    paths: Paths,
    conn: sqlite3.Connection,
    *,
    region: str = "auto",
    max_pages: int = 4,
    max_assets: int = 6,
) -> dict:
    """Resolve, configure, crawl and auto-approve one automotive brand."""
    resolved = resolve_official_site(query, paths.data_dir / "brand_directory.json", region=region)
    slugs, domains = get_automotive_registry(conn)
    check = verify_automotive(
        query=query,
        resolved=resolved,
        page_text=_fetch_page_evidence(resolved["homepage"]),
        registered_slugs=slugs,
        registered_domains=domains,
    )
    if not check["is_automotive"]:
        raise ValueError(f"{NON_AUTOMOTIVE_MESSAGE}：{query}（{check['reason']}）")
    relationship = check.get("relationship") or resolved.get("relationship")
    slug = resolved["slug"]
    register_automotive_brand(
        conn,
        slug=slug,
        name=resolved["name"],
        name_en=resolved.get("name_en"),
        aliases=resolved.get("aliases") or [query],
        domains=resolved.get("allowed_domains") or [],
        parent_slug=(relationship or {}).get("parent_slug"),
        verified_via=check["source"],
        evidence=check["reason"],
    )
    log_audit(
        conn,
        {
            "site_slug": slug,
            "url": resolved["homepage"],
            "decision": "industry_check",
            "reason": f"汽车行业校验通过（{check['source']}）：{check['reason']}",
        },
    )
    cfg_path = paths.config_dir / "sites" / f"{slug}.yaml"
    if not cfg_path.exists():
        write_site_config(paths, resolved, max_pages=max_pages)
    cfg = load_site_config(cfg_path)
    upsert_site(conn, cfg.to_dict())
    result = crawl_site(conn, paths, cfg, max_pages=max_pages)
    approved = auto_approve_candidates(conn, paths, slug, max_assets=max_assets)
    return {
        "slug": slug,
        "name": resolved.get("name") or get_site(conn, slug)["name"],
        "resolution": resolved,
        "crawl": result,
        "auto_approved": approved,
    }
