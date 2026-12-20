"""Price-only, read-time grouping. Never upgrades stored provenance."""
import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

from app.measurements import normalize_unit
from app.price_watch import TRACKABLE_PREFIXES
from app.product_evidence import TRUSTED_MEASUREMENTS, ItemEvidence, readiness_reasons


def _text(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _receipt_signature(raw: str, name: str, brand: str, key: str) -> str:
    """Ignore scale annotations and redundant wording, retain variant details."""
    raw = re.sub(
        r"\s+(?:-\s*final\s+)?\d+(?:\.\d+)?\s*(?:kg|lb|ea)"
        r"(?:\s*@\s*\$?\d+(?:\.\d+)?/(?:kg|lb|ea))?$", "", raw,
    ) if loose_product(key) else raw
    if key.endswith(".eggs") and re.search(r"\bomega[- ]?3\b", name):
        raw = re.sub(r"\b(?:o3|03|omega[- ]?3)\b", "omega 3", raw)
        raw = re.sub(r"\b(?:lrg|l)\b", "large", raw)
        raw = re.sub(r"\bfree[- ]?run\b", "free run", raw)
    # Allow the brand and a matching size to be repeated or omitted on the
    # register label. Never discard unfamiliar words, percentages or numbers.
    if brand:
        raw = re.sub(r"(?<!\w)" + re.escape(brand) + r"(?!\w)", " ", raw)
    size = re.search(r"\b(\d+(?:\.\d+)?)\s*(kg|g|ml|l|ct|lb)\b", name)
    if size:
        raw = re.sub(r"(?<![\d.])" + re.escape(size[1]) + r"\s*" + size[2] + r"\b", "", raw)
    words = re.findall(r"\d+(?:\.\d+)?%?|[^\W\d_]+|[+%]", raw)
    if key.endswith(".eggs") and "omega" in words and "3" in words:
        # Keep egg grade, size and farming method. A colour already present
        # in the full product name may be omitted from the short label.
        words = [w for w in words if w not in ("brown", "white") or w not in name.split()]
        words.sort()
    return " ".join(words) or raw


def loose_product(key: str) -> bool:
    return key.startswith(("food_dining.groceries.produce.", "transportation.personal_vehicle.fuel"))


def specific_type(key: str, name: str) -> bool:
    leaf = key.split(".")[-1]
    if leaf.startswith(("other_", "unspecified")) or leaf.endswith("_other"):
        return False
    if ".yogurt_fermented." in key:
        for kind in ("greek", "regular", "dahi", "skyr"):
            if kind in key:
                return kind in name.casefold()
        return False
    return True


def measurement_fields(row: dict[str, Any]) -> tuple[str, ...]:
    if row.get("unit_price_amount") is not None and row.get("unit_price_basis_value") is not None:
        return ("measured_value",)
    if row.get("measured_value") is not None:
        return ("measured_value",)
    if row.get("package_value") is not None:
        return ("package_size", "package_count")
    return ("quantity",)


def _candidate(row: dict[str, Any]) -> str | None:
    key = row.get("taxonomy_key") or ""
    name, raw, brand = (_text(row.get(field)) for field in ("normalized_name", "raw_name", "brand"))
    if (not key.startswith(TRACKABLE_PREFIXES) or not name or not raw or not specific_type(key, name)
            or not row.get("transaction_id") or row.get("item_role") != "purchase"
            or row.get("review_decision") or row.get("product_identity_key")
            or row.get("classification_review_status") not in ("reviewed", "suggested")
            or row.get("alias_targets", 0) > 1 or not row.get("currency")):
        return None
    reasons = readiness_reasons(row)
    if any(reason in reasons for reason in ("broad_taxonomy", "missing_unit_price",
                                           "estimated_unit_price", "refund_allocation_unknown")):
        return None
    if not loose_product(key) and (not brand or name == brand):
        return None
    package = ""
    if row.get("package_value") is not None:
        unit = normalize_unit(row.get("package_unit"))
        count = Decimal(str(row.get("quantity") or 0))
        if not unit or unit.normalized_unit != row["normalized_unit"] or count <= 0 or count % 1:
            return None
        size = Decimal(str(row["package_value"])) * unit.factor
        if size <= 0:
            return None
        package = str(size.normalize())
    elif not loose_product(key) and row["normalized_unit"] == "each":
        return None
    fields = measurement_fields(row)
    if fields == ("quantity",) and not (row.get("quantity") and normalize_unit(row.get("unit"))):
        return None
    if row.get("field_provenance"):
        evidence = ItemEvidence.model_validate(row["field_provenance"])
        required = {"identity", "product_type", *fields}
        if brand:
            required.add("brand")
        if package:
            required.update(("package_size", "package_count"))
        if any(getattr(evidence, f).source not in TRUSTED_MEASUREMENTS for f in required):
            return None
    elif row.get("evidence_revision") != 1 or row.get("product_type_key"):
        # Only original pre-evidence rows have an empty JSON object. Explicitly
        # unknown or invalidated fields must never fall back to historical matching.
        return None
    signature = _receipt_signature(raw, name, brand, key)
    parts = [key, signature, name, brand, package, row["normalized_unit"], row["currency"], row.get("product_type_key")]
    return "repeat-" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def match_repeats(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows must already be scoped to one owner and confirmed expenses."""
    groups: dict[str, dict[Any, list[int]]] = defaultdict(lambda: defaultdict(list))
    for index, row in enumerate(rows):
        candidate = _candidate(row)
        if candidate:
            groups[candidate][row["transaction_id"]].append(index)
    result = list(rows)
    for candidate, purchases in groups.items():
        singles = [indices[0] for indices in purchases.values() if len(indices) == 1]
        if len(singles) < 2:
            # A complete new receipt can wait for a repeat. Legacy singletons
            # have no field sources and remain available for optional correction.
            if len(purchases) == 1 and singles and rows[singles[0]].get("field_provenance"):
                result[singles[0]] = {**rows[singles[0]], "_awaiting_repeat": True}
            continue
        for index in singles:
            result[index] = {**rows[index], "_repeat_match": True, "product_identity_key": candidate}
    return result
