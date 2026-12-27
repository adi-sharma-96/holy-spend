"""Candidate conflicts only. No match is inferred from an alias or spelling."""

from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

from app.catalogue import compare
from scripts.catalogue_replay import Row


def collisions(rows: list[Row], baseline: Row) -> Row:
    aliases: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    products: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    families: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    shops: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        owner = r["user_id"]
        shop = compare(r["merchant"])
        if shop:
            shops[owner].add(shop)
        alias = compare(r["raw_name"])
        observation = {
            "item": r["id"],
            "taxonomy": r["taxonomy_key"],
            "revision": r.get("evidence_revision"),
            "source": (r.get("field_provenance") or {}).get("identity", {}).get("source"),
            "package_source": (r.get("field_provenance") or {}).get("package_size", {}).get("source"),
            "transaction": r["transaction_id"],
            "raw": r["raw_name"],
            "merchant": r["merchant"],
            "name": r["normalized_name"],
            "brand": r["brand"],
            "pack": [r["package_value"], r["package_unit"]],
            "unit": r["normalized_unit"],
            "type": r["product_type_key"],
            "variant": r["variant_id"],
            "currency": r["currency"],
            "key": r["product_identity_key"],
            "candidate": baseline["series_candidates"].get(r["id"]),
        }
        if alias:
            aliases[(owner, shop, alias)].append(observation)
        if r["product_identity_key"]:
            products[(owner, r["product_identity_key"])].append(observation)
        if r["normalized_name"]:
            families[(owner, compare(r["normalized_name"]))].append(observation)

    def disposition(values: list[Row], varying: list[str]) -> str:
        for field in ("currency", "unit", "variant", "type", "pack", "brand", "taxonomy"):
            known = {str(v[field]) for v in values if v[field] and v[field] != [None, None]}
            if len(known) > 1:
                return f"Verify conflicting {field} values. Preserve existing keys until resolved."
        if any(v["source"] != "user_confirmed" for v in values):
            return "Preserve historical matches. Independent product confirmation missing on at least one observation."
        if any(not v["type"] for v in values):
            return "Retain legacy series separately. Missing product type cannot establish equivalence."
        if any(v["package_source"] not in ("observed_receipt", "user_confirmed") for v in values if v["pack"][0]):
            return "Hold for pack verification. A matching displayed size is insufficient."
        if "key" not in varying and "candidate" not in varying:
            return "Keep existing reference. Description variation alone cannot justify a split."
        return "Hold distinct histories for mapping and prior-decision checks before any link."

    def conflicts(group: dict[tuple[str, ...], list[Row]], fields: tuple[str, ...]) -> list[dict[str, Any]]:
        return [
            {
                "scope": key,
                "rows": values,
                "varying": varying,
                "impact": len(values),
                "disposition": disposition(values, varying),
            }
            for key, values in sorted(group.items())
            if (varying := [f for f in fields if len({str(v[f]) for v in values}) > 1])
        ]

    return {
        "observed_aliases": conflicts(aliases, ("key", "name", "type", "variant", "pack", "brand", "unit")),
        "possible_splits": conflicts(products, ("name", "brand", "type", "pack", "unit", "variant")),
        "possible_links": conflicts(families, ("key", "candidate", "variant", "type")),
        "merchant_questions": [
            [owner, left, right]
            for owner, names in sorted(shops.items())
            for left in sorted(names)
            for right in sorted(names)
            if left < right and SequenceMatcher(None, left, right).ratio() >= 0.8
        ],
    }
