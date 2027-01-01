"""Image probing and heuristic variant classification.

Suggestions are stored alongside candidates; the final label is always confirmed by a human.
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

from PIL import Image, ImageOps

HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
CJK = re.compile(r"[\u3400-\u9fff]")
LATIN = re.compile(r"[A-Za-z]{2,}")


def detect_format(url: str, content_type: str = "", blob: bytes | None = None) -> str:
    path = urlparse(url).path.lower()
    for ext in ("svg", "png", "webp", "jpg", "jpeg", "gif", "ico", "avif"):
        if path.endswith("." + ext):
            return "jpg" if ext == "jpeg" else ext
    ct = content_type.lower()
    if "svg" in ct:
        return "svg"
    if "png" in ct:
        return "png"
    if "webp" in ct:
        return "webp"
    if "jpeg" in ct or "jpg" in ct:
        return "jpg"
    if "gif" in ct:
        return "gif"
    if "icon" in ct:
        return "ico"
    if blob:
        if blob.lstrip().startswith((b"<svg", b"<?xml")):
            return "svg"
        try:
            im = Image.open(io.BytesIO(blob))
            return (im.format or "bin").lower()
        except Exception:
            pass
    return "bin"


def _luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = rgb
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


def _saturation(rgb: tuple[int, int, int]) -> float:
    mx, mn = max(rgb), min(rgb)
    return 0.0 if mx == 0 else (mx - mn) / mx


def _hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def _probe_svg(blob: bytes) -> dict:
    out: dict = {"width": None, "height": None, "dominant_color": None, "color_scheme": None, "is_light_on_dark": None}
    try:
        root = ET.fromstring(blob)
    except ET.ParseError:
        return out
    vb = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    if vb:
        nums = [float(x) for x in re.split(r"[\s,]+", vb.strip()) if x]
        if len(nums) == 4 and nums[2] > 0 and nums[3] > 0:
            out["width"], out["height"] = int(nums[2]), int(nums[3])
    for attr in ("width", "height"):
        raw = root.attrib.get(attr, "")
        m = re.match(r"^([\d.]+)", raw)
        if m and not out[attr]:
            out[attr] = int(float(m.group(1)))

    def _rgb(val: str) -> tuple[int, int, int] | None:
        val = val.strip()
        if not HEX_COLOR.match(val):
            return None
        h = val[1:]
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))

    colors: list[tuple[int, int, int]] = []
    for el in root.iter():
        for attr in ("fill", "stroke", "stop-color"):
            rgb = _rgb(el.attrib.get(attr) or "")
            if rgb:
                colors.append(rgb)
        if el.tag.endswith("style") and el.text:
            for m in re.finditer(r"(?:fill|stroke)\s*:\s*(#[0-9a-fA-F]{3,8})", el.text):
                rgb = _rgb(m.group(1))
                if rgb:
                    colors.append(rgb)
    if not colors:
        return out
    # Weighted by occurrence, most frequent color is dominant
    counts: dict[tuple[int, int, int], int] = {}
    for c in colors:
        counts[c] = counts.get(c, 0) + 1
    dom = max(counts, key=counts.get)
    out["dominant_color"] = _hex(dom)
    lum = _luminance(dom)
    out["is_light_on_dark"] = 1 if lum > 0.65 else 0
    sat = max(_saturation(c) for c in counts)
    colorful = [c for c in counts if _saturation(c) >= 0.45 and _luminance(c) < 0.9]
    colorful_share = sum(counts[c] for c in colorful) / sum(counts.values())
    if colorful_share >= 0.15:
        out["color_scheme"] = "color"
    elif sat < 0.18:
        out["color_scheme"] = "white" if lum > 0.85 else ("black" if lum < 0.2 else "monochrome")
    else:
        out["color_scheme"] = "monochrome"
    return out


def _probe_raster(blob: bytes) -> dict:
    out: dict = {
        "width": None, "height": None, "dominant_color": None,
        "color_scheme": None, "is_light_on_dark": None,
        "has_solid_background": 0, "background_color": None,
    }
    try:
        im = Image.open(io.BytesIO(blob))
        out["width"], out["height"] = im.size
        im = ImageOps.exif_transpose(im).convert("RGBA")
    except Exception:
        return out
    small = im.copy()
    small.thumbnail((96, 96))
    data = small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata()
    pixels = [p for p in data if p[3] > 64]
    if not pixels:
        return out
    # Detect a baked-in opaque background (e.g. white-on-black favicons), so
    # the background is never mistaken for the logo's own colour scheme.
    sw, sh = small.size
    corners = [small.getpixel((x, y)) for x, y in ((0, 0), (sw - 1, 0), (0, sh - 1), (sw - 1, sh - 1))]
    bg_rgb = None
    if all(p[3] > 220 for p in corners):
        base = corners[0][:3]
        if all(max(abs(a - b) for a, b in zip(p[:3], base)) < 24 for p in corners[1:]):
            bg_rgb = base
            out["has_solid_background"] = 1
            out["background_color"] = _hex(bg_rgb)
    fg_pixels = [
        p for p in pixels
        if bg_rgb is None or max(abs(a - b) for a, b in zip(p[:3], bg_rgb)) > 45
    ]
    if not fg_pixels:
        # A uniform solid-colour image is the mark itself, not a baked-in background.
        bg_rgb = None
        out["has_solid_background"] = 0
        out["background_color"] = None
        fg_pixels = pixels
    if bg_rgb is not None:
        small = small.copy()
        small.putdata([
            (r, g, b, 0) if max(abs(a - b) for a, b in zip((r, g, b), bg_rgb)) <= 45 else (r, g, b, a)
            for (r, g, b, a) in data
        ])
    opaque = Image.new("RGB", small.size, (255, 255, 255))
    opaque.paste(small.convert("RGB"), mask=small.getchannel("A"))
    quantized = opaque.quantize(colors=6, method=Image.Quantize.MEDIANCUT)
    palette = quantized.getpalette() or []
    q_pixels = list(quantized.get_flattened_data()) if hasattr(quantized, "get_flattened_data") else list(quantized.getdata())
    a_pixels = list(small.getchannel("A").get_flattened_data()) if hasattr(small.getchannel("A"), "get_flattened_data") else list(small.getchannel("A").getdata())
    # Count only foreground pixels so a transparent or baked-in background never dominates.
    hist = [0] * 6
    for idx, alpha in zip(q_pixels, a_pixels):
        if alpha > 64 and idx < 6:
            hist[idx] += 1
    ranked = sorted(
        [(hist[i], i) for i in range(6) if i * 3 + 2 < len(palette)],
        reverse=True,
    )
    dom_rgb = (255, 255, 255)
    if ranked and ranked[0][0] > 0:
        idx = ranked[0][1] * 3
        dom_rgb = tuple(palette[idx:idx + 3])
    out["dominant_color"] = _hex(dom_rgb)
    pixels = fg_pixels
    avg_lum = sum(_luminance(p[:3]) for p in pixels) / len(pixels)
    out["is_light_on_dark"] = 1 if avg_lum > 0.65 else 0
    sats = [_saturation(p[:3]) for p in pixels]
    sat = sum(sats) / len(sats)
    chromatic = sum(1 for s in sats if s > 0.35) / len(sats)
    bright = sum(1 for p in pixels if _luminance(p[:3]) > 0.85) / len(pixels)
    dark = sum(1 for p in pixels if _luminance(p[:3]) < 0.2) / len(pixels)
    # Chromatic check must precede luminance: saturated red/blue logos are
    # often dark in luminance but are brand-colour assets, not black marks.
    if chromatic > 0.5 and sat > 0.3:
        out["color_scheme"] = "color"
    elif bright > 0.75:
        out["color_scheme"] = "white"
    elif dark > 0.75:
        out["color_scheme"] = "black"
    elif sat < 0.15:
        out["color_scheme"] = "monochrome"
    else:
        out["color_scheme"] = "color"
    return out


def probe_image(blob: bytes, fmt: str) -> dict:
    if fmt == "svg":
        return _probe_svg(blob)
    return _probe_raster(blob)


def suggest_variant(
    meta: dict,
    *,
    image_url: str,
    discovered_via: str,
    context: str,
    brand_keywords: list[str] | None = None,
) -> dict:
    """Produce a human-reviewable suggestion, never a final truth."""
    text = " ".join([context, urlparse(image_url).path, image_url]).lower()
    language = "unknown"
    if CJK.search(text):
        language = "zh"
    elif LATIN.search(text):
        language = "en"
    if discovered_via in ("favicon", "apple_touch", "manifest") or any(
        k in text for k in ("icon", "emblem", "symbol", "favicon")
    ):
        language = "neutral" if language == "unknown" else language

    w, h = meta.get("width"), meta.get("height")
    if w and h:
        ratio = w / h
        if ratio >= 1.8:
            orientation = "horizontal"
        elif ratio <= 0.55:
            orientation = "vertical"
        elif 0.8 <= ratio <= 1.25:
            orientation = "square"
        else:
            orientation = "horizontal"
    else:
        orientation = "unknown"

    if discovered_via in ("favicon", "apple_touch", "manifest") or orientation == "square":
        variant_type = "emblem"
    elif "wordmark" in text or "text" in text:
        variant_type = "wordmark"
    elif orientation == "horizontal" and any(k in text for k in ("logo", "brand")):
        variant_type = "lockup"
    else:
        variant_type = "unknown"

    color_scheme = meta.get("color_scheme")
    if any(k in text for k in ("dark", "black", "white", "mono", "inverse", "reversed", "negative")):
        if "white" in text or "inverse" in text or "negative" in text:
            color_scheme = color_scheme or "white"
        elif "black" in text or "dark" in text:
            color_scheme = color_scheme or "black"
        elif "mono" in text:
            color_scheme = color_scheme or "monochrome"

    return {
        "color_scheme": color_scheme or "unknown",
        "has_solid_background": int(meta.get("has_solid_background") or 0),
        "background_color": meta.get("background_color"),
        "language": language,
        "orientation": orientation,
        "variant_type": variant_type,
        "reason": f"via={discovered_via}, size={w}x{h}, scheme={color_scheme}",
    }
