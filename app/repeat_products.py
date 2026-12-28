"""Price-only, read-time grouping. Never upgrades stored provenance."""
import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

from app.measurements import normalize_unit
from app.normalization import normalize_lookup_text, product_text
from app.price_watch import TRACKABLE_PREFIXES
from app.product_evidence import TRUSTED_MEASUREMENTS, ItemEvidence, readiness_reasons
from app.product_types import supported_spelling, taxonomy_type


def _receipt_signature(raw: str, name: str, brand: str, key: str) -> str:
    """Ignore scale annotations and redundant wording, retain variant details."""
    raw = re.sub(
        r"\s+(?:-\s*final\s+)?\d+(?:\.\d+)?\s*(?:kg|lb|ea|each)"
        r"(?:\s*@\s*\$?\d+(?:\.\d+)?/(?:kg|lb|ea|each))?$", "", raw,
    ) if loose_product(key) else raw
    if key.endswith(".eggs") and re.search(r"\bomega[- ]?3\b", name):
        raw = re.sub(r"\b(?:o3|03|omega[- ]?3)\b", "omega 3", raw)
        raw = re.sub(r"\b(?:lrg|l)\b", "large", raw)
        raw = re.sub(r"\bfree[- ]?run\b", "free run", raw)
    # Allow the brand and a matching size to be repeated or omitted on the
    # register label. Never discard unfamiliar words, percentages or numbers.
    if brand:
        raw = re.sub(r"(?<!\w)" + re.escape(brand) + r"(?!\w)", " ", raw)
    size = re.search(r"\b(\d+(?:\.\d+)?)\s*(kg|g|ml|l|ct|lb|each)\b", name)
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
    # A receipt decision must pass the independent P1 price gates.
    if str(((row.get("field_provenance") or {}).get("identity") or {}).get("source_ref") or "").startswith("choice:"):
        return None
    key = row.get("taxonomy_key") or ""
    brand = product_text(row.get("brand"))
    name = product_text(row.get("normalized_name"), brand)
    raw = product_text(row.get("raw_name"), brand)
    if (not key.startswith(TRACKABLE_PREFIXES) or not name or not raw or not specific_type(key, name)
            or not row.get("transaction_id") or row.get("item_role") != "purchase"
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
    # Quantity already contributes to the unit price. Keep the single-pack
    # key stable across quantities, retaining pack size and multipack wording.
    parts = [key, signature, name, brand, package, row["normalized_unit"], row["currency"],
             "1" if package else "0", str(row.get("user_id")), str(row.get("variant_id")),
             str(row.get("concept_id"))]
    return "repeat-" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def check_aliases(conn: Any, user_id: Any, rows: list[dict[str, Any]]) -> None:
    """Compare current and historical alias spellings within the same owner."""
    targets: dict[str, set[tuple[Any, ...]]] = defaultdict(set)
    aliases = conn.execute(
        """select raw_name_normalized, category_id, taxonomy_node_id, concept_id, variant_id
           from user_product_aliases where user_id = %(user_id)s""", {"user_id": user_id},
    ).fetchall()
    for alias in aliases:
        targets[normalize_lookup_text(alias["raw_name_normalized"])].add(
            tuple(alias[field] for field in ("category_id", "taxonomy_node_id", "concept_id", "variant_id"))
        )
    for row in rows:
        raw = row.get("raw_name") or ""
        keys = {normalize_lookup_text(raw, row.get("brand")), normalize_lookup_text(raw)}
        row["alias_targets"] = len(set().union(*(targets[k] for k in keys)))


def match_repeats(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows must already be scoped to one owner and confirmed expenses."""
    groups: dict[str, dict[Any, list[int]]] = defaultdict(lambda: defaultdict(list))
    anchors: dict[str, set[tuple[str, str]]] = defaultdict(set)
    blocked: set[str] = set()
    result = list(rows)
    for index, row in enumerate(rows):
        candidate = _candidate(row)
        if not candidate:
            continue
        if row.get("review_decision") in ("rejected", "deferred"):
            blocked.add(candidate)
        elif row.get("product_identity_key"):
            evidence = ItemEvidence.model_validate(row["field_provenance"] or {})
            if not readiness_reasons(row) and evidence.product_type.source == "user_confirmed":
                anchors[candidate].add((row["product_identity_key"], row["product_type_key"]))
            else:
                blocked.add(candidate)
        elif not row.get("review_decision"):
            groups[candidate][row["transaction_id"]].append(index)
    for candidate, purchases in groups.items():
        singles = [indices[0] for indices in purchases.values() if len(indices) == 1]
        if candidate in blocked or len(anchors[candidate]) > 1:
            continue
        if not singles:
            continue
        key = rows[singles[0]]["taxonomy_key"]
        label = rows[singles[0]].get("taxonomy_name") or key.split(".")[-1].replace("_", " ")
        derived = taxonomy_type(key)
        if anchors[candidate]:
            identity, kind = next(iter(anchors[candidate]))
            for index in singles:
                receipt = rows[index]
                observed = receipt.get("product_type_key")
                compatible = observed in (None, kind) or (
                    supported_spelling(key, label, kind) and supported_spelling(key, label, observed)
                )
                if receipt.get("field_provenance") and compatible:
                    result[index] = {**receipt, "_repeat_match": True, "product_identity_key": identity,
                                     "product_type_key": kind}
            continue
        # Resolve only after candidate evidence, owner, alias and decision
        # checks. Preserve the stored key and use one comparison spelling.
        asserted = {rows[i]["product_type_key"] for i in singles
                    if rows[i].get("product_type_key") not in (None, derived)}
        if asserted and not all(supported_spelling(key, label, kind) for kind in asserted):
            # A leaf alone cannot establish a narrower historical type.
            # Keep the existing observations and let genuine conflicts block.
            singles = [i for i in singles if rows[i].get("product_type_key") != derived]
        elif asserted:
            preferred = min(asserted)
            for i in singles:
                if rows[i].get("product_type_key"):
                    result[i] = {**rows[i], "product_type_key": preferred}
        identity_key = candidate
        if not asserted and any(rows[i].get("product_type_key") == derived for i in singles):
            # Preserve existing untyped series and their IDs, including
            # packaged legacy observations. Never transfer a type to them.
            untyped = [i for i in singles if not rows[i].get("product_type_key")]
            if len(untyped) >= 2:
                for i in untyped:
                    result[i] = {**rows[i], "_repeat_match": True, "product_identity_key": candidate}
            singles = [i for i in singles if rows[i].get("product_type_key")]
            identity_key += "-typed"
        # Missing type evidence is not a conflicting assertion. Exclude modern
        # untyped observations from a typed series, retaining true legacy rows.
        if any(rows[i].get("product_type_key") for i in singles):
            singles = [i for i in singles if rows[i].get("product_type_key") or not rows[i].get("field_provenance")]
        kinds = {result[i].get("product_type_key") for i in singles}
        if len(kinds) > 1:
            # Only original untyped produce can form a separate legacy series.
            # Never assign it the newer type or bypass a real type conflict.
            if (len(kinds) != 2 or None not in kinds
                    or not rows[singles[0]]["taxonomy_key"].startswith("food_dining.groceries.produce.")):
                continue
            legacy = [i for i in singles if rows[i].get("product_type_key") is None]
            if len(legacy) >= 2:
                for i in legacy:
                    result[i] = {**rows[i], "_repeat_match": True, "product_identity_key": candidate + "-legacy"}
            singles = [i for i in singles if rows[i].get("product_type_key") is not None]
        if len(singles) < 2:
            # A complete new receipt can wait for a repeat. Legacy singletons
            # have no field sources and remain available for optional correction.
            if (len(purchases) == 1 or len(kinds) > 1) and singles and rows[singles[0]].get("field_provenance"):
                result[singles[0]] = {**rows[singles[0]], "_awaiting_repeat": True}
            continue
        for index in singles:
            result[index] = {**result[index], "_repeat_match": True, "product_identity_key": identity_key}
    return result
