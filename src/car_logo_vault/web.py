"""FastAPI web app: database browser, review wall, and compliant crawl trigger."""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .automotive_guard import NON_AUTOMOTIVE_MESSAGE
from .brand_onboard import onboard_brand
from .catalog import build_brand_catalog, group_by_letter, search_brands
from .config import load_all_sites, load_site_config
from .db import init_db, log_audit
from .crawl import crawl_site
from .db import (
    approve_candidate,
    get_asset,
    get_site,
    get_stats,
    list_assets,
    list_audit,
    list_candidates,
    list_runs,
    list_sites,
    set_candidate_status,
    update_asset,
)
from .models import Paths

MEDIA_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
}


def create_app(paths: Paths | None = None, conn: sqlite3.Connection | None = None) -> FastAPI:
    paths = paths or Paths.discover()
    conn = conn or init_db(paths)
    app = FastAPI(title="CarLogoVault", version="0.1.0", description="Database-first official logo collector")
    templates = Jinja2Templates(directory=str(paths.root / "templates"))
    app.mount("/static", StaticFiles(directory=str(paths.root / "static")), name="static")
    app.state.paths = paths
    app.state.conn = conn
    jobs: dict[str, dict] = {}
    jobs_lock = threading.Lock()

    def ctx(request: Request, **extra: Any) -> dict[str, Any]:
        return {"request": request, "stats": get_stats(conn), **extra}

    def relationship_info(site_slug: str) -> dict | None:
        site = get_site(conn, site_slug)
        parent_slug = (site or {}).get("parent_slug")
        if not parent_slug:
            return None
        parent = get_site(conn, parent_slug)
        parent_name = (parent or {}).get("name") or parent_slug
        brand_name = (site or {}).get("name") or site_slug
        return {
            "parent_slug": parent_slug,
            "parent_name": parent_name,
            "note": f"{brand_name} 是 {parent_name} 旗下子品牌",
        }

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "stats": get_stats(conn)}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, q: str | None = None, brand: str | None = None):
        brands = build_brand_catalog(conn)
        matched = search_brands(brands, q) if q else []
        slugs = {b["slug"] for b in brands}
        initial_slug = (
            brand if brand in slugs
            else (matched[0]["slug"] if matched else (brands[0]["slug"] if brands else None))
        )
        return templates.TemplateResponse(
            request,
            "catalog.html",
            ctx(
                request,
                groups=group_by_letter(brands),
                brands=brands,
                q=q or "",
                initial_slug=initial_slug,
            ),
        )

    @app.get("/brand/{slug}", response_class=HTMLResponse)
    def brand_page(request: Request, slug: str):
        site = get_site(conn, slug)
        if not site:
            raise HTTPException(404, "Brand not found")
        brands = build_brand_catalog(conn)
        brand = next((b for b in brands if b["slug"] == slug), None)
        return templates.TemplateResponse(request, "brand_detail.html", ctx(request, brand=brand, site=site, relationship=relationship_info(slug)))

    @app.post("/brands/add")
    def add_brand(query: str = Form(...), region: str = Form("auto")):
        query = query.strip()
        if not query:
            raise HTTPException(400, "请输入品牌名称或官网 URL")
        job_id = uuid.uuid4().hex[:10]
        with jobs_lock:
            jobs[job_id] = {"id": job_id, "query": query, "region": region, "status": "queued", "message": "正在检索官方站点…"}

        def worker() -> None:
            try:
                with jobs_lock:
                    jobs[job_id]["status"] = "running"
                    jobs[job_id]["message"] = "检索官网 → 合规抓取 → 自动入库中…"
                bg_conn = init_db(paths)
                try:
                    result = onboard_brand(query, paths, bg_conn, region=region)
                finally:
                    bg_conn.close()
                res = result["resolution"]
                with jobs_lock:
                    jobs[job_id]["status"] = "done"
                    hint = "（官网按访问地重定向至中国站，可直接输入国际站 URL）" if res.get("region_redirect") else ""
                    jobs[job_id]["message"] = (
                        f"{result['name']}：汽车品牌 · {res.get('region', 'cn')} 地区 · 来源 {res['source']}，"
                        f"抓取 {result['crawl']['candidates']} 个候选，自动入库 {len(result['auto_approved'])} 个 Logo{hint}"
                    )
                    jobs[job_id]["result"] = result
            except Exception as exc:
                msg = str(exc)[:400]
                if NON_AUTOMOTIVE_MESSAGE in msg:
                    log_audit(
                        conn,
                        {
                            "url": query,
                            "decision": "rejected_non_automotive",
                            "reason": f"检索接入阶段拦截：{msg}",
                        },
                    )
                with jobs_lock:
                    jobs[job_id]["status"] = "error"
                    jobs[job_id]["message"] = msg

        threading.Thread(target=worker, daemon=True).start()
        return JSONResponse({"job_id": job_id, "status": "queued"})

    @app.get("/api/jobs/{job_id}")
    def api_job(job_id: str):
        with jobs_lock:
            job = jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        return job

    @app.get("/api/brands")
    def api_brands():
        return build_brand_catalog(conn)

    @app.post("/assets/{asset_id}/withdraw")
    def withdraw_asset(asset_id: int):
        existing = get_asset(conn, asset_id)
        if not existing:
            raise HTTPException(404, "Asset not found")
        update_asset(conn, asset_id, {"status": "rejected", "notes": "用户撤回自动入库资产"})
        return RedirectResponse(url=f"/?brand={existing['site_slug']}", status_code=303)

    @app.get("/sites", response_class=HTMLResponse)
    def sites_page(request: Request):
        return templates.TemplateResponse(request, "sites.html", ctx(request, sites=list_sites(conn)))

    @app.post("/sites/{slug}/crawl")
    def trigger_crawl(slug: str, max_pages: int | None = Form(None)):
        cfg_path = paths.config_dir / "sites" / f"{slug}.yaml"
        if not cfg_path.exists():
            raise HTTPException(404, f"Site config not found: {slug}")
        cfg = load_site_config(cfg_path)
        try:
            result = crawl_site(conn, paths, cfg, max_pages=max_pages)
        except Exception as exc:
            raise HTTPException(502, f"Crawl failed: {exc}") from exc
        return RedirectResponse(url=f"/review?site={slug}", status_code=303)

    @app.get("/review", response_class=HTMLResponse)
    def review_page(request: Request, site: str | None = None, status: str = "pending"):
        return templates.TemplateResponse(
            request,
            "review.html",
            ctx(
                request,
                sites=list_sites(conn),
                candidates=list_candidates(conn, site_slug=site, status=status or None),
                active_site=site,
                active_status=status,
            ),
        )

    @app.post("/review/{candidate_id}/approve")
    def approve(
        candidate_id: int,
        color_scheme: str = Form(""),
        language: str = Form(""),
        orientation: str = Form(""),
        variant_type: str = Form(""),
        dominant_color: str = Form(""),
        tags: str = Form(""),
        notes: str = Form(""),
    ):
        overrides = {
            "color_scheme": color_scheme or None,
            "language": language or None,
            "orientation": orientation or None,
            "variant_type": variant_type or None,
            "dominant_color": dominant_color or None,
            "tags": [t.strip() for t in tags.split(",") if t.strip()],
            "notes": notes or None,
        }
        try:
            approve_candidate(conn, paths, candidate_id, overrides)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(url="/review", status_code=303)

    @app.post("/review/{candidate_id}/reject")
    def reject(candidate_id: int, reason: str = Form("")):
        set_candidate_status(conn, candidate_id, "rejected", reason or "manual rejection")
        return RedirectResponse(url="/review", status_code=303)

    @app.get("/assets", response_class=HTMLResponse)
    def assets_page(
        request: Request,
        site: str | None = None,
        format: str | None = None,
        color_scheme: str | None = None,
        language: str | None = None,
        orientation: str | None = None,
        q: str | None = None,
    ):
        return templates.TemplateResponse(
            request,
            "assets.html",
            ctx(
                request,
                sites=list_sites(conn),
                assets=list_assets(
                    conn,
                    site_slug=site,
                    format=format,
                    color_scheme=color_scheme,
                    language=language,
                    orientation=orientation,
                    q=q,
                ),
                filters={"site": site, "format": format, "color_scheme": color_scheme,
                         "language": language, "orientation": orientation, "q": q},
            ),
        )

    @app.get("/assets/{asset_id}", response_class=HTMLResponse)
    def asset_detail(request: Request, asset_id: int):
        asset = get_asset(conn, asset_id)
        if not asset:
            raise HTTPException(404, "Asset not found")
        return templates.TemplateResponse(request, "asset_detail.html", ctx(request, asset=asset, relationship=relationship_info(asset["site_slug"])))

    @app.post("/assets/{asset_id}")
    def patch_asset(
        asset_id: int,
        color_scheme: str = Form(""),
        language: str = Form(""),
        orientation: str = Form(""),
        variant_type: str = Form(""),
        tags: str = Form(""),
        notes: str = Form(""),
    ):
        patch = {
            "color_scheme": color_scheme or None,
            "language": language or None,
            "orientation": orientation or None,
            "variant_type": variant_type or None,
            "tags": [t.strip() for t in tags.split(",") if t.strip()],
            "notes": notes or None,
        }
        update_asset(conn, asset_id, {k: v for k, v in patch.items() if v is not None or k == "notes"})
        return RedirectResponse(url=f"/assets/{asset_id}", status_code=303)

    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(request: Request, site: str | None = None):
        return templates.TemplateResponse(
            request, "audit.html", ctx(request, entries=list_audit(conn, site_slug=site, limit=200))
        )

    @app.get("/file/{kind}/{filepath:path}")
    def serve_file(kind: str, filepath: str):
        if kind not in ("candidates", "assets"):
            raise HTTPException(404)
        base = (paths.data_dir / kind).resolve()
        target = (base / filepath).resolve()
        if not str(target).startswith(str(base) + os.sep) or not target.is_file():
            raise HTTPException(404)
        return FileResponse(target, media_type=MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream"))

    # ----------------------------------------------------------------------- #
    # Read-oriented JSON API (database is the primary artifact)
    # ----------------------------------------------------------------------- #

    @app.get("/api/stats")
    def api_stats():
        return get_stats(conn)

    @app.get("/api/sites")
    def api_sites():
        return list_sites(conn)

    @app.get("/api/runs")
    def api_runs(site: str | None = None, limit: int = 50):
        return list_runs(conn, site_slug=site, limit=limit)

    @app.get("/api/candidates")
    def api_candidates(site: str | None = None, status: str | None = "pending", limit: int = 200):
        return list_candidates(conn, site_slug=site, status=status, limit=limit)

    @app.get("/api/assets")
    def api_assets(
        site: str | None = None,
        format: str | None = None,
        color_scheme: str | None = None,
        language: str | None = None,
        orientation: str | None = None,
        q: str | None = None,
        limit: int = 300,
    ):
        return list_assets(
            conn,
            site_slug=site,
            format=format,
            color_scheme=color_scheme,
            language=language,
            orientation=orientation,
            q=q,
            limit=limit,
        )

    @app.get("/api/assets/{asset_id}")
    def api_asset(asset_id: int):
        asset = get_asset(conn, asset_id)
        if not asset:
            raise HTTPException(404, "Asset not found")
        return asset

    @app.get("/api/audit")
    def api_audit(site: str | None = None, limit: int = 200):
        return list_audit(conn, site_slug=site, limit=limit)

    return app
