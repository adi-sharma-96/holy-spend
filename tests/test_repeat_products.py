from typing import Any

import pytest

from app.errors import ValidationReferenceError
from app.plugin_models import ExpenseDraftInput
from app.product_evidence import EvidenceSource
from app.receipt_details import require_receipt_details
from app.repeat_products import match_repeats


def milk(**updates: Any) -> dict[str, Any]:
    return {
        "transaction_id": "a", "item_role": "purchase", "raw_name": "Milk 2% 4L",
        "normalized_name": "Farm 2% Milk 4 L", "brand": "Farm",
        "taxonomy_key": "food_dining.groceries.dairy_eggs.milk.cows_milk.fresh_milk",
        "classification_review_status": "suggested", "currency": "CAD", "normalized_unit": "L",
        "quantity": 1, "package_value": 4, "package_unit": "L", "price": "1.85",
        "field_provenance": {}, "evidence_revision": 1, **updates,
    }


def test_legacy_repeats_match_without_rewriting_evidence() -> None:
    rows = [milk(), milk(transaction_id="b", price="1.95", package_value=4000, package_unit="ml")]
    first, second = match_repeats(rows)
    assert first["product_identity_key"] == second["product_identity_key"]
    assert first["field_provenance"] == {}
    assert all("product_identity_key" not in row for row in rows)


def test_register_abbreviations_preserve_egg_size_and_farming_method() -> None:
    rows = [
        milk(transaction_id=i, normalized_name="Farm Omega-3 Brown Eggs 18 ct",
             raw_name=raw, normalized_unit="each", package_value=18, package_unit="count",
             taxonomy_key="food_dining.groceries.dairy_eggs.eggs")
        for i, raw in enumerate([
            "Eggs Lrg FreeRun O3", "Farm Free Run Omega-3 Brown Eggs, L (18 ct)",
            "Eggs Lrg FreeRun 03", "Eggs Medium FreeRun O3", "Eggs Lrg Organic O3",
            "Eggs FreeRun O3",
        ], 1)
    ]
    matched = match_repeats(rows)
    assert len({r["product_identity_key"] for r in matched[:3]}) == 1
    assert matched[3:] == rows[3:]


def test_scale_annotations_do_not_split_produce_but_qualifiers_do() -> None:
    rows = [
        milk(transaction_id=i, normalized_name="Bananas", raw_name=raw, brand=None,
             normalized_unit="kg", package_value=None, package_unit=None,
             measured_value=1, measured_unit="kg",
             taxonomy_key="food_dining.groceries.produce.fruit.tropical.bananas")
        for i, raw in enumerate(["Bananas", "Bananas 1.00 kg @ $1.50/kg", "Organic Bananas"], 1)
    ]
    a, b, organic = match_repeats(rows)
    assert a["product_identity_key"] == b["product_identity_key"]
    assert organic == rows[2]


def test_shared_name_does_not_erase_receipt_variant() -> None:
    rows = [
        milk(transaction_id=i, normalized_name="Farm Smooth Peanut Butter 750 g",
             raw_name=raw, normalized_unit="kg", package_value=750, package_unit="g",
             taxonomy_key="food_dining.groceries.spreads.peanut_butter")
        for i, raw in enumerate(["Farm Peanut Butter", "Farm Only All Natural Peanut Butter"], 1)
    ]
    assert match_repeats(rows) == rows


@pytest.mark.parametrize("change", [
    {"transaction_id": "a"}, {"brand": "Other"}, {"raw_name": "Lactose free 2% 4L"},
    {"normalized_name": "Farm Chocolate Milk"}, {"package_value": 2}, {"currency": "USD"},
    {"normalized_price_is_estimated": True}, {"has_refund": True}, {"alias_targets": 2},
    {"review_decision": "rejected"}, {"review_decision": "deferred"}, {"evidence_revision": 2},
    {"field_provenance": {"identity": {"source": "estimate"}}},
    {"classification_review_status": "needs_review"}, {"quantity": None},
])
def test_conflicts_do_not_create_a_repeat(change: dict[str, Any]) -> None:
    rows = [milk(), {**milk(transaction_id="b"), **change}]
    assert match_repeats(rows) == rows


@pytest.mark.parametrize("key", ["produce.fruit.tropical.tropical_other", "dairy_eggs.yogurt_fermented.yogurt"])
def test_repeated_broad_leaves_stay_out(key: str) -> None:
    rows = [milk(transaction_id=i, taxonomy_key="food_dining.groceries." + key) for i in (1, 2)]
    assert match_repeats(rows) == rows


def test_receipt_detail_gate_uses_observations_without_product_approval() -> None:
    draft = ExpenseDraftInput.model_validate({
        "transaction_date": "2026-01-01", "source_type": "email", "total_amount": "5",
        "items": [{
            "raw_name": "Farm 2% 4L", "normalized_name": "Farm 2% Milk", "brand": "Farm",
            "taxonomy_node_key": milk()["taxonomy_key"], "quantity": 1, "package_value": 4,
            "package_unit": "L", "line_total_amount": "5",
            "field_provenance": {k: {"source": "observed_receipt"} for k in
                                 ("brand", "identity", "product_type", "package_size", "package_count")},
        }],
    })
    require_receipt_details(draft)
    draft.items[0].field_provenance.package_size.source = EvidenceSource.ESTIMATE
    with pytest.raises(ValidationReferenceError, match="package_size"):
        require_receipt_details(draft)
