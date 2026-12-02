"""Value cleaning shared by ingestion and checks."""
from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from . import config

_WS = re.compile(r"\s+")
_ML_ID = re.compile(r"\b(MLM[U]?-?\d{6,})", re.IGNORECASE)


def text(value: str | None) -> str:
    """Trim and collapse whitespace; keeps case and punctuation."""
    return _WS.sub(" ", (value or "")).strip()


def key(value: str | None) -> str:
    """Lowercase, no punctuation, single spaces: for comparing wording."""
    v = re.sub(r"[^\w\s|]", " ", text(value).lower())
    return _WS.sub(" ", v).strip()


def match_type(value: str | None) -> str | None:
    v = text(value).lower().replace(" ", "_")
    return v or None


def yes_no(value: str | None) -> bool | None:
    v = text(value).lower()
    if v in ("yes", "y", "true", "1"):
        return True
    if v in ("no", "n", "false", "0"):
        return False
    return None


def number(value: str | None) -> float | None:
    try:
        return float(text(value))
    except ValueError:
        return None


def timestamp(value: str | None) -> datetime | None:
    v = text(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(v, fmt)
        except ValueError:
            continue
    return None


def domain(url: str | None) -> str:
    netloc = urlparse(text(url)).netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def retailer(url: str | None) -> tuple[str | None, bool]:
    """Return (retailer name, in the competitor list?) for a competitor URL."""
    host = domain(url)
    domains: dict = config.rules()["competitor_domains"]
    for d, name in domains.items():
        if host == d or host.endswith("." + d):
            return name, True
    return (host or None), False


def listing_id(url: str | None) -> str | None:
    """The retailer's own listing ID from the URL, where it can be read reliably."""
    u = text(url)
    host = domain(u)
    if "mercadolibre" in host:
        m = _ML_ID.search(u)
        return m.group(1).upper().replace("-", "") if m else None
    # HEB, La Comer and similar VTEX stores end the product path in "-<id>/p".
    m = re.search(r"-(\d+)/p(?:[/?#]|$)", u)
    if m:
        return m.group(1)
    return None


def s3_expiry(url: str) -> datetime | None:
    """Expiry time of a pre-signed S3 URL (X-Amz-Date + X-Amz-Expires)."""
    from datetime import timedelta, timezone

    q = parse_qs(urlparse(url).query)
    try:
        signed = datetime.strptime(q["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return signed + timedelta(seconds=int(q["X-Amz-Expires"][0]))
    except (KeyError, ValueError, IndexError):
        return None


def condition(value: str | None) -> str:
    """Map a condition word (English or Spanish) to new|refurbished|renewed|used|open_box. Missing = new."""
    v = key(value)
    if not v:
        return "new"
    # Longest term first and whole words only, so "seminuevo" is not read as "nuevo".
    terms = sorted(((w, c) for c, ws in config.rules()["conditions"].items() for w in ws),
                   key=lambda t: len(t[0]), reverse=True)
    for word, canonical in terms:
        if re.search(rf"\b{re.escape(word)}\b", v):
            return canonical
    return v
