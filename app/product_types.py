"""Resolve type spellings within a taxonomy leaf, never product identities."""

from app.normalization import product_text


def matches_label(label: str, query: str) -> bool:
    """Accept a regular singular only against an actual plural taxonomy label."""
    name, text = product_text(label), product_text(query)
    return name == text or (len(text) >= 3 and not text.endswith("s") and name == text + "s")


def taxonomy_type(key: str) -> str:
    # Distinguish a classification-derived type from owner-defined keys.
    return f"taxonomy:{key}"


def supported_spelling(key: str, label: str, kind: str) -> bool:
    """Require the complete label or a qualified path accounting for all its words.

    For example the path may put a modifier after the noun. Do not accept
    arbitrary word permutations, a bare modifier or a more specific variant.
    """
    if kind in (taxonomy_type(key), key):
        return True
    text = product_text(kind)
    if matches_label(label, text) or matches_label(label, text.replace("_", " ")):
        return True
    # A dotted spelling must be an actual suffix, not just a bag of tokens.
    return key.endswith("." + text) and sorted(text.replace(".", " ").replace("_", " ").split()) == sorted(
        product_text(label).split()
    )
