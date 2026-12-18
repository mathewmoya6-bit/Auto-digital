import asyncio
import json
from types import SimpleNamespace

from bs4 import BeautifulSoup

from app.modules.scraper.autochek import AutochekScraper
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
