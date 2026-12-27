"""Offline dashboard adapter for sanitized list/detail exports. No DB or connector."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.dashboard import DashboardRepository
from app.plugin_models import CatalogueEvidence, DashboardWindow, PersonalBasketRequest
from app.price_watch import TRACKABLE_PREFIXES
from app.repeat_products import match_repeats

Row = dict[str, Any]


def observations(details: list[Row], owner: str) -> list[Row]:
    rows = []
    for entry in details:
        t = entry["transaction"]
        projected = entry.get("catalogue_evidence")
        proof = {}
        if projected is not None:
            for record in projected:
                parsed = CatalogueEvidence.model_validate(record)
                proof[str(parsed.id)] = parsed
            if len(proof) != len(projected) or set(proof) != {i["id"] for i in t["items"]}:
                raise ValueError("incomplete catalogue evidence")
        for i in t["items"]:
            checked = proof.get(i["id"])
            if checked and checked.evidence_revision != i["evidence_revision"]:
                raise ValueError("stale catalogue evidence")
            # Only an explicit server projection can authorize restoring an empty object.
            if i.get("stored_evidence_empty") is True:
                if any(
                    f.get("source") != "unknown" or f.get("source_text") or f.get("source_ref")
                    for f in i["field_provenance"].values()
                ):
                    raise ValueError("contradictory stored evidence marker")
                i = {**i, "field_provenance": {}}
            refund = any(a["type"] == "refund" and a["item_id"] in (None, i["id"]) for a in t["adjustments"])
            rows.append(
                {
                    **i,
                    "user_id": owner,
                    "transaction_id": t["id"],
                    "status": t["status"],
                    "transaction_type": t["transaction_type"],
                    "currency": t["currency"],
                    "transaction_date": date.fromisoformat(t["transaction_date"]),
                    "created": t["created_at"],
                    "merchant": t["merchant_name_normalized"] or t["merchant_name_raw"],
                    "taxonomy_key": i["taxonomy_node_key"],
                    "price": i["normalized_unit_price_amount"],
                    "has_refund": refund,
                    "supporting_evidence_available": checked is not None,
                    "review_decision": checked.review_decision if checked else None,
                    **({"alias_targets": checked.alias_targets} if checked else {}),
                }
            )
    return sorted(rows, key=lambda r: (r["transaction_date"], r["created"], r["transaction_id"], r["id"]))


class OfflineDashboard(DashboardRepository):
    def _resolve_price_rows(self, rows: list[Row], start: date | None = None) -> list[Row]:
        # Inputs already contain the projected counts. Never replace them with
        # counts from a fictitious empty alias table.
        matched = match_repeats(rows)
        return [r for r in matched if start is None or r["transaction_date"] >= start]


class Frozen:
    """Mirror the dashboard's SQL bounds. Export lacks alias and suppression tables."""

    def __init__(self, rows: list[Row]):
        self.rows = rows
        self.result: list[Row] = []

    def execute(self, sql: str, params: Row) -> "Frozen":
        if "from user_product_aliases" in sql:
            self.result = []
        elif "dashboard:price-changes" in sql:
            self.result = self.rows[::-1]
        else:
            self.result = [r for r in self.rows if r["currency"] == params["currency"]]
            if "dashboard:tracked-total" in sql:
                self.result = [
                    {
                        "total": sum(
                            Decimal(r["line_total_amount"])
                            for r in self.result
                            if r["transaction_date"] >= params["window_start"]
                        )
                    }
                ]
            elif "dashboard:personal-basket" not in sql:
                raise ValueError("Unsupported query")
        return self

    def fetchall(self) -> list[Row]:
        return [dict(r) for r in self.result]

    def fetchone(self) -> Row:
        return self.result[0]


def replay(rows: list[Row], end: date) -> Row:
    if len({r["user_id"] for r in rows}) > 1:
        raise ValueError("mixed owners")
    eligible = [
        r
        for r in rows
        if r["status"] == "confirmed"
        and r["transaction_type"] == "expense"
        and r["item_role"] == "purchase"
        and r["transaction_date"] <= end
        and (r["taxonomy_key"] or "").startswith(TRACKABLE_PREFIXES)
    ]
    repo = OfflineDashboard(Frozen(eligible), UUID(int=1), today=lambda: end)
    start = end - timedelta(days=179)
    window = DashboardWindow(
        label="snapshot",
        current_start=start,
        current_end=end,
        previous_start=start - timedelta(days=180),
        previous_end=start - timedelta(days=1),
    )
    prices = repo._price_changes(window, len(rows))
    return {
        "all_history": [p.model_dump(mode="json") for p in prices],
        "coverage": repo.price_coverage.model_dump(mode="json"),
        "series_candidates": {r["id"]: r["product_identity_key"] for r in match_repeats(eligible)},
        "basket": {
            c: repo.get_personal_basket(PersonalBasketRequest(currency=c)).model_dump(mode="json")
            for c in sorted({r["currency"] for r in rows})
        },
    }
