"""Attribute extraction: a vision model reads the reference and competitor screenshots and returns a
structured comparison. It never sees the submitted answers (blind call).

Model: the OpenAI-compatible LLM gateway in .env (GAB_LLM_*) when configured, otherwise Claude via
the Anthropic API.

The model judges perception and equivalence only (what each page says, and whether two values
are the same, an allowed variant of each other, different or missing). The match type itself is
decided by rules_engine.decide() from this comparison.
"""
from __future__ import annotations

import base64
import io
import json
import os
from dataclasses import dataclass

import anthropic
from PIL import Image

from .. import config

MODEL = os.environ.get("SPARK_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("SPARK_EFFORT", "high")
PROMPT_VERSION = "extract-v3"
# v2: look everywhere incl. packaging and search headings; source per value; final re-check
# v3 (2 Dec human-vs-agent delta): titles, barcodes/SKU, units in the listing (x3), attribute kind
#     (defining / descriptive / packaging_label), inferred values from images, page conflicts,
#     screenshot language and collapsed spec sections

# Long product pages are captured as very tall screenshots; send them as tiles the model can read.
TILE_ASPECT = 1.4      # tile height = width * TILE_ASPECT
MAX_EDGE = 1568        # longest edge sent per tile
MAX_TILES = 6

REL = ["same", "equivalent", "different", "missing_ref", "missing_oc", "missing_both"]
PAGE = ["ok", "not_found", "search_results", "redirect", "error"]

_pair = lambda extra=None: {  # noqa: E731
    "type": "object",
    "properties": {"ref": {"type": "string"}, "oc": {"type": "string"}, "relation": {"type": "string", "enum": REL},
                   "source": {"type": "string"}, **(extra or {})},
    "required": ["ref", "oc", "relation", "source", *(extra or {}).keys()],
    "additionalProperties": False,
}

def _side(value: dict, source: bool = False) -> dict:
    props = {"ref": value, "oc": value, **({"source": {"type": "string"}} if source else {})}
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


SCHEMA = {
    "type": "object",
    "properties": {
        "reference_page": {"type": "string", "enum": PAGE},
        "competitor_page": {"type": "string", "enum": PAGE},
        "client_exclusive": {"type": "boolean"},
        "condition": {"type": "object", "properties": {"ref": {"type": "string"}, "oc": {"type": "string"}},
                      "required": ["ref", "oc"], "additionalProperties": False},
        "brand": _pair({"oc_role": {"type": "string", "enum": ["brand", "seller", "manufacturer", "unknown"]}}),
        "product_type": _pair({"extra_items": {"type": "boolean"}}),
        "model_number": _pair(),
        "attributes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "ref": {"type": "string"},
                    "oc": {"type": "string"},
                    "relation": {"type": "string", "enum": REL},
                    "exception": {"type": "string"},
                    "source": {"type": "string"},
                    "kind": {"type": "string", "enum": ["defining", "descriptive", "packaging_label"]},
                    "inferred": {"type": "string"},
                },
                "required": ["name", "ref", "oc", "relation", "exception", "source", "kind", "inferred"],
                "additionalProperties": False,
            },
        },
        "title": _side({"type": "string"}),
        "barcode": {**_side({"type": "string"}, source=True)},
        "units": {**_side({"type": "string"}, source=True)},
        "page_conflict": {"type": "boolean"},
        "screenshot_language": _side({"type": "string", "enum": ["english", "spanish", "mixed"]}),
        "specs_collapsed": _side({"type": "boolean"}),
        "category": {"type": "string"},
        "images_match": {"type": "boolean"},
        "linked_variant": {"type": "string", "enum": ["same", "different", "unclear", "not_applicable"]},
        "out_of_stock": {"type": "object", "properties": {"ref": {"type": "boolean"}, "oc": {"type": "boolean"}},
                         "required": ["ref", "oc"], "additionalProperties": False},
        "timestamp_visible": {"type": "object", "properties": {"ref": {"type": "boolean"}, "oc": {"type": "boolean"}},
                              "required": ["ref", "oc"], "additionalProperties": False},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "notes": {"type": "string"},
    },
    "required": ["reference_page", "competitor_page", "client_exclusive", "condition", "brand", "product_type",
                 "model_number", "attributes", "title", "barcode", "units", "page_conflict", "screenshot_language",
                 "specs_collapsed", "category", "images_match", "linked_variant", "out_of_stock",
                 "timestamp_visible", "confidence", "notes"],
    "additionalProperties": False,
}


def _system_prompt() -> str:
    rules = config.rules()
    categories = ", ".join(rules["category_mandatory_attributes"].keys())
    cat_attrs = "; ".join(f"{k}: {', '.join(v)}" for k, v in rules["category_mandatory_attributes"].items())
    return f"""You compare two product listings for Project Spark, a product-matching audit for a Mexican retail client.
WM is the reference product page on walmart.com.mx. OC is the competitor product page.
You receive screenshots of both pages. Pages may be in Spanish or browser-translated English.

Your job is to read both pages carefully and report what each one states, attribute by attribute, and how each
pair of values relates. You do not decide the final match type; a rules engine does that from your report, so
report faithfully and do not shade values toward a match or a mismatch.

Where to look (read the whole screenshot, every part, top to bottom):
- A value is "shown" if it appears ANYWHERE on that page's screenshot: the product title, a page or search
  heading, the breadcrumb, a spec or features table, the description, a variant selector, the URL, listing or
  card titles, and text printed on the product or package in the images (for example "CONT. 80", "750 g",
  "250 g", a brand logo). Packaging text counts as the page stating the value.
- Only report a value as missing after you have checked all of these places and it is not there.

When a page is not a single product page (search results, redirect, category page, error):
- Still set reference_page / competitor_page correctly ("search_results", "redirect", ...).
- Still read what is visible. On a search-results page, take values from the search heading or query and from
  the listing titles that correspond to the WM product (for example a heading "Parents Choice baby wipes, 80
  count" and listings titled "... 80 Count" mean the OC side shows count 80). Report those values, set the
  source to say where they came from (for example "search heading and listing titles"), and say in notes that
  no single product is linked.

How to fill the report:
- reference_page / competitor_page: "ok" when a single product page is shown; "not_found" for a 404 or an
  "unavailable / not found" page with no product; "search_results" when a list of products is shown instead of
  one product; "redirect" when the home page or a category page is shown; "error" for other broken pages.
- client_exclusive: true only if the WM page or image says the product is exclusive to Walmart.
- condition: the condition each page states (new, refurbished, renewed, used, open box; or the Spanish words).
  Use "" when a page does not state one.
- brand.oc_role: "brand" when OC shows the brand itself; "seller" when OC shows a store reselling the same brand
  (for example "Visit the X Store"); "manufacturer" when OC is another company's own product (often titled
  "compatible con" or "repuesto para"); "unknown" otherwise.
- product_type.extra_items: true when one listing includes items the other does not (TV vs TV with table).
- model_number: compare ignoring spaces, hyphens and other special characters.
- attributes: one entry per attribute that either page states. Use these names where they fit:
  size, colour, pack, count, flavour, scent, finish, unit_of_measure, format, material, style, edition, gender,
  age_group, and for categories: {cat_attrs}. Use another short snake_case name only when none fits.
  Always include an entry for each primary attribute the product type normally has (size or net content,
  colour, pack or count, flavour or scent where relevant), even when a page omits it.
  Values: copy the page's value in its original words; "" only when the page does not show it anywhere.
  source: where you read each value, as "WM: <place>; OC: <place>", using places such as title, spec table,
  description, package image, variant selector, search heading, listing titles, URL; write "not shown" for a
  side where the value does not appear after checking every place.
  kind:
    "defining" = the product is sold in variants that differ on this attribute, so a different value means a
      different item to the buyer: size or net content, colour or shade, flavour, scent, count or pack,
      model, capacity, storage;
    "descriptive" = a detail that describes the same item but does not pick a variant: gender or age group of
      a bag or accessory, skin or hair type, type of milk, material when the images match, intended use,
      a generic "flavour: Natural" or "format: Blocks" that only one page bothers to list;
    "packaging_label" = the name a store gives the container or presentation (Container, Jar, Bottle,
      Envase, Presentacion, Tetrapack) rather than a property of the product inside.
  inferred: only when the value is missing on one page. If that page's title, URL, product images or the
    text printed on the package show the value anyway, or its images show the very same package or item as
    the other page (same artwork, same printed net content, same colourway), write the value it shows or
    implies (for example "blue, visible in the main image", "1 bottle, single unit shown", "same FUD 1 kg
    pack as WM"). Leave "" when nothing on that page supports a value. Never infer a value that conflicts
    with what the page shows.
- relation for every pair:
  same = identical meaning (units converted, synonyms like TV/Television, Body Wash/Shower Gel/Bath Gel,
    spelling of special characters such as Levi's/Levis, a listed value and the same value in Spanish);
  equivalent = differs only in a way that still counts as a match: two names for the same colour family
    (Black / Noir / Jet Black), only the package or label artwork differs while every attribute matches, the
    exact shade is no longer sold and a very close shade is listed, or only the number or angle of images differs.
    When you use "equivalent", set exception to a few words saying which.
  different = the values differ;
  missing_ref / missing_oc / missing_both = the value is not shown on that page.
  exception is "" unless relation is "equivalent".
- title: each page's product title as shown (or the search heading when there is no product).
- barcode: any barcode, EAN, UPC, GTIN or SKU number printed on each page (spec table, details, URL);
  digits only, several separated by spaces; "" when none. source: where you read it.
- units: how many separately sellable items each listing sells, as a number. "1" for one item, even when that
  item contains many pieces (one pack of 80 wipes is 1; one box of 20 sausages is 1). A multi-pack is more
  than 1: "x3", "X3", "pack of 3", "paquete de 3", "3-pack", "kit con 3", "set de 2" in the title or URL, or
  several identical items shown together. Read the title and the URL, and look at EVERY product image and
  thumbnail, not only the first: a main image that shows one item does not override "x3" in the title.
  source: where you read it.
- page_conflict: true when one page contradicts itself on a defining attribute (title says 1 Lt, package
  says 1 kg; title says 2 g, spec table says 3.7 ml). Explain in notes which value you used and why.
- screenshot_language: the language the page text is shown in: "english" when the browser translation to
  English is on, "spanish" when the page is in Spanish, "mixed" when only part is translated.
- specs_collapsed: true when the page has a specifications / details / "Especificaciones" / "Ver más"
  section that is shown collapsed or cut off, so its attributes are not visible in the screenshot.
- Ignore price, reviews, seller type, image count and assembled dimensions or weight.
- category: one of {categories}, or "other".
- images_match: true when the main product images show the same item.
- linked_variant: when OC offers several variants (sizes, colours), "same" if the selected/linked variant is the
  reference one, "different" if another variant is selected, "unclear" if the page does not show which one is
  linked, "not_applicable" when there are no variants.
- out_of_stock: true when that page says the product is out of stock, unavailable or "agotado".
- timestamp_visible: true when the screenshot shows the capture date and time, for example the clock in the
  operating system's menu bar at the top or the taskbar at the bottom.
- confidence: "low" when a screenshot is cut off, unreadable, or does not show the attributes needed.
- notes: one or two short sentences on anything a human reviewer should know.

Before you answer, check your report:
- For every value you marked missing (missing_ref, missing_oc, missing_both, or ""), look again at that page's
  title, headings, listing titles, spec table, description and package images. If the value appears, fill it
  in, set its source, and correct the relation.
- For every value you filled in, make sure the source names a place where it really appears.
- For every attribute missing on one page, decide whether that page's images or title still show it, and fill
  "inferred" if so.
- Read both titles and both URLs once more for a multi-pack marker (x2, x3, pack, paquete, kit) and set units.
- Compare any barcode or SKU you found with the digits in the WM URL (/ip/00<digits>).
"""


def _tiles(path: str) -> list[str]:
    """Split a tall screenshot into readable tiles; return base64 PNGs."""
    img = Image.open(path).convert("RGB")
    w, h = img.size
    tile_h = int(w * TILE_ASPECT)
    out = []
    for top in range(0, h, tile_h):
        if len(out) >= MAX_TILES:
            break
        tile = img.crop((0, top, w, min(top + tile_h, h)))
        tile.thumbnail((MAX_EDGE, MAX_EDGE))
        buf = io.BytesIO()
        tile.save(buf, format="PNG", optimize=True)
        out.append(base64.standard_b64encode(buf.getvalue()).decode("ascii"))
    return out


def _image_blocks(label: str, path: str) -> list[dict]:
    tiles = _tiles(path)
    blocks: list[dict] = [{"type": "text", "text": f"{label} screenshot ({len(tiles)} part(s), top to bottom):"}]
    for t in tiles:
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": t}})
    return blocks


@dataclass
class Extraction:
    comparison: dict
    model: str
    raw_text: str
    usage: dict


class ExtractionError(Exception):
    pass


def to_comparison(data: dict, wm_url: str | None = None, oc_url: str | None = None) -> dict:
    """Convert the model's JSON into the rules-engine comparison shape (task URLs added for barcode checks)."""
    cmp = dict(data)
    cmp["urls"] = {"ref": wm_url or "", "oc": oc_url or ""}
    cmp["attributes"] = {
        a["name"].strip().lower().replace(" ", "_"): {
            "ref": a["ref"], "oc": a["oc"], "relation": a["relation"], "exception": a["exception"] or None,
            "source": a.get("source") or None, "kind": a.get("kind") or None, "inferred": a.get("inferred") or None,
        }
        for a in data.get("attributes", [])
    }
    cmp["category"] = None if data.get("category") in (None, "", "other") else data["category"]
    return cmp


def _parse(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ExtractionError(f"Response was not valid JSON: {exc}") from exc


class GatewayClient:
    """OpenAI-compatible chat completions endpoint (the LiteLLM gateway configured in .env)."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120, temperature: str = "default"):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.temperature = temperature

    @classmethod
    def from_env(cls) -> "GatewayClient | None":
        base, key = os.environ.get("GAB_LLM_BASE_URL"), os.environ.get("GAB_LLM_API_KEY")
        if not (base and key):
            return None
        return cls(base, key, os.environ.get("GAB_LLM_MODEL", "gpt-5.6"),
                   float(os.environ.get("GAB_LLM_TIMEOUT_SECONDS", "120")),
                   os.environ.get("GAB_LLM_TEMPERATURE", "default"))

    def complete(self, system: str, content: list[dict]) -> tuple[str, str, dict]:
        import requests

        parts = []
        for b in content:
            if b["type"] == "text":
                parts.append({"type": "text", "text": b["text"]})
            else:
                parts.append({"type": "image_url",
                              "image_url": {"url": f"data:{b['source']['media_type']};base64,{b['source']['data']}"}})
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": parts}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "listing_comparison", "schema": SCHEMA, "strict": True}},
        }
        if self.temperature not in ("", "default", None):
            body["temperature"] = float(self.temperature)
        try:
            # Connect within 10 s; allow GAB_LLM_TIMEOUT_SECONDS for the model's answer.
            resp = requests.post(f"{self.base_url}/chat/completions", json=body, timeout=(10, self.timeout),
                                 headers={"Authorization": f"Bearer {self.api_key}"})
        except requests.ConnectTimeout as exc:
            raise ExtractionError(f"Cannot reach the LLM gateway at {self.base_url} (connection timed out). "
                                  "It is on the internal network: connect to the VPN and try again.") from exc
        except requests.RequestException as exc:
            raise ExtractionError(f"Network error calling the LLM gateway: {exc}") from exc
        if resp.status_code != 200:
            raise ExtractionError(f"LLM gateway error {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        choice = data["choices"][0]
        msg = choice.get("message", {})
        if msg.get("refusal"):
            raise ExtractionError(f"Model declined the request: {msg['refusal'][:200]}")
        if choice.get("finish_reason") == "length":
            raise ExtractionError("Response was cut off before the report was complete")
        usage = data.get("usage") or {}
        return (msg.get("content") or "", data.get("model", self.model),
                {"input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens")})


def provider_label() -> str:
    gw = GatewayClient.from_env()
    if gw:
        return f"{gw.model} via {gw.base_url}"
    return f"{MODEL} via Anthropic API"


def extract(reference_png: str, competitor_png: str, wm_url: str, oc_url: str, client=None) -> Extraction:
    """Use the LLM gateway from .env when configured; otherwise the Anthropic API.
    A client passed in (tests, or an explicit Anthropic client) takes precedence."""
    content: list[dict] = [
        {"type": "text", "text": f"WM (reference) URL: {wm_url}\nOC (competitor) URL: {oc_url}"},
        *_image_blocks("WM (reference)", reference_png),
        *_image_blocks("OC (competitor)", competitor_png),
        {"type": "text", "text": "Compare the two listings and fill in the report."},
    ]
    if client is None:
        client = GatewayClient.from_env()
    if isinstance(client, GatewayClient):
        text, model, usage = client.complete(_system_prompt(), content)
        return Extraction(comparison=to_comparison(_parse(text), wm_url, oc_url), model=model, raw_text=text, usage=usage)

    client = client or anthropic.Anthropic()
    try:
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=_system_prompt(),
            messages=[{"role": "user", "content": content}],
            output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}},
            # Server-side fallback: if the model declines, the API re-runs the request on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.RateLimitError as exc:
        raise ExtractionError(f"Rate limited: {exc.message}") from exc
    except anthropic.APIStatusError as exc:
        raise ExtractionError(f"API error {exc.status_code}: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise ExtractionError(f"Network error: {exc}") from exc

    if response.stop_reason == "refusal":
        cat = getattr(response.stop_details, "category", None) if response.stop_details else None
        raise ExtractionError(f"Model declined the request (category: {cat})")
    if response.stop_reason == "max_tokens":
        raise ExtractionError("Response hit max_tokens before the report was complete")

    text = next((b.text for b in response.content if b.type == "text"), "")
    data = _parse(text)
    usage = {"input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens}
    return Extraction(comparison=to_comparison(data, wm_url, oc_url), model=response.model, raw_text=text, usage=usage)
