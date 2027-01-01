"""Tests for brand resolution rules, alphabetical catalog and auto-approval."""

from __future__ import annotations

from pathlib import Path

from car_logo_vault.auto_approve import auto_approve_candidates
from car_logo_vault.brand_resolver import (
    REGIONS,
    _display_name_en,
    _is_blocked,
    _is_suspicious_tld,
    _registrable_domain,
    _score_results,
    _slug_from_domain,
    normalise_region,
    resolve_official_site,
    search_directory,
)
from car_logo_vault.catalog import build_brand_catalog, group_by_letter, search_brands
from car_logo_vault.db import approve_candidate, init_db, upsert_candidate, upsert_site
from car_logo_vault.models import Candidate, Paths


def test_domain_guardrails():
    assert _registrable_domain("www.bmw.com.cn") == "bmw.com.cn"
    assert _registrable_domain("cdn-public.nio.com") == "nio.com"
    assert _is_suspicious_tld("zeekrplay.cyou")
    assert not _is_suspicious_tld("www.zeekrlife.com")
    assert _is_blocked("baike.baidu.com")
    assert _is_blocked("carlogos.org")
    assert not _is_blocked("www.astonmartin.com")
    assert _slug_from_domain("zeekrlife.com") == "zeekrlife"
    assert _display_name_en("Home | Lucid Motors", "lucidmotors.com") == "Lucid Motors"


def test_directory_fuzzy_match(tmp_path: Path):
    p = tmp_path / "brand_directory.json"
    hit = search_directory("宝马", p)
    assert hit and hit["slug"] == "bmw"
    hit = search_directory("BMW", p)
    assert hit and hit["slug"] == "bmw"
    assert search_directory("不存在的品牌xyz", p) is None


def test_region_aware_resolution(tmp_path: Path):
    assert normalise_region("auto", "蔚来") == "cn"
    assert normalise_region("auto", "Nike") == "global"
    assert normalise_region("eu", "蔚来") == "eu"
    p = tmp_path / "brand_directory.json"
    cn = resolve_official_site("蔚来", p, region="cn")
    gl = resolve_official_site("蔚来", p, region="global")
    assert cn["homepage"] == "https://www.nio.cn"
    assert gl["homepage"] == "https://www.nio.com"
    assert set(gl["available_regions"]) >= {"cn", "global"}
    assert search_directory("Tesla", p, region="cn")["homepage"] == "https://www.tesla.cn"
    assert search_directory("Tesla", p, region="global")["homepage"] == "https://www.tesla.com"


def test_region_scoring_and_channel_consensus():
    hits = [
        {"url": "https://www.brand.cn/", "title": "Brand 官网", "source": "bing"},
        {"url": "https://www.brand.com/", "title": "Brand Official Website", "source": "bing"},
    ]
    cn = _score_results(hits, "Brand", REGIONS["cn"])
    gl = _score_results(hits, "Brand", REGIONS["global"])
    assert cn[0][2] == "brand.cn"
    assert gl[0][2] == "brand.com"
    # Cross-channel consensus boosts the same domain across independent sources.
    with_consensus = hits + [{"url": "https://www.brand.com/", "title": "Brand Official Website", "source": "wikidata"}]
    assert len(_score_results(with_consensus, "Brand", REGIONS["cn"])[0][3]) == 2
    assert _display_name_en("Nike Com | Official", "nike.com") == "Nike"


def test_catalog_and_auto_approve(tmp_path: Path):
    paths = Paths(
        root=tmp_path,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "test.db",
        assets_dir=tmp_path / "data" / "assets",
        candidates_dir=tmp_path / "data" / "candidates",
        cache_dir=tmp_path / "data" / "cache",
        config_dir=tmp_path / "config",
    )
    conn = init_db(paths)
    for slug, name, en in [("nio", "蔚来", "NIO"), ("bmw", "宝马", "BMW"), ("zeekr", "极氪", "Zeekr")]:
        upsert_site(conn, {"slug": slug, "name": name, "name_en": en, "homepage": f"https://{slug}.com", "allowed_domains": [f"{slug}.com"]})
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><path fill="#111" d="M0 0H100V100H0Z"/></svg>'
    for slug in ("bmw", "nio"):
        rel = f"candidates/{slug}/logo.svg"
        (paths.data_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (paths.data_dir / rel).write_bytes(svg)
        cid, _ = upsert_candidate(conn, Candidate(
            site_slug=slug, source_page=f"https://{slug}.com", image_url=f"https://{slug}.com/logo.svg",
            discovered_via="img_tag", local_path=rel, format="svg", score=60,
        ))
        assert cid

    approved = auto_approve_candidates(conn, paths, "bmw", max_assets=3)
    assert len(approved) == 1
    a = conn.execute("SELECT auto_approved FROM assets WHERE id=?", (approved[0]["asset_id"],)).fetchone()
    assert a["auto_approved"] == 1
    # Manual approval remains auto_approved=0
    cid = conn.execute("SELECT id FROM candidates WHERE site_slug='nio'").fetchone()["id"]
    approve_candidate(conn, paths, cid)
    assert conn.execute("SELECT auto_approved FROM assets WHERE site_slug='nio'").fetchone()[0] == 0

    brands = build_brand_catalog(conn)
    assert [b["slug"] for b in brands] == ["bmw", "nio", "zeekr"]
    groups = group_by_letter(brands)
    assert [g["letter"] for g in groups] == ["B", "N", "Z"]
    assert [b["slug"] for b in search_brands(brands, "宝马")] == ["bmw"]
