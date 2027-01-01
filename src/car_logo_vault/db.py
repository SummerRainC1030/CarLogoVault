"""SQLite persistence layer. The database is the primary product surface."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from .automotive_guard import (
    AUTOMOTIVE_BRANDS,
    INDUSTRY_AUTOMOTIVE,
    NON_AUTOMOTIVE_MESSAGE,
    domain_matches,
    is_automotive_entry,
)
from .brand_filter import is_compliance_badge
from .models import Candidate, Paths, utcnow

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS automotive_brands (
    slug TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_en TEXT,
    aliases TEXT NOT NULL DEFAULT '[]',
    domains TEXT NOT NULL DEFAULT '[]',
    parent_slug TEXT,
    verified_via TEXT NOT NULL,
    evidence TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    name_en TEXT,
    parent_slug TEXT,
    homepage TEXT NOT NULL,
    allowed_domains TEXT NOT NULL,
    seed_urls TEXT NOT NULL,
    config_path TEXT,
    crawl_delay REAL NOT NULL DEFAULT 2.0,
    user_agent TEXT,
    industry TEXT NOT NULL DEFAULT 'automotive' CHECK (industry = 'automotive'),
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_slug TEXT NOT NULL REFERENCES sites(slug),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    pages_fetched INTEGER NOT NULL DEFAULT 0,
    candidates_found INTEGER NOT NULL DEFAULT 0,
    new_candidates INTEGER NOT NULL DEFAULT 0,
    changed_assets INTEGER NOT NULL DEFAULT 0,
    robots_allowed INTEGER,
    error TEXT,
    summary TEXT
);

CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_slug TEXT NOT NULL,
    run_id INTEGER REFERENCES crawl_runs(id),
    source_page TEXT NOT NULL,
    image_url TEXT NOT NULL,
    discovered_via TEXT NOT NULL,
    local_path TEXT,
    sha256 TEXT,
    format TEXT,
    width INTEGER,
    height INTEGER,
    byte_size INTEGER,
    dominant_color TEXT,
    is_light_on_dark INTEGER,
    suggested_variant TEXT,
    score REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    UNIQUE(site_slug, image_url)
);

CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_slug TEXT NOT NULL REFERENCES sites(slug),
    candidate_id INTEGER REFERENCES candidates(id),
    brand TEXT NOT NULL,
    source_page TEXT NOT NULL,
    source_url TEXT NOT NULL,
    local_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    format TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    byte_size INTEGER NOT NULL,
    dominant_color TEXT,
    color_scheme TEXT,
    has_background INTEGER NOT NULL DEFAULT 0,
    language TEXT,
    orientation TEXT,
    variant_type TEXT,
    tags TEXT,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    auto_approved INTEGER NOT NULL DEFAULT 0,
    current_version INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(site_slug, sha256)
);

CREATE TABLE IF NOT EXISTS asset_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id INTEGER NOT NULL REFERENCES assets(id),
    version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    local_path TEXT NOT NULL,
    source_url TEXT NOT NULL,
    byte_size INTEGER,
    recorded_at TEXT NOT NULL,
    UNIQUE(asset_id, version)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    site_slug TEXT,
    url TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'GET',
    status_code INTEGER,
    robots_checked INTEGER NOT NULL DEFAULT 0,
    robots_allowed INTEGER,
    crawl_delay REAL,
    decision TEXT NOT NULL,
    reason TEXT,
    bytes_received INTEGER,
    requested_at TEXT NOT NULL,
    user_agent TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_site ON crawl_runs(site_slug, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_candidates_site_status ON candidates(site_slug, status, score DESC);
CREATE INDEX IF NOT EXISTS idx_candidates_sha ON candidates(sha256);
CREATE INDEX IF NOT EXISTS idx_assets_site ON assets(site_slug, status);
CREATE INDEX IF NOT EXISTS idx_assets_source ON assets(site_slug, source_url);
CREATE INDEX IF NOT EXISTS idx_assets_sha ON assets(sha256);
CREATE INDEX IF NOT EXISTS idx_versions_asset ON asset_versions(asset_id, version DESC);
CREATE INDEX IF NOT EXISTS idx_audit_run ON audit_logs(run_id, requested_at DESC);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(paths: Paths) -> sqlite3.Connection:
    paths.ensure()
    conn = connect(paths.db_path)
    conn.executescript(SCHEMA)
    # Lightweight migration for databases created before auto_approved existed.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)").fetchall()}
    if "auto_approved" not in cols:
        conn.execute("ALTER TABLE assets ADD COLUMN auto_approved INTEGER NOT NULL DEFAULT 0")
    if "has_background" not in cols:
        conn.execute("ALTER TABLE assets ADD COLUMN has_background INTEGER NOT NULL DEFAULT 0")
    site_cols = {r[1] for r in conn.execute("PRAGMA table_info(sites)").fetchall()}
    if "industry" not in site_cols:
        conn.execute(
            "ALTER TABLE sites ADD COLUMN industry TEXT NOT NULL DEFAULT 'automotive' "
            "CHECK (industry = 'automotive')"
        )
    if "parent_slug" not in site_cols:
        conn.execute("ALTER TABLE sites ADD COLUMN parent_slug TEXT")
    brand_cols = {r[1] for r in conn.execute("PRAGMA table_info(automotive_brands)").fetchall()}
    if "parent_slug" not in brand_cols:
        conn.execute("ALTER TABLE automotive_brands ADD COLUMN parent_slug TEXT")

    # Seed the curated automotive registry so existing databases inherit the
    # same allowlist used by retrieval and onboarding.
    now = utcnow()
    for slug, item in AUTOMOTIVE_BRANDS.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO automotive_brands (
                slug, name, name_en, aliases, domains, parent_slug, verified_via, evidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'curated', ?, ?)
            """,
            (
                slug,
                item["name"],
                item["name_en"],
                json.dumps([item["name"], item["name_en"], *item["aliases"]], ensure_ascii=False),
                json.dumps(item["domains"], ensure_ascii=False),
                item.get("parent_slug"),
                "汽车品牌名录",
                now,
            ),
        )
        conn.execute(
            "UPDATE automotive_brands SET parent_slug=COALESCE(parent_slug, ?) WHERE slug=?",
            (item.get("parent_slug"), slug),
        )

    # Any pre-existing site that is not recognised as automotive is disabled
    # and recorded in the audit trail rather than silently retained.
    for row in conn.execute("SELECT * FROM sites WHERE enabled=1").fetchall():
        site = _decode_site(row)
        if not is_automotive_entry(site, trust_industry=False):
            conn.execute("UPDATE sites SET enabled=0, updated_at=? WHERE slug=?", (now, site["slug"]))
            log_audit(
                conn,
                {
                    "site_slug": site["slug"],
                    "url": site["homepage"],
                    "decision": "rejected_non_automotive",
                    "reason": f"迁移时禁用非汽车品牌站点：{site['name']}",
                },
            )
        else:
            conn.execute(
                """
                INSERT OR IGNORE INTO automotive_brands (
                    slug, name, name_en, aliases, domains, verified_via, evidence, created_at
                ) VALUES (?, ?, ?, ?, ?, 'migrated', ?, ?)
                """,
                (
                    site["slug"],
                    site["name"],
                    site.get("name_en"),
                    json.dumps([site["name"], site.get("name_en") or ""], ensure_ascii=False),
                    json.dumps(site["allowed_domains"], ensure_ascii=False),
                    "既有数据库站点复核",
                    now,
                ),
            )
    conn.commit()
    return conn


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


# --------------------------------------------------------------------------- #
# Automotive registry & sites
# --------------------------------------------------------------------------- #

def register_automotive_brand(
    conn: sqlite3.Connection,
    *,
    slug: str,
    name: str,
    name_en: str | None = None,
    aliases: list[str] | None = None,
    domains: list[str] | None = None,
    parent_slug: str | None = None,
    verified_via: str = "site_evidence",
    evidence: str | None = None,
) -> None:
    """Persist a brand only after it passed the automotive industry check."""
    conn.execute(
        """
        INSERT INTO automotive_brands (
            slug, name, name_en, aliases, domains, parent_slug, verified_via, evidence, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(slug) DO UPDATE SET
            name=excluded.name,
            name_en=excluded.name_en,
            aliases=excluded.aliases,
            domains=excluded.domains,
            parent_slug=COALESCE(excluded.parent_slug, automotive_brands.parent_slug),
            verified_via=excluded.verified_via,
            evidence=excluded.evidence
        """,
        (
            slug,
            name,
            name_en,
            json.dumps(aliases or [], ensure_ascii=False),
            json.dumps(domains or [], ensure_ascii=False),
            parent_slug,
            verified_via,
            evidence,
            utcnow(),
        ),
    )
    conn.commit()


def get_automotive_registry(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
    slugs: set[str] = set()
    domains: set[str] = set()
    for row in conn.execute("SELECT slug, domains FROM automotive_brands").fetchall():
        slugs.add(row["slug"])
        try:
            domains.update(json.loads(row["domains"] or "[]"))
        except ValueError:
            pass
    return slugs, domains


def ensure_automotive_site(conn: sqlite3.Connection, site: dict[str, Any]) -> None:
    """Fail closed unless the site is a registered / curated automotive brand."""
    if site.get("industry", INDUSTRY_AUTOMOTIVE) != INDUSTRY_AUTOMOTIVE:
        reason = f"{NON_AUTOMOTIVE_MESSAGE}：{site.get('name') or site.get('slug')}"
        log_audit(conn, {"site_slug": site.get("slug"), "url": site.get("homepage", ""),
                         "decision": "rejected_non_automotive", "reason": reason})
        raise ValueError(reason)
    slugs, domains = get_automotive_registry(conn)
    registered = (
        site.get("slug") in slugs
        or any(domain_matches(d, domains) for d in site.get("allowed_domains", []))
        or is_automotive_entry(site, trust_industry=False)
    )
    if not registered:
        reason = f"{NON_AUTOMOTIVE_MESSAGE}：{site.get('name') or site.get('slug')} 未通过汽车行业校验"
        log_audit(conn, {"site_slug": site.get("slug"), "url": site.get("homepage", ""),
                         "decision": "rejected_non_automotive", "reason": reason})
        raise ValueError(reason)


def _assert_automotive_slug(conn: sqlite3.Connection, slug: str) -> None:
    row = conn.execute("SELECT industry, enabled FROM sites WHERE slug=?", (slug,)).fetchone()
    if not row or row["industry"] != INDUSTRY_AUTOMOTIVE:
        raise ValueError(f"{NON_AUTOMOTIVE_MESSAGE}：{slug}")


def _assert_brand_logo_url(
    conn: sqlite3.Connection, slug: str, image_url: str, context: str = ""
) -> None:
    """Defense in depth: never persist a filing/police/trust badge as a brand logo."""
    if not is_compliance_badge(image_url, context):
        return
    reason = f"非品牌 Logo：合规备案/认证徽标（{image_url}）"
    log_audit(conn, {"site_slug": slug, "url": image_url,
                     "decision": "rejected_non_brand_badge", "reason": reason})
    raise ValueError(reason)


def upsert_site(conn: sqlite3.Connection, site: dict[str, Any]) -> None:
    ensure_automotive_site(conn, site)
    now = utcnow()
    conn.execute(
        """
        INSERT INTO sites (
            slug, name, name_en, parent_slug, homepage, allowed_domains, seed_urls,
            config_path, crawl_delay, user_agent, industry, enabled, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(slug) DO UPDATE SET
            name=excluded.name,
            name_en=excluded.name_en,
            parent_slug=COALESCE(excluded.parent_slug, sites.parent_slug),
            homepage=excluded.homepage,
            allowed_domains=excluded.allowed_domains,
            seed_urls=excluded.seed_urls,
            config_path=excluded.config_path,
            crawl_delay=excluded.crawl_delay,
            user_agent=excluded.user_agent,
            industry=excluded.industry,
            enabled=excluded.enabled,
            updated_at=excluded.updated_at
        """,
        (
            site["slug"],
            site["name"],
            site.get("name_en"),
            site.get("parent_slug"),
            site["homepage"],
            json.dumps(site["allowed_domains"], ensure_ascii=False),
            json.dumps(site.get("seed_urls", []), ensure_ascii=False),
            site.get("config_path"),
            site.get("crawl_delay", 2.0),
            site.get("user_agent"),
            INDUSTRY_AUTOMOTIVE,
            1 if site.get("enabled", True) else 0,
            now,
            now,
        ),
    )
    conn.commit()


def get_site(conn: sqlite3.Connection, slug: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM sites WHERE slug = ?", (slug,)).fetchone()
    return _decode_site(row) if row else None


def list_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM sites ORDER BY slug").fetchall()
    return [_decode_site(r) for r in rows]


def _decode_site(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["allowed_domains"] = json.loads(d["allowed_domains"])
    d["seed_urls"] = json.loads(d["seed_urls"])
    d["enabled"] = bool(d["enabled"])
    return d


# --------------------------------------------------------------------------- #
# Crawl runs & audit
# --------------------------------------------------------------------------- #

def create_run(conn: sqlite3.Connection, site_slug: str) -> int:
    _assert_automotive_slug(conn, site_slug)
    cur = conn.execute(
        "INSERT INTO crawl_runs (site_slug, started_at, status) VALUES (?, ?, 'running')",
        (site_slug, utcnow()),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    *,
    pages_fetched: int = 0,
    candidates_found: int = 0,
    new_candidates: int = 0,
    changed_assets: int = 0,
    robots_allowed: bool | None = None,
    error: str | None = None,
    summary: dict | None = None,
) -> None:
    conn.execute(
        """
        UPDATE crawl_runs SET
            finished_at=?, status=?, pages_fetched=?, candidates_found=?,
            new_candidates=?, changed_assets=?, robots_allowed=?, error=?, summary=?
        WHERE id=?
        """,
        (
            utcnow(),
            status,
            pages_fetched,
            candidates_found,
            new_candidates,
            changed_assets,
            None if robots_allowed is None else int(robots_allowed),
            error,
            json.dumps(summary, ensure_ascii=False) if summary is not None else None,
            run_id,
        ),
    )
    conn.commit()


def list_runs(conn: sqlite3.Connection, site_slug: str | None = None, limit: int = 30) -> list[dict]:
    if site_slug:
        rows = conn.execute(
            "SELECT * FROM crawl_runs WHERE site_slug=? ORDER BY id DESC LIMIT ?",
            (site_slug, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM crawl_runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return rows_to_dicts(rows)


def log_audit(conn: sqlite3.Connection, entry: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (
            run_id, site_slug, url, method, status_code, robots_checked,
            robots_allowed, crawl_delay, decision, reason, bytes_received,
            requested_at, user_agent
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry.get("run_id"),
            entry.get("site_slug"),
            entry["url"],
            entry.get("method", "GET"),
            entry.get("status_code"),
            int(entry.get("robots_checked", False)),
            None if entry.get("robots_allowed") is None else int(entry["robots_allowed"]),
            entry.get("crawl_delay"),
            entry["decision"],
            entry.get("reason"),
            entry.get("bytes_received"),
            entry.get("requested_at") or utcnow(),
            entry.get("user_agent"),
        ),
    )
    conn.commit()


def list_audit(conn: sqlite3.Connection, site_slug: str | None = None, limit: int = 100) -> list[dict]:
    if site_slug:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE site_slug=? ORDER BY id DESC LIMIT ?",
            (site_slug, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return rows_to_dicts(rows)


# --------------------------------------------------------------------------- #
# Candidates
# --------------------------------------------------------------------------- #

def upsert_candidate(conn: sqlite3.Connection, cand: Candidate) -> tuple[int, bool]:
    """Insert or update a discovered candidate. Returns (id, is_new)."""
    _assert_automotive_slug(conn, cand.site_slug)
    _assert_brand_logo_url(conn, cand.site_slug, cand.image_url)
    existing = conn.execute(
        "SELECT id, run_id FROM candidates WHERE site_slug=? AND image_url=?",
        (cand.site_slug, cand.image_url),
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE candidates SET
                run_id=?, discovered_via=?, local_path=?, sha256=?, format=?,
                width=?, height=?, byte_size=?, dominant_color=?, is_light_on_dark=?,
                suggested_variant=?, score=?, reason=?
            WHERE id=?
            """,
            (
                cand.run_id,
                cand.discovered_via,
                cand.local_path,
                cand.sha256,
                cand.format,
                cand.width,
                cand.height,
                cand.byte_size,
                cand.dominant_color,
                cand.is_light_on_dark,
                cand.suggested_variant,
                cand.score,
                cand.reason,
                existing["id"],
            ),
        )
        conn.commit()
        return int(existing["id"]), False

    cur = conn.execute(
        """
        INSERT INTO candidates (
            site_slug, run_id, source_page, image_url, discovered_via,
            local_path, sha256, format, width, height, byte_size,
            dominant_color, is_light_on_dark, suggested_variant, score,
            status, reason, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cand.site_slug,
            cand.run_id,
            cand.source_page,
            cand.image_url,
            cand.discovered_via,
            cand.local_path,
            cand.sha256,
            cand.format,
            cand.width,
            cand.height,
            cand.byte_size,
            cand.dominant_color,
            cand.is_light_on_dark,
            cand.suggested_variant,
            cand.score,
            cand.status,
            cand.reason,
            utcnow(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid), True


def list_candidates(
    conn: sqlite3.Connection,
    site_slug: str | None = None,
    status: str | None = "pending",
    limit: int = 300,
) -> list[dict]:
    clauses, params = [], []
    if site_slug:
        clauses.append("site_slug=?")
        params.append(site_slug)
    if status:
        clauses.append("status=?")
        params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM candidates{where} ORDER BY score DESC, id DESC LIMIT ?", params
    ).fetchall()
    out = rows_to_dicts(rows)
    for d in out:
        d["suggested_variant"] = _maybe_json(d["suggested_variant"])
    return out


def get_candidate(conn: sqlite3.Connection, candidate_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["suggested_variant"] = _maybe_json(d["suggested_variant"])
    return d


def set_candidate_status(
    conn: sqlite3.Connection, candidate_id: int, status: str, reason: str | None = None
) -> None:
    conn.execute(
        "UPDATE candidates SET status=?, reason=?, reviewed_at=? WHERE id=?",
        (status, reason, utcnow(), candidate_id),
    )
    conn.commit()


# --------------------------------------------------------------------------- #
# Assets & versioning
# --------------------------------------------------------------------------- #

def find_asset_by_source_url(conn: sqlite3.Connection, site_slug: str, source_url: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM assets WHERE site_slug=? AND source_url=? AND status='active'",
        (site_slug, source_url),
    ).fetchone()
    return dict(row) if row else None


def find_asset_by_sha(conn: sqlite3.Connection, site_slug: str, sha256: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM assets WHERE site_slug=? AND sha256=?",
        (site_slug, sha256),
    ).fetchone()
    return dict(row) if row else None


def approve_candidate(
    conn: sqlite3.Connection,
    paths: Paths,
    candidate_id: int,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Promote a reviewed candidate into the asset library, tracking versions."""
    cand = get_candidate(conn, candidate_id)
    if not cand:
        raise ValueError(f"Candidate {candidate_id} not found")
    _assert_automotive_slug(conn, cand["site_slug"])
    _assert_brand_logo_url(conn, cand["site_slug"], cand["image_url"], cand.get("reason") or "")
    if not cand["local_path"]:
        raise ValueError("Candidate has no downloaded file")
    src = Path(cand["local_path"])
    if not src.is_absolute():
        src = paths.data_dir / src
    if not src.exists():
        raise ValueError(f"Candidate file missing: {src}")

    import hashlib

    blob = src.read_bytes()
    sha = hashlib.sha256(blob).hexdigest()
    ext = (cand["format"] or src.suffix.lstrip(".") or "bin").lower()
    rel_target = Path("assets") / cand["site_slug"] / f"{sha}.{ext}"
    dst = paths.data_dir / rel_target
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        shutil.copy2(src, dst)

    dup = find_asset_by_sha(conn, cand["site_slug"], sha)
    if dup:
        set_candidate_status(conn, candidate_id, "duplicate", f"Matches asset #{dup['id']}")
        return {"action": "duplicate", "asset_id": dup["id"], "asset": dict(dup)}

    suggested = cand["suggested_variant"] or {}
    ov = overrides or {}
    fields = {
        "color_scheme": ov.get("color_scheme", suggested.get("color_scheme")),
        "language": ov.get("language", suggested.get("language")),
        "orientation": ov.get("orientation", suggested.get("orientation")),
        "variant_type": ov.get("variant_type", suggested.get("variant_type")),
        "dominant_color": ov.get("dominant_color", cand["dominant_color"]),
        "has_background": int(ov.get("has_background", suggested.get("has_solid_background") or 0)),
        "tags": json.dumps(ov.get("tags", []), ensure_ascii=False),
        "notes": ov.get("notes"),
    }
    now = utcnow()
    site = get_site(conn, cand["site_slug"])
    brand = ov.get("brand") or (site["name"] if site else cand["site_slug"])

    existing = find_asset_by_source_url(conn, cand["site_slug"], cand["image_url"])
    if existing:
        # Same official URL now serves different bytes: record a new version.
        version = int(existing["current_version"]) + 1
        conn.execute(
            """
            UPDATE assets SET
                candidate_id=?, brand=?, source_page=?, local_path=?, sha256=?,
                format=?, width=?, height=?, byte_size=?, dominant_color=?,
                color_scheme=?, has_background=?, language=?, orientation=?, variant_type=?,
                tags=?, notes=?, status='active', current_version=?,
                last_seen_at=?, updated_at=?
            WHERE id=?
            """,
            (
                candidate_id,
                brand,
                cand["source_page"],
                str(rel_target).replace("\\", "/"),
                sha,
                cand["format"],
                cand["width"],
                cand["height"],
                len(blob),
                fields["dominant_color"],
                fields["color_scheme"],
                fields["has_background"],
                fields["language"],
                fields["orientation"],
                fields["variant_type"],
                fields["tags"],
                fields["notes"],
                version,
                now,
                now,
                existing["id"],
            ),
        )
        asset_id = existing["id"]
        action = "updated"
    else:
        conn.execute(
            """
            INSERT INTO assets (
                site_slug, candidate_id, brand, source_page, source_url, local_path,
                sha256, format, width, height, byte_size, dominant_color,
                color_scheme, has_background, language, orientation, variant_type, tags, notes,
                status, current_version, first_seen_at, last_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)
            """,
            (
                cand["site_slug"],
                candidate_id,
                brand,
                cand["source_page"],
                cand["image_url"],
                str(rel_target).replace("\\", "/"),
                sha,
                cand["format"],
                cand["width"],
                cand["height"],
                len(blob),
                fields["dominant_color"],
                fields["color_scheme"],
                fields["has_background"],
                fields["language"],
                fields["orientation"],
                fields["variant_type"],
                fields["tags"],
                fields["notes"],
                now,
                now,
                now,
            ),
        )
        asset_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        version = 1
        action = "created"

    conn.execute(
        """
        INSERT OR IGNORE INTO asset_versions (
            asset_id, version, sha256, local_path, source_url, byte_size, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            asset_id,
            version,
            sha,
            str(rel_target).replace("\\", "/"),
            cand["image_url"],
            len(blob),
            now,
        ),
    )
    set_candidate_status(conn, candidate_id, "approved", overrides.get("notes") if overrides else None)
    conn.commit()
    asset = dict(conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone())
    return {"action": action, "asset_id": asset_id, "asset": asset}


def list_assets(
    conn: sqlite3.Connection,
    *,
    site_slug: str | None = None,
    format: str | None = None,
    color_scheme: str | None = None,
    language: str | None = None,
    orientation: str | None = None,
    q: str | None = None,
    status: str = "active",
    limit: int = 300,
) -> list[dict]:
    clauses, params = ["status=?"], [status]
    for col, val in [
        ("site_slug", site_slug),
        ("format", format),
        ("color_scheme", color_scheme),
        ("language", language),
        ("orientation", orientation),
    ]:
        if val:
            clauses.append(f"{col}=?")
            params.append(val)
    if q:
        clauses.append("(brand LIKE ? OR notes LIKE ? OR source_url LIKE ? OR tags LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like, like])
    params.append(limit)
    sql = "SELECT * FROM assets WHERE " + " AND ".join(clauses) + " ORDER BY site_slug, id DESC LIMIT ?"
    return rows_to_dicts(conn.execute(sql, params).fetchall())


def get_asset(conn: sqlite3.Connection, asset_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["versions"] = rows_to_dicts(
        conn.execute(
            "SELECT * FROM asset_versions WHERE asset_id=? ORDER BY version DESC", (asset_id,)
        ).fetchall()
    )
    return d


def update_asset(conn: sqlite3.Connection, asset_id: int, patch: dict[str, Any]) -> dict | None:
    allowed = {"color_scheme", "has_background", "language", "orientation", "variant_type", "dominant_color", "tags", "notes", "status"}
    sets, params = [], []
    for k, v in patch.items():
        if k in allowed:
            if k == "tags" and not isinstance(v, str):
                v = json.dumps(v, ensure_ascii=False)
            sets.append(f"{k}=?")
            params.append(v)
    if not sets:
        return get_asset(conn, asset_id)
    sets.append("updated_at=?")
    params.extend([utcnow(), asset_id])
    conn.execute(f"UPDATE assets SET {', '.join(sets)} WHERE id=?", params)
    conn.commit()
    return get_asset(conn, asset_id)


def get_stats(conn: sqlite3.Connection) -> dict[str, int]:
    def scalar(sql: str) -> int:
        return int(conn.execute(sql).fetchone()[0])

    return {
        "sites": scalar("SELECT COUNT(*) FROM sites"),
        "enabled_sites": scalar("SELECT COUNT(*) FROM sites WHERE enabled=1"),
        "runs": scalar("SELECT COUNT(*) FROM crawl_runs"),
        "pending_candidates": scalar("SELECT COUNT(*) FROM candidates WHERE status='pending'"),
        "approved_candidates": scalar("SELECT COUNT(*) FROM candidates WHERE status='approved'"),
        "assets": scalar("SELECT COUNT(*) FROM assets WHERE status='active'"),
        "versions": scalar("SELECT COUNT(*) FROM asset_versions"),
        "audit_entries": scalar("SELECT COUNT(*) FROM audit_logs"),
        "automotive_brands": scalar("SELECT COUNT(*) FROM automotive_brands"),
        "non_automotive_rejected": scalar(
            "SELECT COUNT(*) FROM audit_logs WHERE decision='rejected_non_automotive'"
        ),
    }


def _maybe_json(value: str | None) -> dict | list | None:
    if not value:
        return None
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return None
