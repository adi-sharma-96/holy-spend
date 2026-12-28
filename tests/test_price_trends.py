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
