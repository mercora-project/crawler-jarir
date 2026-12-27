import asyncio
import json
import time
from types import SimpleNamespace

from scrapy.crawler import Crawler
from scrapy.http import Request, TextResponse
from scrapy.spidermiddlewares.httperror import HttpError
from scrapy.utils.project import get_project_settings
from twisted.python.failure import Failure

from jarir.middlewares import (
    CurlCffiDownloaderMiddleware,
    LARGE_BODY_SKIP_BYTES,
    compute_retry_backoff,
    is_store_blocked,
)
from jarir.parsers import extract_gtin, parse_batch_response, parse_product_source
from jarir.services.contracts import ProductDetail, ScrapedListingRecord, get_store_id
from jarir.spiders.product_spider import ProductSpider


AE_COUNTRY = {
    "code": "ae",
    "name": "Jarir Bookstore (AE)",
    "store": "ae-en",
    "prefix": "ae-en",
    "domain": "www.jarir.com",
    "currency": "AED",
    "accept_language": "en-AE,en;q=0.9",
    "store_id": get_store_id("jarir", "ae"),
}


def _sample_source(**overrides):
    base = {
        "sku": "666718",
        "status": 1,
        "name": "Apple iPhone 16 Pro Max 256 GB Desert Titanium",
        "jarir_brand": "apple",
        "bar_code1": "12345678",  # Jarir internal 8-digit code (must be rejected)
        "bar_code2": "0195949035944",  # Valid 13-digit EAN/GTIN
        "final_price": 4799.0,
        "jarir_final_price": 4899.0,
        "regular_price": 5099.0,
        "price": 5099.0,
        "price_ex_tax": 4570.48,
        "base_price_ex_vat": 4570.48,
        "is_stock_available": True,
        "url_path": "apple-iphone-16-pro-max-666718.html",
        "image": "/media/catalog/product/i/p/iphone16_main.jpg",
        "media_gallery": [
            {"pos": 2, "type": "image", "url": "https://www.jarir.com/media/catalog/product/i/p/iphone16_side.jpg"},
            {"pos": 1, "type": "image", "url": "https://www.jarir.com/media/catalog/product/i/p/iphone16_back.jpg"},
            {"pos": 3, "type": "video", "url": "https://www.jarir.com/videos/iphone16.mp4"},
        ],
        "GTM_categories": [
            {"level": 2, "name": "Smartphones"},
            {"level": 1, "name": "Electronics"},
        ],
        "category": [
            {"level": 0, "name": "Default Category"},
            {"level": 1, "name": "Fallback Cat"},
        ],
        "starRatings": 4.6667,
        "reviewCount": 42,
        "jb_product_update_at": "2026-12-19T12:00:00Z",
        "model_number": "MYWJ3AE/A",
    }
    base.update(overrides)
    return base


def test_extract_gtin_rejects_internal_8_digit_codes():
    assert extract_gtin({"bar_code1": "12345678"}) is None
    assert extract_gtin({"bar_code1": "12345678", "bar_code2": "0195949035944"}) == "0195949035944"
    # Zero-padded internal store barcodes must be rejected
    assert extract_gtin({"bar_code2": "000020271787"}) is None
    assert extract_gtin({"bar_code2": "000020527792"}) is None
    # Valid global UPC-12 (including zero-prefixed), EAN-13, and ISBN-13 must pass
    assert extract_gtin({"bar_code2": "072067160003"}) == "072067160003"
    assert extract_gtin({"bar_code2": "195950638233"}) == "195950638233"
    assert extract_gtin({"bar_code2": "9780132350884"}) == "9780132350884"
    # Invalid check digit
    assert extract_gtin({"bar_code2": "0195949035945"}) is None


def test_parse_product_source_maps_to_contract():
    item = parse_product_source(_sample_source(), country=AE_COUNTRY)
    assert item is not None
    assert item["sku"] == "666718"
    assert item["brand"] == "Apple"
    assert item["current_price"] == 4799.0
    assert item["original_price"] == 5099.0
    assert item["in_stock"] is True
    assert item["seller_name"] == "Jarir Bookstore"
    assert item["url"] == "https://www.jarir.com/ae-en/apple-iphone-16-pro-max-666718.html"
    assert "/api/catalogv2/" not in item["url"]
    assert item["rating"] == 4.67
    assert item["rating_count"] == 42
    assert item["images"] == [
        "https://www.jarir.com/media/catalog/product/i/p/iphone16_main.jpg",
        "https://www.jarir.com/media/catalog/product/i/p/iphone16_back.jpg",
        "https://www.jarir.com/media/catalog/product/i/p/iphone16_side.jpg",
    ]

    attrs = json.loads(item["raw_attributes_json"])
    assert attrs["gtin"] == "0195949035944"
    assert attrs["ean_or_upc"] == "0195949035944"
    assert attrs["price_source"] == "catalogv2"
    assert attrs["breadcrumbs"] == ["Electronics", "Smartphones"]
    assert attrs["category_path"] == "Electronics > Smartphones"
    assert attrs["updated_at"] == "2026-12-19T12:00:00Z"
    assert attrs["discount_percent"] == 5.88

    # Verify full ScrapedListingRecord compatibility
    record = ScrapedListingRecord.from_product_detail(ProductDetail(**item)).to_backend_dict()
    assert record["StoreId"] == AE_COUNTRY["store_id"]
    assert record["StoreSku"] == "666718"
    assert record["CurrentPrice"] == 4799.0
    assert record["OriginalPrice"] == 5099.0
    assert record["InStock"] is True
    assert record["Currency"] == "AED"


def test_parse_product_source_skips_inactive_and_uses_category_fallback():
    assert parse_product_source(_sample_source(status=2), country=AE_COUNTRY) is None
    assert parse_product_source(_sample_source(name=""), country=AE_COUNTRY) is None

    item = parse_product_source(
        _sample_source(
            GTM_categories=None,
            url_path=None,
            url_key="fallback-slug",
            final_price=None,
            jarir_final_price=None,
            GTM_final_price=None,
            regular_price=300.0,
            price=350.0,
        ),
        country=AE_COUNTRY,
    )
    assert item is not None
    assert item["url"] == "https://www.jarir.com/ae-en/fallback-slug.html"
    assert item["current_price"] == 350.0
    assert item["original_price"] == 350.0
    attrs = json.loads(item["raw_attributes_json"])
    assert attrs["breadcrumbs"] == ["Fallback Cat"]
    assert attrs["discount_percent"] == 0.0


def test_parse_batch_response_guards():
    assert parse_batch_response("<html>Cloudflare</html>", country=AE_COUNTRY) == []
    assert parse_batch_response(json.dumps({"success": False, "code": 500}), country=AE_COUNTRY) == []

    body = json.dumps(
        {
            "success": True,
            "code": 200,
            "data": {
                "hits": {
                    "total": 2,
                    "hits": [
                        {"_source": _sample_source(sku="666718")},
                        {"_source": _sample_source(sku="666717", name="Second Item", is_stock_available=False)},
                    ],
                }
            },
        }
    )
    items = parse_batch_response(body, country=AE_COUNTRY, requested_skus=["666718", "666717", "666784"])
    assert [i["sku"] for i in items] == ["666718", "666717"]
    assert items[1]["in_stock"] is False


def test_product_spider_handles_cf_challenge_and_batch_yield(monkeypatch):
    monkeypatch.setenv("SCRAPY_SETTINGS_MODULE", "jarir.settings")
    settings = get_project_settings()
    crawler = Crawler(ProductSpider, settings)
    spider = ProductSpider.from_crawler(crawler, skus="666718,666717,666784", save_to_redis="false")
    targets = spider._load_direct_targets()
    assert len(targets) == 1
    assert targets[0]["url"].endswith("/sku/666718,666717,666784/size/40")

    req = Request(
        url=targets[0]["url"],
        meta={"country": AE_COUNTRY, "requested_skus": ["666718", "666717", "666784"]},
    )
    cf_resp = TextResponse(
        url=targets[0]["url"],
        status=200,
        headers={b"cf-mitigated": b"challenge"},
        body="Just a moment...",
        encoding="utf-8",
        request=req,
    )
    assert list(spider.parse_pdp(cf_resp)) == []

    ok_resp = TextResponse(
        url=targets[0]["url"],
        status=200,
        body=json.dumps(
            {
                "success": True,
                "code": 200,
                "data": {"hits": {"total": 2, "hits": [{"_source": _sample_source(sku="666718")}, {"_source": _sample_source(sku="666717")}]}},
            }
        ),
        encoding="utf-8",
        request=req,
    )
    yielded = list(spider.parse_pdp(ok_resp))
    assert len(yielded) == 2
    assert {y.sku for y in yielded} == {"666718", "666717"}


def test_is_store_blocked_skips_json_and_large_bodies():
    json_payload = json.dumps({"title": "Access Denied: Just a moment"}).encode("utf-8")
    assert is_store_blocked(json_payload, status=200, headers={"Content-Type": "application/json; charset=utf-8"}) is False

    xml_payload = b"<url><loc>https://www.jarir.com/ae-en/access-denied-123.html</loc></url><!-- Just a moment... -->"
    assert is_store_blocked(xml_payload, status=200, headers={"Content-Type": "application/xml"}) is False

    large_html = ("<html><body>Access Denied " + ("x" * LARGE_BODY_SKIP_BYTES) + "</body></html>").encode("utf-8")
    assert is_store_blocked(large_html, status=200, headers={"Content-Type": "text/html"}) is False

    small_cf_html = b"<html><title>Just a moment...</title></html>"
    assert is_store_blocked(small_cf_html, status=200, headers={"Content-Type": "text/html"}) is True
    assert is_store_blocked(b"{}", status=403, headers={"Content-Type": "application/json"}) is True
    assert is_store_blocked(json_payload, status=200, headers={"Content-Type": "application/json", "cf-mitigated": "challenge"}) is True


def test_gtm_brand_fallback_when_brand_missing_or_numeric():
    item_missing = parse_product_source(
        _sample_source(brand=None, jarir_brand=None, brand_label=None, manufacturer_label=None, GTM_brand="Sony"),
        country=AE_COUNTRY,
    )
    assert item_missing is not None
    assert item_missing["brand"] == "Sony"

    item_numeric = parse_product_source(
        _sample_source(brand="12345", jarir_brand=None, brand_label=None, manufacturer_label=None, GTM_brand="sony"),
        country=AE_COUNTRY,
    )
    assert item_numeric is not None
    assert item_numeric["brand"] == "Sony"


def test_book_item_with_isbn13_and_missing_optional_fields():
    book_src = {
        "sku": "27177",
        "status": 1,
        "name": "Clean Code: A Handbook of Agile Software Craftsmanship",
        "bar_code1": "12345678",
        "bar_code2": "9780132350884",
        "final_price": 149.0,
        "regular_price": 149.0,
        "is_stock_available": True,
        "url_path": "clean-code-27177.html",
        "category": [{"level": 1, "name": "Books"}],
    }
    item = parse_product_source(book_src, country=AE_COUNTRY)
    assert item is not None
    assert item["express_delivery"] is False
    assert item["rating"] is None
    assert item["rating_count"] is None
    assert item["model_number"] is None

    attrs = json.loads(item["raw_attributes_json"])
    assert attrs["gtin"] == "9780132350884"
    assert attrs["ean_or_upc"] == "9780132350884"
    assert attrs["breadcrumbs"] == ["Books"]

    record = ScrapedListingRecord.from_product_detail(ProductDetail(**item)).to_backend_dict()
    assert record["IsPrimeOrExpress"] is False


def test_compute_retry_backoff_and_clamping():
    d0 = compute_retry_backoff(0, base_delay=2.0, max_delay=30.0, jitter=0.5)
    d1 = compute_retry_backoff(1, base_delay=2.0, max_delay=30.0, jitter=0.5)
    d2 = compute_retry_backoff(2, base_delay=2.0, max_delay=30.0, jitter=0.5)
    d_max = compute_retry_backoff(5, base_delay=2.0, max_delay=30.0, jitter=0.5)
    assert d0 == 2.5
    assert d1 == 4.5
    assert d2 == 8.5
    assert d_max == 30.0

    # Respects numeric Retry-After and clamps at max_delay
    assert compute_retry_backoff(0, retry_after="12", base_delay=2.0, max_delay=30.0) == 12.0
    assert compute_retry_backoff(0, retry_after="120", base_delay=2.0, max_delay=30.0) == 30.0


def test_product_spider_errback_logs_http_status(caplog):
    spider = ProductSpider(skus="666718", save_to_redis="false")
    resp = TextResponse(
        url="https://www.jarir.com/api/catalogv2/product/store/ae-en/sku/666718/size/40",
        status=429,
        body="Too Many Requests",
        encoding="utf-8",
    )
    failure = Failure(HttpError(resp, "Ignoring non-200 response"))
    with caplog.at_level("ERROR"):
        spider.handle_request_error(failure)
    assert "status=429" in caplog.text
    assert "666718" in caplog.text


def test_middleware_retries_status_zero_and_empty_200(monkeypatch):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    class FakeSession:
        def __init__(self, status_code, content):
            self._status_code = status_code
            self._content = content

        async def request(self, **kwargs):
            return SimpleNamespace(
                url=kwargs["url"],
                status_code=self._status_code,
                content=self._content,
                headers={"Content-Type": "application/json"},
            )

        async def close(self):
            pass

    mw = CurlCffiDownloaderMiddleware(warmup_enabled=False, retry_backoff_base=2.0, retry_backoff_max=30.0)
    mw.session = FakeSession(status_code=0, content=b"")
    req = Request(url="https://www.jarir.com/api/catalogv2/product/store/ae-en/sku/666718/size/40")
    resp_zero = asyncio.run(mw.process_request(req))
    assert resp_zero.status == 503
    assert mw._force_rotate is True
    assert len(sleeps) == 1 and sleeps[0] >= 2.0

    mw._force_rotate = False
    mw.session = FakeSession(status_code=200, content=b"   ")
    resp_empty = asyncio.run(mw.process_request(req))
    assert resp_empty.status == 503
    assert mw._force_rotate is True
    assert len(sleeps) == 2 and sleeps[1] >= 2.0


def test_middleware_enforces_download_delay():
    mw = CurlCffiDownloaderMiddleware(
        warmup_enabled=False,
        download_delay=0.05,
        randomize_download_delay=False,
    )

    async def run_three():
        t0 = time.monotonic()
        await mw._wait_download_delay()
        await mw._wait_download_delay()
        await mw._wait_download_delay()
        return time.monotonic() - t0

    elapsed = asyncio.run(run_three())
    assert elapsed >= 0.09


def test_middleware_refcounted_rotation_never_closes_inflight_session(monkeypatch):
    events = []
    created_sessions = []

    class SlowFakeSession:
        def __init__(self, idx):
            self.idx = idx
            self.closed = False
            self.in_flight = 0

        async def request(self, **kwargs):
            if self.closed:
                raise RuntimeError("Session is closed, cannot send request.")
            self.in_flight += 1
            events.append(("start", self.idx))
            try:
                await asyncio.sleep(0.05 if self.idx == 1 else 0.01)
                if self.closed:
                    raise RuntimeError("Session is closed, cannot send request.")
                return SimpleNamespace(
                    url=kwargs["url"],
                    status_code=200,
                    content=b'{"ok": true}',
                    headers={"Content-Type": "application/json"},
                )
            finally:
                self.in_flight -= 1
                events.append(("end", self.idx))

        async def close(self):
            assert self.in_flight == 0, f"Session {self.idx} closed with {self.in_flight} in-flight request(s)!"
            self.closed = True
            events.append(("close", self.idx))

    async def fake_create_and_warmup(proxy):
        s = SlowFakeSession(len(created_sessions) + 1)
        created_sessions.append(s)
        return s

    mw = CurlCffiDownloaderMiddleware(warmup_enabled=False, rotate_every=1, download_delay=0.0)
    monkeypatch.setattr(mw, "_create_and_warmup_session", fake_create_and_warmup)

    async def run_concurrent():
        req1 = Request(url="https://www.jarir.com/api/catalogv2/product/store/ae-en/sku/1/size/40")
        req2 = Request(url="https://www.jarir.com/api/catalogv2/product/store/ae-en/sku/2/size/40")
        req3 = Request(url="https://www.jarir.com/api/catalogv2/product/store/ae-en/sku/3/size/40")
        res1, res2, res3 = await asyncio.gather(
            mw.process_request(req1),
            mw.process_request(req2),
            mw.process_request(req3),
        )
        await mw.spider_closed()
        return res1, res2, res3

    res1, res2, res3 = asyncio.run(run_concurrent())
    assert [res1.status, res2.status, res3.status] == [200, 200, 200]
    assert len(created_sessions) == 3
    assert all(s.closed for s in created_sessions)
    # Session 1 must finish its request BEFORE being closed
    assert events.index(("end", 1)) < events.index(("close", 1))
    assert events.index(("start", 2)) < events.index(("end", 1))


def test_jarir_loop_b_converts_storefront_url_to_batch_api(monkeypatch):
    monkeypatch.setenv("SCRAPY_SETTINGS_MODULE", "jarir.settings")
    settings = get_project_settings()
    crawler = Crawler(ProductSpider, settings)
    spider = ProductSpider.from_crawler(
        crawler,
        countries="ae",
        urls="https://www.jarir.com/ae-en/sample-phone-666718.html",
        save_to_redis="false",
    )
    targets = spider._load_direct_targets()
    assert len(targets) == 1
    assert "/api/catalogv2/" in targets[0]["url"]
    assert "666718" in targets[0]["url"]

    req = spider._make_pdp_request({"sku": "batch:ae:1234", "url": "https://www.jarir.com/ae-en/sample-item-666717.html", "country_code": "ae"})
    assert req is not None
    assert "/api/catalogv2/" in req.url
    assert "666717" in req.url


def test_jarir_countries_all_default_and_refresh_bypass(monkeypatch):
    from unittest.mock import MagicMock

    monkeypatch.setenv("SCRAPY_SETTINGS_MODULE", "jarir.settings")
    settings = get_project_settings()
    crawler = Crawler(ProductSpider, settings)

    # Bare Redis daemon defaults to all 5 countries
    spider = ProductSpider.from_crawler(crawler, save_to_redis="false")
    assert set(spider.target_countries.keys()) == {"ae", "sa", "kw", "qa", "bh"}

    # -a countries=all expands to all 5 countries
    spider_all = ProductSpider.from_crawler(crawler, countries="all", save_to_redis="false")
    assert set(spider_all.target_countries.keys()) == {"ae", "sa", "kw", "qa", "bh"}

    # Refresh bypasses seen_keys/is_crawled and same SKU is isolated per country
    mock_svc = MagicMock()
    spider.redis_service = mock_svc
    spider.target_countries = {k: v for k, v in spider.target_countries.items() if k in ("ae", "sa")}
    spider.seen_keys = {("ae", "123")}
    mock_svc.is_crawled.side_effect = lambda store, cc, sku: cc == "ae"
    mock_svc.pop_crawl_targets.side_effect = [
        [
            {"sku": "123", "country_code": "ae"},
            {"sku": "123", "country_code": "ae", "job_type": "refresh"},
        ],
        [],
        [
            {"sku": "123", "country_code": "sa"},
        ],
        [],
    ]
    batch = spider._pop_redis_batch()
    assert [(b["country_code"], b["sku"], b.get("job_type")) for b in batch] == [
        ("ae", "123", "refresh"),
        ("sa", "123", None),
    ]
