"""Deterministic identity evidence read from URLs and titles (added after the 2 Dec human-vs-agent delta).

- Barcodes: a walmart.com.mx product URL is /ip/<GTIN>, often zero-padded and without the final check digit
  (/ip/00750630625440 for EAN 7506306254404). Competitor URLs and pages often carry the full EAN or a SKU.
  A barcode match is strong evidence that two listings are the same product (3AZQBQ, 3UZCNR, 1XZBH9).
- Units in a listing: "x3", "pack of 3", "paquete de 3", "3-pack" in a title or URL mean a multi-pack (80B70X).
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlparse

from .. import config

_DIGITS = re.compile(r"(?<!\d)(\d{8,14})(?!\d)")
_WM_IP = re.compile(r"/ip/(?:[^/]*/)?0*(\d{8,14})(?!\d)")


def _norm(code: str) -> str:
    return re.sub(r"\D", "", code or "").lstrip("0")


def codes_in_url(url: str | None) -> list[str]:
    """Barcode-like numbers (8 to 14 digits) in a URL; Walmart /ip/ IDs first."""
    url = unquote(url or "")
    out: list[str] = []
    m = _WM_IP.search(urlparse(url).path)
    if m:
        out.append(_norm(m.group(1)))
    for d in _DIGITS.findall(url):
        d = _norm(d)
        if len(d) >= 8 and d not in out:
            out.append(d)
    return out


def codes_in_text(value: str | None) -> list[str]:
    return [_norm(d) for d in _DIGITS.findall(value or "") if len(_norm(d)) >= 8]


def same_code(a: str, b: str) -> bool:
    """Equal after removing leading zeros, or equal once the check digit is dropped from the longer one.
    At least 11 digits must agree, so short store SKUs never match by chance."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a == b:
        return len(a) >= 8
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 11 and len(long_) == len(short) + 1 and long_[:-1] == short


def barcode_match(ref_codes: list[str], oc_codes: list[str]) -> tuple[str, str] | None:
    for r in ref_codes:
        for o in oc_codes:
            if same_code(r, o):
                return r, o
    return None


def _multipack_patterns() -> list[re.Pattern]:
    words = "|".join(re.escape(w) for w in config.rules().get("multipack_words", ["pack", "paquete", "kit"]))
    return [
        # x3, X 3, -x3-  (not 4x4 or 20x30: the x must not follow a digit or letter)
        re.compile(r"(?<![a-z0-9])x\s?(\d{1,2})(?![0-9a-z])", re.IGNORECASE),
        # pack of 3, paquete de 3, kit con 3
        re.compile(rf"\b(?:{words})\s+(?:of|de|con)\s+(\d{{1,2}})\b", re.IGNORECASE),
        # 3-pack, 3 pack, 3pk
        re.compile(r"(?<![\d.])(\d{1,2})[\s-]?(?:pack|pk)\b", re.IGNORECASE),
    ]


def units_stated(*texts: str | None) -> int | None:
    """Largest multi-pack count (>= 2) stated in titles or URL slugs; None when none is stated."""
    found: list[int] = []
    for t in texts:
        t = unquote(t or "").replace("-", " ").replace("_", " ")
        for pat in _multipack_patterns():
            found += [int(x) for x in pat.findall(t) if int(x) >= 2]
    return max(found) if found else None


def url_slug(url: str | None) -> str:
    """The readable part of a URL (path and fragment), where stores put the product title."""
    u = urlparse(url or "")
    return f"{u.path} {u.fragment.split('?')[0]}"


def parse_units(value: str | None) -> int | None:
    """Number of sellable units the model reported ("1", "3", "pack of 3")."""
    v = (value or "").strip()
    if not v:
        return None
    m = re.search(r"\d+", v)
    return int(m.group()) if m else None
