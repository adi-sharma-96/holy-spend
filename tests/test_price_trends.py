from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.plugin_models import PersonalBasketRequest
from app.price_trends import build_index, weights

END = date(2026, 12, 1)
Row = dict[str, Any]


def line(day: int, store: str, price: int, count: int = 1, **fields: Any) -> Row:
    return {
        "id": (store, day),
        "transaction_id": (store, day),
        "transaction_date": END - timedelta(days=60 - day),
        "currency": "CAD",
        "purchase_channel": "in_store",
        "merchant": store,
        "product_type_key": "fruit",
        "product_identity_key": "apple",
        "taxonomy_key": "food_dining.groceries.produce.fruit.apples",
        "classification_review_status": "reviewed",
        "normalized_name": "Apples",
        "normalized_unit": "kg",
        "price": price,
        "quantity": count,
        "unit": "kg",
        "line_total_amount": price * count,
        "field_provenance": {k: {"source": "user_confirmed"} for k in ("identity", "quantity", "product_type")},
        **fields,
    }


@pytest.mark.parametrize(
    ("stores", "prices", "counts", "same", "paid"),
    [
        ("AB", [10, 8], [1, 1], None, "-20.0"),
        ("ABAB", [10, 20, 11, 18], [1] * 4, "-3.3", "-3.3"),
        ("ABAB", [10, 20, 11, 18], [9, 1, 1, 9], "6.4", "-3.3"),
        ("AABB", [10, 10, 20, 20], [1] * 4, "0", "100.0"),
    ],
)
def test_prices(stores: str, prices: list[int], counts: list[int], same: str | None, paid: str) -> None:
    rows = [line(i, s, prices[i], counts[i]) for i, s in enumerate(stores)]
    result = build_index(rows, "my_inflation", "CAD", END)
    assert result.overall_delta_percent == (Decimal(same) if same else None)
    assert result.product_count == int(same is not None)
    if same is not None:
        product = result.products[0]
        assert product.baseline_price is None and product.current_price is None
        assert len(product.trends) == 2
    assert build_index(rows[::-1], "what_i_paid", "CAD", END).overall_delta_percent == Decimal(paid)


@pytest.mark.parametrize("n", range(8))
def test_samples(n: int) -> None:
    rows = [line(i, "A", 10, i + 1) for i in range(n)]
    result = build_index(rows, "my_inflation", "CAD", END)
    if n < 2:
        assert result.overall_delta_percent is None
    else:
        assert result.overall_delta_percent == 0
        assert result.products[0].trends[0].sample_size == min(3, n // 2)


def test_net_dates_and_duplicates() -> None:
    a = line(1, "A", 10)
    b = line(
        2,
        "A",
        16,
        line_total_amount=10,
        line_subtotal_amount=16,
        line_discount_amount=8,
        line_tax_amount=1,
        line_fee_amount=1,
    )
    rows = [a, a, b, dict(b, id="split"), dict(b, id="later", transaction_id=3)]
    result = build_index(rows, "my_inflation", "CAD", END)
    assert result.overall_delta_percent == -20
    assert result.covered_spend == 34
    assert result.visits == 3
    assert result.comparison_coverage.eligible_items == 4
    assert build_index([a, line(2, "A", 8)], "my_inflation", "CAD", END).overall_delta_percent == -20


@pytest.mark.parametrize(
    "fields",
    [
        {"purchase_channel": "unknown"},
        {"purchase_channel": "delivery"},
        {"branch": "West"},
        {"transaction_date": END - timedelta(days=180)},
        {"transaction_date": END + timedelta(days=1)},
        {"has_refund": True},
        {"currency": "USD"},
        {"unallocated_discount": True},
        {"normalized_unit": "each"},
        {"product_identity_key": "premium"},
        {"review_decision": "rejected"},
        {"normalized_price_is_estimated": True},
    ],
)
def test_scope(fields: Row) -> None:
    rows = [line(1, "A", 10), line(2, "A", 10, **fields)]
    assert not build_index(rows, "my_inflation", "CAD", END).products


@pytest.mark.parametrize(
    ("store", "fields", "changed"),
    [
        ("Unknown", {}, None),
        ("B", {"purchase_channel": "unknown"}, None),
        ("B", {"purchase_channel": "delivery"}, None),
        ("a", {}, False),
        ("B", {}, True),
        ("A", {"purchase_channel": "online"}, True),
    ],
)
def test_pooled_store_evidence(store: str, fields: Row, changed: bool | None) -> None:
    rows = [line(1, "A", 10), line(2, store, 8, **fields)]
    result = build_index(rows, "what_i_paid", "CAD", END)
    assert result.overall_delta_percent == -20
    assert result.products[0].trends[0].store_mix_changed is changed


def test_cap_and_legacy() -> None:
    assert list(weights({"a": Decimal(90), "b": Decimal(5), "c": Decimal(5)}).values()) == [
        Decimal(".35"),
        Decimal(".325"),
        Decimal(".325"),
    ]
    assert PersonalBasketRequest(currency="CAD").mode is None
    with pytest.raises(ValidationError):
        PersonalBasketRequest.model_validate({"currency": "CAD", "mode": "unknown"})

@pytest.mark.parametrize("unit", ["package", "carton", "pack", "tub"])
@pytest.mark.parametrize("label", ["1X4kg", "1 x 4 kg", "1\u00d74 kg"])
def test_container_count_is_independent(unit: str, label: str) -> None:
    from app.price_trends import exclusion

    row = line(1, "A", 5, 2, raw_name=label, unit=unit, package_value=4, package_unit="kg",
               unit_price_amount=5, paid=Decimal(10))
    for field in ("package_count", "package_size", "measured_value"):
        row["field_provenance"][field] = {"source": "observed_receipt"}
    assert not exclusion(row)
    assert row["basis"] == 8 and row["raw_name"] == label
    assert not exclusion(dict(row, measured_value=8, measured_unit="kg"))
    for conflict in (dict(quantity=None), dict(quantity="1.5"), dict(quantity=0), dict(unit="bag"),
                     dict(unit_price_amount=4), dict(measured_value=4, measured_unit="kg"),
                     dict(raw_name="1 x 1 x 4 kg"), dict(raw_name="1 x 4 kg + bonus"),
                     dict(raw_name="2 x 2 kg"), dict(raw_name="1 x 3 kg")):
        assert exclusion({**row, **conflict})
    del row["field_provenance"]["package_count"]
    assert exclusion(row) == "unverified_package_count"


def test_store_corrections_and_collisions() -> None:
    from app.price_trends import resolve_stores, scope

    alias = dict(observed="Market (Main)", retailer="Market", branch="Main")
    row = line(1, "Market", 5, observed_store="MARKET Main.")
    other = dict(row, branch="North")
    conflict = dict(row, merchant="Market South")
    ambiguous = dict(row)
    resolve_stores([row, other, conflict], [alias])
    assert row["branch"] == "Main" and other["branch"] == "North"
    assert scope(conflict)[1]
    assert scope(row) != scope(dict(row, purchase_channel="delivery", provider_key="courier"))
    resolve_stores([ambiguous], [alias, dict(alias, branch="East")])
    assert scope(ambiguous)[1]
    platform = line(1, "Market Main", 5, observed_store="Market Main")
    resolve_stores([platform], [dict(alias, retailer="Uber Eats")])
    assert scope(platform)[1]


@pytest.mark.parametrize("sign", [-1, 1])
def test_discount_allocation(sign: int) -> None:
    from app.price_trends import discount_unknown

    row: Row = dict(id="a", purchase_channel="delivery", discount_amount=2, delivery_fee=2, line_savings=0)
    waiver = dict(amount=2 * sign, subtype="delivery_discount")
    assert not discount_unknown(dict(row, discounts=[waiver]))
    assert discount_unknown(dict(row, discounts=[waiver], delivery_fee=None))
    assert discount_unknown(dict(row, discounts=[waiver], delivery_fee=1))
    assert discount_unknown(dict(row, discounts=[waiver, waiver], delivery_fee=4))
    assert discount_unknown(dict(row, discounts=[dict(waiver, subtype="membership_benefit")]))
    assert discount_unknown(dict(row, discounts=[waiver, dict(amount=sign)]))
    linked = dict(item_id="a", amount=2 * sign)
    assert not discount_unknown(dict(row, id="b", discounts=[linked]))
    assert discount_unknown(dict(row, discounts=[linked]))
    assert not discount_unknown(dict(row, discounts=[linked], line_discount_amount=2))
    assert discount_unknown(dict(row, discounts=[linked, linked], line_discount_amount=2))


def test_pump_channel_requires_explicit_receipt_evidence() -> None:
    from app.models import TransactionDraftCreate

    def channel(name: str, **kwargs: Any) -> str:
        return TransactionDraftCreate.model_validate(dict(
            source_type="receipt", transaction_date=END, total_amount=10,
            items=[dict(raw_name=name, line_total_amount=10,
                        taxonomy_node_key="transportation.personal_vehicle.fuel.gasoline")], **kwargs,
        )).purchase_channel

    assert channel("Gasoline pump #6") == "in_store"
    assert channel("Gasoline") == "unknown"
    assert channel("Gasoline pump #6", provider_key="courier") == "unknown"
    assert channel("Gasoline pump #6", purchase_channel="online") == "online"


def test_sparse_coverage_is_plain_decimal_for_mcp() -> None:
    result = build_index([line(1, "A", 2, line_total_amount=Decimal("2.00"))], "my_inflation", "CAD", END)
    assert result.overall_delta_percent is None
    assert result.model_dump(mode="json")["coverage_percent"] == "0"


def test_flat_contributions_are_plain_decimal_for_mcp() -> None:
    rows = [line(day, "A", price, id=(day, price), product_identity_key=str(price))
            for day in (1, 2) for price in (1, 2, 4)]
    result = build_index(rows, "my_inflation", "CAD", END)
    assert result.overall_delta_percent == 0
    for product in result.model_dump(mode="json")["products"]:
        assert product["contribution_pp"] == "0"
    assert result.model_dump(mode="json")["contributions_pp"] == {"grocery": "0"}


def test_promotion_receipt_to_both_views() -> None:
    from uuid import UUID

    from app.models import TransactionItem
    from app.plugin_models import ExpenseDraftInput
    from app.price_trends import apply_promotions
    from app.promotions import bind, signature

    draft = ExpenseDraftInput.model_validate(
        dict(
            source_type="receipt",
            transaction_date=END,
            total_amount="24",
            subtotal_amount="30",
            discount_amount="6",
            items=[
                dict(raw_name=name, category_slug="groceries", quantity=1, line_total_amount=price)
                for name, price in [("Apple", 10), ("Pear", 5), ("Other", 15)]
            ],
            adjustments=[
                dict(
                    type="discount",
                    amount=-3,
                    promotion=dict(scope="product", eligible=[0, 1], evidence="$3 off fruit"),
                ),
                dict(
                    type="coupon", amount=3, promotion=dict(scope="basket", eligible=[0, 1, 2], evidence="$3 off order")
                ),
            ],
        )
    )
    saved = [
        TransactionItem.model_construct(id=UUID(int=i), **item.model_dump()) for i, item in enumerate(draft.items, 1)
    ]
    lines = {str(item.id): signature(item) for item in saved}
    entries = [
        dict(amount=adj.amount, proof=dict(bind(adj.promotion, draft.items, saved[::-1]), credit_cents=300))
        for adj in draft.adjustments
        if adj.promotion
    ]
    # The other two lines remain in the allocation base even when absent from the index.
    first = line(1, "A", 10)
    second = line(
        2, "A", 10, id=saved[0].id, receipt_subtotal=30, discount_amount=6, discounts=entries, unallocated_discount=True
    )
    snapshots = {second["transaction_id"]: lines}
    apply_promotions([second], snapshots)
    assert second["promotion_plan"] == (200, 89, True)
    from app.plugin_models import BasketMode

    cases: list[tuple[BasketMode, Decimal]] = [("my_inflation", Decimal("8")), ("what_i_paid", Decimal("7.11"))]
    for mode, paid in cases:
        result = build_index([first, second], mode, "CAD", END)
        assert result.covered_spend == 10 + paid
        assert result.estimated_lines == 1 and result.products[0].trends[0].days[-1].estimated
        assert "estimated" in str(result.summary)
    assert second["line_total_amount"] == 10
    for bad in (dict(discount_amount=7), dict(receipt_subtotal=29), dict(discounts=entries + [dict(amount=1)])):
        changed = {**second, **bad}
        apply_promotions([changed], snapshots)
        assert changed["unallocated_discount"] and "promotion_plan" not in changed
    apply_promotions([second], {second["transaction_id"]: dict(list(lines.items())[1:])})
    assert second["unallocated_discount"]


def test_basket_only_is_estimated_in_pooled_mode() -> None:
    rows = [line(1, "A", 10), line(2, "A", 10, promotion_plan=(0, 200, False))]
    same = build_index(rows, "my_inflation", "CAD", END)
    pooled = build_index(rows, "what_i_paid", "CAD", END)
    assert same.overall_delta_percent == 0 and same.estimated_lines == 0
    assert pooled.overall_delta_percent == -20 and pooled.estimated_lines == 1


def test_promotion_remainder_and_fee_guards() -> None:
    from app.promotions import allocate, split

    assert split(2, {"c": 100, "b": 100, "a": 100}) == {"a": 1, "b": 1, "c": 0}
    lines = {"a": ["A", "purchase", "1", "10.00", "0.00", "0.00", "0.00"]}
    proof = dict(credit_cents=200, scope="fee", targets=[], lines=lines, evidence="Service fee waived")
    row = dict(discounts=[dict(amount=2, proof=proof)], receipt_subtotal=10, receipt_fees=2, discount_amount=2)
    assert allocate(row, lines) == {"a": (0, 0, False)}
    with pytest.raises(ValueError):
        allocate(dict(row, receipt_fees=1), lines)


@pytest.mark.parametrize("targets", [[], [-1], [1, 1], ["1"]])
def test_invalid_promotion_targets(targets: list[Any]) -> None:
    from app.plugin_models import ExpenseDraftAdjustment

    with pytest.raises(ValidationError):
        ExpenseDraftAdjustment.model_validate(
            dict(type="discount", amount=2, promotion=dict(scope="basket", eligible=targets, evidence="printed coupon"))
        )


def test_channel_filters_both_denominator_and_purchase_dates() -> None:
    rows = [line(1, "A", 10), line(2, "A", 12), line(3, "A", 8, purchase_channel="online"),
            line(4, "A", 6, purchase_channel="delivery", provider_key="provider"),
            line(5, "A", 99, purchase_channel=None)]
    store = build_index(rows, "my_inflation", "CAD", END, channel="in_store")
    assert store.channel == "in_store"
    assert store.total_tracked_spend == store.covered_spend == 22
    online = build_index(rows, "what_i_paid", "CAD", END, channel="online")
    assert online.total_tracked_spend == online.covered_spend == 14
    assert build_index(rows, "my_inflation", "CAD", END, channel="online").product_count == 0
    with pytest.raises(ValidationError):
        PersonalBasketRequest(currency="CAD", channel="online")


def test_history_does_not_prefix_fuel_with_station_brand() -> None:
    from app.dashboard import _price_label

    row = {"taxonomy_key": "transport.fuel", "brand": "Shell", "normalized_name": "Regular gasoline"}
    assert _price_label(row, "").lower() == "regular gasoline"
    assert row["brand"] == "Shell"
