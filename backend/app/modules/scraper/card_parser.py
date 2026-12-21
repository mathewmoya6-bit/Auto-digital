"""Conservative extraction of vehicle data from public inventory cards.

Reads only data present in publicly accessible inventory HTML or JSON-LD.
It does not bypass bot checks, authentication, or access controls.
"""
import hashlib
import json
import re
from typing import Any, Dict, Iterable, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag


MAKES = (
    "Mercedes-Benz", "Land Rover", "Rolls-Royce", "Aston Martin",
    "Mitsubishi Fuso", "Volkswagen", "Range Rover", "Alfa Romeo",
    "Toyota", "Nissan", "Honda", "Subaru", "Mazda", "Suzuki",
    "Isuzu", "BMW", "Audi", "Ford", "Hyundai", "Kia", "Lexus",
    "Volvo", "Peugeot", "Renault", "Jeep", "Porsche", "Daihatsu",
    "Mitsubishi", "Chevrolet", "Citroen", "Fiat", "Jaguar", "Mini",
    "Tesla", "Tata", "Mahindra", "Hino", "Bentley", "Ferrari",
)
PRICE_RE = re.compile(r"(?:KShs?|KES)\.?\s*([\d,]+(?:\.\d+)?)", re.I)
YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
MILEAGE_RE = re.compile(r"\b([\d,]+)\s*(?:km|kms|kilomet(?:er|re)s?)\b", re.I)
ENGINE_RE = re.compile(r"\b([\d,]{3,5})\s*cc\b", re.I)
TOWNS = (
    "Nairobi", "Mombasa", "Kisumu", "Nakuru", "Eldoret", "Kiambu",
    "Thika", "Ruiru", "Rongai", "Embu", "Busia", "Nyeri", "Meru",
    "Machakos", "Kajiado", "Ngong", "Kakamega", "Kitale", "Kisii",
)


def _text(node: Tag) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def _vehicle_identity(raw: str) -> tuple[str, Optional[str], Optional[int], Optional[str]]:
    value = re.sub(r"^\s*\d+\s*Pics?\s*", "", raw, flags=re.I)
    value = re.sub(r"\bView\s+Details?\b.*$", "", value, flags=re.I).strip()
    value = re.sub(r"\b(?:KShs?|KES)\.?\s*[\d,.]+", " ", value, flags=re.I)
    value = re.sub(r"\s+", " ", value).strip(" -|:")
    for candidate in sorted(MAKES, key=len, reverse=True):
        match = re.search(rf"\b{re.escape(candidate)}\b", value, re.I)
        if not match:
            continue
        make = candidate
        tail = value[match.end():].strip(" -|:")
        year_match = YEAR_RE.search(tail)
        if year_match:
            year = int(year_match.group(1))
            model = tail[:year_match.start()].strip(" -|:")
            title = f"{make} {model} {year}".strip()
        else:
            year = None
            model = re.split(r"\s+", tail)[0] if tail else ""
            title = f"{make} {model}".strip()
        return title[:500], make, year, model or None

    year_match = YEAR_RE.search(value)
    year = int(year_match.group(1)) if year_match else None
    title = value[:500].strip()
    return title, None, year, None


def _normal_path(url: str) -> str:
    return urlparse(url)._replace(query="", fragment="").path.rstrip("/").lower()


def _find_anchor(soup: BeautifulSoup, listing_url: str):
    target_path = _normal_path(listing_url)
    target_slug = target_path.rsplit("/", 1)[-1]
    for anchor in soup.find_all("a", href=True):
        href = urljoin(listing_url, str(anchor.get("href") or "").strip())
        path = _normal_path(href)
        if path == target_path or (target_slug and path.endswith("/" + target_slug)):
            return anchor
    return None


def _jsonld_items(soup: BeautifulSoup) -> Iterable[dict]:
    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            continue
        stack = parsed if isinstance(parsed, list) else [parsed]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                yield item
                graph = item.get("@graph")
                if isinstance(graph, list):
                    stack.extend(graph)


def _jsonld_listing(soup: BeautifulSoup, listing_url: str, source_name: str) -> Optional[Dict[str, Any]]:
    target_path = _normal_path(listing_url)
    for item in _jsonld_items(soup):
        item_url = item.get("url") or item.get("@id")
        if isinstance(item_url, dict):
            item_url = item_url.get("@id")
        if item_url and _normal_path(urljoin(listing_url, str(item_url))) != target_path:
            continue
        name = item.get("name") or item.get("headline")
        offers = item.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if not isinstance(offers, dict):
            offers = {}
        price_raw = offers.get("price") or item.get("price")
        currency = offers.get("priceCurrency") or "KES"
        try:
            price = int(float(re.sub(r"[^\d.]", "", str(price_raw))))
        except (TypeError, ValueError):
            continue
        if not name or price <= 0:
            continue
        title, make, year, model = _vehicle_identity(str(name))
        image = item.get("image")
        if isinstance(image, list):
            image = image[0] if image else None
        if isinstance(image, dict):
            image = image.get("url")
        slug = urlparse(listing_url).path.rstrip("/").rsplit("/", 1)[-1]
        return {
            "listing_id": slug or hashlib.sha256(listing_url.encode()).hexdigest()[:20],
            "title": title or str(name)[:500],
            "url": listing_url,
            "price": price,
            "currency": str(currency or "KES").upper(),
            "make": make,
            "model": model,
            "year": year,
            "mileage": None,
            "engine_size": None,
            "fuel_type": None,
            "transmission": None,
            "location": "Kenya",
            "condition": None,
            "seller_name": source_name.title(),
            "seller_type": None,
            "image_url": urljoin(listing_url, str(image)) if image else None,
        }
    return None


def parse_vehicle_card(
    soup: BeautifulSoup,
    listing_url: str,
    source_name: str,
) -> Optional[Dict[str, Any]]:
    """Parse a public result card, with JSON-LD as a safe fallback."""
    anchor = _find_anchor(soup, listing_url)
    if anchor is None:
        return _jsonld_listing(soup, listing_url, source_name)

    # Search several ancestors. The first matching ancestor can be too small
    # (title only) or too large (whole result grid), so choose the smallest
    # ancestor containing both a plausible title and a visible price.
    candidates = []
    for parent in anchor.parents:
        if not isinstance(parent, Tag) or parent.name in {"body", "html"}:
            break
        candidate_text = _text(parent)
        if not candidate_text or len(candidate_text) > 2200:
            continue
        if PRICE_RE.search(candidate_text):
            candidates.append((len(candidate_text), parent, candidate_text))
    if candidates:
        _, card, card_text = min(candidates, key=lambda entry: entry[0])
    else:
        card = anchor
        card_text = _text(anchor)

    anchor_text = _text(anchor)
    title, make, year, model = _vehicle_identity(anchor_text)
    # CTA-only links and image-only anchors are common; use the card's text.
    if not title or len(title) < 5 or re.fullmatch(r"(view|details?|more|read more)", title, re.I):
        title, make, year, model = _vehicle_identity(card_text)
    if not title or len(title) < 4:
        return _jsonld_listing(soup, listing_url, source_name)

    price_match = PRICE_RE.search(card_text) or PRICE_RE.search(anchor_text)
    if not price_match:
        return _jsonld_listing(soup, listing_url, source_name)
    try:
        price = int(float(price_match.group(1).replace(",", "")))
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None

    year_match = YEAR_RE.search(card_text)
    year = year or (int(year_match.group(1)) if year_match else None)
    mileage_match = MILEAGE_RE.search(card_text)
    engine_match = ENGINE_RE.search(card_text)
    lower = card_text.lower()
    fuel = next((x for x in ("Petrol", "Diesel", "Hybrid", "Electric", "CNG", "LPG") if x.lower() in lower), None)
    transmission = "Automatic" if re.search(r"\bautomatic\b", lower) else ("Manual" if re.search(r"\bmanual\b", lower) else None)
    location = next((town for town in TOWNS if re.search(rf"\b{re.escape(town)}\b", card_text, re.I)), "Kenya")
    path = urlparse(listing_url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1]
    listing_id = re.sub(r"[^A-Za-z0-9_-]", "", slug)[:180] or hashlib.sha256(listing_url.encode()).hexdigest()[:20]

    image = card.find("img") if isinstance(card, Tag) else None
    image_url = None
    if image:
        image_url = image.get("src") or image.get("data-src") or image.get("data-lazy-src") or image.get("data-original")
        if image_url:
            image_url = urljoin(listing_url, str(image_url))

    return {
        "listing_id": listing_id,
        "title": title,
        "url": listing_url,
        "price": price,
        "currency": "KES",
        "make": make,
        "model": model,
        "year": year,
        "mileage": int(mileage_match.group(1).replace(",", "")) if mileage_match else None,
        "engine_size": int(engine_match.group(1).replace(",", "")) if engine_match else None,
        "fuel_type": fuel,
        "transmission": transmission,
        "location": location,
        "condition": "Used" if any(x in lower for x in ("used", "locally used", "foreign used")) else None,
        "seller_name": source_name.title(),
        "seller_type": None,
        "image_url": image_url,
    }
