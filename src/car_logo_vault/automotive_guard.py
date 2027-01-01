"""Automotive-only industry guard for retrieval and database writes.

CarLogoVault deliberately collects *car maker brand logos only*. This module is
the single source of truth for that scope decision:

  * A curated automotive brand registry (names, aliases, official domains) gives
    deterministic acceptance for known car makers.
  * Content/domain signals classify unknown brands with fail-closed semantics:
    an unfamiliar brand is only accepted when the official site or search
    evidence actually talks about cars/vehicles and shows no competing industry
    signals.
  * The database stores verified brands in ``automotive_brands`` and constrains
    ``sites.industry`` to ``automotive``, so no non-automotive site can be
    persisted through the normal write path.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlparse

INDUSTRY_AUTOMOTIVE = "automotive"
NON_AUTOMOTIVE_MESSAGE = "仅收录汽车品牌 Logo，非汽车品牌禁止入库"

# Parent-brand relationships for sub-brands. Sub-brands ARE collected as their
# own brand entries, but their detail pages must disclose the parent brand;
# when crawling the parent's official site, sub-brand marks are excluded so
# they do not pollute the parent's asset set.
SUBBRAND_TO_PARENT: dict[str, dict] = {
    "阿维塔": {"parent": "长安汽车", "parent_slug": "changan", "aliases": ["avatr", "阿维塔"]},
    "深蓝": {"parent": "长安汽车", "parent_slug": "changan", "aliases": ["deepal", "深蓝", "深蓝汽车"]},
    "启源": {"parent": "长安汽车", "parent_slug": "changan", "aliases": ["nevo", "启源"]},
    "凯程": {"parent": "长安汽车", "parent_slug": "changan", "aliases": ["kaicheng", "凯程"]},
    "uni": {"parent": "长安汽车", "parent_slug": "changan", "aliases": ["uni"]},
    "乐道": {"parent": "蔚来", "parent_slug": "nio", "aliases": ["onvo", "乐道"]},
    "萤火虫": {"parent": "蔚来", "parent_slug": "nio", "aliases": ["firefly", "萤火虫"]},
}

# Curated automotive brand registry. Aliases are matched exactly after
# normalisation (never as loose substrings) to avoid homonym collisions.
AUTOMOTIVE_BRANDS: dict[str, dict] = {
    "nio": {"name": "蔚来", "name_en": "NIO", "aliases": ["nio", "蔚来"], "domains": ["nio.com", "nio.cn", "cdn-public.nio.com"]},
    "tesla": {"name": "特斯拉", "name_en": "Tesla", "aliases": ["tesla", "特斯拉"], "domains": ["tesla.com", "tesla.cn", "digitalassets.tesla.com"]},
    "xiaomi": {"name": "小米汽车", "name_en": "Xiaomi EV", "aliases": ["xiaomi", "小米", "小米汽车", "mi", "xiaomi ev"], "domains": ["xiaomiev.com", "xiaomiauto.com", "s1.xiaomiev.com"]},
    "byd": {"name": "比亚迪", "name_en": "BYD", "aliases": ["byd", "比亚迪"], "domains": ["byd.com", "bydglobal.com", "bydauto.com.cn"]},
    "bmw": {"name": "宝马", "name_en": "BMW", "aliases": ["bmw", "宝马"], "domains": ["bmw.com", "bmw.com.cn", "bmwgroup.com"]},
    "mercedes-benz": {"name": "奔驰", "name_en": "Mercedes-Benz", "aliases": ["mercedes", "benz", "mercedes-benz", "奔驰"], "domains": ["mercedes-benz.com", "mercedes-benz.com.cn", "group.mercedes-benz.com", "media.mercedes-benz.com", "mbusa.com"]},
    "audi": {"name": "奥迪", "name_en": "Audi", "aliases": ["audi", "奥迪"], "domains": ["audi.com", "audi.cn"]},
    "porsche": {"name": "保时捷", "name_en": "Porsche", "aliases": ["porsche", "保时捷"], "domains": ["porsche.com", "porsche.cn"]},
    "toyota": {"name": "丰田", "name_en": "Toyota", "aliases": ["toyota", "丰田"], "domains": ["toyota.com", "toyota.com.cn", "global.toyota"]},
    "volkswagen": {"name": "大众", "name_en": "Volkswagen", "aliases": ["volkswagen", "vw", "大众"], "domains": ["volkswagen.com", "volkswagen.com.cn", "vw.com"]},
    "li-auto": {"name": "理想汽车", "name_en": "Li Auto", "aliases": ["li auto", "lixiang", "理想", "理想汽车"], "domains": ["lixiang.com", "lixiang.cn"]},
    "xpeng": {"name": "小鹏汽车", "name_en": "XPeng", "aliases": ["xpeng", "xiaopeng", "小鹏", "小鹏汽车"], "domains": ["xpeng.com", "xiaopeng.com", "xiaopeng.cn"]},
    "aito": {"name": "问界", "name_en": "AITO", "aliases": ["aito", "问界"], "domains": ["aitoauto.com", "seres.cn"]},
    "volvo": {"name": "沃尔沃", "name_en": "Volvo", "aliases": ["volvo", "沃尔沃"], "domains": ["volvocars.com", "volvocars.com.cn", "volvo.com"]},
    "ford": {"name": "福特", "name_en": "Ford", "aliases": ["ford", "福特"], "domains": ["ford.com", "ford.com.cn"]},
    "honda": {"name": "本田", "name_en": "Honda", "aliases": ["honda", "本田"], "domains": ["honda.com", "honda.com.cn", "global.honda"]},
    "hyundai": {"name": "现代", "name_en": "Hyundai", "aliases": ["hyundai", "现代"], "domains": ["hyundai.com", "hyundai.com.cn"]},
    "nissan": {"name": "日产", "name_en": "Nissan", "aliases": ["nissan", "日产"], "domains": ["nissan.com", "nissan-global.com", "nissan.com.cn"]},
    "land-rover": {"name": "路虎", "name_en": "Land Rover", "aliases": ["land rover", "路虎"], "domains": ["landrover.com", "landrover.com.cn"]},
    "jaguar": {"name": "捷豹", "name_en": "Jaguar", "aliases": ["jaguar", "捷豹"], "domains": ["jaguar.com", "jaguar.com.cn"]},
    "lexus": {"name": "雷克萨斯", "name_en": "Lexus", "aliases": ["lexus", "雷克萨斯"], "domains": ["lexus.com", "lexus.com.cn"]},
    "lucid": {"name": "Lucid", "name_en": "Lucid Motors", "aliases": ["lucid", "lucid motors"], "domains": ["lucidmotors.com"]},
    "astonmartin": {"name": "阿斯顿马丁", "name_en": "Aston Martin", "aliases": ["aston martin", "阿斯顿马丁"], "domains": ["astonmartin.com"]},
    "polestar": {"name": "Polestar", "name_en": "Polestar", "aliases": ["polestar", "极星"], "domains": ["polestar.com"]},
    "zeekrlife": {"name": "极氪", "name_en": "Zeekr", "aliases": ["zeekr", "极氪"], "domains": ["zeekrlife.com", "zeekr.com", "zeekrgroup.com"]},
    "zeekr": {"name": "极氪", "name_en": "Zeekr", "aliases": ["zeekr", "极氪"], "domains": ["zeekrlife.com", "zeekr.com", "zeekrgroup.com"]},
    "changan": {"name": "长安汽车", "name_en": "Changan", "aliases": ["changan", "长安", "长安汽车", "globalchangan"], "domains": ["globalchangan.com", "changan.com.cn"]},
    "avatr": {"name": "阿维塔", "name_en": "AVATR", "aliases": ["avatr", "阿维塔"], "domains": ["avatr.com", "static.avatr.com"], "parent_slug": "changan"},
    "leapmotor": {"name": "零跑汽车", "name_en": "Leapmotor", "aliases": ["leapmotor", "零跑", "零跑汽车"], "domains": ["leapmotor.com"]},
    "voyah": {"name": "岚图汽车", "name_en": "Voyah", "aliases": ["voyah", "岚图", "岚图汽车"], "domains": ["voyah.com", "voyah.com.cn"]},
    "im-motors": {"name": "智己汽车", "name_en": "IM Motors", "aliases": ["im motors", "智己", "智己汽车"], "domains": ["immotors.com"]},
    "geely": {"name": "吉利汽车", "name_en": "Geely", "aliases": ["geely", "吉利", "吉利汽车"], "domains": ["geely.com", "geelyauto.com.cn"]},
    "chery": {"name": "奇瑞汽车", "name_en": "Chery", "aliases": ["chery", "奇瑞", "奇瑞汽车"], "domains": ["chery.com", "chery.cn"]},
    "great-wall": {"name": "长城汽车", "name_en": "Great Wall Motors", "aliases": ["great wall", "great wall motors", "gwm", "长城汽车"], "domains": ["gwm.com.cn", "greatwallmotor.com"]},
    "haval": {"name": "哈弗", "name_en": "Haval", "aliases": ["haval", "哈弗"], "domains": ["haval.com.cn"]},
    "aion": {"name": "埃安", "name_en": "AION", "aliases": ["aion", "埃安"], "domains": ["aion.com.cn"]},
    "hongqi": {"name": "红旗", "name_en": "Hongqi", "aliases": ["hongqi", "红旗"], "domains": ["hongqi.com.cn"]},
    "lynk-co": {"name": "领克", "name_en": "Lynk & Co", "aliases": ["lynk & co", "领克"], "domains": ["lynkco.com"]},
    "arcfox": {"name": "极狐", "name_en": "Arcfox", "aliases": ["arcfox", "极狐"], "domains": ["arcfox.com.cn"]},
    "denza": {"name": "腾势", "name_en": "Denza", "aliases": ["denza", "腾势"], "domains": ["denza.com"]},
    "wuling": {"name": "五菱", "name_en": "Wuling", "aliases": ["wuling", "五菱"], "domains": ["wuling.com.cn"]},
    "mg": {"name": "名爵", "name_en": "MG", "aliases": ["mg motor", "名爵"], "domains": ["mgmotor.com", "mgmotor.com.cn"]},
    "rivian": {"name": "Rivian", "name_en": "Rivian", "aliases": ["rivian"], "domains": ["rivian.com"]},
    "chevrolet": {"name": "雪佛兰", "name_en": "Chevrolet", "aliases": ["chevrolet", "雪佛兰"], "domains": ["chevrolet.com", "chevrolet.com.cn"]},
    "cadillac": {"name": "凯迪拉克", "name_en": "Cadillac", "aliases": ["cadillac", "凯迪拉克"], "domains": ["cadillac.com", "cadillac.com.cn"]},
    "buick": {"name": "别克", "name_en": "Buick", "aliases": ["buick", "别克"], "domains": ["buick.com", "buick.com.cn"]},
    "lincoln": {"name": "林肯", "name_en": "Lincoln", "aliases": ["lincoln", "林肯"], "domains": ["lincoln.com", "lincoln.com.cn"]},
    "jeep": {"name": "Jeep", "name_en": "Jeep", "aliases": ["jeep", "吉普"], "domains": ["jeep.com", "jeep.com.cn"]},
    "kia": {"name": "起亚", "name_en": "Kia", "aliases": ["kia", "起亚"], "domains": ["kia.com", "kia.com.cn"]},
    "acura": {"name": "讴歌", "name_en": "Acura", "aliases": ["acura", "讴歌"], "domains": ["acura.com"]},
    "infiniti": {"name": "英菲尼迪", "name_en": "Infiniti", "aliases": ["infiniti", "英菲尼迪"], "domains": ["infiniti.com", "infiniti.com.cn"]},
    "mazda": {"name": "马自达", "name_en": "Mazda", "aliases": ["mazda", "马自达"], "domains": ["mazda.com", "mazda.com.cn"]},
    "subaru": {"name": "斯巴鲁", "name_en": "Subaru", "aliases": ["subaru", "斯巴鲁"], "domains": ["subaru.com", "subaru.com.cn"]},
    "mitsubishi": {"name": "三菱", "name_en": "Mitsubishi Motors", "aliases": ["mitsubishi motors", "三菱汽车"], "domains": ["mitsubishi-motors.com"]},
    "suzuki": {"name": "铃木", "name_en": "Suzuki", "aliases": ["suzuki", "铃木"], "domains": ["suzuki.com", "globalsuzuki.com"]},
    "bentley": {"name": "宾利", "name_en": "Bentley", "aliases": ["bentley", "宾利"], "domains": ["bentleymotors.com"]},
    "rolls-royce": {"name": "劳斯莱斯", "name_en": "Rolls-Royce", "aliases": ["rolls-royce", "劳斯莱斯"], "domains": ["rolls-roycemotorcars.com"]},
    "ferrari": {"name": "法拉利", "name_en": "Ferrari", "aliases": ["ferrari", "法拉利"], "domains": ["ferrari.com"]},
    "lamborghini": {"name": "兰博基尼", "name_en": "Lamborghini", "aliases": ["lamborghini", "兰博基尼"], "domains": ["lamborghini.com"]},
    "maserati": {"name": "玛莎拉蒂", "name_en": "Maserati", "aliases": ["maserati", "玛莎拉蒂"], "domains": ["maserati.com"]},
    "mclaren": {"name": "迈凯伦", "name_en": "McLaren", "aliases": ["mclaren", "迈凯伦"], "domains": ["mclaren.com", "cars.mclaren.com"]},
    "lotus": {"name": "路特斯", "name_en": "Lotus", "aliases": ["lotus cars", "路特斯"], "domains": ["lotuscars.com"]},
    "renault": {"name": "雷诺", "name_en": "Renault", "aliases": ["renault", "雷诺"], "domains": ["renault.com", "renaultgroup.com"]},
    "peugeot": {"name": "标致", "name_en": "Peugeot", "aliases": ["peugeot", "标致"], "domains": ["peugeot.com"]},
    "citroen": {"name": "雪铁龙", "name_en": "Citroen", "aliases": ["citroen", "雪铁龙"], "domains": ["citroen.com"]},
    "fiat": {"name": "菲亚特", "name_en": "FIAT", "aliases": ["fiat", "菲亚特"], "domains": ["fiat.com"]},
    "alfa-romeo": {"name": "阿尔法罗密欧", "name_en": "Alfa Romeo", "aliases": ["alfa romeo", "阿尔法罗密欧"], "domains": ["alfaromeo.com"]},
    "skoda": {"name": "斯柯达", "name_en": "Skoda", "aliases": ["skoda", "斯柯达"], "domains": ["skoda-auto.com"]},
    "cupra": {"name": "Cupra", "name_en": "CUPRA", "aliases": ["cupra"], "domains": ["cupraofficial.com"]},
    "mini": {"name": "MINI", "name_en": "MINI", "aliases": ["mini", "mini cooper"], "domains": ["mini.com"]},
    "vinfast": {"name": "VinFast", "name_en": "VinFast", "aliases": ["vinfast"], "domains": ["vinfast.com", "vinfast.com.vn"]},
    "togg": {"name": "Togg", "name_en": "Togg", "aliases": ["togg"], "domains": ["togg.com.tr"]},
}

AUTO_EN_RE = re.compile(
    r"\b(?:automobile|automobiles|automotive|automaker|automakers|carmaker|carmakers|"
    r"car|cars|vehicle|vehicles|suv|suvs|sedan|sedans|coupe|hatchback|convertible|"
    r"pickup|pickups|truck|trucks|van|vans|electric vehicle|electric vehicles|"
    r"ev|evs|hybrid|test drive|dealership|motors|motor company|motorcars|"
    r"auto group|motor vehicle|motor vehicles|car maker|car manufacturing)\b",
    re.I,
)
AUTO_CN_TERMS = (
    "汽车", "车企", "整车", "新能源汽车", "新能源车", "电动车", "电动汽车",
    "智能电动", "车型", "试驾", "购车", "经销商", "车友", "造车", "汽车集团",
    "汽车制造", "汽车品牌", "乘用车", "商用车", "自动驾驶", "自動車", "자동차",
)
AUTO_DOMAIN_SUFFIX_RE = re.compile(r"(?:auto|motors|motor|cars|car|vehicle|vehicles|ev|mobility)$")

NON_AUTO_EN_RE = re.compile(
    r"\b(?:sportswear|athletic|sneaker|sneakers|footwear|apparel|clothing|fashion|"
    r"cosmetics|skincare|beauty|beverage|beverages|coffee|soft drink|restaurant|"
    r"bank|banking|insurance|pharma|pharmaceutical|hotel|airline|airlines|"
    r"smartphone|semiconductor|cloud computing|video game|gaming|streaming|"
    r"supermarket|real estate|furniture|motorcycle|motorcycles|bicycle|bicycles)\b",
    re.I,
)
NON_AUTO_CN_TERMS = (
    "运动品牌", "运动鞋", "球鞋", "服饰", "服装", "鞋类", "体育用品", "运动服",
    "化妆品", "护肤", "饮料", "咖啡", "银行", "保险", "医药", "酒店", "航空",
    "手机", "半导体", "超市", "房产", "家具", "摩托车", "自行车", "奶茶",
)


def norm_name(text: str) -> str:
    return re.sub(r"[\s_\-]+", " ", unicodedata.normalize("NFKC", text or "").lower()).strip()


def norm_domain(host: str) -> str:
    host = (host or "").lower().strip().lstrip(".")
    if "://" in host:
        host = urlparse(host).hostname or ""
    # Match exact registrable domain or a subdomain of a listed domain.
    return host


def domain_matches(domain: str, allowed: list[str] | set[str]) -> str | None:
    dom = norm_domain(domain)
    for candidate in allowed:
        c = norm_domain(candidate)
        if not c:
            continue
        if dom == c or dom.endswith("." + c):
            return c
    return None


def _allowlist_hit(name: str) -> dict | None:
    key = norm_name(name)
    if not key:
        return None
    for slug, item in AUTOMOTIVE_BRANDS.items():
        candidates = {slug, item["name"], item["name_en"], *item["aliases"]}
        if any(norm_name(c) == key for c in candidates):
            return {"slug": slug, **item}
    return None


def _allowlist_domain_hit(domain: str) -> dict | None:
    dom = norm_domain(domain)
    if not dom:
        return None
    for slug, item in AUTOMOTIVE_BRANDS.items():
        if domain_matches(dom, item["domains"]):
            return {"slug": slug, **item}
    return None


def subbrand_parent(name: str) -> dict | None:
    """Return parent info when ``name`` is a known sub-brand of a car maker."""
    key = norm_name(name)
    if not key:
        return None
    for sub, info in SUBBRAND_TO_PARENT.items():
        if key == norm_name(sub) or any(key == norm_name(a) for a in info["aliases"]):
            return {"subbrand": sub, **info}
    return None


def brand_relationship(name: str) -> dict | None:
    """Return parent-brand metadata for a sub-brand, or None for a parent maker."""
    hit = subbrand_parent(name)
    if not hit:
        return None
    return {
        "subbrand": hit["subbrand"],
        "parent_name": hit["parent"],
        "parent_slug": hit["parent_slug"],
        "note": f"{hit['subbrand']} 是 {hit['parent']} 旗下子品牌",
    }


def brand_relationship_for(names: list[str] | tuple[str, ...]) -> dict | None:
    for name in names:
        if name and (rel := brand_relationship(name)):
            return rel
    return None


def is_automotive_name(name: str) -> bool:
    return _allowlist_hit(name) is not None


def is_automotive_domain(domain: str) -> bool:
    return _allowlist_domain_hit(domain) is not None


def is_automotive_entry(entry: dict, *, trust_industry: bool = True) -> bool:
    """Check a brand-directory entry without contacting the network.

    ``trust_industry=False`` ignores a stored ``industry`` column (which may be
    a schema default) and requires an actual identity match instead.
    """
    if trust_industry and entry.get("industry") == INDUSTRY_AUTOMOTIVE:
        return True
    names = [entry.get("slug", ""), entry.get("name", ""), entry.get("name_en", "")]
    names += list(entry.get("aliases") or [])
    names = [entry.get("slug", ""), entry.get("name", ""), entry.get("name_en", "")]
    names += list(entry.get("aliases") or [])
    if any(_allowlist_hit(n) for n in names if n):
        return True
    domains = [entry.get("homepage", "")] + list(entry.get("allowed_domains") or [])
    if any(_allowlist_domain_hit(d) for d in domains if d):
        return True
    return False


def _domain_auto_signal(domains: list[str] | set[str]) -> bool:
    for dom in domains:
        host = norm_domain(dom)
        if not host:
            continue
        for label in host.split("."):
            if AUTO_DOMAIN_SUFFIX_RE.search(label):
                return True
    return False


def collect_signals(text: str) -> tuple[list[str], list[str]]:
    """Return (automotive_signals, competing_industry_signals) found in text."""
    low = unicodedata.normalize("NFKC", text or "").lower()
    auto = {m.group(0).lower() for m in AUTO_EN_RE.finditer(low)}
    auto.update(t for t in AUTO_CN_TERMS if t in low)
    other = {m.group(0).lower() for m in NON_AUTO_EN_RE.finditer(low)}
    other.update(t for t in NON_AUTO_CN_TERMS if t in low)
    return sorted(auto), sorted(other)


def verify_automotive(
    *,
    query: str = "",
    resolved: dict | None = None,
    page_text: str = "",
    search_titles: list[str] | None = None,
    registered_slugs: set[str] | None = None,
    registered_domains: set[str] | None = None,
) -> dict:
    """Classify a brand/URL as automotive. Fails closed when evidence is weak.

    Returns ``{"is_automotive", "confidence", "source", "evidence", "reason"}``.
    """
    resolved = resolved or {}
    names = [query, resolved.get("name", ""), resolved.get("name_en", ""), resolved.get("slug", "")]
    names += list(resolved.get("aliases") or [])
    relationship = brand_relationship_for(names)
    for name in names:
        hit = _allowlist_hit(name)
        if hit:
            result = {
                "is_automotive": True,
                "confidence": 100.0,
                "source": "allowlist",
                "evidence": [f"汽车品牌名录：{hit['name']} / {hit['name_en']}"],
                "reason": "curated automotive brand",
            }
            if relationship:
                result["relationship"] = relationship
            return result

    domains = list(resolved.get("allowed_domains") or [])
    if resolved.get("homepage"):
        domains.append(resolved["homepage"])
    for dom in domains:
        hit = _allowlist_domain_hit(dom)
        if hit:
            result = {
                "is_automotive": True,
                "confidence": 95.0,
                "source": "domain",
                "evidence": [f"官方汽车品牌域名：{hit['domains'][0]}"],
                "reason": "curated automotive domain",
            }
            rel = relationship or brand_relationship_for([hit.get("name", ""), hit.get("name_en", "")])
            if rel:
                result["relationship"] = rel
            return result

    if registered_slugs and resolved.get("slug") in registered_slugs:
        result = {
            "is_automotive": True,
            "confidence": 90.0,
            "source": "db_registry",
            "evidence": [f"数据库已核验汽车品牌：{resolved['slug']}"],
            "reason": "verified in automotive_brands",
        }
        if relationship:
            result["relationship"] = relationship
        return result
    for dom in domains:
        if registered_domains and domain_matches(dom, registered_domains):
            result = {
                "is_automotive": True,
                "confidence": 90.0,
                "source": "db_registry",
                "evidence": [f"数据库已核验汽车品牌域名：{norm_domain(dom)}"],
                "reason": "verified in automotive_brands",
            }
            if relationship:
                result["relationship"] = relationship
            return result

    # Unknown brand: require positive automotive evidence and no competing
    # industry signal. Title/meta are weighted more than generic body text.
    title_text = " ".join(search_titles or [])
    head_text = " ".join(page_text.split()[:120]) if page_text else ""
    body_text = page_text or ""
    auto_all, other_all = collect_signals(f"{title_text} {head_text} {body_text}")
    auto_head, other_head = collect_signals(f"{title_text} {head_text}")
    auto_score = len(set(auto_all)) + len(set(auto_head))
    other_score = len(set(other_all)) + len(set(other_head))
    domain_auto = _domain_auto_signal(domains)

    if other_score and not auto_score and not domain_auto:
        return {
            "is_automotive": False,
            "confidence": 0.0,
            "source": "site_evidence",
            "evidence": other_all[:6],
            "reason": "检测到非汽车行业特征：" + "、".join(other_all[:4]),
        }
    if auto_score >= 2 and auto_score > other_score and not (other_head and auto_head <= other_head):
        result = {
            "is_automotive": True,
            "confidence": 80.0,
            "source": "site_evidence",
            "evidence": auto_all[:6],
            "reason": "官方页面/检索结果包含汽车行业特征",
        }
        if relationship:
            result["relationship"] = relationship
        return result
    if domain_auto and auto_score >= 1 and other_score == 0:
        result = {
            "is_automotive": True,
            "confidence": 75.0,
            "source": "domain+site_evidence",
            "evidence": auto_all[:6],
            "reason": "汽车相关域名且页面含汽车行业特征",
        }
        if relationship:
            result["relationship"] = relationship
        return result
    return {
        "is_automotive": False,
        "confidence": 0.0,
        "source": "site_evidence",
        "evidence": (other_all or auto_all)[:6],
        "reason": "未能确认属于汽车行业（已按保守策略拒绝）",
    }
