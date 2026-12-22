import re
import unicodedata
from decimal import Decimal

from app.measurements import UNIT_DEFINITIONS, normalize_unit

_SIZE = re.compile(
    r"(?<![\w.,/])(\d+(?:\.\d+)?)\s*(" + "|".join(UNIT_DEFINITIONS) + r")\b"
)
_PUNCT = str.maketrans({**dict.fromkeys("‘’ʼ", "'"), **dict.fromkeys("‐‑‒–—−", "-")})


def _size(match: re.Match[str]) -> str:
    unit = normalize_unit(match[2])
    assert unit
    value = Decimal(match[1]) * unit.factor
    return f"{value.normalize():f} {unit.normalized_unit.lower()}"


def product_text(value: str | None, brand: str | None = None) -> str:
    """Canonical lookup text only. Keep variant markers such as + and %."""
    text = unicodedata.normalize("NFKC", value or "").translate(_PUNCT).casefold()
    text = " ".join(text.split())
    if brand:
        prefix = product_text(brand)
        if prefix:
            text = re.sub(r"^(?:" + re.escape(prefix) + r"\s+)+(?=" + re.escape(prefix) + r"(?!\w))", "", text)
    return _SIZE.sub(_size, text)


def normalize_lookup_text(value: str, brand: str | None = None) -> str:
    return re.sub(r"[^\w+%.]+", " ", product_text(value, brand)).strip()
