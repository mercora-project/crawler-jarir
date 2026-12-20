import os
from dotenv import load_dotenv
from jarir.services.contracts import get_store_id

load_dotenv()

STORE_NAME = "jarir"
BOT_NAME = "jarir"

SPIDER_MODULES = ["jarir.spiders"]
NEWSPIDER_MODULE = "jarir.spiders"

ROBOTSTXT_OBEY = False
USER_AGENT = None
DEFAULT_REQUEST_HEADERS = {
    "Accept": "application/json, application/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-AE,en;q=0.9",
}

TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"

CURL_CFFI_IMPERSONATE = "chrome"
PROXY_ENV_VAR = "MERCORA_PROXY_AE"
PROXY_ROTATE_EVERY = 15
SESSION_WARMUP_ENABLED = True
SESSION_WARMUP_URL = "https://www.jarir.com/ae-en/"
DOWNLOAD_TIMEOUT = 20

CONCURRENT_REQUESTS = 2
CONCURRENT_REQUESTS_PER_DOMAIN = 2
DOWNLOAD_DELAY = 0.75
DOWNLOAD_DELAY_JITTER = 0.5

AUTOTHROTTLE_ENABLED = True
AUTOTHROTTLE_START_DELAY = 0.75
AUTOTHROTTLE_MAX_DELAY = 30.0
AUTOTHROTTLE_TARGET_CONCURRENCY = 2.0

RETRY_ENABLED = True
RETRY_TIMES = 4
RETRY_HTTP_CODES = [403, 429, 500, 502, 503, 504]
RETRY_BACKOFF_BASE = 2.0
RETRY_BACKOFF_MAX = 30.0

DOWNLOADER_MIDDLEWARES = {
    "scrapy.downloadermiddlewares.httpcompression.HttpCompressionMiddleware": None,
    "jarir.middlewares.CurlCffiDownloaderMiddleware": 543,
}

ITEM_PIPELINES = {
    "jarir.pipelines.RedisIngestionPipeline": 400,
}

SAVE_TO_REDIS = True
PUSH_TO_BACKEND_QUEUE = True
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))
REDIS_KEY_PREFIX = "mercora"
BACKEND_QUEUE_KEY = "mercora:scraped_listings_queue"

BATCH_SIZE = 40
DEFAULT_COUNTRIES = ["ae"]
MAX_PAGES_PER_CATEGORY = int(os.getenv("MAX_PAGES_PER_CATEGORY", "20"))
MAX_CONSECUTIVE_EMPTY_PAGES = 2
CRAWL_SUBCATEGORIES = True
MAX_SUBCATEGORY_DEPTH = int(os.getenv("MAX_SUBCATEGORY_DEPTH", "2"))
QUEUE_IDLE_TIMEOUT = 0.0
DAEMON_MAX_RUNTIME_SECONDS = int(os.getenv("DAEMON_MAX_RUNTIME_SECONDS", "172800"))
DAEMON_POLL_INTERVAL_SECONDS = float(os.getenv("DAEMON_POLL_INTERVAL_SECONDS", "2.0"))
SEEN_RESET_IDLE_SECONDS = int(os.getenv("SEEN_RESET_IDLE_SECONDS", "180"))

COUNTRIES = {
    "ae": {
        "code": "ae",
        "name": "Jarir Bookstore (AE)",
        "store": "ae-en",
        "prefix": "ae-en",
        "domain": "www.jarir.com",
        "currency": "AED",
        "accept_language": "en-AE,en;q=0.9",
        "sitemap_url": "https://www.jarir.com/ae-en/sitemap_ae_en.xml",
        "store_id": get_store_id("jarir", "ae"),
    },
    "sa": {
        "code": "sa",
        "name": "Jarir Bookstore (SA)",
        "store": "sa-en",
        "prefix": "sa-en",
        "domain": "www.jarir.com",
        "currency": "SAR",
        "accept_language": "en-SA,en;q=0.9",
        "sitemap_url": "https://www.jarir.com/sa-en/sitemap_sa_en.xml",
        "store_id": get_store_id("jarir", "sa"),
    },
    "kw": {
        "code": "kw",
        "name": "Jarir Bookstore (KW)",
        "store": "kw-en",
        "prefix": "kw-en",
        "domain": "www.jarir.com",
        "currency": "KWD",
        "accept_language": "en-KW,en;q=0.9",
        "sitemap_url": "https://www.jarir.com/kw-en/sitemap_kw_en.xml",
        "store_id": get_store_id("jarir", "kw"),
    },
    "qa": {
        "code": "qa",
        "name": "Jarir Bookstore (QA)",
        "store": "qa-en",
        "prefix": "qa-en",
        "domain": "www.jarir.com",
        "currency": "QAR",
        "accept_language": "en-QA,en;q=0.9",
        "sitemap_url": "https://www.jarir.com/qa-en/sitemap_qa_en.xml",
        "store_id": get_store_id("jarir", "qa"),
    },
    "bh": {
        "code": "bh",
        "name": "Jarir Bookstore (BH)",
        "store": "bh-en",
        "prefix": "bh-en",
        "domain": "www.jarir.com",
        "currency": "BHD",
        "accept_language": "en-BH,en;q=0.9",
        "sitemap_url": "https://www.jarir.com/bh-en/sitemap_bh_en.xml",
        "store_id": get_store_id("jarir", "bh"),
    },
}

IGNORED_BRANDS = {"generic", "unbranded", "no brand", "oem", "unknown", "other"}
CATEGORIES = {}

LOG_LEVEL = "INFO"
FEED_EXPORT_ENCODING = "utf-8"
