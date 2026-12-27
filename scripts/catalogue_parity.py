"""Offline sensitivity only. Never infer empty evidence on a live read or in a proposal."""

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from app.dashboard import _price_observations
from app.plugin_models import ComparisonCoverage
from scripts.catalogue_replay import Row, replay


def scenario(rows: list[Row], links: dict[str, str], end: date) -> Row:
    ambiguous = {
        r["id"]
        for r in rows
        if r.get("stored_evidence_empty") is None
        and r["evidence_revision"] == 1
        and not r["product_type_key"]
        and r["field_provenance"]
        and all(
            f.get("source") == "unknown" and not f.get("source_text") and not f.get("source_ref")
            for f in r["field_provenance"].values()
        )
    }
    copy = [{**r, "field_provenance": {}} if r["id"] in ambiguous else r for r in rows]
    return {
        "hypothetical_empty": sorted(ambiguous),
        "before": replay(copy, end),
        "after": replay([{**r, "product_identity_key": links[r["id"]]} if r["id"] in links else r for r in copy], end),
    }


def server_comparison(server: Row, histories: Row, rows: list[Row], simulation: Row, end: date) -> Row:
    """Compare multisets, then observation IDs. Private owner salts differ for repeat series."""

    def signature(p: Row) -> tuple[Any, ...]:
        return (
            p["baseline_date"],
            p["current_date"],
            p["normalized_unit"],
            p["purchase_count"],
            Decimal(p["baseline_price"]),
            Decimal(p["current_price"]),
            Decimal(p["spend_amount"]),
        )

    live = server["basket"]
    local = simulation["basket"][live["currency"]]
    actual = Counter(map(signature, live["products"]))
    predicted = Counter(map(signature, local["products"]))
    by_id = {r["id"]: r for r in rows}
    candidates = simulation["series_candidates"]
    # A candidate key is not an observation. Apply the same split-receipt veto as the dashboard.
    observed = _price_observations(
        [
            {**r, "product_identity_key": candidates[r["id"]]}
            for r in rows
            if candidates.get(r["id"]) and end - timedelta(days=179) <= r["transaction_date"] <= end
        ],
        ComparisonCoverage(),
    )
    checks = []
    for product in live["products"]:
        key = product["identity_key"]
        points = [p for s in histories.get(key, {}).get("series", []) for p in s["points"]]
        ids = [p["transaction_item_id"] for p in points]
        compatible = [p for p in local["products"] if signature(p) == signature(product)]
        memberships = [
            [
                r["id"]
                for r in observed
                if r["currency"] == live["currency"]
                and f"{candidates.get(r['id'])}@{r['normalized_unit']}" == p["identity_key"]
            ]
            for p in compatible
        ]
        verified = (
            bool(points)
            and len(ids) == len(set(ids)) == product["purchase_count"]
            and any(set(ids) == set(group) for group in memberships)
            and all(
                p["transaction_item_id"] in by_id
                and by_id[p["transaction_item_id"]]["transaction_id"] == p["transaction_id"]
                and str(by_id[p["transaction_item_id"]]["transaction_date"]) == p["transaction_date"]
                and by_id[p["transaction_item_id"]]["normalized_unit"] == p["normalized_unit"]
                and Decimal(by_id[p["transaction_item_id"]]["price"]) == Decimal(p["normalized_unit_price_amount"])
                and Decimal(by_id[p["transaction_item_id"]]["line_total_amount"]) == Decimal(p["line_total_amount"])
                for p in points
            )
        )
        checks.append(
            {"server": key, "items": ids, "verified": verified, "local": [p["identity_key"] for p in compatible]}
        )
    return {
        "matching_tuples": sum((actual & predicted).values()),
        "server_series": sum(actual.values()),
        "local_series": sum(predicted.values()),
        "membership_matches": sum(c["verified"] for c in checks),
        "observations": sum(len(c["items"]) for c in checks),
        "checks": checks,
    }
