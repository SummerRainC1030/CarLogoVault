"""Compliance gate: robots.txt, domain allowlist, per-host rate limiting, audit trail.

Nothing leaves the machine without passing this gate. There is no bypass switch.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from protego import Protego

from .db import log_audit
from .models import utcnow


@dataclass
class Decision:
    allowed: bool
    reason: str
    robots_allowed: bool | None = None
    crawl_delay: float | None = None


def domain_allowed(url: str, allowed_domains: list[str]) -> bool:
    """Exact host or subdomain match only; prevents evilnio.com matching nio.com."""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    for domain in allowed_domains:
        d = domain.lower().lstrip(".")
        if host == d or host.endswith("." + d):
            return True
    return False


class ComplianceGate:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        allowed_domains: list[str],
        user_agent: str,
        min_delay: float = 2.0,
        run_id: int | None = None,
        site_slug: str | None = None,
        robots_ttl: float = 3600.0,
    ) -> None:
        self.conn = conn
        self.allowed_domains = [d.lower().lstrip(".") for d in allowed_domains]
        self.user_agent = user_agent
        self.min_delay = max(0.0, float(min_delay))
        self.run_id = run_id
        self.site_slug = site_slug
        self.robots_ttl = robots_ttl
        self._robots: dict[str, tuple[float, Protego | None, float | None]] = {}
        self._next_allowed: dict[str, float] = {}
        self._lock = threading.Lock()

    def _load_robots(self, host: str) -> tuple[Protego | None, float | None]:
        now = time.monotonic()
        cached = self._robots.get(host)
        if cached and now - cached[0] < self.robots_ttl:
            return cached[1], cached[2]

        robots_url = f"https://{host}/robots.txt"
        parser: Protego | None = None
        delay: float | None = None
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True, headers={"User-Agent": self.user_agent}) as client:
                resp = client.get(robots_url)
            self._audit(
                url=robots_url,
                decision="ok" if resp.status_code == 200 else "robots_unavailable",
                status_code=resp.status_code,
                robots_checked=0,
                bytes_received=len(resp.content),
            )
            if resp.status_code == 200:
                parser = Protego.parse(resp.text)
                raw_delay = parser.crawl_delay(self.user_agent)
                if raw_delay is not None:
                    delay = float(raw_delay)
            elif resp.status_code == 404:
                # RFC 9309: 404 means no robots policy, all paths allowed.
                parser = Protego.parse("User-agent: *\nAllow: /\n")
        except Exception as exc:
            self._audit(url=robots_url, decision="robots_error", reason=str(exc)[:200])
            # Fail closed on network/5xx errors: if robots.txt cannot be read, do not crawl.
            parser = None
        self._robots[host] = (now, parser, delay)
        return parser, delay

    def check(self, url: str) -> Decision:
        """Evaluate compliance before any request. Also records the decision."""
        if not urlparse(url).scheme.startswith("http"):
            d = Decision(False, "non_http_url")
            self._audit(url=url, decision="blocked_by_scheme", reason=d.reason)
            return d
        if not domain_allowed(url, self.allowed_domains):
            d = Decision(False, "outside_allowed_domains")
            self._audit(url=url, decision="blocked_by_domain", reason=d.reason)
            return d
        host = urlparse(url).hostname or ""
        parser, robots_delay = self._load_robots(host)
        if parser is None:
            d = Decision(False, "robots_unavailable_fail_closed")
            self._audit(url=url, decision="blocked_by_robots", robots_checked=1, robots_allowed=0, reason=d.reason)
            return d
        allowed = bool(parser.can_fetch(url, self.user_agent))
        effective_delay = max(self.min_delay, robots_delay or 0.0)
        if not allowed:
            d = Decision(False, "disallowed_by_robots", False, effective_delay)
            self._audit(
                url=url,
                decision="blocked_by_robots",
                robots_checked=1,
                robots_allowed=0,
                crawl_delay=effective_delay,
                reason=d.reason,
            )
            return d
        d = Decision(True, "allowed", True, effective_delay)
        self._audit(
            url=url,
            decision="allowed",
            robots_checked=1,
            robots_allowed=1,
            crawl_delay=effective_delay,
        )
        return d

    def wait(self, url: str, delay: float | None = None) -> None:
        """Serialize requests per host and honour the effective crawl delay."""
        host = urlparse(url).hostname or ""
        wait_for = max(self.min_delay, delay or 0.0)
        with self._lock:
            now = time.monotonic()
            target = max(now, self._next_allowed.get(host, 0.0)) + wait_for
            # Do not sleep while holding the lock: reserve the slot first.
            self._next_allowed[host] = target
        sleep_time = target - now
        if sleep_time > 0:
            time.sleep(sleep_time)

    def _audit(
        self,
        *,
        url: str,
        decision: str,
        status_code: int | None = None,
        robots_checked: int = 0,
        robots_allowed: int | None = None,
        crawl_delay: float | None = None,
        reason: str | None = None,
        bytes_received: int | None = None,
    ) -> None:
        log_audit(
            self.conn,
            {
                "run_id": self.run_id,
                "site_slug": self.site_slug,
                "url": url,
                "decision": decision,
                "status_code": status_code,
                "robots_checked": robots_checked,
                "robots_allowed": robots_allowed,
                "crawl_delay": crawl_delay,
                "reason": reason,
                "bytes_received": bytes_received,
                "requested_at": utcnow(),
                "user_agent": self.user_agent,
            },
        )
