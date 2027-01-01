"""Generic brand-asset candidate extraction.

Strategy adapted from OpenBrand (MIT, tight-studio/OpenBrand) and ported to Python,
extended with JSON-LD, CSS backgrounds and declarative site hints.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag

STRONG_LOGO_HINTS = ("logo", "wordmark", "emblem", "标志", "商标", "徽标", "字标")
WEAK_ICON_HINTS = ("icon", "mark", "symbol", "favicon", "品牌", "brand")
NOISE_PATHS = (
    "/icons/", "/products/", "/models/", "/cars/", "/news/", "/blog/",
    "/cms/", "/test-drive", "/signin", "/avatar", "/social_instagram/",
    "/activity-", "/vehicle/", "/gallery/",
)
CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", re.I)
IMG_EXTS = (".svg", ".png", ".webp", ".jpg", ".jpeg", ".gif", ".ico", ".avif")

# HTML parsers lowercase attribute names; SVG is case-sensitive and must be
# restored before an inline <svg> is written out as a standalone .svg file.
SVG_CAMEL_ATTRS = {
    "viewbox": "viewBox",
    "preserveaspectratio": "preserveAspectRatio",
    "gradientunits": "gradientUnits",
    "gradienttransform": "gradientTransform",
    "patternunits": "patternUnits",
    "patterntransform": "patternTransform",
    "clippathunits": "clipPathUnits",
    "filterunits": "filterUnits",
    "primitiveunits": "primitiveUnits",
    "markerwidth": "markerWidth",
    "markerheight": "markerHeight",
    "markerunits": "markerUnits",
    "refx": "refX",
    "refy": "refY",
    "stddeviation": "stdDeviation",
    "basefrequency": "baseFrequency",
    "numoctaves": "numOctaves",
    "targetx": "targetX",
    "targety": "targetY",
    "attributename": "attributeName",
    "attributetype": "attributeType",
    "calcmode": "calcMode",
    "keytimes": "keyTimes",
    "keysplines": "keySplines",
    "repeatcount": "repeatCount",
    "repeatdur": "repeatDur",
    "pathlength": "pathLength",
}


def normalise_svg_markup(svg: Tag) -> bytes:
    """Serialise an inline <svg> as a valid standalone SVG document."""
    copy = BeautifulSoup(str(svg), "lxml").find("svg")
    if copy is None:
        return b""
    for attr in ("class", "id", "data-testid"):
        copy.attrs.pop(attr, None)
    fixed: dict[str, str] = {}
    for key, val in list(copy.attrs.items()):
        low = key.lower()
        if low in SVG_CAMEL_ATTRS:
            copy.attrs.pop(key, None)
            fixed[SVG_CAMEL_ATTRS[low]] = val
    copy.attrs.update(fixed)
    copy.attrs.setdefault("xmlns", "http://www.w3.org/2000/svg")
    return str(copy).encode("utf-8")


@dataclass
class DiscoveredImage:
    image_url: str
    discovered_via: str
    context: str = ""
    score: float = 0.0
    reason: str = ""
    inline_bytes: bytes | None = None


def _is_absolute_or_relative_image(url: str) -> bool:
    low = url.lower().split("?")[0].split("#")[0]
    return low.startswith("data:image/svg+xml") or low.endswith(IMG_EXTS) or "/image" in low or "logo" in low


def _abs_url(page_url: str, raw: str) -> str | None:
    raw = raw.strip()
    if not raw or raw.startswith(("javascript:", "mailto:", "data:", "blob:", "#")):
        return None
    full = urljoin(page_url, raw)
    parsed = urlparse(full)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return full.split("#")[0]


def _context_of(tag: Tag) -> str:
    parts = [str(tag.get("class") or ""), str(tag.get("id") or ""), str(tag.get("alt") or ""), str(tag.get("title") or "")]
    return " ".join(parts).lower()


def _in_header_or_nav(tag: Tag) -> bool:
    return any(p.name in ("header", "nav") for p in tag.parents if isinstance(p, Tag))


def _has_logo_hint(text: str) -> bool:
    low = text.lower()
    return any(h in low for h in STRONG_LOGO_HINTS)


def _has_weak_hint(text: str) -> bool:
    low = text.lower()
    return any(h in low for h in WEAK_ICON_HINTS)


def _is_noise_path(url: str) -> bool:
    low = urlparse(url).path.lower()
    return any(p in low for p in NOISE_PATHS)


def _srcset_best(srcset: str) -> str | None:
    best_url, best_w = None, -1
    for entry in srcset.split(","):
        bits = entry.strip().split()
        if not bits:
            continue
        w = 0
        for b in bits[1:]:
            m = re.match(r"^(\d+)w$", b)
            if m:
                w = int(m.group(1))
        if w >= best_w:
            best_url, best_w = bits[0], w
    return best_url


def extract_candidates(html: str, page_url: str) -> list[DiscoveredImage]:
    """Return scored candidate images from a single HTML page."""
    soup = BeautifulSoup(html, "lxml")
    found: dict[str, DiscoveredImage] = {}

    def add(img: DiscoveredImage) -> None:
        key = img.image_url or hashlib.sha256(img.inline_bytes or b"").hexdigest()[:16]
        prev = found.get(key)
        if prev is None or img.score > prev.score:
            found[key] = img

    # 1. Link rel: icons, apple-touch-icons, manifest hints
    for link in soup.find_all("link", href=True):
        rel = " ".join(link.get("rel") or []).lower()
        href = str(link.get("href"))
        ctx = _context_of(link)
        if "apple-touch-icon" in rel:
            url = _abs_url(page_url, href)
            if url:
                add(DiscoveredImage(url, "apple_touch", ctx, 48, "apple-touch-icon link"))
        elif "icon" in rel and "mask-icon" not in rel:
            url = _abs_url(page_url, href)
            if url:
                sizes = str(link.get("sizes") or "")
                score = 40 if any(s in sizes for s in ("180", "192", "256", "512")) else 28
                add(DiscoveredImage(url, "favicon", ctx, score, f"icon link sizes={sizes}"))
        elif "manifest" in rel:
            url = _abs_url(page_url, href)
            if url:
                add(DiscoveredImage(url, "manifest_url", ctx, 20, "web app manifest"))

    # 2. Meta tags (og:image, twitter:image)
    for meta in soup.find_all("meta"):
        key = str(meta.get("property") or meta.get("name") or "").lower()
        content = str(meta.get("content") or "")
        if key in ("og:image", "og:image:secure_url", "twitter:image"):
            url = _abs_url(page_url, content)
            if url:
                add(DiscoveredImage(url, "og_image", content.lower(), 18, f"meta {key}"))

    # 3. JSON-LD structured data often carries an explicit official logo URL
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for k, v in node.items():
                    if k.lower() in ("logo", "image") and isinstance(v, str):
                        url = _abs_url(page_url, v)
                        if url:
                            is_logo = k.lower() == "logo"
                            add(DiscoveredImage(
                                url,
                                "json_ld",
                                k.lower(),
                                55 if is_logo else 20,
                                "structured data logo" if is_logo else "structured data image",
                            ))
                    elif isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(node, list):
                stack.extend(node)

    # 4. <img> tags
    for img in soup.find_all("img"):
        ctx = _context_of(img)
        src = str(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "")
        srcset = str(img.get("srcset") or img.get("data-srcset") or "")
        raw = _srcset_best(srcset) or src
        url = _abs_url(page_url, raw)
        if not url:
            continue
        score = 5
        reasons = []
        strong = _has_logo_hint(ctx) or _has_logo_hint(urlparse(url).path)
        weak = _has_weak_hint(ctx) or _has_weak_hint(urlparse(url).path)
        if strong:
            score += 40
            reasons.append("logo hint")
        elif weak:
            score += 6
        if _in_header_or_nav(img):
            score += 20 if strong else 5
            reasons.append("header/nav")
        w = img.get("width")
        h = img.get("height")
        try:
            wi, hi = int(str(w)), int(str(h))
            if wi >= 120 and hi >= 40:
                score += 8
                reasons.append(f"{wi}x{hi}")
            elif wi <= 48 and hi <= 48:
                score -= 10
        except (ValueError, TypeError):
            pass
        if _is_noise_path(url):
            score -= 25
            reasons.append("noise path")
        if score >= 20 or _is_absolute_or_relative_image(url):
            add(DiscoveredImage(url, "img_tag", ctx, max(score, 1), ", ".join(reasons)))

    # 4b. Download links on official brand-asset / press-kit pages
    for a in soup.find_all("a", href=True):
        href = str(a.get("href"))
        url = _abs_url(page_url, href)
        if not url or _is_noise_path(url):
            continue
        link_text = a.get_text(" ", strip=True).lower()
        path = urlparse(url).path.lower()
        is_image_link = path.endswith(IMG_EXTS) or "download" in link_text or "下载" in link_text
        if not is_image_link:
            continue
        strong = _has_logo_hint(link_text) or _has_logo_hint(path) or _has_logo_hint(_context_of(a))
        if not (strong or "download" in link_text or "下载" in link_text):
            continue
        score = 62 if strong else 40
        if path.endswith((".svg", ".png")):
            score += 6
        add(DiscoveredImage(url, "download_link", f"{link_text} {_context_of(a)}", score, "asset download link"))

    # 5. Inline SVG in header/nav or with logo class/id
    for svg in soup.find_all("svg"):
        ctx = _context_of(svg)
        if not (_in_header_or_nav(svg) or _has_logo_hint(ctx)):
            continue
        blob = normalise_svg_markup(svg)
        if len(blob) < 40 or len(blob) > 500_000:
            continue
        digest = hashlib.sha256(blob).hexdigest()[:12]
        strong = _has_logo_hint(ctx)
        score = 55 if strong else 18
        if _in_header_or_nav(svg) and strong:
            score += 10
        add(DiscoveredImage(
            image_url=f"{page_url.split('#')[0]}#inline-svg-{digest}",
            discovered_via="inline_svg",
            context=ctx,
            score=score,
            reason="inline svg",
            inline_bytes=blob,
        ))

    # 6. Inline CSS background-image
    for tag in soup.find_all(style=True):
        style = str(tag.get("style") or "")
        for raw in CSS_URL.findall(style):
            url = _abs_url(page_url, raw)
            if url:
                ctx = _context_of(tag)
                score = 25 if _has_logo_hint(ctx) else 6
                add(DiscoveredImage(url, "css_bg", ctx, score, "inline style background"))
    for style_tag in soup.find_all("style"):
        text = style_tag.string or ""
        if "logo" not in text.lower() and "brand" not in text.lower():
            continue
        for raw in CSS_URL.findall(text):
            url = _abs_url(page_url, raw)
            if url and (_has_logo_hint(raw) or _has_weak_hint(raw)):
                score = 24 if _has_logo_hint(raw) else 14
                add(DiscoveredImage(url, "css_bg", raw.lower(), score, "stylesheet background"))

    return sorted(found.values(), key=lambda x: x.score, reverse=True)


def extract_manifest_icons(data: dict, manifest_url: str) -> list[DiscoveredImage]:
    out = []
    for icon in data.get("icons", []):
        src = icon.get("src")
        if not src:
            continue
        url = _abs_url(manifest_url, str(src))
        if not url:
            continue
        sizes = str(icon.get("sizes") or "")
        score = 42 if any(s in sizes for s in ("192", "256", "512")) else 26
        out.append(DiscoveredImage(url, "manifest", sizes.lower(), score, f"manifest icon sizes={sizes}"))
    return out
