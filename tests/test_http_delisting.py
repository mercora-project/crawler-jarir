import json
from unittest.mock import MagicMock
from scrapy.crawler import Crawler
from scrapy.http import TextResponse
from scrapy.utils.project import get_project_settings

from jarir.middlewares import is_store_blocked
from jarir.pipelines import RedisIngestionPipeline
from jarir.services.tools import sanitize_currency_and_prices
from jarir.spiders.product_spider import ProductSpider


def _make_spider(monkeypatch):
    monkeypatch.setenv("SCRAPY_SETTINGS_MODULE", "jarir.settings")
    settings = get_project_settings()
    crawler = Crawler(ProductSpider, settings)
    spider = ProductSpider.from_crawler(crawler, countries="ae", save_to_redis="false")
    return spider, crawler


def test_middleware_does_not_flag_404_or_410_as_blocked():
    assert is_store_blocked(b"Access Denied", status=404) is False
    assert is_store_blocked(b"Access Denied", status=410) is False
    assert is_store_blocked(b"Access Denied", status=403) is True


def test_refresh_404_410_and_empty_api_emit_oos_while_discovery_drops(monkeypatch):
    spider, _ = _make_spider(monkeypatch)

    for status in (404, 410):
        req_r = spider._make_pdp_request({"sku": "666718", "country_code": "ae", "job_type": "refresh"})
        out_r = list(spider.parse_pdp(TextResponse(url=req_r.url, status=status, body="not found", encoding="utf-8", request=req_r)))
        assert len(out_r) == 1
        assert out_r[0].in_stock is False
        assert out_r[0].current_price is None
        assert json.loads(out_r[0].raw_attributes_json)["availability_reason"] == f"http_{status}"

        req_d = spider._make_pdp_request({"sku": "666718", "country_code": "ae"})
        assert list(spider.parse_pdp(TextResponse(url=req_d.url, status=status, body="not found", encoding="utf-8", request=req_d))) == []

    req_empty = spider._make_pdp_request({"sku": "666718", "country_code": "ae", "job_type": "refresh"})
    out_empty = list(spider.parse_pdp(TextResponse(url=req_empty.url, status=200, body=json.dumps({"data": {"hits": {"hits": []}}}), encoding="utf-8", request=req_empty)))
    assert len(out_empty) == 1
    assert out_empty[0].in_stock is False
    assert json.loads(out_empty[0].raw_attributes_json)["availability_reason"] == "api_not_found"

    # 403 / CF challenge never emits OOS
    req_403 = spider._make_pdp_request({"sku": "666718", "country_code": "ae", "job_type": "refresh"})
    assert list(spider.parse_pdp(TextResponse(url=req_403.url, status=403, body="Access Denied", encoding="utf-8", request=req_403))) == []


def test_pipeline_pushes_refresh_oos_and_drops_currency_mismatch(monkeypatch):
    spider, crawler = _make_spider(monkeypatch)
    crawler.spider = spider
    pipeline = RedisIngestionPipeline.from_crawler(crawler)
    pipeline.save_to_redis = True
    pipeline.push_to_backend_queue = True
    mock_svc = MagicMock()
    pipeline.redis_service = mock_svc

    oos = spider._build_refresh_oos_item({"sku": "666718", "url": "https://www.jarir.com/ae-en/x-666718.html", "title": "Book"}, spider.target_countries["ae"], "api_not_found")
    pipeline.process_item(oos)
    mock_svc.push_to_ingestion_queue.assert_called_once()
    assert json.loads(mock_svc.push_to_ingestion_queue.call_args.args[0])["InStock"] is False

    mock_svc.reset_mock()
    oos.currency = "SAR"
    pipeline.process_item(oos)
    mock_svc.push_to_ingestion_queue.assert_not_called()
    assert sanitize_currency_and_prices(0, 50, True, "AED", "AED") == (None, None, False)
