"""Resolve a brand name to its official website, then cache the mapping locally.

Resolution order (each stage fails soft and falls through to the next):
  1. Explicit URL supplied by the user
  2. Local brand directory (region-aware fuzzy match across CN/EN names and aliases)
  3. Multiple public lookup channels, chosen by region:
       - Bing (cn.bing.com / www.bing.com with region cc)
       - 360 Search (cn, exposes real target URLs in data-mdurl)
       - Baidu (cn, parses embedded URLs or follows a few redirects)
       - DuckDuckGo HTML (global)
       - Wikidata P856 / official website (structured, language independent)
  4. Direct candidate-domain probing when search channels cannot confirm a site
     (only accepts a root page whose title matches the brand)

Every candidate is scored for official-domain signals and region preference,
then passed through the same strict compliance gate as any manually set site.
No captcha, paywall or access-control mechanism is ever bypassed.
"""

from __future__ import annotations

import difflib
import json
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from .automotive_guard import (
    INDUSTRY_AUTOMOTIVE,
    NON_AUTOMOTIVE_MESSAGE,
    collect_signals,
    brand_relationship_for,
    is_automotive_entry,
    verify_automotive,
)

# Third-party aggregators, encyclopedias, social media and marketplaces are
# never treated as an official brand site.
DEALER_SIGNALS = (
    "shanghai", "beijing", "guangzhou", "shenzhen", "chengdu", "hangzhou",
    "wuhan", "nanjing", "suzhou", "tianjin", "chongqing", "hongkong",
    "dealer", "dealership", "4s", "经销商", "授权", "展厅", "门店", "试驾预约",
)

BLOCKED_DOMAINS = (
    "wikipedia.org", "wikimedia.org", "wikidata.org", "baike.baidu.com",
    "baike.sogou.com", "baidu.com", "bing.com", "google.com", "duckduckgo.com",
    "so.com", "360.cn", "sogou.com", "yahoo.com", "brave.com", "fwol.cn", "hao.360.com",
    "carlogos.org", "cdnlogo.com", "logowik.com", "brandfetch.com", "logo.dev",
    "logohub.", "dezigma.com", "thesvg.com", "worldvectorlogo.com",
    "zhihu.com", "weibo.com", "douyin.com", "bilibili.com", "xiaohongshu.com",
    "youtube.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "linkedin.com", "reddit.com", "tiktok.com", "pinterest.com",
    "amazon.com", "jd.com", "taobao.com", "tmall.com", "autohome.com.cn",
    "dongchedi.com", "pcauto.com.cn", "58.com", "yiche.com", "che168.com",
    "motorsport.com", "forbes.com", "bloomberg.com", "reuters.com",
    "gov.cn", "org.cn", "edu.cn", "crunchbase.com",
)

# Region profiles: search endpoint, language, preferred TLDs, candidate suffixes.
# "auto" infers from the query script (CJK -> cn, Latin -> global).
REGIONS: dict[str, dict] = {
    "cn": {
        "label": "中国大陆",
        "cc": "CN",
        "setlang": "zh-CN",
        "bing_host": "cn.bing.com",
        "query_suffix": "官网",
        "tld_bonus": ("cn",),
        "suffixes": ("com.cn", "cn", "com"),
        "channels": ("bing", "so360", "baidu", "wikidata"),
    },
    "global": {
        "label": "全球",
        "cc": "US",
        "setlang": "en",
        "bing_host": "www.bing.com",
        "query_suffix": "official website",
        "tld_bonus": ("com", "global", "io", "eu"),
        "suffixes": ("com", "global", "cn"),
        "channels": ("bing", "wikidata", "duckduckgo"),
    },
    "us": {
        "label": "美国",
        "cc": "US",
        "setlang": "en",
        "bing_host": "www.bing.com",
        "query_suffix": "official website",
        "tld_bonus": ("com", "us"),
        "suffixes": ("com", "us"),
        "channels": ("bing", "wikidata", "duckduckgo"),
    },
    "eu": {
        "label": "欧洲",
        "cc": "DE",
        "setlang": "en",
        "bing_host": "www.bing.com",
        "query_suffix": "official website",
        "tld_bonus": ("de", "eu", "fr", "it", "com"),
        "suffixes": ("com", "de", "eu"),
        "channels": ("bing", "wikidata", "duckduckgo"),
    },
    "jp": {
        "label": "日本",
        "cc": "JP",
        "setlang": "ja",
        "bing_host": "www.bing.com",
        "query_suffix": "公式サイト",
        "tld_bonus": ("jp", "com"),
        "suffixes": ("co.jp", "jp", "com"),
        "channels": ("bing", "wikidata", "duckduckgo"),
    },
    "kr": {
        "label": "韩国",
        "cc": "KR",
        "setlang": "ko",
        "bing_host": "www.bing.com",
        "query_suffix": "공식 홈페이지",
        "tld_bonus": ("kr", "com"),
        "suffixes": ("co.kr", "kr", "com"),
        "channels": ("bing", "wikidata", "duckduckgo"),
    },
}

SEARCH_TIMEOUT = 6.0

# Initial seed directory for common brands; user discoveries are appended to
# data/brand_directory.json so repeated lookups never hit the network again.
# Entries may optionally carry a "regions" map with per-region homepage and
# allowed_domains; the flat fields remain the fallback.
SEED_DIRECTORY: list[dict] = [
    {"slug": "nio", "name": "蔚来", "name_en": "NIO", "aliases": ["nio", "蔚来"], "homepage": "https://www.nio.cn", "allowed_domains": ["nio.cn", "nio.com", "cdn-public.nio.com"],
     "regions": {"cn": {"homepage": "https://www.nio.cn", "allowed_domains": ["nio.cn", "cdn-public.nio.com"]}, "global": {"homepage": "https://www.nio.com", "allowed_domains": ["nio.com"]}}},
    {"slug": "tesla", "name": "特斯拉", "name_en": "Tesla", "aliases": ["tesla", "特斯拉"], "homepage": "https://www.tesla.cn", "allowed_domains": ["tesla.cn", "tesla.com", "digitalassets.tesla.com"],
     "regions": {"cn": {"homepage": "https://www.tesla.cn", "allowed_domains": ["tesla.cn", "digitalassets.tesla.com"]}, "global": {"homepage": "https://www.tesla.com", "allowed_domains": ["tesla.com", "digitalassets.tesla.com"]}, "eu": {"homepage": "https://www.tesla.com", "allowed_domains": ["tesla.com"]}}},
    {"slug": "xiaomi", "name": "小米汽车", "name_en": "Xiaomi EV", "aliases": ["xiaomi", "小米", "小米汽车", "mi"], "homepage": "https://www.xiaomiev.com", "allowed_domains": ["xiaomiev.com", "s1.xiaomiev.com", "xiaomiauto.com"],
     "regions": {"cn": {"homepage": "https://www.xiaomiev.com", "allowed_domains": ["xiaomiev.com", "s1.xiaomiev.com", "xiaomiauto.com"]}, "global": {"homepage": "https://www.mi.com/global/", "allowed_domains": ["mi.com"]}}},
    {"slug": "byd", "name": "比亚迪", "name_en": "BYD", "aliases": ["byd", "比亚迪"], "homepage": "https://www.byd.com", "allowed_domains": ["byd.com", "bydglobal.com"],
     "regions": {"cn": {"homepage": "https://www.byd.com/cn", "allowed_domains": ["byd.com"]}, "global": {"homepage": "https://www.bydglobal.com", "allowed_domains": ["bydglobal.com", "byd.com"]}}},
    {"slug": "bmw", "name": "宝马", "name_en": "BMW", "aliases": ["bmw", "宝马"], "homepage": "https://www.bmw.com.cn", "allowed_domains": ["bmw.com.cn", "bmwgroup.com", "bmw.com"],
     "regions": {"cn": {"homepage": "https://www.bmw.com.cn", "allowed_domains": ["bmw.com.cn", "bmwgroup.com"]}, "global": {"homepage": "https://www.bmwgroup.com", "allowed_domains": ["bmwgroup.com", "bmw.com"]}}},
    {"slug": "mercedes-benz", "name": "奔驰", "name_en": "Mercedes-Benz", "aliases": ["mercedes", "benz", "奔驰"], "homepage": "https://www.mercedes-benz.com.cn", "allowed_domains": ["mercedes-benz.com.cn", "mercedes-benz.com", "group.mercedes-benz.com", "media.mercedes-benz.com", "mbusa.com"],
     "regions": {"cn": {"homepage": "https://www.mercedes-benz.com.cn", "allowed_domains": ["mercedes-benz.com.cn"]}, "global": {"homepage": "https://group.mercedes-benz.com", "allowed_domains": ["group.mercedes-benz.com", "mercedes-benz.com"]}, "us": {"homepage": "https://www.mbusa.com", "allowed_domains": ["mbusa.com"]}}},
    {"slug": "audi", "name": "奥迪", "name_en": "Audi", "aliases": ["audi", "奥迪"], "homepage": "https://www.audi.cn", "allowed_domains": ["audi.cn", "audi.com"]},
    {"slug": "porsche", "name": "保时捷", "name_en": "Porsche", "aliases": ["porsche", "保时捷"], "homepage": "https://www.porsche.com", "allowed_domains": ["porsche.com", "porsche.cn"]},
    {"slug": "toyota", "name": "丰田", "name_en": "Toyota", "aliases": ["toyota", "丰田"], "homepage": "https://www.toyota.com", "allowed_domains": ["toyota.com", "toyota.com.cn", "global.toyota"],
     "regions": {"cn": {"homepage": "https://www.toyota.com.cn", "allowed_domains": ["toyota.com.cn", "toyota.com"]}, "global": {"homepage": "https://global.toyota", "allowed_domains": ["global.toyota", "toyota.com"]}, "us": {"homepage": "https://www.toyota.com", "allowed_domains": ["toyota.com"]}}},
    {"slug": "volkswagen", "name": "大众", "name_en": "Volkswagen", "aliases": ["volkswagen", "vw", "大众"], "homepage": "https://www.volkswagen.com.cn", "allowed_domains": ["volkswagen.com.cn", "volkswagen.com", "vw.com"]},
    {"slug": "li-auto", "name": "理想汽车", "name_en": "Li Auto", "aliases": ["li auto", "lixiang", "理想", "理想汽车"], "homepage": "https://www.lixiang.com", "allowed_domains": ["lixiang.com", "lixiang.cn"]},
    {"slug": "xpeng", "name": "小鹏汽车", "name_en": "XPeng", "aliases": ["xpeng", "小鹏", "小鹏汽车"], "homepage": "https://www.xiaopeng.com", "allowed_domains": ["xiaopeng.com", "xpeng.com", "xiaopeng.cn"]},
    {"slug": "aito", "name": "问界", "name_en": "AITO", "aliases": ["aito", "问界"], "homepage": "https://www.aitoauto.com", "allowed_domains": ["aitoauto.com", "seres.cn"]},
    {"slug": "volvo", "name": "沃尔沃", "name_en": "Volvo", "aliases": ["volvo", "沃尔沃"], "homepage": "https://www.volvocars.com", "allowed_domains": ["volvocars.com", "volvocars.com.cn", "volvo.com"]},
    {"slug": "ford", "name": "福特", "name_en": "Ford", "aliases": ["ford", "福特"], "homepage": "https://www.ford.com", "allowed_domains": ["ford.com", "ford.com.cn"]},
    {"slug": "honda", "name": "本田", "name_en": "Honda", "aliases": ["honda", "本田"], "homepage": "https://www.honda.com", "allowed_domains": ["honda.com", "honda.com.cn", "global.honda"]},
    {"slug": "hyundai", "name": "现代", "name_en": "Hyundai", "aliases": ["hyundai", "现代"], "homepage": "https://www.hyundai.com", "allowed_domains": ["hyundai.com", "hyundai.com.cn"]},
    {"slug": "nissan", "name": "日产", "name_en": "Nissan", "aliases": ["nissan", "日产"], "homepage": "https://www.nissan-global.com", "allowed_domains": ["nissan-global.com", "nissan.com", "nissan.com.cn"]},
    {"slug": "land-rover", "name": "路虎", "name_en": "Land Rover", "aliases": ["land rover", "路虎"], "homepage": "https://www.landrover.com", "allowed_domains": ["landrover.com", "landrover.com.cn"]},
    {"slug": "jaguar", "name": "捷豹", "name_en": "Jaguar", "aliases": ["jaguar", "捷豹"], "homepage": "https://www.jaguar.com", "allowed_domains": ["jaguar.com", "jaguar.com.cn"]},
    {"slug": "lexus", "name": "雷克萨斯", "name_en": "Lexus", "aliases": ["lexus", "雷克萨斯"], "homepage": "https://www.lexus.com", "allowed_domains": ["lexus.com", "lexus.com.cn"]},
    {"slug": "changan", "name": "长安汽车", "name_en": "CHANGAN", "aliases": ["changan", "长安", "长安汽车", "globalchangan"], "homepage": "https://www.globalchangan.com/", "allowed_domains": ["globalchangan.com", "changan.com.cn"]},
    {"slug": "avatr", "name": "阿维塔", "name_en": "AVATR", "aliases": ["avatr", "阿维塔"], "homepage": "https://www.avatr.com/", "allowed_domains": ["avatr.com"], "parent_slug": "changan"},
]

MULTI_PART_TLDS = ("com.cn", "co.uk", "co.jp", "com.au", "com.br", "co.kr", "com.tw", "com.sg", "co.id")

# TLDs commonly used by official sites; cheap/registration-farm TLDs are
# excluded to avoid lookalike/mirror sites being mistaken for an official domain.
OFFICIAL_TLDS = {
    "com", "cn", "net", "org", "eu", "de", "uk", "jp", "kr", "global", "io",
    "se", "it", "fr", "nl", "no", "ch", "at", "ca", "es", "pt", "pl", "cz",
    "hk", "tw", "sg", "in", "ae", "sa", "my", "th", "id", "au", "br", "mx",
    "us", "co", "fi", "dk", "be", "ie", "za", "tr", "ru", "il", "nz",
}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower().strip()
    return re.sub(r"[\s_\-]+", " ", text)


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _norm(text)).strip("-")
    return slug or "brand"


def _compact(text: str) -> str:
    return re.sub(r"[\s·•\-_]+", "", unicodedata.normalize("NFKC", text or "").lower())


def _slug_from_domain(dom: str) -> str:
    first = dom.split(".")[0]
    slug = _slugify(first)
    return slug if len(slug) >= 3 else "brand"


_GENERIC_TITLE_WORDS = {
    "home", "welcome", "official", "website", "china", "global", "zh", "en",
    "homepage", "officialsite", "com", "cn", "net", "org", "group", "inc",
    "corporation", "site", "www",
}


def _display_name_en(title: str, dom: str) -> str:
    for seg in re.split(r"[|｜\-–—]", title):
        seg = seg.strip()
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 &.\-]{1,40}", seg)
            and not re.search(r"\b(" + "|".join(_GENERIC_TITLE_WORDS) + r")\b", seg, re.I)
        ):
            # Avoid "Nike Nike" when a title repeats the same word twice.
            words = seg.split()
            if len(words) == 2 and words[0].lower() == words[1].lower():
                return words[0][:40]
            return seg[:40]
    words = [w for w in re.findall(r"[A-Za-z]{3,}", title) if w.lower() not in _GENERIC_TITLE_WORDS]
    if words:
        dedup = list(dict.fromkeys(w.lower() for w in words))
        return " ".join(dedup[:2]).title()
    return dom.split(".")[0].capitalize()


def _registrable_domain(host: str) -> str:
    host = host.lower().lstrip(".")
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    tail3 = ".".join(parts[-3:])
    if tail3 in MULTI_PART_TLDS:
        return tail3
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov", "ac"):
        return tail3
    return ".".join(parts[-2:])


def _is_blocked(host: str) -> bool:
    low = host.lower()
    return any(b in low for b in BLOCKED_DOMAINS)


def _is_suspicious_tld(dom: str) -> bool:
    return dom.split(".")[-1] not in OFFICIAL_TLDS


def _load_directory(path: Path) -> list[dict]:
    if not path.exists():
        return [dict(item) for item in SEED_DIRECTORY]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except (ValueError, OSError):
        pass
    return [dict(item) for item in SEED_DIRECTORY]


def _save_directory(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")


def normalise_region(region: str | None, query: str) -> str:
    """Resolve 'auto' or an explicit region key against the query script."""
    key = (region or "auto").lower().strip()
    if key in REGIONS and key != "auto":
        return key
    return "cn" if re.search(r"[\u3400-\u9fff]", query or "") else "global"


def _region_entry(entry: dict, region: str) -> dict:
    """Apply the per-region homepage/domains overlay when available."""
    out = dict(entry)
    regions = entry.get("regions") or {}
    overlay = regions.get(region)
    if isinstance(overlay, dict):
        out.update({k: v for k, v in overlay.items() if v})
    out["region"] = region
    out["available_regions"] = sorted(regions.keys())
    return out


def search_directory(query: str, path: Path, region: str = "cn") -> dict | None:
    """Fuzzy match a brand name against the local directory, honouring region."""
    q = _norm(query)
    if not q:
        return None
    entries = _load_directory(path)
    best, best_score = None, 0.0
    for entry in entries:
        if not is_automotive_entry(entry):
            continue
        names = [entry.get("name", ""), entry.get("name_en", "")] + list(entry.get("aliases") or [])
        for name in names:
            n = _norm(name)
            if not n:
                continue
            if q == n:
                score = 1.0
            elif q in n or n in q:
                score = 0.85 if len(q) >= 2 else 0.4
            else:
                score = difflib.SequenceMatcher(None, q, n).ratio() * 0.8
            if score > best_score:
                best, best_score = entry, score
    return _region_entry(best, region) if best_score >= 0.62 else None


def _client() -> httpx.Client:
    return httpx.Client(
        follow_redirects=True,
        timeout=SEARCH_TIMEOUT,
        headers={"User-Agent": "Mozilla/5.0 (compatible; CarLogoVault/0.1; official brand site lookup)"},
    )


def _fetch_page_evidence(url: str) -> str:
    """Bounded, best-effort read of a candidate homepage for industry checks."""
    if not url or not url.startswith(("http://", "https://")):
        return ""
    try:
        with _client() as client:
            resp = client.get(url, timeout=3.0)
            if resp.status_code >= 400:
                return ""
            soup = BeautifulSoup(resp.text[:120_000], "lxml")
            title = (soup.title or "").get_text(" ", strip=True)
            metas = " ".join(
                str(m.get("content") or "")
                for m in soup.select(
                    'meta[name="description"], meta[property="og:description"], meta[property="og:title"]'
                )
            )
            body = soup.get_text(" ", strip=True)[:2000]
            return " ".join(part for part in (title, metas, body) if part)
    except Exception:
        return ""


def _search_bing(query: str, profile: dict) -> list[dict]:
    cn_query = bool(re.search(r"[\u3400-\u9fff]", query))
    search_q = f"{query} 官网" if cn_query else f"{query} {profile['query_suffix']}"
    url = f"https://{profile['bing_host']}/search"
    with _client() as client:
        resp = client.get(
            url,
            params={"q": search_q, "setlang": profile["setlang"], "cc": profile["cc"]},
        )
        resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    out = []
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a[href]")
        if not a:
            continue
        href = str(a.get("href") or "")
        if href.startswith(("http://", "https://")):
            out.append({"url": href, "title": a.get_text(" ", strip=True)})
    return out[:12]


def _search_so360(query: str) -> list[dict]:
    """360 Search exposes the real destination URL in data-mdurl."""
    with _client() as client:
        resp = client.get("https://www.so.com/s", params={"q": f"{query} 官网"})
        resp.raise_for_status()
    if "captcha" in str(resp.url):
        return []
    soup = BeautifulSoup(resp.text, "lxml")
    out = []
    for a in soup.select("h3 a[data-mdurl], .res-title a[data-mdurl]"):
        href = str(a.get("data-mdurl") or "").strip()
        if href.startswith(("http://", "https://")):
            out.append({"url": href, "title": a.get_text(" ", strip=True)})
    return out[:10]


def _search_baidu(query: str) -> list[dict]:
    """Baidu redirect links; resolve real URLs only for the first few hits."""
    with _client() as client:
        resp = client.get("http://www.baidu.com/s", params={"wd": f"{query} 官网"})
        resp.raise_for_status()
    if len(resp.content) < 10_000:  # anti-bot / interstitial page: do not attempt to bypass
        return []
    soup = BeautifulSoup(resp.text, "lxml")
    raw: list[tuple[str, str]] = []
    for h3 in soup.select("h3"):
        a = h3.select_one("a[href]")
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        real = ""
        click = h3.get("data-click") or a.get("data-click") or ""
        match = re.search(r'"url"\s*:\s*"(https?://[^"]+)"', str(click))
        if match:
            real = match.group(1).replace("\\/", "/")
        elif a.get("mu"):
            real = str(a.get("mu"))
        raw.append((str(a.get("href")), title, real))
    # Resolve up to 4 redirect links to their final destination.
    out: list[dict] = []
    with _client() as client:
        for href, title, real in raw[:8]:
            if not real and "baidu.com/link?" in href:
                try:
                    r = client.head(href, timeout=3.0)
                    real = str(r.url)
                except Exception:
                    try:
                        r = client.get(href, timeout=3.0)
                        real = str(r.url)
                    except Exception:
                        continue
            if real.startswith(("http://", "https://")) and not _is_blocked(urlparse(real).hostname or ""):
                out.append({"url": real, "title": title})
            if len(out) >= 6:
                break
    return out


def _search_duckduckgo(query: str) -> list[dict]:
    with _client() as client:
        resp = client.get("https://html.duckduckgo.com/html/", params={"q": f"{query} official website"})
        resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    out = []
    for a in soup.select("a.result__a[href]"):
        href = str(a.get("href") or "")
        if href.startswith(("http://", "https://")):
            out.append({"url": href, "title": a.get_text(" ", strip=True)})
    return out[:10]


def _search_wikidata(query: str, profile: dict) -> list[dict]:
    """Structured official-website property P856 from Wikidata."""
    langs = ["zh", "en"] if profile["cc"] == "CN" else ["en", "zh"]
    ids: list[str] = []
    with _client() as client:
        for lang in langs:
            try:
                r = client.get(
                    "https://www.wikidata.org/w/api.php",
                    params={"action": "wbsearchentities", "search": query, "language": lang, "format": "json", "limit": 3},
                    timeout=2.0,
                )
                if r.status_code == 200:
                    ids.extend(x["id"] for x in r.json().get("search", []) if x.get("id"))
            except Exception:
                continue
            if ids:
                break
        if not ids:
            return []
        try:
            r = client.get(
                "https://www.wikidata.org/w/api.php",
                params={"action": "wbgetentities", "ids": "|".join(ids[:5]), "props": "claims|labels", "languages": "|".join(langs), "format": "json"},
                timeout=2.0,
            )
            r.raise_for_status()
        except Exception:
            return []
    out = []
    for qid, entity in r.json().get("entities", {}).items():
        claims = entity.get("claims", {}) or {}
        label = (entity.get("labels", {}).get("en") or entity.get("labels", {}).get("zh") or {}).get("value", "")
        for claim in claims.get("P856", []):
            site = ((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value")
            if isinstance(site, str) and site.startswith(("http://", "https://")):
                out.append({"url": site, "title": label or query})
    return out


CHANNELS = {
    "bing": _search_bing,
    "so360": lambda q, p: _search_so360(q),
    "baidu": lambda q, p: _search_baidu(q),
    "duckduckgo": lambda q, p: _search_duckduckgo(q),
    "wikidata": _search_wikidata,
}


def _probe_domain_candidates(query: str, profile: dict) -> list[dict]:
    """Last-resort direct probing of likely official domains."""
    tokens = [t for t in re.findall(r"[a-z0-9]{3,}", _norm(query)) if t not in ("official", "website", "auto", "motors", "汽车", "官网")]
    if not tokens:
        return []
    stem = "".join(tokens[:2])
    candidates = [f"{stem}.{suffix}" for suffix in profile["suffixes"]]
    stems = [tokens[0], stem]
    out = []
    deadline = time.monotonic() + 8.0
    with _client() as client:
        for dom in dict.fromkeys(candidates):
            if time.monotonic() >= deadline:
                break
            for host in (dom, "www." + dom):
                if time.monotonic() >= deadline:
                    break
                try:
                    r = client.get("https://" + host + "/", timeout=2.5)
                    if r.status_code >= 400 or _is_blocked(urlparse(str(r.url)).hostname or ""):
                        continue
                    final_dom = _registrable_domain(urlparse(str(r.url)).hostname or "")
                    if _is_blocked(final_dom) or _is_suspicious_tld(final_dom):
                        continue
                    title = ""
                    try:
                        title = (BeautifulSoup(r.text[:80_000], "lxml").title or "").get_text(" ", strip=True)
                    except Exception:
                        pass
                    # Require a brand-name signal in the page title.
                    if any(t in _compact(title) or t in _compact(final_dom) for t in stems):
                        out.append({"url": str(r.url), "title": title or final_dom, "source": "domain_probe"})
                        break
                except Exception:
                    continue
            if out:  # Candidates are region-ordered; take the first verified hit.
                break
    return out


def _score_results(results: list[dict], query: str, profile: dict) -> list[tuple[float, dict, str, set[str]]]:
    q = _norm(query)
    latin_tokens = [t for t in q.split() if re.match(r"^[a-z0-9]{2,}$", t)]
    cn_query = bool(re.search(r"[\u3400-\u9fff]", q))
    by_domain: dict[str, tuple[float, dict, set[str]]] = {}
    for rank, item in enumerate(results):
        p = urlparse(item["url"])
        host = (p.hostname or "").lower()
        if not host or _is_blocked(host):
            continue
        dom = _registrable_domain(host)
        if _is_suspicious_tld(dom):
            continue
        title = item["title"].lower()
        auto_t, other_t = collect_signals(item["title"])
        if other_t and not auto_t:
            score -= 60  # competing industry signal: never prefer non-automotive hits
        # Navigation/directory sites often print the real official domain in the
        # title ("... 官方网站 -www.astonmartin.com_名站在线"). Use that signal:
        # reward the actual domain, penalise the unrelated landing domain.
        advertised = re.findall(r"\b(?:www\.)?([a-z0-9-]+\.(?:com|cn|com\.cn|global|net))\b", title)
        score = 0.0
        if advertised:
            if dom in advertised:
                score += 60
            elif not any(tok in dom for tok in latin_tokens):
                score -= 40
        if any(tok in dom for tok in latin_tokens):
            score += 45
        title_latin = [t for t in re.findall(r"[a-z]{4,}", title)]
        if any(t in dom for t in title_latin):
            score += 35
        if cn_query and _compact(query) in _compact(title):
            score += 30
        if any(k in title for k in ("官网", "official", "home", "官方", "公式", "공식")):
            score += 25
        if p.path in ("", "/") or len(p.path) < 20:
            score += 12
        if host in (dom, "www." + dom):
            score += 25
        elif any(k in host for k in ("preowned", "used", "careers", "shop", "store", "parts", "service", "login", "support", "blog", "news")):
            score -= 35
        elif any(k in host for k in ("global", "group", "media", "press", "brand", "corporate")):
            score += 8
        else:
            score -= 12
        if any(k in title for k in ("车型", "经销商", "经销商查询", "招聘", "新闻", "论坛", "俱乐部", "报价", "图片", "二手车")):
            score -= 20
        if any(k in dom or k in title for k in DEALER_SIGNALS):
            score -= 45
        # Region preference: boost local ccTLD, mildly discount other regions.
        tld = dom.split(".")[-1]
        if tld in profile["tld_bonus"]:
            score += 25
        elif tld in ("cn", "com.cn") and "cn" not in profile["tld_bonus"]:
            score -= 20
        if "cn" not in profile["tld_bonus"] and re.search(r"[\u3400-\u9fff]", title):
            score -= 15
        if item.get("source") == "wikidata":
            score += 20
        if item.get("source") == "domain_probe":
            score += 10
        score += max(0, 10 - rank)
        prev = by_domain.get(dom)
        sources = (prev[2] if prev else set()) | {item.get("source", "bing")}
        if prev is None or score > prev[0]:
            by_domain[dom] = (score, item, sources)
    scored = []
    for dom, (score, item, sources) in by_domain.items():
        if len(sources) >= 2:
            score += 22 * (len(sources) - 1)  # Cross-channel consensus.
        scored.append((score, item, dom, sources))
    scored.sort(key=lambda x: -x[0])
    return scored


def _attach_relationship(resolved: dict, raw: str, check: dict | None = None) -> dict:
    """Attach parent-brand metadata so detail pages can disclose the relationship."""
    rel = (check or {}).get("relationship") or brand_relationship_for(
        [raw, resolved.get("name"), resolved.get("name_en"), resolved.get("slug")]
    )
    if rel:
        resolved["relationship"] = rel
        resolved["parent_slug"] = rel["parent_slug"]
        resolved["parent_name"] = rel["parent_name"]
    return resolved


def resolve_official_site(query: str, directory_path: Path, region: str = "auto") -> dict:
    """Resolve a brand name or URL into an official-site configuration.

    ``region`` may be ``auto``, ``cn``, ``global``, ``us``, ``eu``, ``jp`` or ``kr``.
    Raises ValueError if no convincing official site can be identified.
    """
    raw = (query or "").strip()
    if not raw:
        raise ValueError("请输入品牌名称或官网 URL")
    effective_region = normalise_region(region, raw)
    profile = REGIONS[effective_region]

    # 1. Explicit URL from the user
    if raw.lower().startswith(("http://", "https://")):
        p = urlparse(raw)
        if not p.hostname or _is_blocked(p.hostname):
            raise ValueError("该 URL 不在允许的官方站点范围内")
        dom = _registrable_domain(p.hostname)
        homepage = f"{p.scheme}://{p.netloc}/"
        check = verify_automotive(
            query=raw,
            resolved={"homepage": homepage, "allowed_domains": [dom]},
            page_text=_fetch_page_evidence(homepage),
        )
        if not check["is_automotive"]:
            raise ValueError(f"{NON_AUTOMOTIVE_MESSAGE}：{raw}（{check['reason']}）")
        return _attach_relationship({
            "name": raw,
            "name_en": p.hostname.replace("www.", "").split(".")[0].upper(),
            "slug": _slugify(dom.split(".")[0]),
            "homepage": homepage,
            "allowed_domains": [dom],
            "industry": INDUSTRY_AUTOMOTIVE,
            "region": effective_region,
            "source": "user_url",
            "evidence": [raw],
            "attempts": {},
            "confidence": 100.0,
        }, raw, check)

    # 2. Local directory fuzzy match (region aware, automotive entries only)
    hit = search_directory(raw, directory_path, effective_region)
    if hit:
        check = verify_automotive(query=raw, resolved=hit)
        if not check["is_automotive"]:
            raise ValueError(f"{NON_AUTOMOTIVE_MESSAGE}：{raw}（{check['reason']}）")
        return _attach_relationship({**hit, "industry": INDUSTRY_AUTOMOTIVE, "source": "directory",
                "evidence": [hit.get("homepage", "")], "attempts": {}, "confidence": 100.0}, raw, check)

    # 3. Multiple public lookup channels, fail-soft with explicit attempt trace
    results: list[dict] = []
    attempts: dict[str, str] = {}
    scored: list[tuple[float, dict, str, set[str]]] = []
    deadline = time.monotonic() + 10.0  # keep lookup responsive when channels stall
    for channel in profile["channels"]:
        if time.monotonic() >= deadline:
            attempts[channel] = "skipped:budget"
            continue
        fn = CHANNELS[channel]
        try:
            found = fn(raw, profile)
            results.extend({**r, "source": channel} for r in found)
            attempts[channel] = "ok" if found else "empty"
        except Exception as exc:
            attempts[channel] = f"error:{type(exc).__name__}"
        scored = _score_results(results, raw, profile)
        # Only stop early on a high-confidence root-domain hit; otherwise keep
        # trying fallback channels so a restricted search engine never stalls us.
        if scored and scored[0][0] >= 130:
            break

    if not scored or scored[0][0] < 20:
        probed = _probe_domain_candidates(raw, profile)
        attempts["domain_probe"] = "ok" if probed else "empty"
        scored = _score_results(
            results + [{**r, "source": "domain_probe"} for r in probed], raw, profile
        )

    if not scored or max(s[0] for s in scored) < 20:
        raise ValueError(
            f"未能从公开检索结果确认「{raw}」的官方站点（已尝试：{', '.join(attempts) or '无'}），请直接输入官网 URL"
        )

    scored.sort(key=lambda x: -x[0])
    q = _norm(raw)
    latin_tokens = [t for t in q.split() if re.match(r"^[a-z0-9]{2,}$", t)]

    def _trusted(entry: tuple[float, dict, str, set[str]]) -> bool:
        _, item, dom, sources = entry
        title_low = item["title"].lower()
        has_dom_match = any(tok in dom for tok in latin_tokens) or any(
            t in dom for t in re.findall(r"[a-z]{4,}", title_low)
        )
        # An official-looking title alone is not enough from a single unknown
        # domain: require cross-channel consensus to avoid lookalike sites.
        has_official_title = any(k in title_low for k in ("官网", "official", "官方", "公式", "공식"))
        # Pure-Chinese official titles (e.g. "极氪官网" on zeekrlife.com) have
        # no Latin token to match the domain, so accept them at high confidence.
        has_cn_brand_official = (
            bool(re.search(r"[\u3400-\u9fff]", q))
            and _compact(raw) in _compact(item["title"])
            and any(k in title_low for k in ("官网", "官方"))
            and entry[0] >= 90
        )
        return has_dom_match or (has_official_title and len(sources) >= 2) or has_cn_brand_official

    trusted = [e for e in scored if _trusted(e)]
    if not trusted:
        raise ValueError(f"「{raw}」的检索结果中未找到可信官网，请直接输入官网 URL")
    best_score, best_item, dom, sources = trusted[0]
    for score, item, item_dom, _ in trusted[1:]:
        if item_dom == dom and best_score - score < 15 and len(urlparse(item["url"]).path) < len(urlparse(best_item["url"]).path):
            best_score, best_item = score, item
            break

    pu = urlparse(best_item["url"])
    resolved = {
        "name": raw,
        "name_en": _display_name_en(best_item["title"], dom),
        "slug": _slug_from_domain(dom),
        "homepage": f"{pu.scheme}://{pu.netloc}/",
        "allowed_domains": [dom],
        "aliases": [raw],
        "industry": INDUSTRY_AUTOMOTIVE,
        "region": effective_region,
        "source": sorted(sources)[0] if len(sources) == 1 else "+".join(sorted(sources)),
        "evidence": list(dict.fromkeys(i["url"] for _, i, _, _ in scored[:3])),
        "attempts": attempts,
        "confidence": round(best_score, 1),
        "region_redirect": "cn" not in profile["tld_bonus"] and dom.split(".")[-1] in ("cn", "com.cn"),
    }
    check = verify_automotive(
        query=raw,
        resolved=resolved,
        page_text=_fetch_page_evidence(resolved["homepage"]),
        search_titles=[i["title"] for _, i, _, _ in trusted[:6]],
    )
    if not check["is_automotive"]:
        raise ValueError(f"{NON_AUTOMOTIVE_MESSAGE}：{raw}（{check['reason']}）")
    resolved["industry_check"] = check
    entries = _load_directory(directory_path)
    for idx, entry in enumerate(entries):
        if entry.get("slug") == resolved["slug"]:
            regions = entry.setdefault("regions", {})
            regions[effective_region] = {
                "homepage": resolved["homepage"],
                "allowed_domains": resolved["allowed_domains"],
            }
            entries[idx] = entry
            break
    else:
        cache = {k: v for k, v in resolved.items() if k not in ("source", "evidence", "confidence", "attempts", "industry_check")}
        cache["regions"] = {effective_region: {"homepage": resolved["homepage"], "allowed_domains": resolved["allowed_domains"]}}
        entries.append(cache)
    _save_directory(directory_path, entries)
    return _attach_relationship(resolved, raw, check)
