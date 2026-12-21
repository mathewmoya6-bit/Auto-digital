"""Conservative extraction of vehicle data from public inventory cards.

This parser deliberately does not bypass bot checks, authentication, or access controls.
It only reads listing information already present in the public search-page HTML.
"""
import hashlib
import re
from typing import Any, Dict, Optional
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


def _vehicle_identity(raw: str) -> tuple[str, str, Optional[int], str]:
    value = re.sub(r"^\s*\d+\s*Pics?\s*", "", raw, flags=re.I)
    value = re.sub(r"\bView Detail\b.*$", "", value, flags=re.I).strip()
    value = re.sub(r"\b(?:KShs?|KES)\.?\s*[\d,.]+.*$", "", value, flags=re.I).strip()
    value = re.sub(r"\s+", " ", value)

    make = ""
    model = ""
    year = None
    for candidate in sorted(MAKES, key=len, reverse=True):
        match = re.search(rf"\b{re.escape(candidate)}\b", value, re.I)
        if not match:
            continue
        make = candidate
        tail = value[match.end():].strip(" -|:")
        year_match = YEAR_RE.search(tail)
        if year_match:
            year = int(year_match.group(1))
            model = tail[:year_match.start()].strip(" -|")
            title = f"{make} {model} {year}".strip()
        else:
            model = re.split(r"\s+", tail)[0] if tail else ""
            title = f"{make} {model}".strip()
        return title[:500], make, year, model
    year_match = YEAR_RE.search(value)
    if year_match:
        year = int(year_match.group(1))
        value = value[:year_match.end()]
    return value[:500], make, year, model


def parse_vehicle_card(
    soup: BeautifulSoup,
    listing_url: str,
    source_name: str,
) -> Optional[Dict[str, Any]]:
    """Parse a public listing card matching listing_url; return None if weak."""
    target = urljoin(listing_url, listing_url)
    anchor = None
    for candidate in soup.find_all("a", href=True):
        href = urljoin(listing_url, str(candidate.get("href") or "").strip())
        if urlparse(href)._replace(query="", fragment="").geturl().rstrip("/") == target.rstrip("/"):
            anchor = candidate
            break
    if anchor is None:
        # Compare normalized paths as some sites change www/non-www hosts.
        target_path = urlparse(target).path.rstrip("/")
        for candidate in soup.find_all("a", href=True):
            href = urljoin(listing_url, str(candidate.get("href") or "").strip())
            if urlparse(href).path.rstrip("/") == target_path:
                anchor = candidate
                break
    if anchor is None:
        return None

    card = anchor
    card_text = _text(anchor)
    for parent in anchor.parents:
        if not isinstance(parent, Tag) or parent.name in {"body", "html"}:
            break
        candidate_text = _text(parent)
        if len(candidate_text) > 1800:
            break
        if PRICE_RE.search(candidate_text):
            card = parent
            card_text = candidate_text
            break
        if len(candidate_text) > len(card_text):
            card = parent
            card_text = candidate_text

    anchor_text = _text(anchor)
    title, make, year, model = _vehicle_identity(anchor_text or card_text)
    if not title or len(title) < 4:
        title, make, year, model = _vehicle_identity(card_text)
    if not title or len(title) < 4:
        return None

    price_match = PRICE_RE.search(card_text) or PRICE_RE.search(anchor_text)
    if not price_match:
        return None
    try:
        price = int(float(price_match.group(1).replace(",", "")))
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None

    year = year or (int(YEAR_RE.search(card_text).group(1)) if YEAR_RE.search(card_text) else None)
    mileage_match = MILEAGE_RE.search(card_text)
    engine_match = ENGINE_RE.search(card_text)
    lower = card_text.lower()
    fuel = next((x for x in ("Petrol", "Diesel", "Hybrid", "Electric", "CNG", "LPG") if x.lower() in lower), None)
    transmission = "Automatic" if re.search(r"\bautomatic\b", lower) else ("Manual" if re.search(r"\bmanual\b", lower) else None)
    location = next((town for town in TOWNS if re.search(rf"\b{re.escape(town)}\b", card_text, re.I)), "Kenya")
    path = urlparse(listing_url).path.rstrip("/")
    slug = path.split("/")[-1] or listing_url
    listing_id = re.sub(r"[^A-Za-z0-9_-]", "", slug)[:180] or hashlib.sha256(listing_url.encode()).hexdigest()[:20]

    image = card.find("img") if isinstance(card, Tag) else None
    image_url = None
    if image:
        image_url = image.get("src") or image.get("data-src") or image.get("data-lazy-src")
        if image_url:
            image_url = urljoin(listing_url, str(image_url))

    return {
        "listing_id": listing_id,
        "title": title,
        "url": listing_url,
        "price": price,
        "currency": "KES",
        "make": make or None,
        "model": model or None,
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
