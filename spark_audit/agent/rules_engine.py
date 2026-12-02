"""Match-type checks C1 to C12 (design doc, "Match-type checks").

Input is a *comparison*: the attributes the vision model read from the reference (WM) and
competitor (OC) pages, with a relation for each attribute. The model does the reading and the
judgement of equivalence (synonyms, colour families, package-only image changes); this module
applies the Training Guide V3 rules to that comparison deterministically, in order.

Comparison shape (all keys optional unless noted):
{
  "reference_page": "ok" | "not_found" | "search_results" | "redirect",
  "competitor_page": same values,
  "client_exclusive": bool,
  "condition": {"ref": str|None, "oc": str|None},
  "brand": {"ref": str, "oc": str, "relation": REL, "oc_role": "brand"|"seller"|"manufacturer"|"unknown"},
  "product_type": {"ref": str, "oc": str, "relation": REL, "extra_items": bool},
  "model_number": {"ref": str, "oc": str, "relation": REL},
  "attributes": {name: {"ref": str|None, "oc": str|None, "relation": REL, "exception": str|None,
                        "kind": "defining"|"descriptive"|"packaging_label", "inferred": str|None}},
  "title": {"ref": str, "oc": str},           # product titles as shown
  "barcode": {"ref": str, "oc": str},         # barcode / EAN / UPC / SKU read on each page
  "units": {"ref": str, "oc": str},           # sellable units in the listing (1 unless a multi-pack)
  "urls": {"ref": str, "oc": str},            # task links (added by the pipeline, not the model)
  "category": str|None,          # key of category_mandatory_attributes, e.g. "apparel"
  "images_match": bool|None,
  "linked_variant": "same" | "different" | "unclear" | "not_applicable",
}
REL is one of: same, equivalent, different, missing_ref, missing_oc, missing_both.
"equivalent" means the values differ only in a way Training Guide §6.1 allows (C11).

v3.1 (2 Dec human-vs-agent delta):
- a barcode match between the pages is strong evidence of the same product (Identity step);
- a multi-pack on one side only ("x3" in the OC title or URL) is an Incorrect Match on Pack (Units step);
- C7 ignores packaging labels (Container vs Jar) when the images show the same pack or the barcodes match;
- C8/C9: a missing attribute gives Not Sure only when it is unresolved, i.e. not inferable from the images,
  title or barcode, and only when it defines the product variant. Descriptive details (gender of a bag,
  skin type) are resolved by matching images.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import config, normalise as n
from . import identity

MISSING = {"missing_ref", "missing_oc", "missing_both"}
PAGE_PROBLEM = {"not_found", "search_results", "redirect", "error"}

# Attribute name -> client Note keyword (Training Guide §3.2).
NOTE_KEYWORD = {
    "colour": "Color", "color": "Color", "colour_code": "Color Code", "product_type": "Product type",
    "size": "Size", "dimensions": "Size", "screen_size": "Size", "model_number": "Model", "count": "Count",
    "pack": "Pack", "sets": "Sets", "ounce": "Ounce", "gram": "Gram", "ml": "ML", "lbs": "LBs",
    "scent": "Scent", "flavour": "Flavor", "flavor": "Flavor", "style": "Design", "design": "Design",
    "pattern": "Design", "gender": "Gender", "edition": "Edition", "condition": "Condition",
    "hours": "Hours", "brand": "Brand", "units": "Pack",
}
SINGLE_UNIT = re.compile(r"^\s*(1|one|uno|una|1\s*(pieza|pza|pz|unidad|unit|pc|pack|paquete))\s*$", re.IGNORECASE)


@dataclass
class Decision:
    match_type: str | None  # None when the task is not validated (C2)
    check_id: str
    deciding_attributes: list[str] = field(default_factory=list)
    explanation: str = ""
    ambiguous: bool = False  # passed through a rule T&Q has not settled; send to human review
    exceptions_applied: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)  # barcode match, inferences: why missing values were accepted
    resolved_missing: int = 0  # missing values accepted through inference (lowers confidence)

    @property
    def expected_note(self) -> str:
        if self.match_type in ("exact_match", None):
            return ""
        if self.match_type in ("competitor_page_problem", "reference_page_problem"):
            return config.rules()["page_problem_notes"][self.match_type][0]
        kws: list[str] = []
        for a in self.deciding_attributes:
            kw = NOTE_KEYWORD.get(a, a.replace("_", " ").title())
            if kw not in kws:
                kws.append(kw)
        return "|".join(kws)


def _rel(entry: dict | None) -> str:
    return (entry or {}).get("relation") or "missing_both"


def _fmt(name: str, entry: dict) -> str:
    return f"{name}: WM {entry.get('ref') or '(not shown)'}, OC {entry.get('oc') or '(not shown)'}"


def decide(cmp: dict) -> Decision:
    rules = config.rules()

    # C1 Page problem (reference first: without a reference there is nothing to compare)
    ref_page = (cmp.get("reference_page") or "ok").lower()
    oc_page = (cmp.get("competitor_page") or "ok").lower()
    if ref_page in PAGE_PROBLEM:
        return Decision("reference_page_problem", "C1", explanation=f"Reference page: {ref_page}")
    if oc_page in PAGE_PROBLEM:
        return Decision("competitor_page_problem", "C1", explanation=f"Competitor page: {oc_page}")

    # C2 Client-exclusive: not validated
    if cmp.get("client_exclusive"):
        return Decision(None, "C2", explanation="Reference marks the product as exclusive to the client; not validated")

    # C3 Condition (missing counts as new)
    cond = cmp.get("condition") or {}
    ref_c, oc_c = n.condition(cond.get("ref")), n.condition(cond.get("oc"))
    if ref_c != oc_c:
        return Decision("incorrect_match", "C3", ["condition"],
                        f"Condition differs: WM {ref_c}, OC {oc_c}")

    # C4 Brand vs manufacturer
    brand = cmp.get("brand") or {}
    if _rel(brand) == "different":
        role = (brand.get("oc_role") or "unknown").lower()
        if role != "seller":
            why = "OC brand is another manufacturer" if role == "manufacturer" else "brand differs"
            return Decision("incorrect_match", "C4", ["brand"], f"{why}. {_fmt('Brand', brand)}")

    # C5 Product type
    pt = cmp.get("product_type") or {}
    if _rel(pt) == "different" or pt.get("extra_items"):
        why = "one listing includes extra items" if pt.get("extra_items") else "product types differ"
        return Decision("incorrect_match", "C5", ["product_type"], f"{why}. {_fmt('Product type', pt)}")

    # C6 Model number (special characters ignored; missing has no effect)
    mn = cmp.get("model_number") or {}
    if _rel(mn) == "different":
        strip = lambda s: re.sub(r"[^0-9a-z]", "", (s or "").lower())  # noqa: E731
        if not (mn.get("ref") and mn.get("oc") and strip(mn["ref"]) == strip(mn["oc"])):
            return Decision("incorrect_match", "C6", ["model_number"], _fmt("Model number", mn))

    attrs: dict = cmp.get("attributes") or {}
    exceptions = [f"{k}: {v.get('exception')}" for k, v in attrs.items() if _rel(v) == "equivalent" and v.get("exception")]
    images_match = cmp.get("images_match")

    # Identity: barcode on the WM URL or page against the OC page, SKU or URL
    urls = cmp.get("urls") or {}
    bc = cmp.get("barcode") or {}
    ref_codes = identity.codes_in_url(urls.get("ref")) + identity.codes_in_text(bc.get("ref"))
    oc_codes = identity.codes_in_url(urls.get("oc")) + identity.codes_in_text(bc.get("oc"))
    barcode = identity.barcode_match(ref_codes, oc_codes)
    evidence: list[str] = [f"barcode WM {barcode[0]} = OC {barcode[1]}"] if barcode else []

    # Units: a multi-pack on one side only is a different product (Pack)
    titles, units = cmp.get("title") or {}, cmp.get("units") or {}
    ref_units = identity.units_stated(titles.get("ref"), identity.url_slug(urls.get("ref")))
    oc_units = identity.units_stated(titles.get("oc"), identity.url_slug(urls.get("oc")))
    ref_units = ref_units or identity.parse_units(units.get("ref"))
    oc_units = oc_units or identity.parse_units(units.get("oc"))
    if (ref_units or oc_units) and max(ref_units or 1, oc_units or 1) >= 2 and (ref_units or 1) != (oc_units or 1):
        return Decision("incorrect_match", "C7", ["pack"],
                        f"Units in the listing differ: WM {ref_units or 1}, OC {oc_units or 1} "
                        f"(from titles, URLs and pack images)", exceptions_applied=exceptions, evidence=evidence)

    # C7 Attribute mismatch (any one mismatch is Incorrect Match); packaging labels are not product attributes
    pack_labels = set(rules.get("packaging_label_attributes", []))
    diffs = []
    for k, v in attrs.items():
        if _rel(v) != "different":
            continue
        if (v.get("kind") == "packaging_label" or k in pack_labels) and (images_match or barcode):
            exceptions.append(f"{k}: packaging label differs ({v.get('ref')} vs {v.get('oc')}); same pack "
                              + ("by barcode" if barcode else "in the images"))
            continue
        diffs.append(k)
    if diffs:
        # With matching barcodes a difference may be a listing error: decide, but send to a human.
        return Decision("incorrect_match", "C7", diffs, "; ".join(_fmt(k, attrs[k]) for k in diffs),
                        ambiguous=bool(barcode), exceptions_applied=exceptions, evidence=evidence)

    # C8 Missing values: only an unresolved, variant-defining attribute gives Not Sure
    primary = set(rules["primary_attributes"])
    ok_missing = set(rules["missing_ok_attributes"])
    ok_if_images = set(rules["missing_ok_if_images_match"])
    stated_units = {"ref": ref_units, "oc": oc_units}
    category = (cmp.get("category") or "").lower()
    mandatory = rules["category_mandatory_attributes"].get(category, [])

    def kind(k: str, v: dict) -> str:
        """The model's kind; without one, primary and category-mandatory attributes count as defining."""
        return v.get("kind") or ("defining" if k in primary or k in mandatory else "descriptive")

    def resolution(k: str, v: dict) -> str | None:
        """Why a missing value does not count as missing, or None when it does."""
        if k in ok_missing:
            return "not needed"
        if barcode:
            return "same barcode"
        if (v.get("inferred") or "").strip():
            return f"inferred: {v['inferred'].strip()}"
        if k in ("count", "pack", "units"):
            shown = v.get("ref") if _rel(v) == "missing_oc" else v.get("oc")
            other = "oc" if _rel(v) == "missing_oc" else "ref"
            if SINGLE_UNIT.match(shown or "") and not stated_units[other]:
                return "single unit on both pages"
        if images_match and (kind(k, v) != "defining" or k in ok_if_images):
            return "images match"
        return None

    missing, resolved = [], []
    for k, v in attrs.items():
        if _rel(v) not in MISSING:
            continue
        why = resolution(k, v)
        if why:
            if why not in ("not needed",):
                resolved.append(f"{k} ({why})")
            continue
        if k in mandatory and k not in primary and not v.get("kind"):
            continue  # left to C9, which names the category rule
        missing.append(k)
    if _rel(brand) in MISSING:
        if barcode or images_match:
            resolved.append("brand (" + ("same barcode" if barcode else "images match") + ")")
        else:
            missing.insert(0, "brand")
    evidence += [f"missing value accepted: {r}" for r in resolved]
    defining_missing = [k for k in missing if k == "brand" or kind(k, attrs[k]) == "defining"]
    if defining_missing or len(missing) > 1:
        decided = defining_missing or missing
        # Matching images suggest the same item even though the page does not state the value: let a human confirm.
        image_only = [k for k in decided if images_match]
        return Decision("not_sure", "C8", decided,
                        "Missing on one page and not inferable: "
                        + "; ".join(_fmt(k, attrs.get(k, brand)) for k in decided),
                        ambiguous=bool(image_only), exceptions_applied=exceptions, evidence=evidence,
                        resolved_missing=len(resolved))

    # C9 Category mandatory attributes (Training Guide §7), same resolution as C8
    cat_missing = [a for a in mandatory if a in attrs and _rel(attrs[a]) in MISSING and not resolution(a, attrs[a])]
    if cat_missing:
        return Decision("not_sure", "C9", cat_missing,
                        f"{category}: mandatory attribute missing: " + ", ".join(cat_missing),
                        exceptions_applied=exceptions, evidence=evidence, resolved_missing=len(resolved))

    # C10 Linked variant
    lv = (cmp.get("linked_variant") or "not_applicable").lower()
    if lv == "different":
        return Decision("incorrect_match", "C10", ["linked_variant"], "The selected variant differs from the reference",
                        exceptions_applied=exceptions, evidence=evidence)
    if lv == "unclear" and not barcode:
        return Decision("not_sure", "C10", ["linked_variant"], "The page does not show which variant is linked",
                        exceptions_applied=exceptions, evidence=evidence)

    # C11 is applied through "equivalent" relations; C12 Exact Match
    expl = "All attributes match"
    if exceptions:
        expl += " (allowed differences: " + "; ".join(exceptions) + ")"
    if evidence:
        expl += ". Evidence: " + "; ".join(evidence)
    return Decision("exact_match", "C12", explanation=expl, exceptions_applied=exceptions, evidence=evidence,
                    resolved_missing=len(resolved))
