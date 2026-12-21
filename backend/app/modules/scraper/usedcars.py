# Auto-D Kenya - UsedCars.co.ke scraper

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from app.modules.scraper.base_scraper import BaseScraper
from app.modules.scraper.card_parser import parse_vehicle_card

logger = logging.getLogger(__name__)


class UsedCarsScraper(BaseScraper):
    """Scraper for public vehicle adverts on UsedCars.co.ke."""

    LISTING_PATH = re.compile(
        r"/[^/?#]+-for-sale-[0-9a-f]{8}-[0-9a-f-]{27,}(?:[/?#]|$)",
        re.IGNORECASE,
    )
    EXCLUDED_PATHS = (
        "/login", "/register", "/sell", "/contact", "/about",
        "/blog", "/terms", "/privacy", "/dealers",
    )

    def __init__(self):
        super().__init__(
            source_name="usedcars",
            base_url="https://www.usedcars.co.ke",
        )
        self.search_url = "https://www.usedcars.co.ke/cars-for-sale"

    def _listing_links(self, soup: BeautifulSoup) -> List[str]:
        urls: Set[str] = set()
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "").strip()
            url = self.absolute_url(href)
            parsed = urlparse(url)
            if parsed.netloc.lower() not in {"www.usedcars.co.ke", "usedcars.co.ke"}:
                continue
            if any(part in parsed.path.lower() for part in self.EXCLUDED_PATHS):
                continue
            if self.LISTING_PATH.search(parsed.path):
                urls.add(f"{parsed.scheme}://{parsed.netloc}{parsed.path}")
        return sorted(urls)

    @staticmethod
    def _json_ld(soup: BeautifulSoup) -> List[dict]:
        records = []
        for tag in soup.select('script[type="application/ld+json"]'):
            raw = tag.string or tag.get_text()
            if not raw:
                continue
            try:
                value = json.loads(raw)
            except (TypeError, ValueError):
                continue
            stack = value if isinstance(value, list) else [value]
            while stack:
                item = stack.pop()
                if isinstance(item, list):
                    stack.extend(item)
                elif isinstance(item, dict):
                    records.append(item)
                    graph = item.get("@graph")
                    if isinstance(graph, list):
                        stack.extend(graph)
        return records

    def _parse_page(self, url: str, soup: BeautifulSoup) -> Optional[Dict[str, Any]]:
        title = ""
        h1 = soup.find("h1")
        if h1:
            title = self.clean_text(h1.get_text(" ", strip=True))
        if not title:
            meta = soup.find("meta", property="og:title")
            if meta:
                title = self.clean_text(meta.get("content"))
        if not title:
            title_tag = soup.find("title")
            if title_tag:
                title = self.clean_text(title_tag.get_text(" ", strip=True))
        for separator in (" | ", " - ", " – "):
            if separator in title:
                title = title.split(separator)[0].strip()
                break

        text = self.clean_text(soup.get_text(" ", strip=True))
        if not title or len(title) < 3:
            return None

        price = None
        price_patterns = (
            r"Ksh\.?\s*([\d,]+(?:\.\d+)?)",
            r"KES\s*([\d,]+(?:\.\d+)?)",
        )
        for pattern in price_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                price = self.parse_price(match.group(1))
                if price:
                    break

        year = self.parse_year(title + " " + text[:1200])
        mileage = self.parse_mileage(text)
        engine_match = re.search(r"\b([0-9,]{3,5})\s*cc\b", text, re.IGNORECASE)
        engine_size = None
        if engine_match:
            try:
                engine_size = int(engine_match.group(1).replace(",", ""))
            except ValueError:
                pass

        lower = text.lower()
        fuel_type = next((v for v in ("Petrol", "Diesel", "Hybrid", "Electric") if v.lower() in lower), None)
        transmission = "Automatic" if "automatic" in lower else ("Manual" if "manual" in lower else None)
        body_types = ("SUV", "Sedan", "Hatchback", "Wagon", "Van", "Bus", "Truck", "Pickup")
        body_type = next((v for v in body_types if v.lower() in lower), None)

        make = ""
        model = ""
        makes = (
            "Mercedes-Benz", "Land Rover", "Mitsubishi", "Volkswagen",
            "Toyota", "Nissan", "Honda", "Subaru", "Mazda", "Suzuki",
            "Isuzu", "BMW", "Audi", "Ford", "Hyundai", "Kia", "Lexus",
            "Volvo", "Peugeot", "Renault", "Jeep", "Porsche", "Daihatsu",
        )
        for candidate in makes:
            match = re.search(rf"\b{re.escape(candidate)}\b\s+([A-Za-z0-9-]+)", title, re.IGNORECASE)
            if match:
                make, model = candidate, match.group(1)
                break

        parsed = urlparse(url)
        slug = parsed.path.rstrip("/").split("/")[-1]
        uuid_match = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27,})$", slug, re.IGNORECASE)
        listing_id = uuid_match.group(1) if uuid_match else hashlib.sha256(url.encode()).hexdigest()[:20]

        return {
            "listing_id": listing_id,
            "title": title,
            "url": url,
            "price": price,
            "currency": "KES",
            "make": make or None,
            "model": model or None,
            "year": year,
            "mileage": mileage,
            "engine_size": engine_size,
            "fuel_type": fuel_type,
            "transmission": transmission,
            "body_type": body_type,
            "location": "Kenya",
            "condition": "Used" if "used" in lower or "locally used" in lower else None,
            "seller_name": None,
            "seller_type": None,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
        }

    async def scrape(self, pages: int = 3, limit_per_page: int = 20) -> Dict[str, Any]:
        listings: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        pages_scraped = 0
        try:
            for page in range(1, pages + 1):
                url = self.search_url if page == 1 else f"{self.search_url}?page={page}"
                try:
                    soup = await self.fetch_soup(url)
                except Exception as exc:
                    logger.warning("UsedCars page %s fetch failed: %s", page, exc)
                    continue

                links = self._listing_links(soup)
                logger.info("UsedCars page %s exposed %s detail URLs", page, len(links))
                if not links:
                    if page == 1:
                        raise RuntimeError("UsedCars.co.ke returned no recognised vehicle detail URLs")
                    break

                pages_scraped += 1
                for detail_url in links[:limit_per_page]:
                    try:
                        # Public result cards expose the key vehicle fields. Parse these first;
                        # detail pages are a fallback when card data is incomplete.
                        listing = parse_vehicle_card(soup, detail_url, self.source_name)
                        if not listing:
                            detail_soup = await self.fetch_soup(detail_url)
                            listing = self._parse_page(detail_url, detail_soup)
                        if listing and listing["listing_id"] not in seen:
                            seen.add(listing["listing_id"])
                            listings.append(listing)
                    except Exception as exc:
                        logger.debug("UsedCars detail parse failed for %s: %s", detail_url, exc)

                if len(links) < limit_per_page:
                    break

            if not listings:
                raise RuntimeError(
                    "UsedCars.co.ke pages loaded but no vehicle detail pages could be parsed"
                )

            return {
                "status": "success",
                "source": self.source_name,
                "listings": listings,
                "listings_found": len(listings),
                "pages_scraped": pages_scraped,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
        finally:
            await self.close()
