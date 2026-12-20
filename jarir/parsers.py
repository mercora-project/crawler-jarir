from datetime import datetime, timezone
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse
import xml.etree.ElementTree as ET

from jarir.services.contracts import get_store_id
from jarir.services.tools import (
    calculate_discount_percent,
    canonicalize_url,
    clean_title,
    extract_model_and_mpn,
    normalize_brand,
    normalize_specs,
    parse_price,
    validate_gtin,
)

logger = logging.getLogger("JarirParsers")

BATCH_SIZE = 40
API_BASE_URL = "https://www.jarir.com/api/catalogv2/product/store"
SKU_URL_RE = re.compile(r"[-/\s]([a-zA-Z0-9]+)\.html$")
LOC_TAG_RE = re.compile(r"<loc>\s*([^<]+?)\s*</loc>", re.IGNORECASE)
IGNORED_BRAND_VALUES = {"generic", "unbranded", "no brand", "oem", "unknown", "other", "n/a", "none"}
SPEC_CANDIDATE_KEYS = (
    "model",
    "model_number",
    "mpn",
    "part_number",
    "manufacturer_part_number",
    "color",
    "colour",
    "color_label",
    "size",
    "capacity",
    "storage",
    "internal_memory",
    "ram",
    "screen_size",
    "weight",
    "dimensions",
    "warranty",
    "operating_system",
    "processor",
    "connectivity",
    "battery",
    "material",
    "isbn",
    "author",
    "publisher",
    "language",
)


def _extract_xml_locs(xml_text: str) -> List[str]:
    if not xml_text:
        return []

    locs: List[str] = []
    try:
        root = ET.fromstring(xml_text)
        for elem in root.iter():
            tag = elem.tag.split("}", 1)[-1].lower() if isinstance(elem.tag, str) else ""
            if tag == "loc" and elem.text:
                cleaned = elem.text.strip()
                if cleaned:
                    locs.append(cleaned)
    except ET.ParseError:
        for match in LOC_TAG_RE.finditer(xml_text):
            cleaned = match.group(1).strip()
            if cleaned:
                locs.append(cleaned)

    return locs


def parse_sitemap_index_for_product_sitemaps(xml_text: str) -> List[str]:
    seen = set()
    sitemaps: List[str] = []
    for loc in _extract_xml_locs(xml_text):
        if "_product_" not in loc.lower():
            continue
        if loc in seen:
            continue
        seen.add(loc)
        sitemaps.append(loc)
    return sitemaps


def extract_sku_from_url(url: str) -> Optional[str]:
    if not url:
        return None

    decoded = unquote(url).strip()
    parsed = urlparse(decoded)
    target = parsed.path or decoded
    match = SKU_URL_RE.search(target)
    if not match:
        return None
    sku = match.group(1).strip()
    return sku or None


def extract_skus_from_product_sitemap(xml_text: str) -> List[str]:
    seen = set()
    skus: List[str] = []
    for loc in _extract_xml_locs(xml_text):
        sku = extract_sku_from_url(loc)
        if not sku or sku in seen:
            continue
        seen.add(sku)
        skus.append(sku)
    return skus


def chunk_skus(skus: List[str], batch_size: int = BATCH_SIZE) -> List[List[str]]:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")

    deduped: List[str] = []
    seen = set()
    for raw in skus:
        sku = str(raw).strip()
        if not sku or sku in seen:
            continue
        seen.add(sku)
        deduped.append(sku)

    return [deduped[i : i + batch_size] for i in range(0, len(deduped), batch_size)]


def build_batch_api_url(store: str, skus: List[str], batch_size: int = BATCH_SIZE) -> str:
    clean_skus = [str(s).strip() for s in skus if str(s).strip()]
    if not clean_skus:
        raise ValueError("skus must contain at least one SKU")
    size = max(1, min(int(batch_size), BATCH_SIZE))
    return f"{API_BASE_URL}/{store.strip('/')}/sku/{','.join(clean_skus)}/size/{size}"


def make_batch_sku(country_code: str, chunk: List[str]) -> str:
    digest = hashlib.sha1(",".join(chunk).encode("utf-8")).hexdigest()[:16]
    return f"batch:{country_code.strip().lower()}:{digest}"


def extract_gtin(src: Dict[str, Any]) -> Optional[str]:
    if not isinstance(src, dict):
        return None

    for field in ("bar_code2", "bar_code1"):
        raw = src.get(field)
        if raw is None:
            continue
        digits = re.sub(r"\D", "", str(raw))
        # Reject Jarir's internal 8-digit barcodes (including zero-padded 12-digit forms).
        if len(digits) not in (12, 13, 14):
            continue
        if len(digits.lstrip("0")) <= 8:
            continue
        if validate_gtin(digits):
            return digits
    return None


def _extract_brand(src: Dict[str, Any]) -> Optional[str]:
    for field in ("brand", "GTM_brand", "jarir_brand", "brand_label", "manufacturer_label"):
        raw = src.get(field)
        if raw is None:
            continue
        if isinstance(raw, (int, float)):
            continue
        text = str(raw).strip()
        if not text or text.isdigit() or text.lower() in IGNORED_BRAND_VALUES:
            continue
        return normalize_brand(text)
    return None


def _extract_prices(src: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    current_price: Optional[float] = None
    for field in ("final_price", "jarir_final_price", "GTM_final_price", "price"):
        val = parse_price(src.get(field))
        if val is not None and val > 0:
            current_price = val
            break

    original_price: Optional[float] = None
    for field in ("regular_price", "price"):
        val = parse_price(src.get(field))
        if val is not None and val > 0:
            original_price = val
            break

    if current_price is not None:
        if original_price is None or original_price < current_price:
            original_price = current_price

    return current_price, original_price


def _normalize_image_url(raw: Any) -> Optional[str]:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.startswith(("http://", "https://")):
        return text
    if text.startswith("//"):
        return f"https:{text}"
    if text.startswith("/"):
        return f"https://www.jarir.com{text}"
    if text.startswith("media/"):
        return f"https://www.jarir.com/{text}"
    return f"https://www.jarir.com/media/catalog/product/{text.lstrip('/')}"


def _extract_images(src: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    seen = set()

    def _add(raw_url: Any) -> None:
        norm = _normalize_image_url(raw_url)
        if norm and norm not in seen:
            seen.add(norm)
            urls.append(norm)

    _add(src.get("image"))

    gallery = src.get("media_gallery")
    if isinstance(gallery, list):
        def _sort_key(item: Any) -> int:
            if not isinstance(item, dict):
                return 9999
            pos = item.get("pos")
            try:
                return int(pos)
            except (TypeError, ValueError):
                return 9999

        for entry in sorted(gallery, key=_sort_key):
            if not isinstance(entry, dict):
                continue
            entry_type = str(entry.get("type") or "").strip().lower()
            if entry_type and entry_type != "image":
                continue
            _add(entry.get("url") or entry.get("file") or entry.get("image") or entry.get("src"))

    return urls


def _extract_breadcrumbs(src: Dict[str, Any]) -> List[str]:
    def _parse_cat_list(raw_cats: Any, filter_default: bool = False) -> List[str]:
        if not isinstance(raw_cats, list):
            return []

        items: List[Tuple[int, str]] = []
        for idx, entry in enumerate(raw_cats):
            if isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("label") or "").strip()
                raw_level = entry.get("level", idx)
                try:
                    level = int(raw_level)
                except (TypeError, ValueError):
                    level = idx
            elif isinstance(entry, str):
                name = entry.strip()
                level = idx
            else:
                continue

            if not name:
                continue
            if filter_default and name.lower() == "default category":
                continue
            items.append((level, name))

        items.sort(key=lambda pair: pair[0])
        deduped: List[str] = []
        seen = set()
        for _, name in items:
            if name not in seen:
                seen.add(name)
                deduped.append(name)
        return deduped

    gtm_crumbs = _parse_cat_list(src.get("GTM_categories"), filter_default=False)
    if gtm_crumbs:
        return gtm_crumbs
    return _parse_cat_list(src.get("category"), filter_default=True)


def _extract_specs(src: Dict[str, Any]) -> Dict[str, str]:
    raw_specs: Dict[str, Any] = {}

    for container_key in ("specifications", "attributes"):
        container = src.get(container_key)
        if isinstance(container, dict):
            for k, v in container.items():
                if v is not None and not isinstance(v, (dict, list)):
                    raw_specs[str(k)] = v
        elif isinstance(container, list):
            for entry in container:
                if not isinstance(entry, dict):
                    continue
                k = entry.get("name") or entry.get("label") or entry.get("code")
                v = entry.get("value") or entry.get("val")
                if k and v is not None and not isinstance(v, (dict, list)):
                    raw_specs[str(k)] = v

    for key in SPEC_CANDIDATE_KEYS:
        val = src.get(key)
        if val is not None and not isinstance(val, (dict, list)):
            raw_specs.setdefault(key, val)

    return normalize_specs(raw_specs)


def _build_canonical_url(src: Dict[str, Any], store: str, sku: str) -> str:
    url_path = str(src.get("url_path") or "").strip()
    if url_path:
        return canonicalize_url(f"https://www.jarir.com/{store.strip('/')}/{url_path.lstrip('/')}")

    url_key = str(src.get("url_key") or "").strip()
    if url_key:
        suffix = "" if url_key.endswith(".html") else ".html"
        return canonicalize_url(f"https://www.jarir.com/{store.strip('/')}/{url_key.strip('/')}{suffix}")

    return canonicalize_url(f"https://www.jarir.com/{store.strip('/')}/{sku}.html")


def _parse_rating(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return round(val, 2)


def _parse_rating_count(raw: Any) -> Optional[int]:
    if raw is None or raw == "":
        return None
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return None
    if val < 0:
        return None
    return val


def parse_product_source(
    src: Dict[str, Any],
    country: Dict[str, Any],
    category: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(src, dict):
        return None

    status = src.get("status")
    if status not in (1, "1"):
        return None

    sku = str(src.get("sku") or "").strip()
    raw_name = src.get("name")
    title = clean_title(str(raw_name)) if raw_name is not None else ""
    if not sku or not title:
        return None

    c_code = str(country.get("code") or "ae").strip().lower()
    store = str(country.get("store") or country.get("prefix") or f"{c_code}-en").strip()
    currency = str(country.get("currency") or "AED").strip().upper()
    store_id = country.get("store_id") or get_store_id("jarir", c_code)

    brand = _extract_brand(src)
    current_price, original_price = _extract_prices(src)
    in_stock = bool(src.get("is_stock_available"))
    discount_percent = (
        None if current_price is None else (calculate_discount_percent(current_price, original_price) or 0.0)
    )

    specs_dict = _extract_specs(src)
    model_number = extract_model_and_mpn(title, specs_dict, brand=brand)
    gtin = extract_gtin(src)

    images = _extract_images(src)
    breadcrumbs = _extract_breadcrumbs(src)
    category_path = " > ".join(breadcrumbs)
    cat_id = (category or {}).get("id", "")
    cat_name = (category or {}).get("name", "") or category_path

    rating = _parse_rating(src.get("starRatings"))
    rating_count = _parse_rating_count(src.get("reviewCount"))
    express_delivery = bool(src.get("is_express_delivery") or src.get("express_delivery") or False)
    updated_at = src.get("jb_product_update_at") or src.get("updated_at")

    raw_attributes_envelope = {
        "category_path": category_path,
        "breadcrumbs": breadcrumbs,
        "model_number": model_number,
        "mpn": model_number,
        "gtin": gtin,
        "ean_or_upc": gtin,
        "model_name": None,
        "condition": "New",
        "discount_percent": discount_percent,
        "price_source": "catalogv2",
        "variant_dimensions": {},
        "images": images,
        "feature_bullets": [],
        "family_id": None,
        "specs": specs_dict,
        "updated_at": updated_at,
    }

    pdp_url = _build_canonical_url(src, store=store, sku=sku)

    return {
        "sku": sku,
        "url": pdp_url,
        "title": title,
        "brand": brand,
        "model_number": model_number,
        "current_price": current_price,
        "original_price": original_price,
        "currency": currency,
        "country_code": c_code,
        "in_stock": in_stock,
        "seller_name": "Jarir Bookstore",
        "express_delivery": express_delivery,
        "rating": rating,
        "rating_count": rating_count,
        "images": images,
        "specifications": specs_dict,
        "store_id": store_id,
        "category_id": cat_id,
        "category_name": cat_name,
        "raw_attributes_json": json.dumps(raw_attributes_envelope, ensure_ascii=False),
        "scraped_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def parse_batch_response(
    raw_body: Any,
    country: Dict[str, Any],
    requested_skus: Optional[List[str]] = None,
    category: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    if isinstance(raw_body, dict):
        payload = raw_body
    else:
        if isinstance(raw_body, bytes):
            text = raw_body.decode("utf-8", errors="ignore").strip()
        else:
            text = str(raw_body or "").strip()
        if not text:
            logger.warning("Empty batch API response body")
            return []
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            logger.warning("Invalid JSON in Jarir batch API response: %s", exc)
            return []

    if not isinstance(payload, dict) or payload.get("success") is not True:
        logger.warning("Unexpected Jarir batch API response (success=%r)", payload.get("success") if isinstance(payload, dict) else None)
        return []

    hits = (
        (payload.get("data") or {}).get("hits", {}).get("hits", [])
        if isinstance(payload.get("data"), dict)
        else []
    )
    if not isinstance(hits, list):
        logger.warning("Unexpected Jarir batch API hits structure: %r", type(hits).__name__)
        return []

    items: List[Dict[str, Any]] = []
    returned_skus = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        src = hit.get("_source")
        if not isinstance(src, dict):
            continue
        if src.get("sku") is not None:
            returned_skus.add(str(src.get("sku")).strip())
        parsed = parse_product_source(src, country=country, category=category)
        if parsed is not None:
            items.append(parsed)

    if requested_skus:
        missing = [s for s in requested_skus if str(s).strip() and str(s).strip() not in returned_skus]
        if missing:
            logger.debug(
                "Jarir batch returned %d/%d requested SKUs (missing=%d sample=%s)",
                len(returned_skus),
                len(requested_skus),
                len(missing),
                missing[:5],
            )

    return items


def parse_category_page(
    html: str,
    country: Dict[str, Any],
    category: Dict[str, Any],
) -> List[Dict[str, Any]]:
    _ = (html, country, category)
    return []


def parse_pdp_page(
    html: str,
    sku: str,
    country: Dict[str, Any],
    category: Optional[Dict[str, Any]] = None,
    url: Optional[str] = None,
) -> Dict[str, Any]:
    _ = (sku, url)
    items = parse_batch_response(html, country=country, category=category)
    return items[0] if items else {}
