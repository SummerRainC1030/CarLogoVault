"""HTTP fetcher with cache, conditional requests, and redirect re-validation."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .compliance import ComplianceGate, domain_allowed
from .db import log_audit
from .models import Paths, utcnow


@dataclass
class FetchResult:
    url: str
    final_url: str
    status_code: int
    content: bytes
    content_type: str
    headers: dict[str, str]
    from_cache: bool = False


class Fetcher:
    def __init__(
        self,
        paths: Paths,
        gate: ComplianceGate,
        *,
        run_id: int | None = None,
        site_slug: str | None = None,
        cache_ttl: float = 3600.0,
        timeout: float = 15.0,
    ) -> None:
        self.paths = paths
        self.gate = gate
        self.run_id = run_id
        self.site_slug = site_slug
        self.cache_ttl = cache_ttl
        self.timeout = timeout
        self.cache_dir = paths.cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            max_redirects=5,
            headers={"User-Agent": gate.user_agent},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "Fetcher":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _cache_paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / f"{key}.bin", self.cache_dir / f"{key}.json"

    def _read_cache(self, url: str) -> FetchResult | None:
        body, meta = self._cache_paths(url)
        if not body.exists() or not meta.exists():
            return None
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return None
        if time.time() - info.get("cached_at", 0) > self.cache_ttl:
            return None
        return FetchResult(
            url=url,
            final_url=info.get("final_url", url),
            status_code=int(info.get("status_code", 200)),
            content=body.read_bytes(),
            content_type=info.get("content_type", ""),
            headers=info.get("headers", {}),
            from_cache=True,
        )

    def _write_cache(self, url: str, result: FetchResult) -> None:
        body, meta = self._cache_paths(url)
        body.write_bytes(result.content)
        meta.write_text(
            json.dumps(
                {
                    "url": url,
                    "final_url": result.final_url,
                    "status_code": result.status_code,
                    "content_type": result.content_type,
                    "headers": result.headers,
                    "cached_at": time.time(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def get(self, url: str, *, accept: str | None = None) -> FetchResult | None:
        decision = self.gate.check(url)
        if not decision.allowed:
            return None

        cached = self._read_cache(url)
        headers: dict[str, str] = {}
        if accept:
            headers["Accept"] = accept
        if cached:
            etag = cached.headers.get("etag")
            last_mod = cached.headers.get("last-modified")
            if etag:
                headers["If-None-Match"] = etag
            if last_mod:
                headers["If-Modified-Since"] = last_mod
        else:
            etag = last_mod = None

        self.gate.wait(url, decision.crawl_delay)
        try:
            resp = self._client.get(url, headers=headers)
        except Exception as exc:
            log_audit(
                self.gate.conn,
                {
                    "run_id": self.run_id,
                    "site_slug": self.site_slug,
                    "url": url,
                    "decision": "network_error",
                    "reason": str(exc)[:300],
                    "requested_at": utcnow(),
                    "user_agent": self.gate.user_agent,
                },
            )
            return None

        if resp.status_code == 304 and cached:
            self._write_cache(url, cached)
            log_audit(
                self.gate.conn,
                {
                    "run_id": self.run_id,
                    "site_slug": self.site_slug,
                    "url": url,
                    "status_code": 304,
                    "decision": "not_modified",
                    "robots_checked": 1,
                    "robots_allowed": 1,
                    "bytes_received": 0,
                    "requested_at": utcnow(),
                    "user_agent": self.gate.user_agent,
                },
            )
            return cached

        final_url = str(resp.url)
        if not domain_allowed(final_url, self.gate.allowed_domains):
            log_audit(
                self.gate.conn,
                {
                    "run_id": self.run_id,
                    "site_slug": self.site_slug,
                    "url": url,
                    "status_code": resp.status_code,
                    "decision": "blocked_by_redirect",
                    "reason": f"redirected outside allowlist: {final_url}",
                    "requested_at": utcnow(),
                    "user_agent": self.gate.user_agent,
                },
            )
            return None

        result = FetchResult(
            url=url,
            final_url=final_url,
            status_code=resp.status_code,
            content=resp.content,
            content_type=resp.headers.get("content-type", ""),
            headers={k.lower(): v for k, v in resp.headers.items()},
        )
        if resp.status_code == 200:
            self._write_cache(url, result)
        log_audit(
            self.gate.conn,
            {
                "run_id": self.run_id,
                "site_slug": self.site_slug,
                "url": url,
                "status_code": resp.status_code,
                "decision": "ok" if resp.status_code == 200 else "http_error",
                "robots_checked": 1,
                "robots_allowed": 1,
                "bytes_received": len(resp.content),
                "requested_at": utcnow(),
                "user_agent": self.gate.user_agent,
            },
        )
        return result
