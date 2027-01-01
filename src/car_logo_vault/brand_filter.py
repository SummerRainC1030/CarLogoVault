"""Brand-logo-only gate: reject vehicle photos, model badges and UI artwork.

The vault currently collects *corporate brand logos only*. This module is the
single source of truth for that scope decision and is applied before a
discovered image is stored as a candidate.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

# Path segments that belong to vehicle / editorial / retail content, not brand marks.
VEHICLE_PATH_TOKENS = (
    "/gallery", "/tesla-gallery", "/cars/", "/car-", "/vehicle", "/vehicles/",
    "/models/", "/model-", "/product/", "/products/", "/news/", "/blog/",
    "/wallpaper", "/hero", "/banner", "/city/", "/store/", "/charging",
    "/supercharger", "/test-drive", "/activity-", "/cms/", "/events/",
    "/owners", "/shop/", "/press-room", "/press-release", "/design-studio",
    "/vehicleSlider", "/slider-",
)

# Model / sub-brand tokens: a logo carrying one of these is a model badge,
# not the automaker's corporate brand logo.
MODEL_TOKENS = (
    "cybertruck", "roadster", "model-3", "model-s", "model-x", "model-y",
    "model3", "models", "modelx", "modely",
    "su7", "yu7", "ultra", "et5", "et7", "et9", "es6", "es8", "es9", "ec6", "ec7",
    "nio-power", "nio-service", "nio-app",
    "nio-house", "we-robot", "optimus", "semi", "cybercab",
    "human-x-car", "car-x-home", "icon-screen", "nio-house",
)

# Sub-brands / product lines shown on a parent car maker's official site.
# These are filtered only when crawling the *parent* site, so the sub-brand's
# own official site can still collect its own marks.
SUBBRAND_TOKENS_BY_PARENT: dict[str, tuple[str, ...]] = {
    "changan": ("avatr", "阿维塔", "deepal", "深蓝", "nevo", "启源", "kaicheng", "凯程", "uni"),
    "nio": ("onvo", "乐道", "firefly", "萤火虫"),
}

# Numeric model series shared across Chinese EV makers: ES9, ET7, EC6, SU7, YU7...
MODEL_SERIES_RE = re.compile(r"(?:^|[^a-z0-9])(?:es|et|ec|su|yu)\d(?:$|[^a-z0-9])")

STRONG_BRAND_TOKENS = (
    "logo", "wordmark", "emblem", "标志", "商标", "徽标", "字标",
    "favicon", "apple-touch-icon", "manifest",
)

# Raster photo formats; a corporate logo is normally SVG/PNG/ICO/WebP.
PHOTO_EXTS = (".jpg", ".jpeg")
FAVICON_VIA = ("favicon", "apple_touch", "manifest", "manifest_url")

# Regulatory / certification / trust badges often sit in site footers and use
# "logo" in their filename (e.g. wangan_logo.png = Chinese police filing seal).
# They are never an automaker's brand mark, even when served from the official domain.
COMPLIANCE_BADGE_TOKENS = (
    "wangan", "gongan", "beian", "icp", "jingcha", "police", "cyber-police",
    "net-police", "public-security", "gov-filing", "website-filing",
    "trust-seal", "trusted-site", "trust-logo", "cert-badge", "certification-badge",
    "security-badge", "ssl-badge", "verify-badge", "verified-badge", "credit-badge",
    "cnnic", "kexin", "credential", "compliance-badge", "record-badge",
    "315-badge", "anti-fraud", "business-license",
)
COMPLIANCE_BADGE_ZH = (
    "公安备案", "网安备案", "联网备案", "备案号", "icp备", "网络警察", "网警",
    "国徽", "警徽", "营业执照", "可信网站", "可信认证", "官网认证", "企业认证",
    "工商认证", "安全认证", "实名认证", "增值电信", "经营许可证", "消费者权益",
    "315认证", "备案标志", "备案图标", "公安标志",
)


def _tokens(text: str) -> str:
    # Split camelCase (nioHouse -> nio-house) before normalising.
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", text)
    return text.lower().replace("_", "-").replace(" ", "-")


def is_compliance_badge(image_url: str, context: str = "") -> bool:
    """Detect government filing, police, trust and certification badges."""
    url = _tokens(image_url)
    ctx = _tokens(context)
    for tok in COMPLIANCE_BADGE_TOKENS:
        if re.search(rf"(?:^|[^a-z0-9]){re.escape(tok)}(?:$|[^a-z0-9])", url):
            return True
    low = f"{image_url} {context}".lower()
    return any(tok in low for tok in COMPLIANCE_BADGE_ZH)


def is_brand_logo(
    *,
    image_url: str,
    discovered_via: str,
    context: str = "",
    reason: str = "",
    fmt: str | None = None,
    width: int | None = None,
    height: int | None = None,
    brand_keywords: list[str] | None = None,
    site_slug: str | None = None,
) -> tuple[bool, str]:
    """Return (allowed, reason). Fail closed on ambiguous content."""
    url = _tokens(image_url)
    path = _tokens(urlparse(image_url).path)
    ctx = _tokens(f"{context} {reason}")
    combined = f"{path} {ctx}"

    # 0. Government filing / police / trust badges are out of scope, even on
    #    the official domain and even when the filename contains "logo".
    if is_compliance_badge(image_url, f"{context} {reason}"):
        return False, "compliance/filing/trust badge"

    # 1. Model / sub-brand badges are out of scope even if named "logo".
    if MODEL_SERIES_RE.search(combined):
        return False, "model series badge"
    for tok in MODEL_TOKENS:
        if re.search(rf"(?:^|[^a-z0-9]){re.escape(tok)}(?:$|[^a-z0-9])", combined):
            return False, f"model/sub-brand badge: {tok}"
    for tok in SUBBRAND_TOKENS_BY_PARENT.get(site_slug or "", ()):
        if tok.isascii():
            matched = re.search(rf"(?:^|[^a-z0-9]){re.escape(tok)}(?:$|[^a-z0-9])", combined) is not None
        else:
            matched = tok in combined
        if matched:
            return False, f"sub-brand of {site_slug}: {tok}"

    # 2. Vehicle / gallery / editorial paths are out of scope.
    for tok in VEHICLE_PATH_TOKENS:
        if tok in path:
            return False, f"non-brand path: {tok}"

    # 3. Site favicons / apple-touch / manifest icons are brand marks.
    if discovered_via in FAVICON_VIA:
        return True, "site icon"

    # 4. JPEG photos are excluded unless they are tiny favicon-sized marks.
    if fmt is None and path.endswith(PHOTO_EXTS):
        fmt = "jpg"
    if fmt in ("jpg", "jpeg"):
        if width and height and max(width, height) <= 96:
            return True, "small raster icon"
        return False, "raster photo (jpg) is not a brand logo asset"

    # 5. Strong brand-mark signal in URL path or tag context.
    strong_in_path = any(t in path for t in STRONG_BRAND_TOKENS)
    strong_in_ctx = any(t in ctx for t in STRONG_BRAND_TOKENS)
    if strong_in_path or strong_in_ctx:
        # Reject wide photographic JPEGs even when the filename mentions "logo".
        if fmt in ("jpg", "jpeg") and width and height and width >= 600 and 1.15 <= width / height <= 2.2:
            return False, "photo-like aspect ratio"
        if discovered_via == "download_link" or strong_in_path or fmt == "svg":
            return True, "brand mark signal"
        # Context-only hint on a random <img> still needs brand keyword or header.
        if brand_keywords and any(k in combined for k in brand_keywords):
            return True, "brand keyword + logo hint"

    # 6. Inline SVG in header/nav carrying a strong brand signal.
    if discovered_via == "inline_svg" and strong_in_ctx:
        return True, "inline brand svg"

    # 7. JSON-LD explicit "logo" field.
    if discovered_via == "json_ld" and "logo" in ctx:
        return True, "structured data logo"

    return False, "no brand logo signal"
