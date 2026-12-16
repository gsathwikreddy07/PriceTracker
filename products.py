import json
import re
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


@dataclass(frozen=True)
class Product:
    title: str
    image: str | None
    currency: str
    price: Decimal | None
    list_price: Decimal | None
    availability: str


def symbol(currency):
    return {"USD": "$", "INR": "₹"}[currency]


def amount(node, currency):
    if not node:
        return None
    hidden = node.select_one(".a-offscreen")
    text = hidden.get_text(strip=True) if hidden else ""
    if not text:
        whole = node.select_one(".a-price-whole")
        if not whole:
            return None
        prefix = node.select_one(".a-price-symbol")
        text = (prefix.get_text(strip=True) if prefix else "") + whole.get_text(strip=True).rstrip(".")
        fraction = node.select_one(".a-price-fraction")
        if fraction:
            text += "." + fraction.get_text(strip=True)
    text = re.sub(r"\s+", "", text)
    match = re.fullmatch(r"(US\$|USD|INR|₹|\$)?([0-9,]+(?:\.\d{1,2})?)", text)
    if not match:
        return None
    allowed = {"$", "US$", "USD"} if currency == "USD" else {"₹", "INR"}
    if match[1] and match[1] not in allowed:
        raise ValueError("Unexpected listing currency")
    value = Decimal(match[2].replace(",", ""))
    return value if 0 < value < 10**12 else None


def parse_product(html, currency):
    soup = BeautifulSoup(html, "html.parser")
    title = soup.select_one("#productTitle")
    if not title or not title.get_text(strip=True):
        raise ValueError("Missing Amazon product title")
    image = soup.select_one("#landingImage, #imgBlkFront, #main-image")
    src = (image.get("data-old-hires") or image.get("src")) if image else None
    if src and (not src.startswith("https://") or urlsplit(src).hostname not in
                {"m.media-amazon.com", "images-na.ssl-images-amazon.com", "images-eu.ssl-images-amazon.com"}):
        src = None
    stock = soup.select_one("#availability, #outOfStock")
    availability = stock.get_text(" ", strip=True) if stock else ""
    unavailable = bool(re.search(r"unavailable|out of stock|not in stock", availability, re.I))
    price = original = None
    areas = soup.select("#corePriceDisplay_desktop_feature_div, #corePrice_feature_div, #corePriceDisplay_mobile_feature_div")
    for area in areas:
        if unavailable:
            break
        for offer in area.select(".a-price:not(.a-text-price):not([data-a-strike])"):
            price = amount(offer, currency)
            if price:
                break
        if price:
            break
    if price:
        for area in areas:
            reference = amount(area.select_one(".apex-basisprice-value"), currency)
            if reference and reference >= price:
                original = reference
                break
    if not price and not unavailable:
        raise ValueError("No current offer found")
    return Product(title.get_text(" ", strip=True), src, currency, price, original,
                   availability or "Offer available")


def parse_flipkart(html):
    soup = BeautifulSoup(html, "html.parser")
    for block in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(block.get_text())
        except ValueError:
            continue
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("@type") != "Product" or not entry.get("name"):
                continue
            offers = entry.get("offers")
            if isinstance(offers, list):
                offers = next((item for item in offers if isinstance(item, dict)), None)
            if not isinstance(offers, dict) or offers.get("priceCurrency") != "INR":
                continue
            unavailable = str(offers.get("availability", "")).endswith(("OutOfStock", "SoldOut", "Discontinued"))
            price = None
            if not unavailable:
                value = str(offers.get("price", ""))
                if not re.fullmatch(r"[0-9]{1,12}(?:[.][0-9]{1,2})?", value) or Decimal(value) <= 0:
                    continue
                price = Decimal(value)
            image = entry.get("image")
            if isinstance(image, list):
                image = next(iter(image), None)
            if not isinstance(image, str) or not re.match(r"https://[a-z0-9-]+[.]flixcart[.]com/", image):
                image = None
            return Product(str(entry["name"]), image, "INR", price, None,
                           "Out of stock" if unavailable else "Offer available")
    raise ValueError("No supported Flipkart offer found")


def fetch_product(url):
    parts = urlsplit(url)
    flipkart = parts.hostname in {"flipkart.com", "www.flipkart.com"}
    if parts.scheme != "https" or parts.username or parts.port not in (None, 443):
        raise ValueError("Invalid product URL")
    if flipkart and "/p/" not in parts.path:
        raise ValueError("Use a Flipkart product link")
    if not flipkart and parts.hostname not in {"amazon.in", "www.amazon.in", "amazon.com", "www.amazon.com"}:
        raise ValueError("Use a full Amazon product link.")
    currency = "USD" if parts.hostname.endswith(".com") else "INR"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9" if currency == "USD" else "en-IN,en;q=0.9",
    }
    retries = Retry(total=2, backoff_factor=0.6, status_forcelist=(502, 503, 504),
                    respect_retry_after_header=False, raise_on_status=False)
    with requests.Session() as client:
        client.mount("https://", HTTPAdapter(max_retries=retries))
        response = client.get(url, headers=headers, timeout=(4, 10), allow_redirects=False)
    response.raise_for_status()
    return parse_flipkart(response.content) if flipkart else parse_product(response.content, currency)
