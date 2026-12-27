"""Read-side catalogue. Never feed display text back to comparison or capture."""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.measurements import normalize_unit

UNITS = {"kg": "kg", "g": "g", "ml": "mL", "l": "L", "ct": "ct", "count": "ct"}
SIZE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(kg|g|ml|l|ct|count)\b", re.I)
IMPERIAL = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(lbs?|pounds?|oz|ounces?)\b", re.I)
PERCENT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*%")
MULTIPLIER = re.compile(r"(?<![\d.])(\d+)\s*[xX×]\s*$")


def clean(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFC", str(value or "")).translate(str.maketrans("’‘ʼ", "'''")).split())


def number(value: Any) -> str:
    return format(Decimal(str(value)).normalize(), "f")


def sizes(value: str) -> str:
    return SIZE.sub(lambda m: f"{number(m[1])} {UNITS[m[2].lower()]}", value)


def matches_pack(label: str, value: Any, unit: str) -> bool:
    stored = normalize_unit(unit)
    if not stored:
        return False
    matches = (*SIZE.finditer(label), *IMPERIAL.finditer(label))
    comparable = False
    for match in matches:
        shown = normalize_unit(match[2])
        if not shown:
            return False
        if shown.normalized_unit != stored.normalized_unit:
            # "270 g, 6 ct" states both total mass and a separate piece count.
            if "each" in (stored.normalized_unit, shown.normalized_unit):
                continue
            return False
        comparable = True
        multiplier = MULTIPLIER.search(label[: match.start()])
        count = int(multiplier[1]) if multiplier else 1
        expected = count * Decimal(match[1]) * shown.factor
        recorded = Decimal(str(value)) * stored.factor
        # A printed imperial weight may have been stored rounded to the nearest gram.
        imperial = match.re is IMPERIAL or IMPERIAL.fullmatch("1 " + unit)
        tolerance = Decimal("0.0005") if imperial else Decimal(0)
        if abs(expected - recorded) > tolerance:
            return False
    return comparable


def compare(value: Any) -> str:
    return sizes(clean(value)).casefold()


def merchant(raw: str | None, normalized: str | None) -> tuple[str, bool]:
    """Only typography is evidence-free. Preserve separate provider and channel."""
    observed, preferred = clean(raw), clean(normalized)
    return preferred or observed, bool(observed and preferred and observed.casefold() != preferred.casefold())


@dataclass(frozen=True)
class Product:
    reference: tuple[str, str, str] | None
    label: str
    conflicts: tuple[str, ...]


def resolved_percentage(row: Mapping[str, Any], label: str) -> bool:
    evidence = row.get("field_provenance") or {}
    if (evidence.get("identity") or {}).get("source") != "user_confirmed":
        return False
    printed = {number(v) for v in PERCENT.findall(clean(row.get("raw_name")))}
    rendered = {number(v) for v in PERCENT.findall(label)}
    confirmed = key_percentages(row.get("product_identity_key"))
    return len(printed) == 1 and printed == rendered == confirmed


def key_percentages(key: Any) -> set[str]:
    return {number(v) for v in re.findall(r"(?:^|[-_])(\d+(?:\.\d+)?)pct(?=$|[-_])", clean(key).lower())}


VARIANT_AXES = (
    {"sweetened", "unsweetened"},
    {"plain", "vanilla", "chocolate", "strawberry"},
    {"organic", "conventional"},
    {"jumbo", "standard"},
    {"brown", "white"},
    {"loose", "bagged"},
    {"regular", "premium"},
    {"salted", "unsalted"},
    {"greek", "dahi", "skyr"},
    {"decaf", "caffeinated"},
    {"whole", "skim"},
)

QUALIFIERS = frozenset(word for axis in VARIANT_AXES for word in axis) | {
    "cappuccino", "pistachio", "mango", "blueberry", "raspberry", "peach", "caramel",
    "original", "unflavoured", "unflavored", "flavoured", "flavored", "protein", "lactose",
}


def _pack_counts(text: str) -> set[int]:
    counts = set()
    for size in (*SIZE.finditer(text), *IMPERIAL.finditer(text)):
        if size[2].lower() in ("ct", "count"):
            counts.add(int(Decimal(size[1])))
            continue
        multiplier = MULTIPLIER.search(text[:size.start()])
        counts.add(int(multiplier[1]) if multiplier else 1)
    return counts - {1} if len(counts) > 1 else counts


def unsupported_variant(row: Mapping[str, Any]) -> bool:
    """A total quantity alone cannot establish a pack or a new product variant."""
    identity = (row.get("field_provenance") or {}).get("identity") or {}
    asserted = compare(identity.get("source_text"))
    if asserted.startswith("owner confirmed") and ":" in asserted:
        asserted = asserted.split(":", 1)[1].strip()
    reference = asserted or compare(row.get("variant_name"))
    counts = _pack_counts(reference)
    reference_words = set(re.findall(r"[^\W\d_]+", SIZE.sub("", IMPERIAL.sub("", reference))))
    qualifiers = QUALIFIERS.intersection(reference_words)
    for field in ("raw_name", "normalized_name", "variant_name"):
        text = compare(row.get(field))
        shown = _pack_counts(text)
        if len(shown) > 1 or (shown and shown != (counts or {1})):
            return True
        tokens = set(re.findall(r"[^\W\d_]+", SIZE.sub("", IMPERIAL.sub("", text))))
        words = QUALIFIERS.intersection(tokens)
        if words - qualifiers:
            return True
        # Catch new descriptors even when the flavour is not in our vocabulary.
        if field == "normalized_name" and reference_words & tokens and (qualifiers - words or tokens > reference_words):
            return True
    return len(counts) > 1


def variant_conflict(row: Mapping[str, Any]) -> bool:
    """Positive contradictions veto a target even when its identifier is known."""
    evidence = row.get("field_provenance") or {}
    assertion = (evidence.get("identity") or {}).get("source_text")
    texts = [compare(row.get(k)) for k in ("raw_name", "normalized_name", "variant_name")]
    texts.append(compare(assertion))
    key = clean(row.get("product_identity_key")).replace("_", " ").casefold()
    words = set(re.findall(r"\w+", " ".join([*texts, key])))
    if any(len(axis & words) > 1 for axis in VARIANT_AXES):
        return True
    percents = {number(n) for text in texts for n in PERCENT.findall(text)}
    if len(percents | key_percentages(row.get("product_identity_key"))) > 1:
        return True
    unit = row.get("package_unit")
    if row.get("package_value") and unit and normalize_unit(unit):
        for text in texts:
            if (SIZE.search(text) or IMPERIAL.search(text)) and not matches_pack(text, row["package_value"], unit):
                return True
    return False


def resolve(row: Mapping[str, Any], fallback: str = "Unnamed item") -> Product:
    evidence = row.get("field_provenance") or {}

    def source(field: str) -> str:
        return str((evidence.get(field) or {}).get("source"))

    reviewed = source("identity") == "user_confirmed"
    owner = str(row.get("user_id") or "")
    key = str(row.get("product_identity_key") or "")
    variant = row.get("variant_id")
    ref = None
    if owner and (variant or (reviewed and key)):
        ref = (owner, "variant", str(variant)) if variant else (owner, "reviewed", key)
    raw = clean(row.get("raw_name"))
    normal = clean(row.get("normalized_name"))
    canonical = clean(row.get("variant_name")) if reviewed and variant else ""
    name = canonical or normal or raw or clean(row.get("interpreted_name")) or fallback
    flags = []
    if canonical and normal and compare(canonical) != compare(normal):
        flags.append("variant and description differ")
    printed = {number(v) for v in PERCENT.findall(raw)}
    stated = {number(v) for v in PERCENT.findall(name)}
    confirmed = key_percentages(key)
    if printed and stated and printed != stated:
        flags.append("receipt percentage differs")
    if reviewed and len(printed) == 1 and printed == confirmed and len(stated) <= 1:
        pct = next(iter(printed)) + "%"
        name = PERCENT.sub(pct, name) if stated else f"{name} {pct}"
    brand = clean(row.get("brand"))
    if brand:
        prefix = re.compile(r"^" + re.escape(brand) + r"(?!\w)", re.I)
        while prefix.match(name) and len(name) > len(brand):
            name = name[len(brand) :].strip()
        if name.casefold() == brand.casefold():
            name = ""
    if name.islower():
        name = re.sub(r"\b[a-z]", lambda m: m[0].upper() if not m.start() or name[m.start() - 1] != "'" else m[0], name)
    label = sizes(f"{brand} {name}".strip())
    for word in ("organic", "fairtrade"):
        if word in raw.casefold().split() and word not in label.casefold().split():
            label = f"{word.title()} {label}"
    unit = UNITS.get(clean(row.get("package_unit")).lower())
    if unit and row.get("package_value") and source("package_size") in {"observed_receipt", "user_confirmed"}:
        pack = f"{number(row['package_value'])} {unit}"
        if not SIZE.search(label) and not IMPERIAL.search(label):
            label += f" {pack}"
        elif not matches_pack(label, row["package_value"], unit):
            flags.append("check pack notation")
    return Product(ref, label, tuple(flags))
