"""Core unit tests for compliance, extraction, classification and versioning."""

from __future__ import annotations

import io
import json
from pathlib import Path

from PIL import Image

from car_logo_vault.brand_filter import is_brand_logo
from car_logo_vault.classifier import detect_format, probe_image, suggest_variant
from car_logo_vault.compliance import domain_allowed
from car_logo_vault.db import (
    approve_candidate,
    get_asset,
    init_db,
    upsert_candidate,
    upsert_site,
)
from car_logo_vault.extractor import extract_candidates, normalise_svg_markup
from car_logo_vault.models import Candidate, Paths

SAMPLE_HTML = """
<html><head>
<link rel="icon" href="/favicon-32.png" sizes="32x32">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta property="og:image" content="https://example.com/social.jpg">
<script type="application/ld+json">{"@context":"https://schema.org","logo":"https://example.com/assets/logo.png"}</script>
<style>.brand { background-image: url('/css/brand-bg.png'); }</style>
</head><body>
<header><a href="/"><img src="/img/nio-logo.svg" alt="蔚来 NIO logo" width="180" height="40"></a>
<svg class="brand-logo" viewBox="0 0 100 40"><path fill="#58379B" d="M0 0H100V40H0Z"/></svg>
</header>
<a href="/brand/logo-light.svg" download>下载 SVG</a>
<img src="/cars/car-1.jpg">
</body></html>
"""


def test_domain_allowlist_prevents_suffix_spoofing():
    assert domain_allowed("https://www.nio.com/a", ["nio.com"])
    assert domain_allowed("https://cdn.nio.com/logo.svg", ["nio.com"])
    assert not domain_allowed("https://evilnio.com/logo.svg", ["nio.com"])
    assert not domain_allowed("https://nio.com.attacker.net/x", ["nio.com"])
    assert not domain_allowed("https://carlogos.org/x", ["nio.com"])


def test_extract_candidates_finds_all_sources():
    found = extract_candidates(SAMPLE_HTML, "https://example.com/")
    via = {c.discovered_via for c in found}
    assert {"favicon", "apple_touch", "og_image", "json_ld", "img_tag", "inline_svg", "css_bg", "download_link"} <= via
    header_img = next(c for c in found if c.image_url.endswith("/img/nio-logo.svg"))
    assert header_img.score >= 60
    assert next(c for c in found if c.discovered_via == "download_link").score >= 60
    noise = next(c for c in found if c.image_url.endswith("/cars/car-1.jpg"))
    assert noise.score < header_img.score


def test_probe_and_suggest():
    buf = io.BytesIO()
    Image.new("RGBA", (200, 60), (88, 55, 155, 255)).save(buf, format="PNG")
    blob = buf.getvalue()
    assert detect_format("https://example.com/logo", "image/png", blob) == "png"
    meta = probe_image(blob, "png")
    assert meta["width"] == 200 and meta["height"] == 60
    assert meta["dominant_color"] == "#58379B"
    v = suggest_variant(meta, image_url="https://example.com/nio-logo.png", discovered_via="img_tag", context="logo")
    assert v["orientation"] == "horizontal"
    assert v["color_scheme"] == "color"

    svg = b'<svg viewBox="0 0 120 120"><path fill="#FFFFFF" d="M0 0H120V120H0Z"/></svg>'
    smeta = probe_image(svg, "svg")
    assert smeta["width"] == 120 and smeta["color_scheme"] == "white"
    assert smeta["is_light_on_dark"] == 1


def test_approve_tracks_versions(tmp_path: Path):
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
    upsert_site(conn, {"slug": "nio", "name": "蔚来", "homepage": "https://www.nio.com", "allowed_domains": ["nio.com"]})

    def make_candidate(blob: bytes) -> int:
        import hashlib

        rel = f"candidates/nio/{hashlib.sha256(blob).hexdigest()}.png"
        (paths.data_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (paths.data_dir / rel).write_bytes(blob)
        cid, _ = upsert_candidate(
            conn,
            Candidate(
                site_slug="nio",
                source_page="https://www.nio.com",
                image_url="https://www.nio.com/logo.png",
                discovered_via="img_tag",
                local_path=rel,
                format="png",
                suggested_variant=json.dumps({"color_scheme": "color"}),
            ),
        )
        return cid

    img1 = io.BytesIO()
    Image.new("RGBA", (100, 40), (88, 55, 155, 255)).save(img1, format="PNG")
    img2 = io.BytesIO()
    Image.new("RGBA", (100, 40), (0, 0, 0, 255)).save(img2, format="PNG")

    r1 = approve_candidate(conn, paths, make_candidate(img1.getvalue()))
    assert r1["action"] == "created"
    r2 = approve_candidate(conn, paths, make_candidate(img2.getvalue()))
    assert r2["action"] == "updated"
    asset = get_asset(conn, r1["asset_id"])
    assert asset["current_version"] == 2
    assert len(asset["versions"]) == 2


def test_brand_filter_rejects_vehicle_content():
    # Corporate brand marks pass.
    ok, _ = is_brand_logo(
        image_url="https://cdn-public.nio.com/cdn-static/mynio/nextjs/images/icons/nio-logo-white.svg",
        discovered_via="img_tag", context="header logo", fmt="svg",
    )
    assert ok
    ok, _ = is_brand_logo(
        image_url="https://www.tesla.cn/themes/custom/tesla_frontend/assets/favicons/favicon-196x196.png",
        discovered_via="favicon", fmt="png",
    )
    assert ok
    ok, _ = is_brand_logo(
        image_url="https://www.mi.com/global/about/#inline-svg-abcdef",
        discovered_via="inline_svg", context="logo__mi", fmt="svg",
    )
    assert ok

    # Vehicle photos, model badges, gallery assets are rejected.
    ok, why = is_brand_logo(
        image_url="https://digitalassets.tesla.com/tesla-contents/image/upload/f_auto,q_auto/tesla-logo-thumbnail.jpg",
        discovered_via="img_tag", context="logo", fmt="jpg", width=1600, height=1200,
    )
    assert not ok and "jpg" in why
    ok, _ = is_brand_logo(
        image_url="https://www.nio.cn/admin-file-upload/home-top-slider-wordmark-desktop-es8.png",
        discovered_via="img_tag", context="wordmark", fmt="png",
    )
    assert not ok
    ok, _ = is_brand_logo(
        image_url="https://www.tesla.cn/tesla-gallery/ModelY_interior.jpg",
        discovered_via="img_tag", context="", fmt="jpg",
    )
    assert not ok
    ok, _ = is_brand_logo(
        image_url="https://www.tesla.cn/themes/custom/tds-icon-logo-cybertruck.svg",
        discovered_via="inline_svg", context="tds-icon-logo-cybertruck", fmt="svg",
    )
    assert not ok
    ok, _ = is_brand_logo(
        image_url="https://cdn-public.nio.com/admin-file-upload/0/2026-11-21/00b779/ES9-desktop-CN.png",
        discovered_via="img_tag", context="es9", fmt="png",
    )
    assert not ok
    ok, _ = is_brand_logo(
        image_url="https://cdn-public.nio.com/.../home/nioHouse/title-logo-desktop.png",
        discovered_via="img_tag", context="nioHouse title logo", fmt="png",
    )
    assert not ok
    ok, _ = is_brand_logo(
        image_url="https://i02.appmifile.com/mi-com-product/fly-birds/about-xiaomi/pc/icon-screen03-human-x-car-x-home-logo-v2.png",
        discovered_via="img_tag", context="logo", fmt="png",
    )
    assert not ok


def test_brand_filter_rejects_compliance_badges():
    # Chinese police filing seal served from an automaker's official CDN.
    ok, why = is_brand_logo(
        image_url="https://xps01.xiaopeng.com/domestic/_next/static/media/wangan_logo.f7812904.png",
        discovered_via="img_tag", context="wangan_logo", fmt="png", width=62, height=67,
    )
    assert not ok and "compliance" in why

    # Still rejected via favicon shortcut or alt/title context.
    ok, _ = is_brand_logo(
        image_url="https://www.example-auto.com/favicon.ico",
        discovered_via="favicon", context="公安备案徽标", fmt="ico",
    )
    assert not ok
    ok, _ = is_brand_logo(
        image_url="https://www.example-auto.com/static/trust-seal-logo.png",
        discovered_via="img_tag", context="可信网站认证", fmt="png",
    )
    assert not ok

    # Genuine brand marks still pass.
    ok, _ = is_brand_logo(
        image_url="https://xps01.xiaopeng.com/domestic/_next/static/media/black-logo.d7e75b41.svg",
        discovered_via="img_tag", context="header logo", fmt="svg",
    )
    assert ok


def test_inline_svg_markup_is_valid_standalone():
    from bs4 import BeautifulSoup

    html = '<svg class="logo__mi" viewBox="0 0 112 112" preserveAspectRatio="xMidYMid meet"><path fill="#ff6900" d="M0 0H112V112H0Z"/></svg>'
    tag = BeautifulSoup(html, "lxml").find("svg")
    blob = normalise_svg_markup(tag)
    text = blob.decode("utf-8")
    assert "viewBox=" in text and "viewbox=" not in text
    assert "preserveAspectRatio=" in text
    assert 'xmlns="http://www.w3.org/2000/svg"' in text
    meta = probe_image(blob, "svg")
    assert meta["width"] == 112 and meta["height"] == 112
    assert meta["color_scheme"] == "color"


def test_dark_saturated_logo_is_color_not_black():
    buf = io.BytesIO()
    Image.new("RGBA", (100, 100), (192, 0, 0, 255)).save(buf, format="PNG")
    meta = probe_image(buf.getvalue(), "png")
    assert meta["color_scheme"] == "color"
    r, g, b = (int(meta["dominant_color"][i:i + 2], 16) for i in (1, 3, 5))
    assert r > 130 and g < 80 and b < 80
