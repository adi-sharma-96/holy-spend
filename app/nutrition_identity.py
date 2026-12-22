import re

from app.normalization import product_text

PRODUCE_TAXONOMY_PREFIX = "food_dining.groceries.produce"


def nutrition_identity_key(name: str | None, brand: str | None, category_slug: str | None = None) -> str:
    def slug(value: str) -> str:
        return re.sub(r"[^\w]+", "-", value.replace("+", " plus ")).strip("-")

    is_produce = (category_slug or "").startswith(PRODUCE_TAXONOMY_PREFIX)
    effective_brand = "" if is_produce else (brand or "")
    return f"{slug(product_text(name, brand))}::{slug(product_text(effective_brand))}"
