"""Auto-promote high-confidence brand logo candidates into the asset library.

Every auto-approved asset is flagged so the UI can show it and let the user
withdraw it with a single click. Nothing here bypasses brand_filter or the
compliance gate; those run earlier in the crawl pipeline.
"""

from __future__ import annotations

import sqlite3

from .db import approve_candidate
from .models import Paths

VIA_WEIGHT = {
    "download_link": 30,
    "json_ld": 28,
    "inline_svg": 24,
    "img_tag": 12,
    "favicon": 10,
    "apple_touch": 10,
    "manifest": 10,
    "css_bg": 6,
    "og_image": 2,
}
FMT_WEIGHT = {"svg": 30, "png": 22, "webp": 12, "ico": -18, "gif": -10}


def _confidence(cand: dict) -> float:
    score = float(cand.get("score") or 0)
    score += FMT_WEIGHT.get(cand.get("format") or "", 0)
    score += VIA_WEIGHT.get(cand.get("discovered_via") or "", 0)
    w = cand.get("width") or 0
    h = cand.get("height") or 0
    if w >= 128 and h >= 128:
        score += 8
    if w >= 48 and h >= 48:
        score += 4
    if cand.get("dominant_color") and cand.get("color_scheme") != "unknown":
        score += 2
    return score


def auto_approve_candidates(
    conn: sqlite3.Connection,
    paths: Paths,
    site_slug: str,
    *,
    max_assets: int = 6,
) -> list[dict]:
    """Approve up to max_assets brand-logo candidates for one site."""
    rows = conn.execute(
        "SELECT * FROM candidates WHERE site_slug=? AND status='pending'", (site_slug,)
    ).fetchall()
    ranked = sorted((dict(r) for r in rows), key=_confidence, reverse=True)
    approved: list[dict] = []
    for cand in ranked:
        if len(approved) >= max_assets:
            break
        try:
            res = approve_candidate(
                conn,
                paths,
                cand["id"],
                {"notes": "自动入库（未人工确认），可一键撤回"},
            )
        except (ValueError, OSError):
            continue
        if res["action"] in ("created", "updated"):
            conn.execute("UPDATE assets SET auto_approved=1 WHERE id=?", (res["asset_id"],))
            approved.append({"candidate_id": cand["id"], "asset_id": res["asset_id"], "action": res["action"]})
    conn.commit()
    return approved
