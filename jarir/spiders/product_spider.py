import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import scrapy
from scrapy import signals
from scrapy.exceptions import DontCloseSpider
from scrapy.spidermiddlewares.httperror import HttpError

from jarir.items import ProductDetailItem
from jarir.parsers import (
    BATCH_SIZE,
    build_batch_api_url,
    chunk_skus,
    extract_sku_from_url,
    make_batch_sku,
    parse_batch_response,
)
from jarir.services.contracts import get_store_id
from jarir.services.redis_service import RedisService

logger = logging.getLogger("jarirbookstoreProductSpider")

REDIS_BATCH_SIZE = 4
SKU_SEGMENT_RE = re.compile(r"/sku/([^/]+?)(?:/size/\d+)?/?$", re.IGNORECASE)


def _parse_bool(val: Optional[str]) -> Optional[bool]:
    if val is None:
        return None
    return str(val).lower() in ("true", "1", "yes")


def _extract_skus_from_batch_url(url: str) -> List[str]:
    match = SKU_SEGMENT_RE.search(url or "")
    if not match:
        return []
    return [tok.strip() for tok in match.group(1).split(",") if tok.strip()]


class ProductSpider(scrapy.Spider):
    name = "products"
    allowed_domains = ["jarir.com"]

    def __init__(
        self,
        countries: Optional[str] = None,
        sku: Optional[str] = None,
        skus: Optional[str] = None,
        url: Optional[str] = None,
        urls: Optional[str] = None,
        limit: Optional[str] = None,
        max_items: Optional[str] = None,
        idle_timeout: Optional[str] = None,
        save_to_redis: Optional[str] = None,
        push_to_backend_queue: Optional[str] = None,
        daemon: Optional[str] = None,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._countries_arg = countries

        raw_skus: List[str] = []
        for raw_group in (sku, skus):
            if raw_group:
                for token in str(raw_group).split(","):
                    cleaned = token.strip()
                    if cleaned and cleaned not in raw_skus:
                        raw_skus.append(cleaned)
        self.skus_list = raw_skus

        raw_urls: List[str] = []
        for raw_group in (url, urls):
            if raw_group:
                for token in str(raw_group).split(","):
                    cleaned = token.strip()
                    if cleaned and cleaned not in raw_urls:
                        raw_urls.append(cleaned)
        self.urls_list = raw_urls

        effective_limit = limit if limit is not None else max_items
        self.max_items = int(effective_limit) if effective_limit is not None else None
        self._idle_timeout_arg = float(idle_timeout) if idle_timeout is not None else None
        self.save_to_redis = _parse_bool(save_to_redis)
        self.push_to_backend_queue = _parse_bool(push_to_backend_queue)
        self._daemon_arg = _parse_bool(daemon)

        self.store_name = "jarir"
        self.batch_size = BATCH_SIZE
        self.direct_mode = bool(self.skus_list or self.urls_list)
        self.idle_timeout = 0.0
        self.daemon_mode = False
        self.daemon_max_runtime = 172800.0
        self.daemon_poll_interval = 2.0
        self.seen_reset_idle_seconds = 180.0
        self.started_at = time.monotonic()
        self.seen_reset_done = False

        self.redis_host = "localhost"
        self.redis_port = 6379
        self.redis_db = 0
        self.redis_key_prefix = "mercora"
        self.effective_save_to_redis = True

        self.target_countries: Dict[str, Dict[str, Any]] = {}
        self.default_country: Dict[str, Any] = {
            "code": "ae",
            "name": "Jarir Bookstore (AE)",
            "store": "ae-en",
            "prefix": "ae-en",
            "domain": "www.jarir.com",
            "currency": "AED",
            "accept_language": "en-AE,en;q=0.9",
            "store_id": get_store_id("jarir", "ae"),
        }

        self.redis_service: Optional[RedisService] = None
        self.streaming_redis = False
        self.scheduled_count = 0
        self.seen_skus: set[str] = set()
        self.seen_keys: set[tuple[str, str]] = set()
        self.idle_since: Optional[float] = None

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        spider._init_from_settings(crawler.settings)
        crawler.signals.connect(spider.spider_idle, signal=signals.spider_idle)
        return spider

    def _init_from_settings(self, settings) -> None:
        self.store_name = settings.get("STORE_NAME", "jarir")
        self.batch_size = max(1, min(settings.getint("BATCH_SIZE", BATCH_SIZE), BATCH_SIZE))
        self.idle_timeout = (
            self._idle_timeout_arg
            if self._idle_timeout_arg is not None
            else settings.getfloat("QUEUE_IDLE_TIMEOUT", 0.0)
        )
        self.daemon_max_runtime = settings.getfloat("DAEMON_MAX_RUNTIME_SECONDS", 172800.0)
        self.daemon_poll_interval = settings.getfloat("DAEMON_POLL_INTERVAL_SECONDS", 2.0)
        self.seen_reset_idle_seconds = settings.getfloat("SEEN_RESET_IDLE_SECONDS", 180.0)

        if self._daemon_arg is not None:
            self.daemon_mode = bool(self._daemon_arg) and (not self.direct_mode)
        else:
            self.daemon_mode = (not self.direct_mode) and (self.max_items is None)

        self.redis_host = settings.get("REDIS_HOST", "localhost")
        self.redis_port = settings.getint("REDIS_PORT", 6379)
        self.redis_db = settings.getint("REDIS_DB", 0)
        self.redis_key_prefix = settings.get("REDIS_KEY_PREFIX", "mercora")
        self.effective_save_to_redis = (
            self.save_to_redis
            if self.save_to_redis is not None
            else settings.getbool("SAVE_TO_REDIS", True)
        )

        countries_map = settings.getdict("COUNTRIES")
        default_codes = settings.getlist("DEFAULT_COUNTRIES") or list(countries_map.keys())
        if self._countries_arg:
            selected_codes: List[str] = []
            for raw in self._countries_arg.split(","):
                code = raw.strip().lower()
                if code == "all":
                    for k in countries_map:
                        if k not in selected_codes:
                            selected_codes.append(k)
                elif code and code not in selected_codes:
                    selected_codes.append(code)
        elif not self.direct_mode:
            selected_codes = list(countries_map.keys())
        else:
            selected_codes = list(default_codes)
        self.target_countries = {
            code: countries_map[code] for code in selected_codes if code in countries_map
        }
        if self.target_countries:
            self.default_country = next(iter(self.target_countries.values()))

    def _get_redis_service(self) -> Optional[RedisService]:
        if self.redis_service is None:
            key_root = self.redis_key_prefix.split(":")[0] if ":" in self.redis_key_prefix else self.redis_key_prefix
            svc = RedisService(
                host=self.redis_host,
                port=self.redis_port,
                db=self.redis_db,
                key_prefix=key_root,
            )
            if svc.is_connected():
                self.redis_service = svc
        return self.redis_service

    def _make_pdp_request(self, target: Dict[str, Any]) -> Optional[scrapy.Request]:
        c_code = str(target.get("country_code") or self.default_country.get("code", "ae")).strip().lower()
        country = self.target_countries.get(c_code, self.default_country)
        store = str(country.get("store") or country.get("prefix") or f"{c_code}-en").strip()

        requested_skus = target.get("requested_skus")
        raw_url = str(target.get("url") or "").strip()
        target_url = raw_url if "/api/catalogv2/" in raw_url else ""
        if not target_url:
            raw_sku = str(target.get("sku") or "").strip()
            sku_list: List[str] = []
            if raw_sku and not raw_sku.startswith("batch:"):
                sku_list = [s.strip() for s in raw_sku.split(",") if s.strip()]
            elif raw_url:
                extracted = extract_sku_from_url(raw_url)
                if extracted:
                    sku_list = [extracted]
            if not sku_list:
                self.logger.warning("Could not resolve Jarir batch API URL from target: %s", target)
                return None
            requested_skus = sku_list
            target_url = build_batch_api_url(store, sku_list, batch_size=self.batch_size)

        if not requested_skus:
            requested_skus = _extract_skus_from_batch_url(target_url)

        category = None
        if target.get("category_id") or target.get("category_name"):
            category = {"id": target.get("category_id", ""), "name": target.get("category_name", "")}

        headers = {
            "Accept": "application/json, application/xml;q=0.9, */*;q=0.8",
            "Accept-Language": country.get("accept_language", "en-AE,en;q=0.9"),
        }

        is_refresh = str(target.get("job_type") or "").strip().lower() == "refresh"
        return scrapy.Request(
            url=target_url,
            callback=self.parse_pdp,
            errback=self.handle_request_error,
            dont_filter=True,
            meta={
                "sku": target.get("sku") or "",
                "requested_skus": requested_skus,
                "country": country,
                "category": category,
                "target": target,
                "is_refresh": is_refresh,
                "handle_httpstatus_list": [404, 410],
                "extra_headers": headers,
            },
        )

    def _load_direct_targets(self) -> List[Dict[str, Any]]:
        targets: List[Dict[str, Any]] = []
        c_code = str(self.default_country.get("code", "ae")).strip().lower()
        store = str(self.default_country.get("store") or self.default_country.get("prefix") or f"{c_code}-en").strip()

        if self.skus_list:
            for chunk in chunk_skus(self.skus_list, batch_size=self.batch_size):
                batch_sku = make_batch_sku(c_code, chunk)
                if batch_sku in self.seen_skus:
                    continue
                self.seen_skus.add(batch_sku)
                targets.append(
                    {
                        "sku": batch_sku,
                        "requested_skus": chunk,
                        "url": build_batch_api_url(store, chunk, batch_size=self.batch_size),
                        "country_code": c_code,
                    }
                )

        for url in self.urls_list:
            if "/api/catalogv2/" in url:
                targets.append(
                    {
                        "sku": url,
                        "url": url,
                        "requested_skus": _extract_skus_from_batch_url(url),
                        "country_code": c_code,
                    }
                )
            else:
                extracted = extract_sku_from_url(url)
                if extracted:
                    targets.append(
                        {
                            "sku": extracted,
                            "url": build_batch_api_url(store, [extracted], batch_size=self.batch_size),
                            "requested_skus": [extracted],
                            "country_code": c_code,
                        }
                    )
                else:
                    self.logger.warning("Could not extract SKU from Jarir URL: %s", url)
        return targets

    def _pop_redis_batch(self) -> List[Dict[str, Any]]:
        svc = self._get_redis_service()
        if not svc:
            return []

        remaining = (self.max_items - self.scheduled_count) if self.max_items is not None else REDIS_BATCH_SIZE
        if remaining <= 0:
            return []

        batch_limit = min(REDIS_BATCH_SIZE, remaining)
        targets: List[Dict[str, Any]] = []
        max_pops = batch_limit * 4
        pops = 0
        for c_code in self.target_countries:
            while len(targets) < batch_limit and pops < max_pops:
                popped = svc.pop_crawl_targets(self.store_name, c_code, batch_size=batch_limit - len(targets))
                if not popped:
                    break
                pops += len(popped)
                for item in popped:
                    sku = (item.get("sku") or "").strip()
                    item_country = (item.get("country_code") or c_code).strip().lower()
                    is_refresh = str(item.get("job_type") or "").strip().lower() == "refresh"
                    if sku and not is_refresh and (
                        (item_country, sku) in self.seen_keys
                        or svc.is_crawled(self.store_name, item_country, sku)
                    ):
                        continue
                    if sku:
                        self.seen_skus.add(sku)
                        self.seen_keys.add((item_country, sku))
                    targets.append(item)
        return targets

    async def start(self):
        key_root = self.redis_key_prefix.split(":")[0] if ":" in self.redis_key_prefix else self.redis_key_prefix
        queue_keys = [
            f"{key_root}:{self.store_name}:{c_code}:urls_to_crawl"
            for c_code in self.target_countries
        ]
        self.logger.info(
            "ProductSpider started | countries=%s | daemon=%s | Polling urls_to_crawl key(s): %s",
            list(self.target_countries.keys()),
            self.daemon_mode,
            queue_keys,
        )

        if self.direct_mode:
            for target in self._load_direct_targets():
                if self.max_items is not None and self.scheduled_count >= self.max_items:
                    break
                req = self._make_pdp_request(target)
                if req:
                    self.scheduled_count += 1
                    yield req
            return

        svc = self._get_redis_service()
        if not svc:
            self.logger.warning("No direct SKUs/URLs provided and Redis is unavailable. Exiting.")
            return

        self.streaming_redis = True
        for target in self._pop_redis_batch():
            req = self._make_pdp_request(target)
            if req:
                self.scheduled_count += 1
                yield req

    def spider_idle(self, spider=None):
        if not self.streaming_redis:
            return
        if self.max_items is not None and self.scheduled_count >= self.max_items:
            return

        batch = self._pop_redis_batch()
        if batch:
            self.idle_since = None
            self.seen_reset_done = False
            for target in batch:
                req = self._make_pdp_request(target)
                if req:
                    self.scheduled_count += 1
                    self.crawler.engine.crawl(req)
            raise DontCloseSpider

        if self.idle_since is None:
            self.idle_since = time.monotonic()

        if not self.daemon_mode:
            if self.idle_timeout > 0:
                if (time.monotonic() - self.idle_since) < self.idle_timeout:
                    if self.daemon_poll_interval > 0:
                        time.sleep(min(self.daemon_poll_interval, self.idle_timeout))
                    raise DontCloseSpider
            self.logger.info("Queue empty; closing ProductSpider.")
            return

        if not self.seen_reset_done and (time.monotonic() - self.idle_since) >= self.seen_reset_idle_seconds:
            self.seen_skus.clear()
            self.seen_keys.clear()
            svc = self._get_redis_service()
            if svc:
                for c_code in self.target_countries:
                    svc.reset_crawled_set(self.store_name, c_code)
            self.seen_reset_done = True
            self.logger.info(
                "Idle for %ds; reset seen/crawled memory in Redis and RAM.",
                int(self.seen_reset_idle_seconds),
            )

        if (time.monotonic() - self.started_at) >= self.daemon_max_runtime:
            self.logger.info("Daemon max runtime (48h) reached. Exiting cleanly.")
            return

        if self.daemon_poll_interval > 0:
            time.sleep(self.daemon_poll_interval)
        raise DontCloseSpider

    def _build_refresh_oos_item(
        self,
        target: Dict[str, Any],
        country: Dict[str, Any],
        reason: str,
        url: Optional[str] = None,
    ) -> ProductDetailItem:
        raw_attrs: Dict[str, Any] = {
            "availability_reason": reason,
            "discount_percent": None,
        }
        if target.get("job_id") is not None:
            raw_attrs["job_id"] = target.get("job_id")
        if target.get("listing_id") is not None:
            raw_attrs["listing_id"] = target.get("listing_id")
        return ProductDetailItem(
            sku=str(target.get("sku") or "").strip(),
            url=url or str(target.get("url") or ""),
            title=str(target.get("title") or target.get("raw_title") or ""),
            current_price=None,
            original_price=None,
            currency=str(country.get("currency") or "AED").upper(),
            country_code=str(country.get("code") or "ae").lower(),
            in_stock=False,
            seller_name=None,
            express_delivery=False,
            images=[],
            specifications={"availability_reason": reason},
            store_id=country.get("store_id"),
            category_id=target.get("category_id"),
            category_name=target.get("category_name"),
            raw_attributes_json=json.dumps(raw_attrs, ensure_ascii=False),
            scraped_at_utc=datetime.now(timezone.utc).isoformat(),
        )

    def parse_pdp(self, response):
        cf_mitigated = response.headers.get(b"cf-mitigated", b"").decode("utf-8", errors="ignore").strip().lower()
        if response.status == 403 or cf_mitigated == "challenge":
            self.logger.warning(
                "Cloudflare challenge/403 received for %s (status=%s, cf-mitigated=%s)",
                response.url,
                response.status,
                cf_mitigated or "none",
            )
            return

        country = response.meta["country"]
        category = response.meta.get("category")
        target = response.meta.get("target") or {"sku": response.meta.get("sku", ""), "url": response.url}
        is_refresh = bool(response.meta.get("is_refresh"))
        requested_skus = response.meta.get("requested_skus") or _extract_skus_from_batch_url(response.url)

        if response.status in (404, 410):
            if is_refresh:
                yield self._build_refresh_oos_item(target, country, f"http_{response.status}")
            return

        items = parse_batch_response(
            response.text,
            country=country,
            requested_skus=requested_skus,
            category=category,
        )
        if not items:
            if is_refresh and str(target.get("sku") or "").strip():
                yield self._build_refresh_oos_item(target, country, "api_not_found")
            return
        for parsed in items:
            yield ProductDetailItem(**parsed)

    def handle_request_error(self, failure):
        if failure.check(HttpError):
            response = failure.value.response
            self.logger.error(
                "Request failed (status=%s, url=%s): %s",
                response.status,
                response.url,
                failure.value,
            )
            return
        self.logger.error("Request failed (%s): %s", failure.request.url, failure.value)
