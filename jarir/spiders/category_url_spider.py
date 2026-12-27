import logging
import time
from typing import Any, Dict, List, Optional, Tuple
import scrapy
from scrapy import signals
from scrapy.exceptions import DontCloseSpider

from jarir.items import DiscoveredUrlItem
from jarir.parsers import (
    BATCH_SIZE,
    build_batch_api_url,
    chunk_skus,
    extract_skus_from_product_sitemap,
    make_batch_sku,
    parse_sitemap_index_for_product_sitemaps,
)
from jarir.services.redis_service import RedisService

logger = logging.getLogger("jarirbookstoreCategoryUrlSpider")


def _parse_bool(val: Optional[str]) -> Optional[bool]:
    if val is None:
        return None
    return str(val).lower() in ("true", "1", "yes")


class CategoryUrlSpider(scrapy.Spider):
    name = "category_urls"
    allowed_domains = ["jarir.com"]

    def __init__(
        self,
        countries: Optional[str] = None,
        categories: Optional[str] = None,
        urls: Optional[str] = None,
        max_pages: Optional[str] = None,
        max_sitemaps: Optional[str] = None,
        batch_size: Optional[str] = None,
        save_to_redis: Optional[str] = None,
        daemon: Optional[str] = None,
        one_shot: Optional[str] = None,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._countries_arg = countries
        self._categories_arg = categories
        self._urls_arg = [u.strip() for u in urls.split(",") if u.strip()] if urls else []
        self._max_pages_arg = int(max_pages) if max_pages is not None else None
        self._max_sitemaps_arg = int(max_sitemaps) if max_sitemaps is not None else None
        self._batch_size_arg = int(batch_size) if batch_size is not None else None
        self.save_to_redis = _parse_bool(save_to_redis)
        self._daemon_arg = _parse_bool(daemon)
        self._one_shot_arg = bool(_parse_bool(one_shot)) if one_shot is not None else False
        self.has_initial_seed = bool(self._countries_arg or self._categories_arg or self._urls_arg)

        self.store_name = "jarir"
        self.batch_size = BATCH_SIZE
        self.max_pages = 20
        self._default_max_pages = 20
        self.max_sitemaps: Optional[int] = None
        self.daemon_mode = False
        self.daemon_max_runtime = 172800.0
        self.daemon_poll_interval = 2.0
        self.started_at = time.monotonic()
        self.active_job_countries: List[str] = []

        self.redis_host = "localhost"
        self.redis_port = 6379
        self.redis_db = 0
        self.redis_key_prefix = "mercora"
        self.redis_service: Optional[RedisService] = None

        self.countries_map: Dict[str, Dict[str, Any]] = {}
        self.target_countries: List[Dict[str, Any]] = []
        self.seen_skus_by_country: Dict[str, set[str]] = {}
        self.discovered_keys: set[str] = set()
        self.total_discovered = 0
        self.total_batches = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        spider._init_from_settings(crawler.settings)
        crawler.signals.connect(spider.spider_idle, signal=signals.spider_idle)
        return spider

    def _init_from_settings(self, settings) -> None:
        self.store_name = settings.get("STORE_NAME", "jarir")
        configured_batch = settings.getint("BATCH_SIZE", BATCH_SIZE)
        requested_batch = self._batch_size_arg if self._batch_size_arg is not None else configured_batch
        self.batch_size = max(1, min(requested_batch, BATCH_SIZE))

        self._default_max_pages = settings.getint("MAX_PAGES_PER_CATEGORY", 20)
        self.max_pages = self._max_pages_arg if self._max_pages_arg is not None else self._default_max_pages
        self.max_sitemaps = self._max_sitemaps_arg
        self.daemon_max_runtime = settings.getfloat("DAEMON_MAX_RUNTIME_SECONDS", 172800.0)
        self.daemon_poll_interval = settings.getfloat("DAEMON_POLL_INTERVAL_SECONDS", 2.0)

        self.redis_host = settings.get("REDIS_HOST", "localhost")
        self.redis_port = settings.getint("REDIS_PORT", 6379)
        self.redis_db = settings.getint("REDIS_DB", 0)
        prefix = settings.get("REDIS_KEY_PREFIX", "mercora")
        self.redis_key_prefix = prefix.split(":")[0] if ":" in prefix else prefix

        self.countries_map = settings.getdict("COUNTRIES")
        default_codes = settings.getlist("DEFAULT_COUNTRIES") or list(self.countries_map.keys())
        if self._countries_arg:
            selected_codes: List[str] = []
            for raw in self._countries_arg.split(","):
                code = raw.strip().lower()
                if code == "all":
                    for k in self.countries_map:
                        if k not in selected_codes:
                            selected_codes.append(k)
                elif code and code not in selected_codes:
                    selected_codes.append(code)
        else:
            selected_codes = list(default_codes)
        self.target_countries = [
            self.countries_map[code] for code in selected_codes if code in self.countries_map
        ]

        if self.save_to_redis is not False:
            svc = RedisService(
                host=self.redis_host,
                port=self.redis_port,
                db=self.redis_db,
                key_prefix=self.redis_key_prefix,
            )
            if svc.is_connected():
                self.redis_service = svc

        if self.save_to_redis is False or self._one_shot_arg:
            self.daemon_mode = False
        elif self._daemon_arg is not None:
            self.daemon_mode = bool(self._daemon_arg)
        else:
            self.daemon_mode = self.redis_service is not None

    def _resolve_job(self, job: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        raw_countries = job.get("countries") or ([job["country"]] if job.get("country") else None)
        if raw_countries:
            expanded: List[str] = []
            for raw in raw_countries:
                code = str(raw).strip().lower()
                if code == "all":
                    for k in self.countries_map:
                        if k not in expanded:
                            expanded.append(k)
                elif code in self.countries_map and code not in expanded:
                    expanded.append(code)
            countries = [self.countries_map[c] for c in expanded]
        else:
            countries = list(self.target_countries)

        job_max_pages = int(job["max_pages"]) if job.get("max_pages") is not None else None
        return countries, job_max_pages

    def _sitemap_headers(self, country: Dict[str, Any]) -> Dict[str, str]:
        return {
            "Accept": "application/xml, text/xml;q=0.9, */*;q=0.8",
            "Accept-Language": country.get("accept_language", "en-AE,en;q=0.9"),
        }

    def _build_sitemap_request(
        self,
        url: str,
        country: Dict[str, Any],
        callback,
    ) -> scrapy.Request:
        return scrapy.Request(
            url=url,
            callback=callback,
            errback=self.handle_request_error,
            dont_filter=True,
            meta={
                "country": country,
                "extra_headers": self._sitemap_headers(country),
            },
        )

    def _build_job_requests(self, countries: List[Dict[str, Any]]) -> List[scrapy.Request]:
        requests: List[scrapy.Request] = []
        for country in countries:
            if self._urls_arg:
                for u in self._urls_arg:
                    cb = self.parse_product_sitemap if "_product_" in u.lower() else self.parse_sitemap_index
                    requests.append(self._build_sitemap_request(u, country, callback=cb))
                continue

            sitemap_url = country.get("sitemap_url")
            if not sitemap_url:
                store = country.get("store") or country.get("prefix") or f"{country['code']}-en"
                slug = store.replace("-", "_")
                sitemap_url = f"https://www.jarir.com/{store}/sitemap_{slug}.xml"
            requests.append(
                self._build_sitemap_request(sitemap_url, country, callback=self.parse_sitemap_index)
            )
        return requests

    async def start(self):
        start_key = (
            self.redis_service.get_start_url_key(self.store_name)
            if self.redis_service
            else f"mercora:{self.store_name}:start_url"
        )
        self.logger.info(
            "CategoryUrlSpider started | countries=%s | daemon=%s | Polling start_url key(s): [%s]",
            [c["code"] for c in self.target_countries],
            self.daemon_mode,
            start_key,
        )

        if self.has_initial_seed or not self.daemon_mode:
            if self.daemon_mode:
                self.active_job_countries = [c["code"] for c in self.target_countries]
            for req in self._build_job_requests(self.target_countries):
                yield req
            return

        job = self.redis_service.pop_start_job(self.store_name) if self.redis_service else None
        if job:
            countries, job_max_pages = self._resolve_job(job)
            if countries:
                if job_max_pages is not None:
                    self.max_pages = job_max_pages
                self.active_job_countries = [c["code"] for c in countries]
                for req in self._build_job_requests(countries):
                    yield req
                return

        self.logger.info("Daemon waiting on %s...", start_key)

    def spider_idle(self, spider=None):
        if not self.daemon_mode:
            return

        if self.active_job_countries:
            self.logger.info(
                "Daemon job finished | Countries: %s | SKUs: %d | Batches: %d",
                self.active_job_countries,
                self.total_discovered,
                self.total_batches,
            )
            self.seen_skus_by_country.clear()
            self.discovered_keys.clear()
            self.total_discovered = 0
            self.total_batches = 0
            self.max_pages = self._max_pages_arg if self._max_pages_arg is not None else self._default_max_pages
            if self.redis_service:
                for c_code in self.active_job_countries:
                    self.redis_service.reset_discovered_set(self.store_name, c_code)
            self.active_job_countries = []

        if (time.monotonic() - self.started_at) >= self.daemon_max_runtime:
            self.logger.info("Daemon max runtime (48h) reached. Exiting cleanly.")
            return

        job = self.redis_service.pop_start_job(self.store_name) if self.redis_service else None
        if job:
            countries, job_max_pages = self._resolve_job(job)
            if countries:
                if job_max_pages is not None:
                    self.max_pages = job_max_pages
                self.active_job_countries = [c["code"] for c in countries]
                for req in self._build_job_requests(countries):
                    self.crawler.engine.crawl(req)
                raise DontCloseSpider

        if self.daemon_poll_interval > 0:
            time.sleep(self.daemon_poll_interval)
        raise DontCloseSpider

    def parse_sitemap_index(self, response):
        country = response.meta["country"]
        product_sitemaps = parse_sitemap_index_for_product_sitemaps(response.text)
        if self.max_sitemaps is not None:
            product_sitemaps = product_sitemaps[: self.max_sitemaps]

        self.logger.info(
            "Found %d product sitemap(s) for country=%s in %s",
            len(product_sitemaps),
            country.get("code"),
            response.url,
        )
        for sitemap_url in product_sitemaps:
            yield self._build_sitemap_request(
                sitemap_url,
                country,
                callback=self.parse_product_sitemap,
            )

    def parse_product_sitemap(self, response):
        country = response.meta["country"]
        c_code = str(country.get("code") or "ae").strip().lower()
        store = str(country.get("store") or country.get("prefix") or f"{c_code}-en").strip()

        skus = extract_skus_from_product_sitemap(response.text)
        seen_country = self.seen_skus_by_country.setdefault(c_code, set())
        fresh_skus: List[str] = []
        for sku in skus:
            if sku not in seen_country:
                seen_country.add(sku)
                fresh_skus.append(sku)

        chunks = chunk_skus(fresh_skus, batch_size=self.batch_size)
        self.logger.info(
            "Parsed %d fresh SKU(s) into %d batch(es) from %s",
            len(fresh_skus),
            len(chunks),
            response.url,
        )

        for chunk in chunks:
            batch_sku = make_batch_sku(c_code, chunk)
            dedup_key = f"{c_code}:{batch_sku}"
            if dedup_key in self.discovered_keys:
                continue
            self.discovered_keys.add(dedup_key)
            self.total_discovered += len(chunk)
            self.total_batches += 1

            yield DiscoveredUrlItem(
                sku=batch_sku,
                url=build_batch_api_url(store, chunk, batch_size=self.batch_size),
                title=f"Jarir batch ({len(chunk)} SKUs)",
                category_id="sitemap",
                category_name=f"Sitemap ({store})",
                country_code=c_code,
                country_prefix=store,
                currency=country.get("currency", "AED"),
                store_id=country.get("store_id"),
            )

    def handle_request_error(self, failure):
        self.logger.error("Request failed (%s): %s", failure.request.url, failure.value)
