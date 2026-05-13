"""Tolerant parsers for Apify actor outputs.

Apify actors for the same platform (Amazon, Etsy) vary in their JSON shape.
Each parser tries multiple candidate field names and returns a normalized
`RawProduct`. If a record is unparseable, parsers raise `UnparseableRecord`
and the ingest layer skips + logs that record (not the whole run).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class UnparseableRecord(ValueError):
    pass


@dataclass(frozen=True)
class RawProduct:
    platform: str
    platform_product_id: str
    title: str | None
    price_cents: int | None
    rating: float | None
    review_count: int | None
    url: str | None
    image_url: str  # remote URL; ingest downloads it


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        v = d.get(k)
        if v not in (None, "", []):
            return v
    return None


def _to_cents(price: Any) -> int | None:
    if price is None:
        return None
    if isinstance(price, dict):
        # {"value": 19.99} or {"amount": ...}
        price = _first(price, "value", "amount", "current", "price")
    try:
        return int(round(float(price) * 100))
    except (TypeError, ValueError):
        return None


def _to_int(v: Any) -> int | None:
    if v is None:
        return None
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _to_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_amazon(record: dict[str, Any]) -> RawProduct:
    asin = _first(record, "asin", "ASIN", "productId", "id")
    if not asin:
        raise UnparseableRecord("missing asin/productId")
    image = _first(record, "thumbnailImage", "image", "mainImage", "imageUrl")
    if image is None:
        images = _first(record, "images", "imageUrls", "galleryImages")
        if isinstance(images, list) and images:
            first = images[0]
            image = first if isinstance(first, str) else _first(first or {}, "url", "src")
    if not image:
        raise UnparseableRecord("missing image url")

    return RawProduct(
        platform="amazon",
        platform_product_id=str(asin),
        title=_first(record, "title", "name"),
        price_cents=_to_cents(_first(record, "price", "currentPrice", "priceRaw")),
        rating=_to_float(_first(record, "stars", "rating", "ratingValue")),
        review_count=_to_int(_first(record, "reviewsCount", "reviewCount", "ratingsTotal")),
        url=_first(record, "url", "productUrl", "link"),
        image_url=str(image),
    )


def parse_etsy(record: dict[str, Any]) -> RawProduct:
    listing_id = _first(record, "listingId", "id", "listing_id")
    if not listing_id:
        raise UnparseableRecord("missing listingId/id")
    image = _first(record, "image", "primaryImage", "thumbnail")
    if image is None:
        images = _first(record, "images", "imageUrls")
        if isinstance(images, list) and images:
            first = images[0]
            image = first if isinstance(first, str) else _first(first or {}, "url", "src")
    if not image:
        raise UnparseableRecord("missing image url")
    return RawProduct(
        platform="etsy",
        platform_product_id=str(listing_id),
        title=_first(record, "title", "name"),
        price_cents=_to_cents(_first(record, "price", "priceUsd")),
        rating=_to_float(_first(record, "rating", "averageRating")),
        review_count=_to_int(_first(record, "reviewCount", "numReviews", "totalReviews")),
        url=_first(record, "url", "listingUrl"),
        image_url=str(image),
    )


PARSERS: dict[str, Callable[[dict[str, Any]], RawProduct]] = {
    "amazon": parse_amazon,
    "etsy": parse_etsy,
}


def parse(platform: str, record: dict[str, Any]) -> RawProduct:
    fn = PARSERS.get(platform)
    if not fn:
        raise UnparseableRecord(f"no parser for platform '{platform}'")
    return fn(record)
