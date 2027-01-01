"""Crawl orchestration: config -> compliance -> extract -> probe -> candidate DB."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .brand_filter import VEHICLE_PATH_TOKENS, is_brand_logo
from .classifier import detect_format, probe_image, suggest_variant
from .compliance import ComplianceGate, domain_allowed
from .db import (
    create_run,
    find_asset_by_source_url,
    finish_run,
    upsert_candidate,
    upsert_site,
)
from .extractor import DiscoveredImage, extract_candidates, extract_manifest_icons
from .fetcher import Fetcher
from .models import Candidate, Paths, SiteConfig

ASSET_PAGE_HINTS = ("brand", "media", "press", "logo", "kit", "资源", "品牌", "下载", "标识")
MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _abs(page_url: str, href: str) -> str | None:
    try:
        full = urljoin(page_url, href.strip())
    except ValueError:
        return None
    p = urlparse(full)
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return full.split("#")[0]


def crawl_site(
    conn,
    paths: Paths,
    site: SiteConfig,
    *,
    max_pages: int | None = None,
) -> dict:
    """Run one compliant crawl and return a summary. No asset is auto-approved."""
    upsert_site(conn, site.to_dict())
    run_id = create_run(conn, site.slug)
    gate = ComplianceGate(
        conn,
        allowed_domains=site.allowed_domains,
        user_agent=site.user_agent,
        min_delay=site.crawl_delay,
        run_id=run_id,
        site_slug=site.slug,
    )
    fetcher = Fetcher(paths, gate, run_id=run_id, site_slug=site.slug)

    pages_fetched = 0
    candidates_found = 0
    new_candidates = 0
    changed_assets = 0
    discovered: dict[str, tuple[DiscoveredImage, str]] = {}
    visited: set[str] = set()
    queue: deque[dict] = deque(sorted(site.seed_urls, key=lambda x: -float(x.get("priority", 10))))

    try:
        while queue and pages_fetched < (max_pages or site.max_pages):
            item = queue.popleft()
            url = item.get("url") if isinstance(item, dict) else str(item)
            if not url or url in visited:
                continue
            visited.add(url)
            res = fetcher.get(url, accept="text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8")
            if not res or res.status_code != 200:
                continue
            ctype = res.content_type.lower()
            if "json" in ctype and urlparse(res.final_url).path.lower().endswith("manifest.json"):
                try:
                    icons = extract_manifest_icons(json.loads(res.content), res.final_url)
                except (ValueError, TypeError):
                    icons = []
                for ic in icons:
                    if not domain_allowed(ic.image_url, site.allowed_domains):
                        continue
                    ok, why = is_brand_logo(
                        image_url=ic.image_url,
                        discovered_via=ic.discovered_via,
                        context=ic.context,
                        reason=ic.reason,
                        brand_keywords=site.brand_keywords,
                        site_slug=site.slug,
                    )
                    if not ok:
                        continue
                    discovered.setdefault(ic.image_url, (ic, res.final_url))
                pages_fetched += 1
                continue
            if "html" not in ctype:
                continue
            pages_fetched += 1
            html = res.content.decode("utf-8", errors="replace")
            for im in extract_candidates(html, res.final_url):
                if im.discovered_via == "manifest_url":
                    queue.append({"url": im.image_url, "priority": 15})
                    continue
                if not domain_allowed(im.image_url, site.allowed_domains):
                    continue
                if any(p in im.image_url.lower() for p in site.exclude_patterns):
                    continue
                ok, why = is_brand_logo(
                    image_url=im.image_url,
                    discovered_via=im.discovered_via,
                    context=im.context,
                    reason=im.reason,
                    brand_keywords=site.brand_keywords,
                    site_slug=site.slug,
                )
                if not ok:
                    continue
                discovered.setdefault(im.image_url, (im, res.final_url))

            # Follow a small number of official brand/press resource links
            if pages_fetched <= 3:
                soup = BeautifulSoup(html, "lxml")
                for a in soup.find_all("a", href=True):
                    href = _abs(res.final_url, str(a.get("href")))
                    text = (a.get_text(" ", strip=True) + " " + str(a.get("href"))).lower()
                    if (
                        href
                        and href not in visited
                        and domain_allowed(href, site.allowed_domains)
                        and not any(tok in urlparse(href).path.lower() for tok in VEHICLE_PATH_TOKENS)
                        and any(h in text for h in ASSET_PAGE_HINTS)
                    ):
                        queue.append({"url": href, "priority": 20})

        for image_url, (im, source_page) in discovered.items():
            if im.inline_bytes is not None:
                blob, content_type = im.inline_bytes, "image/svg+xml"
            else:
                fetched = fetcher.get(image_url, accept="image/avif,image/webp,image/svg+xml,image/png,image/*;q=0.8,*/*;q=0.5")
                if not fetched or fetched.status_code != 200:
                    continue
                blob, content_type = fetched.content, fetched.content_type
            if not blob or len(blob) > MAX_IMAGE_BYTES:
                continue
            fmt = detect_format(image_url, content_type, blob)
            if fmt == "bin":
                continue
            meta = probe_image(blob, fmt)
            ok, why = is_brand_logo(
                image_url=image_url,
                discovered_via=im.discovered_via,
                context=im.context,
                reason=im.reason,
                fmt=fmt,
                width=meta.get("width"),
                height=meta.get("height"),
                brand_keywords=site.brand_keywords,
                site_slug=site.slug,
            )
            if not ok:
                continue

            sha = hashlib.sha256(blob).hexdigest()
            rel = f"candidates/{site.slug}/{sha}.{fmt}"
            target = paths.data_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_bytes(blob)

            variant = suggest_variant(
                meta,
                image_url=image_url,
                discovered_via=im.discovered_via,
                context=f"{im.context} {im.reason}",
                brand_keywords=site.brand_keywords,
            )
            score = im.score + (12 if fmt == "svg" else 0)
            if meta.get("width") and meta["width"] >= 200:
                score += 4

            existing = find_asset_by_source_url(conn, site.slug, image_url)
            reason = im.reason
            if existing and existing["sha256"] != sha:
                changed_assets += 1
                reason = f"CHANGED: official URL now serves different bytes (asset #{existing['id']})"

            cand = Candidate(
                site_slug=site.slug,
                run_id=run_id,
                source_page=source_page,
                image_url=image_url,
                discovered_via=im.discovered_via,
                local_path=rel.replace("\\", "/"),
                sha256=sha,
                format=fmt,
                width=meta.get("width"),
                height=meta.get("height"),
                byte_size=len(blob),
                dominant_color=meta.get("dominant_color"),
                is_light_on_dark=meta.get("is_light_on_dark"),
                suggested_variant=json.dumps(variant, ensure_ascii=False),
                score=min(score, 100.0),
                reason=reason,
            )
            _, is_new = upsert_candidate(conn, cand)
            candidates_found += 1
            if is_new:
                new_candidates += 1

        summary = {
            "site": site.slug,
            "pages_fetched": pages_fetched,
            "discovered_urls": len(discovered),
            "candidates": candidates_found,
            "new_candidates": new_candidates,
            "changed_assets": changed_assets,
            "robots_cache_hosts": len(gate._robots),
        }
        finish_run(
            conn,
            run_id,
            "completed",
            pages_fetched=pages_fetched,
            candidates_found=candidates_found,
            new_candidates=new_candidates,
            changed_assets=changed_assets,
            robots_allowed=True,
            summary=summary,
        )
        return {"run_id": run_id, **summary}
    except Exception as exc:
        finish_run(conn, run_id, "failed", error=str(exc)[:500], summary={"site": site.slug})
        raise
    finally:
        fetcher.close()
