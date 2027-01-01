"""Tests for the automotive-only scope guard across retrieval and database."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from car_logo_vault import brand_onboard, brand_resolver
from car_logo_vault.automotive_guard import (
    is_automotive_domain,
    is_automotive_name,
    verify_automotive,
)
from car_logo_vault.db import get_automotive_registry, init_db, register_automotive_brand, upsert_site
from car_logo_vault.models import Paths


def _paths(tmp_path: Path) -> Paths:
    return Paths(
        root=tmp_path,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "test.db",
        assets_dir=tmp_path / "data" / "assets",
        candidates_dir=tmp_path / "data" / "candidates",
        cache_dir=tmp_path / "data" / "cache",
        config_dir=tmp_path / "config",
    )


def test_allowlist_recognises_automakers():
    for name in ("蔚来", "BMW", "Tesla", "极氪", "长安汽车", "CHANGAN", "阿维塔", "AVATR", "Lucid Motors", "AION", "保时捷"):
        assert is_automotive_name(name), name
    assert not is_automotive_name("Nike")
    assert not is_automotive_name("Lululemon")
    assert is_automotive_domain("www.nio.cn")
    assert is_automotive_domain("www.globalchangan.com")
    assert is_automotive_domain("www.avatr.com")
    assert not is_automotive_domain("www.nike.com")


def test_subbrand_allowed_with_parent_relationship(tmp_path: Path):
    from car_logo_vault.automotive_guard import brand_relationship
    from car_logo_vault.brand_filter import is_brand_logo

    rel = brand_relationship("阿维塔")
    assert rel and rel["parent_name"] == "长安汽车" and rel["parent_slug"] == "changan"

    check = verify_automotive(query="阿维塔", resolved={"name": "阿维塔", "slug": "avatr"})
    assert check["is_automotive"]
    assert check["relationship"]["parent_slug"] == "changan"
    assert "长安汽车" in check["relationship"]["note"]

    resolved = brand_resolver.resolve_official_site("阿维塔", tmp_path / "brand_directory.json")
    assert resolved["slug"] == "avatr"
    assert resolved["parent_slug"] == "changan"

    # On the parent site, sub-brand marks are excluded from the parent's assets.
    ok, why = is_brand_logo(
        image_url="https://www.globalchangan.com/static/clientlibs/changancms/images/header/avatr-logo-header.png",
        discovered_via="img_tag", context="avatr", fmt="png", site_slug="changan",
    )
    assert not ok and "sub-brand" in why
    # On the sub-brand's own site, the same brand mark is allowed.
    ok, _ = is_brand_logo(
        image_url="https://static.avatr.com/pc-website/favicon.ico",
        discovered_via="favicon", site_slug="avatr", fmt="ico",
    )
    assert ok


def test_verify_automotive_fail_closed_on_non_automotive():
    nike = verify_automotive(
        query="Nike",
        resolved={"name": "Nike", "slug": "nike", "homepage": "https://www.nike.com", "allowed_domains": ["nike.com"]},
        page_text="Nike 运动鞋 服饰 sportswear sneakers footwear apparel",
    )
    assert not nike["is_automotive"]
    assert "非汽车" in nike["reason"]

    bank = verify_automotive(
        query="Example Bank",
        resolved={"name": "Example Bank", "slug": "example-bank", "homepage": "https://example-bank.com", "allowed_domains": ["example-bank.com"]},
        page_text="Personal banking, credit cards and insurance",
    )
    assert not bank["is_automotive"]

    # Unfamiliar brand with no automotive evidence is rejected.
    unknown = verify_automotive(query="Mystery", resolved={"slug": "mystery", "homepage": "https://mystery.com"})
    assert not unknown["is_automotive"]


def test_verify_automotive_accepts_unlisted_automaker_with_evidence():
    morgan = verify_automotive(
        query="Morgan",
        resolved={"name": "Morgan", "slug": "morgan-motor", "homepage": "https://www.morgan-motor.com", "allowed_domains": ["morgan-motor.com"]},
        page_text="Morgan Motor Company | British sports cars and automobiles",
    )
    assert morgan["is_automotive"]
    assert morgan["source"] in ("domain+site_evidence", "site_evidence")


def test_db_industry_constraint_and_audit(tmp_path: Path):
    paths = _paths(tmp_path)
    conn = init_db(paths)
    slugs, domains = get_automotive_registry(conn)
    assert "nio" in slugs and "bmw" in slugs and "nio.com" in domains

    with pytest.raises(ValueError, match="仅收录汽车品牌"):
        upsert_site(conn, {"slug": "nike", "name": "Nike", "homepage": "https://www.nike.com", "allowed_domains": ["nike.com"]})
    assert conn.execute("SELECT COUNT(*) FROM sites WHERE slug='nike'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE decision='rejected_non_automotive'").fetchone()[0] == 1

    # Direct SQL cannot bypass the column constraint either.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO sites (slug, name, homepage, allowed_domains, seed_urls, industry, created_at, updated_at) "
            "VALUES ('nike2', 'Nike', 'https://nike.com', '[]', '[]', 'sportswear', 't', 't')"
        )

    # Verified custom automotive brand can be registered and persisted.
    register_automotive_brand(
        conn, slug="morgan", name="Morgan", domains=["morgan-motor.com"], verified_via="site_evidence"
    )
    upsert_site(conn, {"slug": "morgan", "name": "Morgan", "homepage": "https://www.morgan-motor.com", "allowed_domains": ["morgan-motor.com"]})
    assert conn.execute("SELECT industry FROM sites WHERE slug='morgan'").fetchone()[0] == "automotive"


def test_migration_disables_legacy_non_automotive_site(tmp_path: Path):
    paths = _paths(tmp_path)
    paths.ensure()
    conn = sqlite3.connect(str(paths.db_path))
    conn.execute(
        "CREATE TABLE sites (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE, name TEXT, "
        "name_en TEXT, homepage TEXT, allowed_domains TEXT, seed_urls TEXT, config_path TEXT, "
        "crawl_delay REAL DEFAULT 2.0, user_agent TEXT, enabled INTEGER DEFAULT 1, "
        "created_at TEXT, updated_at TEXT)"
    )
    conn.execute(
        "INSERT INTO sites (slug, name, homepage, allowed_domains, seed_urls, enabled, created_at, updated_at) "
        "VALUES ('nike', 'Nike', 'https://www.nike.com', '[\"nike.com\"]', '[]', 1, 't', 't')"
    )
    conn.commit()
    conn.close()

    conn = init_db(paths)
    assert conn.execute("SELECT enabled FROM sites WHERE slug='nike'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE decision='rejected_non_automotive'").fetchone()[0] == 1


def test_resolver_rejects_non_automotive_channels(monkeypatch, tmp_path: Path):
    p = tmp_path / "brand_directory.json"
    monkeypatch.setitem(
        brand_resolver.REGIONS, "global", {**brand_resolver.REGIONS["global"], "channels": ("bing",)}
    )
    monkeypatch.setitem(
        brand_resolver.CHANNELS,
        "bing",
        lambda q, prof: [{"url": "https://www.nike.com/", "title": "Nike. Just Do It. Nike.com", "source": "bing"}],
    )
    monkeypatch.setattr(
        brand_resolver, "_fetch_page_evidence", lambda url: "Nike sportswear sneakers footwear apparel 运动鞋 服饰"
    )
    monkeypatch.setattr(brand_resolver, "_probe_domain_candidates", lambda q, prof: [])
    with pytest.raises(ValueError, match="仅收录汽车品牌"):
        brand_resolver.resolve_official_site("Nike", p, region="global")
    assert not p.exists()  # Non-automotive result must never be cached.


def test_resolver_accepts_unlisted_automaker(monkeypatch, tmp_path: Path):
    p = tmp_path / "brand_directory.json"
    monkeypatch.setitem(
        brand_resolver.REGIONS, "global", {**brand_resolver.REGIONS["global"], "channels": ("bing",)}
    )
    monkeypatch.setitem(
        brand_resolver.CHANNELS,
        "bing",
        lambda q, prof: [{"url": "https://www.morgan-motor.com/", "title": "Morgan Motor Company | Sports Cars", "source": "bing"}],
    )
    monkeypatch.setattr(
        brand_resolver, "_fetch_page_evidence", lambda url: "Morgan Motor Company builds British sports cars and automobiles"
    )
    resolved = brand_resolver.resolve_official_site("Morgan", p, region="global")
    assert resolved["industry"] == "automotive"
    assert resolved["slug"] == "morgan-motor"
    assert p.exists()


def test_directory_ignores_non_automotive_entries(tmp_path: Path):
    import json

    p = tmp_path / "brand_directory.json"
    p.write_text(
        json.dumps(
            [
                {"slug": "nike", "name": "Nike", "name_en": "Nike", "homepage": "https://www.nike.com", "allowed_domains": ["nike.com"]},
                {"slug": "bmw", "name": "宝马", "name_en": "BMW", "homepage": "https://www.bmw.com.cn", "allowed_domains": ["bmw.com.cn"]},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert brand_resolver.search_directory("Nike", p) is None
    assert brand_resolver.search_directory("宝马", p)["slug"] == "bmw"


def test_onboard_rejects_non_automotive_before_writing(tmp_path: Path):
    paths = _paths(tmp_path)
    conn = init_db(paths)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        brand_onboard,
        "resolve_official_site",
        lambda *a, **kw: {
            "name": "Nike", "name_en": "Nike", "slug": "nike",
            "homepage": "https://www.nike.com", "allowed_domains": ["nike.com"], "aliases": ["Nike"],
        },
    )
    monkeypatch.setattr(brand_onboard, "_fetch_page_evidence", lambda url: "Nike sportswear sneakers footwear")
    try:
        with pytest.raises(ValueError, match="仅收录汽车品牌"):
            brand_onboard.onboard_brand("Nike", paths, conn)
    finally:
        monkeypatch.undo()
    assert not (paths.config_dir / "sites" / "nike.yaml").exists()
    assert conn.execute("SELECT COUNT(*) FROM sites WHERE slug='nike'").fetchone()[0] == 0


def test_database_rejects_compliance_badge_candidate(tmp_path: Path):
    from car_logo_vault.db import upsert_candidate
    from car_logo_vault.models import Candidate

    paths = _paths(tmp_path)
    conn = init_db(paths)
    upsert_site(conn, {
        "slug": "xpeng", "name": "小鹏汽车", "homepage": "https://www.xiaopeng.com",
        "allowed_domains": ["xiaopeng.com"], "seed_urls": ["https://www.xiaopeng.com"],
    })
    cand = Candidate(
        site_slug="xpeng",
        source_page="https://www.xiaopeng.com",
        image_url="https://xps01.xiaopeng.com/domestic/_next/static/media/wangan_logo.f7812904.png",
        discovered_via="img_tag",
        format="png",
        width=62,
        height=67,
    )
    with pytest.raises(ValueError, match="合规备案"):
        upsert_candidate(conn, cand)
    assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_logs WHERE decision='rejected_non_brand_badge'"
    ).fetchone()[0] == 1
