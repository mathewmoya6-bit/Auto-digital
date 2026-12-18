# app/modules/scraper/autochek.py
# ================================================================
# Auto-D Kenya - Autochek Vehicle Scraper
# ================================================================
# TYPE: MODULE - Autochek.co.ke listing scraper
# ================================================================

import logging
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

# FIXED: Import from base_scraper, not base
from app.modules.scraper.base_scraper import BaseScraper

logger = logging.getLogger(__name__)


class AutochekScraper(BaseScraper):
    """
    Autochek.co.ke vehicle listing scraper.
    
    Extracts:
    - Vehicle listings from search results
    - Detailed vehicle information from individual pages
    - Pricing, specifications, and seller details
    """

    def __init__(self):
        """Initialize Autochek scraper."""
        # FIXED: Call super with required parameters
        super().__init__(
            source_name="autochek",
            base_url="https://autochek.africa"
        )
        self.search_url = f"{self.base_url}/ke/cars-for-sale"

    # ============================================================
    # MAIN SCRAPE METHODS
    # ============================================================

    async def scrape(
        self,
        pages: int = 3,
        limit_per_page: int = 20,
    ) -> Dict[str, Any]:
        """
        Scrape Autochek vehicle listings.
        
        Args:
            pages: Number of pages to scrape
            limit_per_page: Listings per page
            
        Returns:
            Dict[str, Any]: Scraped listings and metadata
        """
        try:
            logger.info(f"Starting Autochek scrape: {pages} pages, {limit_per_page} per page")
            
            all_listings = []
            total_listings = 0
            failed_pages = 0
            
            for page_num in range(1, pages + 1):
                try:
                    logger.info(f"Scraping Autochek page {page_num}/{pages}")
                    
                    # Build URL with pagination
                    if page_num == 1:
                        url = self.search_url
                    else:
                        url = f"{self.search_url}?page={page_num}"
                    
                    # Fetch page - FIXED: use fetch_soup directly
                    soup = await self.fetch_soup(url)
                    
                    if soup is None:
                        logger.warning(f"Failed to fetch Autochek page {page_num}")
                        failed_pages += 1
                        continue
                    
                    # Parse listing URLs from page
                    listing_urls = self._extract_listing_urls(soup)[:limit_per_page]
                    
                    if not listing_urls:
                        logger.warning(f"No listings found on Autochek page {page_num}")
                        failed_pages += 1
                        continue
                    
                    logger.info(f"Found {len(listing_urls)} listing URLs on page {page_num}")
                    
                    # Process each listing
                    for listing_url in listing_urls:
                        try:
                            listing = await self._parse_listing(listing_url)
                            if listing:
                                all_listings.append(listing)
                                total_listings += 1
                        except Exception as e:
                            logger.debug(f"Failed to parse listing {listing_url}: {e}")
                            continue
                    
                    # Respect rate limits
                    await self._rate_limit()
                    
                except Exception as e:
                    logger.error(f"Error scraping Autochek page {page_num}: {e}")
                    failed_pages += 1
                    continue
            
            logger.info(f"Autochek scrape complete: {total_listings} listings from {pages - failed_pages} pages")
            
            return {
                "listings": all_listings,
                "total_listings": total_listings,
                "pages_scraped": pages - failed_pages,
                "pages_failed": failed_pages,
                "source": "autochek",
                "scraped_at": datetime.now(timezone.utc).isoformat(),
            }
            
        except Exception as e:
            logger.exception(f"Autochek scrape failed: {e}")
            return {
                "listings": [],
                "total_listings": 0,
                "pages_scraped": 0,
                "pages_failed": pages,
                "source": "autochek",
                "error": str(e),
            }

    def _extract_listing_urls(self, soup: BeautifulSoup) -> List[str]:
        """
        Extract listing URLs from search results page.
        
        Args:
            soup: BeautifulSoup object of the page
            
        Returns:
            List[str]: List of listing URLs
        """
        listing_urls = []
        
        selectors = [
            "a[href*='/ke/cars-for-sale/']",
            "a[href*='/cars-for-sale/']",
            "a.listing-link",
            "a.vehicle-link",
            "a.car-link",
            "a.product-link",
            ".vehicle-card a",
            ".listing-card a",
            ".car-card a",
        ]
        
        for selector in selectors:
            try:
                elements = soup.select(selector)
                for element in elements:
                    href = element.get("href")
                    if not href:
                        continue
                    
                    # Build full URL
                    if href.startswith("/"):
                        url = urljoin(self.base_url, href)
                    else:
                        url = href
                    
                    # Autochek's current Kenya catalogue uses
                    # /ke/cars-for-sale/{make}/{model}/{listing-id}.
                    parsed = urlparse(url)
                    path_parts = [part for part in parsed.path.strip("/").split("/") if part]
                    is_autochek_host = parsed.netloc.lower() in {
                        "autochek.africa",
                        "www.autochek.africa",
                    }
                    is_vehicle_detail = (
                        is_autochek_host
                        and len(path_parts) >= 5
                        and path_parts[0].lower() == "ke"
                        and path_parts[1].lower() == "cars-for-sale"
                    )
                    if is_vehicle_detail and url not in listing_urls:
                        listing_urls.append(url)
                        
            except Exception as e:
                logger.debug(f"Error extracting listing URLs with selector {selector}: {e}")
                continue
        
        # Limit to a reasonable number
        return listing_urls[:200]

    # ============================================================
    # PARSE INDIVIDUAL LISTING
    # ============================================================

    async def _parse_listing(self, url: str) -> Optional[Dict[str, Any]]:
        """
        Parse a single Autochek vehicle listing.
        """
        try:
            # FIXED: use fetch_soup directly
            soup = await self.fetch_soup(url)
            
            if soup is None:
                return None
            
            title = self._extract_title(soup)
            if not title:
                return None
            
            make, model = self._extract_make_model(title)
            details = self._extract_vehicle_details(soup)
            
            listing = {
                "listing_id": self._extract_listing_id(url, soup),
                "title": title,
                "url": url,
                "price": self._extract_price(soup),
                "currency": "KES",
                "make": make,
                "model": model,
                "year": details.get("year"),
                "mileage": details.get("mileage"),
                "engine_size": details.get("engine_size"),
                "fuel_type": details.get("fuel_type"),
                "transmission": details.get("transmission"),
                "body_type": details.get("body_type"),
                "location": self._extract_location(soup),
                "seller_name": self._extract_seller_name(soup),
                "seller_type": self._extract_seller_type(soup),
                "condition": self._extract_condition(soup),
                "description": self._extract_description(soup),
                "images": self._extract_images(soup),
                "scraped_at": datetime.now(timezone.utc).isoformat(),
            }
            
            return listing
            
        except Exception as e:
            logger.exception(f"Failed parsing listing {url}: {e}")
            return None

    # ============================================================
    # STRUCTURED PRODUCT DATA
    # ============================================================

    @staticmethod
    def _extract_product_schema(soup: BeautifulSoup) -> Dict[str, Any]:
        """Return the Product object from Autochek's JSON-LD, when present."""
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            raw = script.string or script.get_text()
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue

            candidates = payload if isinstance(payload, list) else [payload]
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                graph = candidate.get("@graph")
                if isinstance(graph, list):
                    candidates.extend(item for item in graph if isinstance(item, dict))
                item_type = candidate.get("@type", [])
                if isinstance(item_type, str):
                    item_type = [item_type]
                if "Product" in item_type or (
                    candidate.get("offers") and candidate.get("name")
                ):
                    return candidate
        return {}

    # ============================================================
    # PRICE
    # ============================================================

    def _extract_price(self, soup: BeautifulSoup) -> Optional[int]:
        """Extract the listed sale price, preferring structured Product data."""
        product = self._extract_product_schema(soup)
        offers = product.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if isinstance(offers, dict) and offers.get("price") is not None:
            price = self.parse_price(str(offers.get("price")))
            if price:
                return int(price)

        selectors = [
            ".price",
            ".vehicle-price",
            ".listing-price",
            "[itemprop='price']",
            ".amount",
            ".price-value",
            "span.price",
            "div.price",
        ]
        
        for selector in selectors:
            try:
                element = soup.select_one(selector)
                if element:
                    # FIXED: use parse_price directly
                    price = self.parse_price(element.get_text(" ", strip=True))
                    if price:
                        return int(price)
            except Exception:
                continue
        
        # FIXED: use parse_price directly
        return self.parse_price(soup.get_text(" ", strip=True))

    # ============================================================
    # DESCRIPTION
    # ============================================================

    def _extract_description(self, soup: BeautifulSoup) -> str:
        """Extract listing description."""
        schema_description = self.clean_text(
            str(self._extract_product_schema(soup).get("description") or "")
        )
        if len(schema_description) > 20:
            return schema_description

        selectors = [
            ".description",
            ".vehicle-description",
            ".listing-description",
            ".product-description",
            ".details",
            ".overview",
        ]
        
        for selector in selectors:
            try:
                element = soup.select_one(selector)
                if element:
                    # FIXED: use clean_text directly
                    text = self.clean_text(element.get_text(" ", strip=True))
                    if len(text) > 20:
                        return text
            except Exception:
                continue
        
        meta = soup.find("meta", attrs={"name": "description"})
        if meta:
            # FIXED: use clean_text directly
            return self.clean_text(meta.get("content", ""))
        
        return ""

    # ============================================================
    # IMAGES
    # ============================================================

    def _extract_images(self, soup: BeautifulSoup) -> List[str]:
        """Extract image URLs."""
        images = []
        schema_images = self._extract_product_schema(soup).get("image") or []
        if isinstance(schema_images, str):
            schema_images = [schema_images]
        for image_url in schema_images:
            if isinstance(image_url, str):
                absolute = urljoin(self.base_url, image_url)
                if absolute not in images:
                    images.append(absolute)

        selectors = [
            "img",
            ".gallery img",
            ".vehicle-gallery img",
            ".swiper img",
        ]
        
        for selector in selectors:
            try:
                for img in soup.select(selector):
                    src = img.get("src") or img.get("data-src") or img.get("data-lazy")
                    if not src:
                        continue
                    src = urljoin(self.base_url, src)
                    if src not in images:
                        images.append(src)
            except Exception:
                continue
        
        return images

    # ============================================================
    # SELLER
    # ============================================================

    def _extract_seller_name(self, soup: BeautifulSoup) -> str:
        """Extract seller name."""
        selectors = [
            ".dealer-name",
            ".seller-name",
            ".vendor-name",
            ".dealer",
        ]
        
        for selector in selectors:
            try:
                element = soup.select_one(selector)
                if element:
                    # FIXED: use clean_text directly
                    text = self.clean_text(element.get_text(" ", strip=True))
                    if text:
                        return text
            except Exception:
                continue
        
        return "Autochek"

    def _extract_seller_type(self, soup: BeautifulSoup) -> str:
        """Extract seller type."""
        text = soup.get_text(" ", strip=True).lower()
        
        if "dealer" in text:
            return "Dealer"
        if "private seller" in text:
            return "Private"
        
        return "Dealer"

    # ============================================================
    # TITLE
    # ============================================================

    def _extract_title(self, soup: BeautifulSoup) -> str:
        """Extract vehicle title."""
        selectors = [
            "h1",
            ".vehicle-title",
            ".listing-title",
            ".product-title",
            ".car-title",
        ]
        
        for selector in selectors:
            try:
                element = soup.select_one(selector)
                if element:
                    # FIXED: use clean_text directly
                    title = self.clean_text(element.get_text(" ", strip=True))
                    if title:
                        return title
            except Exception:
                continue
        
        product_name = self._extract_product_schema(soup).get("name")
        if product_name:
            return self.clean_text(str(product_name))

        meta = soup.find("meta", property="og:title")
        if meta:
            # FIXED: use clean_text directly
            return self.clean_text(meta.get("content", ""))
        
        if soup.title:
            # FIXED: use clean_text directly
            return self.clean_text(soup.title.get_text())
        
        return ""

    # ============================================================
    # MAKE / MODEL
    # ============================================================

    def _extract_make_model(self, title: str) -> tuple[str, str]:
        """Extract make and model from title."""
        if not title:
            return "", ""
        
        makes = [
            "Toyota", "Nissan", "Mazda", "Subaru", "Honda",
            "Suzuki", "Mitsubishi", "Mercedes", "Mercedes-Benz",
            "BMW", "Audi", "Volkswagen", "Lexus", "Hyundai",
            "Kia", "Ford", "Isuzu", "Peugeot", "Land Rover",
            "Range Rover", "Jeep", "Volvo"
        ]
        
        words = title.split()
        
        for i, word in enumerate(words):
            for make in makes:
                if word.lower() == make.split()[0].lower():
                    model = ""
                    if i + 1 < len(words):
                        model = words[i + 1]
                    return make, model
        
        return "", ""

    # ============================================================
    # LOCATION
    # ============================================================

    def _extract_location(self, soup: BeautifulSoup) -> str:
        """Extract vehicle location."""
        selectors = [
            ".location",
            ".vehicle-location",
            ".dealer-location",
            ".address",
            ".city",
        ]
        
        for selector in selectors:
            try:
                element = soup.select_one(selector)
                if element:
                    # FIXED: use clean_text directly
                    location = self.clean_text(element.get_text(" ", strip=True))
                    if location:
                        return location
            except Exception:
                continue
        
        text = soup.get_text(" ", strip=True)
        cities = ["Nairobi", "Mombasa", "Kisumu", "Nakuru", "Eldoret", "Thika", "Machakos", "Kiambu"]
        
        for city in cities:
            if city.lower() in text.lower():
                return city
        
        return "Kenya"

    # ============================================================
    # CONDITION
    # ============================================================

    def _extract_condition(self, soup: BeautifulSoup) -> str:
        """Extract vehicle condition."""
        text = soup.get_text(" ", strip=True).lower()
        
        if "brand new" in text:
            return "New"
        if "used" in text or "pre-owned" in text:
            return "Used"
        
        return "Used"

    # ============================================================
    # LISTING ID
    # ============================================================

    def _extract_listing_id(self, url: str, soup: BeautifulSoup) -> str:
        """Extract listing ID from URL or soup."""
        path = urlparse(url).path
        slug = path.rstrip("/").split("/")[-1]
        
        if slug and len(slug) > 4:
            return slug
        
        meta = soup.find("meta", attrs={"name": "listing-id"})
        if meta:
            value = meta.get("content")
            if value:
                return value
        
        return str(abs(hash(url)))

    # ============================================================
    # VEHICLE DETAILS
    # ============================================================

    def _extract_vehicle_details(self, soup: BeautifulSoup) -> Dict[str, Any]:
        """
        Extract vehicle details from the page.
        
        Returns:
            Dict with year, mileage, engine_size, fuel_type, transmission, body_type
        """
        details = {
            "year": None,
            "mileage": None,
            "engine_size": None,
            "fuel_type": None,
            "transmission": None,
            "body_type": None,
        }
        
        # Try to find spec items
        spec_selectors = [
            ".spec-item",
            ".detail-item",
            ".feature-item",
            ".specification-item",
            "li.spec",
        ]
        
        for selector in spec_selectors:
            try:
                items = soup.select(selector)
                for item in items:
                    # FIXED: use clean_text directly
                    text = self.clean_text(item.get_text(" ", strip=True))
                    if not text:
                        continue
                    
                    text_lower = text.lower()
                    
                    # Year
                    if "year" in text_lower or "reg" in text_lower:
                        year_match = re.search(r"\b(19|20)\d{2}\b", text)
                        if year_match:
                            details["year"] = int(year_match.group())
                    
                    # Mileage - FIXED: use parse_mileage
                    if "km" in text_lower or "mileage" in text_lower:
                        mileage_val = self.parse_mileage(text)
                        if mileage_val:
                            details["mileage"] = mileage_val
                    
                    # Engine size - FIXED: use parse_engine_size
                    if "cc" in text_lower or "engine" in text_lower:
                        engine_val = self.parse_engine_size(text)
                        if engine_val:
                            details["engine_size"] = int(engine_val * 1000)  # Convert to cc
                    
                    # Fuel type
                    if "fuel" in text_lower:
                        if "petrol" in text_lower or "gasoline" in text_lower:
                            details["fuel_type"] = "Petrol"
                        elif "diesel" in text_lower:
                            details["fuel_type"] = "Diesel"
                        elif "electric" in text_lower:
                            details["fuel_type"] = "Electric"
                        elif "hybrid" in text_lower:
                            details["fuel_type"] = "Hybrid"
                    
                    # Transmission
                    if "transmission" in text_lower or "gear" in text_lower:
                        if "manual" in text_lower:
                            details["transmission"] = "Manual"
                        elif "automatic" in text_lower or "auto" in text_lower:
                            details["transmission"] = "Automatic"
                        elif "cvt" in text_lower:
                            details["transmission"] = "CVT"
                    
                    # Body type
                    body_types = ["suv", "sedan", "hatchback", "pickup", "van", "truck", "coupe", "convertible", "wagon"]
                    for body in body_types:
                        if body in text_lower:
                            details["body_type"] = body.title()
                            break
            except Exception:
                continue
        
        # Autochek's current product pages expose core vehicle facts in
        # JSON-LD Product.description rather than the older CSS spec cards.
        product_description = str(
            self._extract_product_schema(soup).get("description") or ""
        )
        if product_description:
            description_lower = product_description.lower()

            if details["year"] is None:
                year_match = re.search(r"\\b(19|20)\\d{2}\\b", product_description)
                if year_match:
                    details["year"] = int(year_match.group())

            if details["mileage"] is None:
                mileage_match = re.search(r"([\\d,]+)\\s*km\\b", product_description, re.IGNORECASE)
                if mileage_match:
                    details["mileage"] = self.parse_mileage(mileage_match.group(0))

            if details["fuel_type"] is None:
                for fuel_name in ("petrol", "diesel", "hybrid", "electric"):
                    if re.search(rf"\\b{fuel_name}\\b", description_lower):
                        details["fuel_type"] = fuel_name.title()
                        break

            if details["transmission"] is None:
                if re.search(r"\\bautomatic\\b|\\bauto transmission\\b", description_lower):
                    details["transmission"] = "Automatic"
                elif re.search(r"\\bmanual\\b", description_lower):
                    details["transmission"] = "Manual"
                elif re.search(r"\\bcvt\\b", description_lower):
                    details["transmission"] = "CVT"

        return details
