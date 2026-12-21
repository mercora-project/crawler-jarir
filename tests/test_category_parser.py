from scrapy.crawler import Crawler
from scrapy.http import TextResponse
from scrapy.utils.project import get_project_settings

from jarir.parsers import (
    BATCH_SIZE,
    build_batch_api_url,
    chunk_skus,
    extract_sku_from_url,
    extract_skus_from_product_sitemap,
    make_batch_sku,
    parse_sitemap_index_for_product_sitemaps,
)
from jarir.spiders.category_url_spider import CategoryUrlSpider


def test_parse_sitemap_index_filters_product_sitemaps():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://www.jarir.com/ae-en/sitemap_ae_en_category_1.xml</loc></sitemap>
      <sitemap><loc>https://www.jarir.com/ae-en/sitemap_ae_en_product_1.xml</loc></sitemap>
      <sitemap><loc>https://www.jarir.com/ae-en/sitemap_ae_en_product_2.xml</loc></sitemap>
      <sitemap><loc>https://www.jarir.com/ae-en/sitemap_ae_en_product_1.xml</loc></sitemap>
      <sitemap><loc>https://www.jarir.com/ae-en/sitemap_ae_en_brand_1.xml</loc></sitemap>
    </sitemapindex>
    """
    result = parse_sitemap_index_for_product_sitemaps(xml)
    assert result == [
        "https://www.jarir.com/ae-en/sitemap_ae_en_product_1.xml",
        "https://www.jarir.com/ae-en/sitemap_ae_en_product_2.xml",
    ]


def test_extract_sku_from_url_variants():
    assert extract_sku_from_url("https://www.jarir.com/ae-en/apple-iphone-16-666718.html") == "666718"
    assert extract_sku_from_url("https://www.jarir.com/ae-en/product%20name%20666717.html") == "666717"
    assert extract_sku_from_url("https://www.jarir.com/ae-en/books/ABC123.html") == "ABC123"
    assert extract_sku_from_url("https://www.jarir.com/ae-en/some-product-666784.html?utm_source=x") == "666784"
    assert extract_sku_from_url("https://www.jarir.com/ae-en/category/smartphones") is None


def test_extract_skus_and_chunking():
    urls = [f"<url><loc>https://www.jarir.com/ae-en/item-{i}.html</loc></url>" for i in range(1, 86)]
    # Add duplicate
    urls.append("<url><loc>https://www.jarir.com/ae-en/item-5.html</loc></url>")
    xml = f"<urlset>{''.join(urls)}</urlset>"

    skus = extract_skus_from_product_sitemap(xml)
    assert len(skus) == 85
    assert skus[0] == "1"
    assert skus[-1] == "85"

    chunks = chunk_skus(skus, batch_size=BATCH_SIZE)
    assert [len(c) for c in chunks] == [40, 40, 5]


def test_build_batch_api_url_and_sku():
    url = build_batch_api_url("ae-en", ["666718", "666717", "666784"])
    assert url == "https://www.jarir.com/api/catalogv2/product/store/ae-en/sku/666718,666717,666784/size/40"

    b1 = make_batch_sku("ae", ["666718", "666717"])
    b2 = make_batch_sku("ae", ["666718", "666717"])
    b3 = make_batch_sku("ae", ["666718", "666784"])
    assert b1 == b2
    assert b1 != b3
    assert b1.startswith("batch:ae:")


def test_category_url_spider_emits_batch_discovered_items(monkeypatch):
    monkeypatch.setenv("SCRAPY_SETTINGS_MODULE", "jarir.settings")
    settings = get_project_settings()
    crawler = Crawler(CategoryUrlSpider, settings)
    spider = CategoryUrlSpider.from_crawler(crawler, countries="sa", save_to_redis="false")
    assert spider.target_countries[0]["store"] == "sa-en"
    assert spider.target_countries[0]["currency"] == "SAR"

    idx_xml = """<sitemapindex>
      <sitemap><loc>https://www.jarir.com/sa-en/sitemap_sa_en_product_1.xml</loc></sitemap>
      <sitemap><loc>https://www.jarir.com/sa-en/sitemap_sa_en_misc_1.xml</loc></sitemap>
    </sitemapindex>"""
    idx_resp = TextResponse(
        url="https://www.jarir.com/sa-en/sitemap_sa_en.xml",
        body=idx_xml,
        encoding="utf-8",
    )
    idx_resp.request = spider._build_job_requests(spider.target_countries)[0]
    next_reqs = list(spider.parse_sitemap_index(idx_resp))
    assert len(next_reqs) == 1
    assert next_reqs[0].url == "https://www.jarir.com/sa-en/sitemap_sa_en_product_1.xml"

    prod_xml = "<urlset>" + "".join(
        f"<url><loc>https://www.jarir.com/sa-en/prod-{i}.html</loc></url>" for i in range(1, 46)
    ) + "</urlset>"
    prod_resp = TextResponse(
        url=next_reqs[0].url,
        body=prod_xml,
        encoding="utf-8",
    )
    prod_resp.request = next_reqs[0]
    items = list(spider.parse_product_sitemap(prod_resp))
    assert len(items) == 2
    assert items[0].country_code == "sa"
    assert items[0].currency == "SAR"
    assert "/api/catalogv2/product/store/sa-en/sku/" in items[0].url
    assert items[0].url.endswith("/size/40")
    assert not hasattr(items[0], "specifications")
    assert not hasattr(items[0], "seller_name")


def test_category_urls_daemon_stays_alive_and_consumes_start_url_trigger(monkeypatch):
    from unittest.mock import MagicMock
    import pytest
    from scrapy.exceptions import DontCloseSpider

    monkeypatch.setenv("SCRAPY_SETTINGS_MODULE", "jarir.settings")
    settings = get_project_settings()
    crawler = Crawler(CategoryUrlSpider, settings)

    spider = CategoryUrlSpider.from_crawler(crawler, countries="ae", save_to_redis="true")
    mock_svc = MagicMock()
    mock_svc.get_start_url_key.return_value = "mercora:jarir:start_url"
    mock_svc.pop_start_job.side_effect = [None, {"country": "sa"}]
    spider.redis_service = mock_svc
    spider.daemon_mode = True
    spider.daemon_poll_interval = 0.0
    spider.crawler.engine = MagicMock()

    with pytest.raises(DontCloseSpider):
        spider.spider_idle()
    assert spider.crawler.engine.crawl.call_count == 0

    with pytest.raises(DontCloseSpider):
        spider.spider_idle()
    assert spider.crawler.engine.crawl.call_count == 1
    assert spider.active_job_countries == ["sa"]

    one_shot_spider = CategoryUrlSpider.from_crawler(crawler, countries="ae", one_shot="true")
    assert one_shot_spider.daemon_mode is False
    assert one_shot_spider.spider_idle() is None

    dry_spider = CategoryUrlSpider.from_crawler(crawler, countries="ae", save_to_redis="false")
    assert dry_spider.daemon_mode is False
    assert dry_spider.spider_idle() is None
