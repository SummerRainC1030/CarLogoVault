"""Alphabetical brand catalog built from the asset library."""

from __future__ import annotations

import difflib
import re
import sqlite3
import unicodedata
from collections import defaultdict

from .db import list_assets, list_sites


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "").lower()).strip()


def _initial(brand: dict) -> str:
    for key in ("name_en", "name", "slug"):
        txt = (brand.get(key) or "").strip()
        if not txt:
            continue
        m = re.match(r"^[A-Za-z]", txt)
        if m:
            return m.group(0).upper()
    return "#"


def _cover_score(asset: dict, mode: str = "light") -> float:
    """Score a logo as the catalog thumbnail for a light or dark surface."""
    s = {"svg": 30, "png": 22, "webp": 10, "ico": -20}.get(asset.get("format"), 0)
    vt = asset.get("variant_type")
    if vt == "emblem":
        s += 12
    elif vt == "lockup":
        # Wide lockups shrink to a thin sliver inside the small square thumb.
        s -= 14
    w, h = asset.get("width"), asset.get("height")
    if w and h:
        ratio = w / h
        if 0.65 <= ratio <= 1.55:
            s += 10
        elif ratio >= 2.2 or ratio <= 0.45:
            s -= 22
    if asset.get("has_background"):
        # Baked-in black/white boxes break visual consistency with other brands.
        s -= 30
    if asset.get("color_scheme") in ("color", "white", "black"):
        s += 6
    if (asset.get("width") or 0) >= 120:
        s += 5
    if asset.get("auto_approved"):
        s -= 2
    scheme = asset.get("color_scheme") or ""
    if mode == "dark":
        if scheme in ("white", "light"):
            s += 24
        elif scheme in ("black", "dark"):
            s -= 18
    else:
        if scheme in ("black", "dark", "color"):
            s += 24
        elif scheme in ("white", "light"):
            s -= 18
    return s


def build_brand_catalog(conn: sqlite3.Connection) -> list[dict]:
    """Return one entry per configured brand, sorted alphabetically."""
    sites = list_sites(conn)
    assets = list_assets(conn, limit=5000)
    by_site: dict[str, list[dict]] = defaultdict(list)
    for a in assets:
        by_site[a["site_slug"]].append(a)

    name_by_slug = {s["slug"]: s["name"] for s in sites}
    brands: list[dict] = []
    for site in sites:
        items = by_site.get(site["slug"], [])
        cover_light = max(items, key=lambda a: _cover_score(a, "light")) if items else None
        cover_dark = max(items, key=lambda a: _cover_score(a, "dark")) if items else None
        parent_slug = site.get("parent_slug")
        parent_name = name_by_slug.get(parent_slug) if parent_slug else None
        brands.append({
            "slug": site["slug"],
            "name": site["name"],
            "name_en": site.get("name_en") or site["name"],
            "parent_slug": parent_slug,
            "parent_name": parent_name,
            "relationship_note": f"{site['name']} 是 {parent_name or parent_slug} 旗下子品牌" if parent_slug else None,
            "homepage": site["homepage"],
            "allowed_domains": site.get("allowed_domains", []),
            "asset_count": len(items),
            "auto_count": sum(1 for a in items if a.get("auto_approved")),
            "cover": cover_light,
            "cover_light": cover_light,
            "cover_dark": cover_dark,
            "thumb_light_invert": bool(cover_light and cover_light.get("color_scheme") == "white"),
            "thumb_dark_invert": bool(cover_dark and cover_dark.get("color_scheme") in ("black", "dark")),
            "assets": items,
        })
    brands.sort(key=lambda b: (b["name_en"] or b["name"]).lower())
    return brands


def group_by_letter(brands: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for b in brands:
        groups[_initial(b)].append(b)
    out = [{"letter": c, "brands": groups[c]} for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if groups.get(c)]
    if groups.get("#"):
        out.append({"letter": "#", "brands": groups["#"]})
    return out


def search_brands(brands: list[dict], query: str) -> list[dict]:
    q = _norm(query)
    if not q:
        return brands
    scored: list[tuple[float, dict]] = []
    for b in brands:
        names = [b["name"], b["name_en"], b["slug"]]
        best = 0.0
        for name in names:
            n = _norm(name)
            if q == n:
                best = 1.0
            elif q in n or n in q:
                best = max(best, 0.85)
            else:
                best = max(best, difflib.SequenceMatcher(None, q, n).ratio() * 0.8)
        if best >= 0.5:
            scored.append((best, b))
    scored.sort(key=lambda x: -x[0])
    return [b for _, b in scored]
