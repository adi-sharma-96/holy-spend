import re
from dataclasses import dataclass

from app.price_watch import (
    EXCLUDED_KEY_PARTS,
    EXCLUDED_NAME_WORDS,
    GROCERY_PREFIX,
    TRACKABLE_PREFIXES,
)

PRODUCE_PREFIX = f"{GROCERY_PREFIX}produce."


@dataclass(frozen=True)
class BasketIdentity:
    key: str
    label: str


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _prefixed_label(prefix: str, name: str) -> str:
    """Prepend prefix (brand or merchant) to name for display, unless name
    already starts with it. normalized_name frequently already has the brand
    baked in (e.g. "Chalo Unripened Paneer"), since nothing about receipt
    extraction guarantees it's brand-free - blindly prepending in that case
    produced double-ups like "Chalo Chalo Unripened Paneer"."""
    title = name.title()
    if title.lower().startswith(prefix.strip().lower()):
        return title
    return f"{prefix} {title}"


def exact_basket_identity(
    normalized_name: str | None,
    brand: str | None,
    taxonomy_key: str | None,
    normalized_unit: str | None,
    merchant: str | None,
) -> BasketIdentity | None:
    """Filter trackable consumables and provide a fallback display label.

    The legacy lookup key is store-specific. Dashboard comparisons use the
    independently matched product identity across stores, currency and unit.
    """
    name = str(normalized_name or "").strip()
    key = str(taxonomy_key or "").strip().lower()
    unit = str(normalized_unit or "").strip()
    brand_clean = str(brand or "").strip()
    merchant_clean = str(merchant or "").strip()

    if not name or not unit:
        return None
    if not any(key.startswith(prefix) for prefix in TRACKABLE_PREFIXES):
        return None
    if any(part in key for part in EXCLUDED_KEY_PARTS):
        return None
    # Coffee flavours in a classified yogurt are not prepared beverages.
    # Identity and measurement checks still apply in every comparison.
    yogurt = key.startswith(f"{GROCERY_PREFIX}dairy_eggs.yogurt_fermented.")
    if any(word in f" {name.lower()} " for word in EXCLUDED_NAME_WORDS
           if not (yogurt and word in {"coffee", "latte", "cappuccino"})):
        return None

    name_slug = _slug(name)
    if not name_slug:
        return None

    merchant_slug = _slug(merchant_clean) if merchant_clean else "unknown-store"

    if brand_clean:
        identity_key = f"{name_slug}::{_slug(brand_clean)}@{unit}@store:{merchant_slug}"
        label = _prefixed_label(brand_clean, name)
    elif key.startswith(PRODUCE_PREFIX) and merchant_clean:
        # Most produce has no real manufacturer brand. Merchant is already
        # folded into identity_key below regardless, so this changes display
        # only — it keeps every basket card reading "<store> <product>"
        # instead of branded rows looking mismatched against bare ones.
        identity_key = f"{name_slug}@{unit}@store:{merchant_slug}"
        label = _prefixed_label(merchant_clean, name)
    else:
        identity_key = f"{name_slug}@{unit}@store:{merchant_slug}"
        label = name.title()
    return BasketIdentity(key=identity_key, label=label)
