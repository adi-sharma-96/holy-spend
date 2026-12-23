from typing import Any

import pytest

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
        "merchant_name_raw": "Example", "currency": "CAD",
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
    require_receipt_details(draft)

def test_canonical_receipt_and_nutrition_keys_preserve_labels() -> None:
    from app.normalization import normalize_lookup_text, product_text
    from app.nutrition_identity import nutrition_identity_key

    first = milk(raw_name="O’Neil’s Milk 1000mL", normalized_name="O’Neil’s  O’Neil’s Milk 1 L",
                 brand="O'Neil's", package_value=1)
    second = milk(transaction_id="b", raw_name="O'Neil's Milk 1 L",
                  normalized_name="O'Neil's milk 1000 ml", brand="O’Neil’s", package_value=1000, package_unit="ml")
    left, right = match_repeats([first, second])
    assert left["product_identity_key"] == right["product_identity_key"]
    for key in (normalize_lookup_text, nutrition_identity_key):
        assert key(first["normalized_name"], first["brand"]) == key(second["normalized_name"], second["brand"])
    assert left["normalized_name"] == first["normalized_name"]
    assert product_text("Farm Farmhouse", "Farm") == "farm farmhouse"
    assert len({product_text(s) for s in ("1 L", "1 kg", "1 ct")}) == 3


@pytest.mark.parametrize("change", [
    {"quantity": 0}, {"quantity": 1.5}, {"user_id": "other"}, {"variant_id": "other"},
    {"normalized_name": "Greek yogurt"}, {"normalized_name": "Dahi"},
    {"raw_name": "Mango"}, {"raw_name": "Strawberry"},
])
def test_different_evidence_keeps_series_separate(change: dict[str, Any]) -> None:
    rows = [milk(), milk(transaction_id="b", **change)]
    assert match_repeats(rows) == rows


def test_new_receipt_reuses_only_unambiguous_current_owner_correction() -> None:
    from app.product_evidence import decide_comparison

    def evidence(source: str) -> dict[str, Any]:
        return {k: {"source": source} for k in ("identity", "product_type", "brand", "package_size", "package_count")}

    corrected = milk(user_id="one", product_identity_key="confirmed", product_type_key="milk",
                     classification_review_status="reviewed", review_decision="confirmed",
                     evidence_revision=2, field_provenance=evidence("user_confirmed"))
    receipt = milk(user_id="one", transaction_id="b", raw_name="Milk 2% 4000 ml",
                   field_provenance=evidence("observed_receipt"))
    anchor, matched = match_repeats([corrected, receipt])
    assert decide_comparison(anchor, matched).eligible
    assert matched["field_provenance"] == evidence("observed_receipt")
    assert "product_identity_key" not in receipt
    twice = {**receipt, "quantity": 2}
    assert decide_comparison(anchor, match_repeats([corrected, twice])[1]).eligible
    for change in ({"user_id": "two"}, {"review_decision": "rejected"}, {"alias_targets": 2},
                   {"package_value": 2, "quantity": 2}, {"product_type_key": "cream"}, {"variant_id": "skim"},
                   {"field_provenance": evidence("estimate")}):
        assert not match_repeats([corrected, {**receipt, **change}])[1].get("product_identity_key")
    conflict = {**corrected, "transaction_id": "c", "product_identity_key": "another"}
    assert not match_repeats([corrected, conflict, receipt])[-1].get("product_identity_key")
    reversed_row = milk(user_id="one", evidence_revision=3)
    assert not match_repeats([reversed_row, receipt])[-1].get("product_identity_key")

def test_dairy_styles_and_fruit_variants_each_keep_their_own_series() -> None:
    rows: list[dict[str, Any]] = []
    for kind, flavour in (("greek", "mango"), ("dahi", "mango"), ("greek", "cherry")):
        for _ in range(2):
            rows.append(milk(
                transaction_id=len(rows) + 1, normalized_name=f"Farm {kind} {flavour}",
                raw_name=f"{kind} {flavour}", normalized_unit="kg", package_value=1, package_unit="kg",
                taxonomy_key=f"food_dining.groceries.dairy_eggs.yogurt_fermented.{kind}",
            ))
    keys = [row["product_identity_key"] for row in match_repeats(rows)]
    assert keys[::2] == keys[1::2]
    assert len(set(keys)) == 3


def test_purchase_quantity_does_not_change_package_identity() -> None:
    from app.product_evidence import decide_comparison

    one = milk(line_total_amount="7.40")
    two = milk(transaction_id="b", quantity=2, line_total_amount="14.80")
    left, right = match_repeats([one, two])
    assert decide_comparison(left, right).eligible
    assert right["quantity"] == 2 and right["price"] == left["price"]
    for change in ({"package_value": 2}, {"raw_name": "Milk 2% twin pack 4L"},
                   {"transaction_id": "a"}, {"has_refund": True}, {"normalized_price_is_estimated": True}):
        rows = [one, {**two, **change}]
        assert match_repeats(rows) == rows


def produce(tx: int, kind: str | None = None, **updates: Any) -> dict[str, Any]:
    return milk(transaction_id=tx, normalized_name="Pears", raw_name="Pears", brand=None,
                taxonomy_key="food_dining.groceries.produce.fruit.pears",
                package_value=None, package_unit=None, normalized_unit="kg", measured_value=1,
                measured_unit="kg", product_type_key=kind, field_provenance={
                    k: {"source": "observed_receipt"} for k in ("identity", "product_type", "measured_value")
                } if kind else {}, **updates)


def test_legacy_produce_and_typed_receipts_repeat_independently() -> None:
    rows = [produce(1), produce(2), produce(3, "pear"), produce(4, "pear")]
    a, b, c, d = match_repeats(rows)
    assert a["product_identity_key"] == b["product_identity_key"]
    assert c["product_identity_key"] == d["product_identity_key"] != a["product_identity_key"]
    assert a["product_type_key"] is None and a["field_provenance"] == {}
    assert match_repeats(rows[::-1]) == [d, c, b, a]
    assert match_repeats(rows[:3])[-1]["_awaiting_repeat"]
    assert match_repeats(rows[1:])[0] == rows[1]
    assert all("product_identity_key" not in row for row in rows)


def test_real_conflicts_still_block_mixed_produce() -> None:
    base = [produce(1), produce(2), produce(3, "pear"), produce(4, "pear")]
    for extra in (produce(5, "other"), produce(5, "pear", review_decision="rejected"),
                  produce(5, review_decision="deferred")):
        assert match_repeats([*base, extra]) == [*base, extra]
    for extra in (produce(5, evidence_revision=2), produce(5, alias_targets=2),
                  {**produce(5), "field_provenance": {"identity": {"source": "unknown"}}}):
        assert match_repeats([*base, extra])[-1] == extra


def test_taxonomy_type_never_displaces_legacy_or_specific_series() -> None:
    leaf = "food_dining.groceries.dairy_eggs.yogurt_fermented.greek_yogurt.flavoured"
    sources = {field: {"source": "observed_receipt"}
               for field in ("identity", "product_type", "brand", "package_size", "package_count")}

    def yogurt(tx: int, kind: str | None) -> dict[str, Any]:
        return milk(transaction_id=tx, taxonomy_key=leaf, taxonomy_name="Flavoured Greek Yogurt",
                    normalized_name="Mango Greek Yogurt", raw_name="Mango Greek Yogurt 650g",
                    package_value=650, package_unit="g", normalized_unit="kg", product_type_key=kind,
                    field_provenance=sources if kind else {})

    incoming = yogurt(3, "taxonomy:" + leaf)
    for kind in (None, "greek_yogurt.flavoured.mango"):
        previous = [yogurt(1, kind), yogurt(2, kind)]
        baseline = match_repeats(previous)
        assert baseline[0]["product_identity_key"] == baseline[1]["product_identity_key"]
        matched = match_repeats([*previous, incoming])
        assert matched[:2] == baseline
        assert not matched[2].get("product_identity_key")
    old = yogurt(1, "greek_yogurt.flavoured")
    display = yogurt(2, "flavoured greek yogurt")
    rows = [old, display, incoming]
    matched = match_repeats(rows)
    assert len({row["product_identity_key"] for row in matched}) == 1
    assert match_repeats(rows[::-1]) == matched[::-1]
    assert incoming["product_type_key"] == "taxonomy:" + leaf
    for extra in (yogurt(4, "greek_yogurt.plain"), dict(incoming, transaction_id=4, review_decision="rejected")):
        assert not any(row.get("product_identity_key") for row in match_repeats([*rows, extra]))
