import asyncio
import json
from types import SimpleNamespace

from bs4 import BeautifulSoup

from app.modules.scraper.autochek import AutochekScraper
from app.modules.scraper.cheki import ChekiScraper
from app.modules.scraper.jiji import JijiScraper
from app.modules.scraper.usedcars import UsedCarsScraper
from app.modules.scraper.card_parser import parse_vehicle_card
import app.modules.scraper.worker as worker_module


def test_autochek_extracts_only_kenyan_vehicle_detail_urls():
    scraper = AutochekScraper()
    try:
        soup = BeautifulSoup(
            """
            <a href="/ke/cars-for-sale">All cars</a>
            <a href="/ke/cars-for-sale/honda">Honda category</a>
            <a href="/ke/cars-for-sale/volkswagen/polo/qSC5poyyu">Polo listing</a>
            <a href="/ke/cars-for-sale/nissan/note/1bE8fC3WJ">Note listing</a>
            <a href="https://example.com/ke/cars-for-sale/a/b/c">External link</a>
            """,
            "html.parser",
        )

        urls = scraper._extract_listing_urls(soup)

        assert len(urls) == 2
        assert all(url.startswith("https://autochek.africa/ke/cars-for-sale/") for url in urls)
        assert any(url.endswith("/qSC5poyyu") for url in urls)
    finally:
        asyncio.run(scraper.close())


def test_autochek_reads_sale_price_and_specs_from_product_jsonld():
    scraper = AutochekScraper()
    try:
        product = {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "Volkswagen Polo - 2018",
            "description": (
                "Foreign 2018 Volkswagen Polo with 70845 km mileage. "
                "5-cylinder engine, automatic transmission, petrol fuel type."
            ),
            "image": ["https://media.autochek.africa/file/test.webp"],
            "offers": {"price": 1715000, "priceCurrency": "KES"},
        }
        soup = BeautifulSoup(
            "<h1>Volkswagen Polo - 2018</h1>"
            f'<script type="application/ld+json">{json.dumps(product)}</script>',
            "html.parser",
        )

        assert scraper._extract_price(soup) == 1715000
        details = scraper._extract_vehicle_details(soup)
        assert details["year"] == 2018
        assert details["mileage"] == 70845
        assert details["fuel_type"] == "Petrol"
        assert details["transmission"] == "Automatic"
        assert scraper._extract_images(soup) == ["https://media.autochek.africa/file/test.webp"]
    finally:
        asyncio.run(scraper.close())


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows

    def select(self, *_args, **_kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class _FakeSupabase:
    def table(self, name):
        assert name == "market_sources"
        return _FakeQuery(
            [
                {"id": 1, "name": "jiji", "enabled": False},
                {"id": 2, "name": "cheki", "enabled": False},
                {"id": 3, "name": "autochek", "enabled": True},
                {"id": 7, "name": "beepbeep", "enabled": False},
            ]
        )


def test_run_all_uses_only_enabled_sources(monkeypatch):
    monkeypatch.setattr(worker_module, "get_supabase", lambda: _FakeSupabase())
    monkeypatch.setattr(worker_module, "VehicleLookup", lambda: object())
    worker = worker_module.ScraperWorker()
    called = []

    async def fake_run_source(source, **_kwargs):
        called.append(source)
        return {
            "status": "completed",
            "listings_found": 1,
            "listings_saved": 1,
            "listings_failed": 0,
            "deactivated": 0,
        }

    worker.run_source = fake_run_source
    result = asyncio.run(worker.run_all(parallel=False))

    assert called == ["autochek"]
    assert result["status"] == "success"
    assert result["sources_run"] == 1
    assert result["total_saved"] == 1



def test_jiji_current_nested_vehicle_url_and_card_are_parsed():
    url = "https://jiji.co.ke/nakuru/cars/toyota-corolla-fielder-2014-black-gsW30e0d2FFJ7j47cuPJAkp2.html"
    html = """
    <article class="listing-card">
      <a href="/nakuru/cars/toyota-corolla-fielder-2014-black-gsW30e0d2FFJ7j47cuPJAkp2.html">
        <h3>Toyota Corolla Fielder 2014 Black</h3>
      </a>
      <span class="price">KSh 1,250,000</span>
      <span>Automatic Petrol 85,000 km</span>
    </article>
    """
    scraper = JijiScraper()
    try:
        soup = BeautifulSoup(html, "html.parser")
        urls = scraper._extract_listing_urls(soup)
        assert url in urls
        listing = parse_vehicle_card(soup, url, "jiji")
        assert listing is not None
        assert listing["price"] == 1250000
        assert listing["make"] == "Toyota"
        assert listing["year"] == 2014
    finally:
        asyncio.run(scraper.close())


def test_cheki_current_vehicle_route_and_kes_card_are_parsed():
    url = "https://cheki.co.ke/vehicle/toyota-town-ace-2010-petrol"
    html = """
    <article class="vehicle-card">
      <a href="/vehicle/toyota-town-ace-2010-petrol">
        <h3>Toyota Town Ace 2010 Petrol</h3>
      </a>
      <span>KES 670,000</span>
      <span>1,500 CC</span>
      <span>Embu</span>
    </article>
    """
    scraper = ChekiScraper()
    try:
        soup = BeautifulSoup(html, "html.parser")
        assert url in scraper._extract_listing_urls(soup)
        listing = parse_vehicle_card(soup, url, "cheki")
        assert listing is not None
        assert listing["price"] == 670000
        assert listing["make"] == "Toyota"
        assert listing["year"] == 2010
    finally:
        asyncio.run(scraper.close())


def test_usedcars_uuid_vehicle_route_and_ksh_card_are_parsed():
    url = "https://www.usedcars.co.ke/toyota-land-cruiser-2020-for-sale-b0cc0ea2-c98e-45d2-bd01-c701535238d5"
    html = """
    <article class="car-listing">
      <a href="/toyota-land-cruiser-2020-for-sale-b0cc0ea2-c98e-45d2-bd01-c701535238d5">
        <h3>21 Pics Toyota Land Cruiser 2020 Japan Petrol Automatic 62600 Km 4600 cc 4WD</h3>
      </a>
      <span>Ksh. 8,382,253</span>
    </article>
    """
    scraper = UsedCarsScraper()
    try:
        soup = BeautifulSoup(html, "html.parser")
        assert scraper._listing_links(soup) == [url]
        listing = parse_vehicle_card(soup, url, "usedcars")
        assert listing is not None
        assert listing["price"] == 8382253
        assert listing["make"] == "Toyota"
        assert listing["year"] == 2020
    finally:
        asyncio.run(scraper.close())
