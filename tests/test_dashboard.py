from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.dashboard import DashboardRepository, dashboard_window
from app.plugin_models import (
    DashboardPeriod,
    ExpenseDashboardRequest,
    ItemPriceHistoryRequest,
    MerchantBreakdownRequest,
    PersonalBasketRequest,
    SearchKnownItemsRequest,
)

USER_ID = UUID("33333333-3333-3333-3333-333333333333")
TRANSACTION_ID = UUID("55555555-5555-5555-5555-555555555555")
ITEM_ID = UUID("66666666-6666-6666-6666-666666666666")


class FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def fetchone(self) -> dict[str, Any] | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return self.rows


def _evidence(name: str, unit: str, *, measured: bool = True) -> dict[str, Any]:
    return {
        "product_identity_key": name.replace(" ", "-"),
        "product_type_key": name.replace(" ", "-"),
        "classification_review_status": "reviewed",
        "field_provenance": {
            "identity": {"source": "user_confirmed"},
            "product_type": {"source": "user_confirmed"},
            "measured_value": {"source": "observed_receipt"},
            "quantity": {"source": "observed_receipt"},
        },
        "normalized_price_is_estimated": False,
        "normalized_unit": unit,
        "has_refund": False,
        "measured_value": Decimal("1") if measured else None,
        "quantity": None if measured else Decimal("1"),
    }


COVERAGE = {
    "id": USER_ID, "currency": "CAD", "kind": "tracking",
    "start_date": date(2026, 1, 1), "end_date": None,
    "reason": "Synthetic complete ledger", "recorded_at": "2026-07-01T00:00:00Z",
}


class FakeDashboardConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, sql: str, params: dict[str, Any]) -> FakeResult:
        if "select raw_name_normalized" in sql:
            return FakeResult([])
        self.calls.append((sql, params))
        if "spending:coverage" in sql:
            return FakeResult([COVERAGE])
        if "dashboard:profile" in sql:
            return FakeResult([{"display_name": "Adi", "default_currency": "CAD"}])
        if "dashboard:totals" in sql:
            return FakeResult(
                [
                    {
                        "classification": "ordinary",
                        "currency": "CAD",
                        "current_count": 1,
                        "previous_count": 1,
                        "current_amount": Decimal("325.40"),
                        "previous_amount": Decimal("280.00"),
                    },
                    {
                        "classification": "unreviewed",
                        "currency": "USD",
                        "current_count": 1,
                        "previous_count": 1,
                        "current_amount": Decimal("40.00"),
                        "previous_amount": Decimal("0"),
                    },
                ]
            )
        if "dashboard:categories" in sql:
            return FakeResult(
                [
                    {
                        "category_slug": "grocery",
                        "category_name": "Grocery & Everyday Retail",
                        "taxonomy_level": 2,
                        "taxonomy_level_name": "Group",
                        "has_children": True,
                        "currency": "CAD",
                        "current_count": 1,
                        "previous_count": 1,
                        "current_amount": Decimal("200"),
                        "previous_amount": Decimal("150"),
                    },
                    {
                        "category_slug": "eating_out",
                        "category_name": "Eating Out",
                        "taxonomy_level": 2,
                        "taxonomy_level_name": "Group",
                        "has_children": True,
                        "currency": "CAD",
                        "current_count": 1,
                        "previous_count": 1,
                        "current_amount": Decimal("50"),
                        "previous_amount": Decimal("70"),
                    },
                ]
            )
        if "dashboard:spend-trend" in sql:
            return FakeResult(
                [
                    {
                        "period_start": date(2026, 6, 1),
                        "label": "Jun",
                        "currency": "CAD",
                        "amount": Decimal("280.00"),
                    },
                    {
                        "period_start": date(2026, 7, 1),
                        "label": "Jul",
                        "currency": "CAD",
                        "amount": Decimal("325.40"),
                    },
                ]
            )
        if "dashboard:review" in sql:
            return FakeResult([{"needs_review_count": 2}])
        if "dashboard:recent" in sql:
            return FakeResult(
                [
                    {
                        "id": TRANSACTION_ID,
                        "transaction_type": "expense",
                        "source_type": "receipt",
                        "status": "confirmed",
                        "transaction_date": date(2026, 7, 25),
                        "merchant_name_raw": "Fresh Market",
                        "merchant_name_normalized": "Fresh Market",
                        "currency": "CAD",
                        "total_amount": Decimal("48.50"),
                        "confirmed_at": None,
                        "item_count": 5,
                    }
                ]
            )
        if "dashboard:daily-spend" in sql:
            return FakeResult(
                [
                    {
                        "spend_date": date(2026, 7, 10),
                        "currency": "CAD",
                        "amount": Decimal("10.98"),
                        "transaction_count": 1,
                    },
                    {
                        "spend_date": date(2026, 7, 25),
                        "currency": "CAD",
                        "amount": Decimal("48.50"),
                        "transaction_count": 2,
                    },
                ]
            )
        if "dashboard:price-changes" in sql:
            rows = [
                    {
                        "normalized_name": "honeycrisp apples",
                        "taxonomy_key": "food_dining.groceries.produce.fruit.apples_pears.apples",
                        "taxonomy_name": "Apples",
                        "currency": "CAD",
                        "normalized_unit": "kg",
                        "price": Decimal("6.59"),
                        "transaction_date": date(2026, 7, 25),
                        "merchant": "Fresh Market",
                        "quantity": None,
                        "unit": None,
                        "measured_value": Decimal("1.25"),
                        "measured_unit": "kg",
                        "package_value": None,
                        "package_unit": None,
                        "updated_at": None,
                        "id": ITEM_ID,
                    },
                    {
                        "normalized_name": "gala apples",
                        "taxonomy_key": "food_dining.groceries.produce.fruit.apples_pears.apples",
                        "taxonomy_name": "Apples",
                        "currency": "CAD",
                        "normalized_unit": "kg",
                        "price": Decimal("5.49"),
                        "transaction_date": date(2026, 7, 10),
                        "merchant": "Budget Foods",
                        "quantity": None,
                        "unit": None,
                        "measured_value": Decimal("2"),
                        "measured_unit": "kg",
                        "package_value": None,
                        "package_unit": None,
                        "updated_at": None,
                        "id": ITEM_ID,
                    },
                    {
                        "normalized_name": "nova red onions",
                        "taxonomy_key": "food_dining.groceries.produce.vegetables.alliums.onions",
                        "taxonomy_name": "Onions",
                        "currency": "CAD",
                        "normalized_unit": "kg",
                        "price": Decimal("3.67"),
                        "transaction_date": date(2026, 7, 22),
                        "merchant": "Fresh Market",
                        "quantity": None,
                        "unit": None,
                        "measured_value": Decimal("1"),
                        "measured_unit": "kg",
                        "package_value": None,
                        "package_unit": None,
                        "updated_at": None,
                        "id": ITEM_ID,
                    },
                ]
            for row in rows:
                original_measurement = row["measured_value"]
                row.update(_evidence(str(row["normalized_name"]), str(row["normalized_unit"])))
                row["measured_value"] = original_measurement
                row["normalized_unit_price_amount"] = row["price"]
            return FakeResult(rows)
        if "dashboard:item-price-history" in sql:
            return FakeResult(
                [
                    {
                        "transaction_id": TRANSACTION_ID,
                        "transaction_item_id": ITEM_ID,
                        "transaction_date": date(2026, 7, 25),
                        "merchant_name": "Fresh Market",
                        "display_name": "Apples",
                        "normalized_name": "honeycrisp apples",
                        "brand": None,
                        "concept_id": None,
                        "variant_id": None,
                        "product_identity_key": None,
                        "product_type_key": None,
                        "field_provenance": {},
                        "classification_review_status": "reviewed",
                        "taxonomy_key": "food_dining.groceries.produce.fruit.apples_pears.apples",
                        "taxonomy_name": "Apples",
                        "currency": "CAD",
                        "normalized_unit": "kg",
                        "normalized_unit_price_amount": Decimal("6.59"),
                        "is_estimated": True,
                        "quantity": None,
                        "unit": None,
                        "measured_value": Decimal("2"),
                        "measured_unit": "lb",
                        "package_value": None,
                        "package_unit": None,
                        "line_total_amount": Decimal("5.98"),
                    }
                ]
            )
        raise AssertionError(f"Unexpected SQL: {sql}")


class FakeDashboardConnWithZeroCategory(FakeDashboardConn):
    def execute(self, sql: str, params: dict[str, Any]) -> FakeResult:
        if "select raw_name_normalized" in sql:
            return FakeResult([])
        if "dashboard:categories" in sql:
            self.calls.append((sql, params))
            return FakeResult(
                [
                    {
                        "category_slug": "grocery",
                        "category_name": "Grocery & Everyday Retail",
                        "taxonomy_level": 2,
                        "taxonomy_level_name": "Group",
                        "has_children": True,
                        "currency": "CAD",
                        "current_count": 1,
                        "previous_count": 1,
                        "current_amount": Decimal("200"),
                        "previous_amount": Decimal("150"),
                    },
                    {
                        "category_slug": "subscriptions",
                        "category_name": "Subscriptions",
                        "taxonomy_level": 2,
                        "taxonomy_level_name": "Group",
                        "has_children": False,
                        "currency": "CAD",
                        "current_count": 1,
                        "previous_count": 1,
                        "current_amount": Decimal("0"),
                        "previous_amount": Decimal("40"),
                    },
                ]
            )
        return super().execute(sql, params)


class FakeMerchantConn:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, sql: str, params: dict[str, Any]) -> FakeResult:
        if "select raw_name_normalized" in sql:
            return FakeResult([])
        self.calls.append((sql, params))
        if "spending:coverage" in sql:
            return FakeResult([COVERAGE])
        if "dashboard:merchants" in sql:
            return FakeResult([
                {**row, "current_count": row["visit_count"], "previous_count": int(row["previous_amount"] != 0)}
                for row in self.rows
            ])
        raise AssertionError(f"Unexpected SQL: {sql}")


class FakeBasketConn:
    def __init__(self, rows: list[dict[str, Any]], total_tracked_spend: str = "0") -> None:
        self.rows = rows
        self.total_tracked_spend = total_tracked_spend
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, sql: str, params: dict[str, Any]) -> FakeResult:
        if "select raw_name_normalized" in sql:
            return FakeResult([])
        self.calls.append((sql, params))
        if "dashboard:tracked-total" in sql:
            return FakeResult([{"total": Decimal(self.total_tracked_spend)}])
        if "dashboard:price-changes" in sql:
            return FakeResult(self.rows[::-1])
        if "dashboard:personal-basket" in sql:
            return FakeResult(self.rows)
        raise AssertionError(f"Unexpected SQL: {sql}")


def _basket_row(
    name: str,
    taxonomy_key: str,
    unit: str,
    price: str,
    line_total: str,
    when: date,
    merchant: str = "Test Market",
    brand: str | None = None,
) -> dict[str, Any]:
    if taxonomy_key.endswith(".apples_pears"):
        taxonomy_key += ".apples"
    if taxonomy_key.endswith(".yogurt_fermented.yogurt"):
        taxonomy_key = taxonomy_key.replace(".yogurt_fermented.yogurt", ".yogurt_fermented.greek_yogurt.flavoured")
    if taxonomy_key.endswith(".alliums"):
        taxonomy_key += ".onions"
    row = {
        "normalized_name": name,
        "brand": brand,
        "taxonomy_key": taxonomy_key,
        "normalized_unit": unit,
        "price": Decimal(price),
        "line_total_amount": Decimal(line_total),
        "transaction_date": when,
        "merchant": merchant,
    }
    row.update(_evidence(name, unit, measured=unit != "each"))
    row["normalized_unit_price_amount"] = row["price"]
    row["currency"] = "CAD"
    return row


def test_cappuccino_flavoured_yogurt_is_not_a_prepared_drink() -> None:
    rows = [
        _basket_row("cappuccino yogurt", "food_dining.groceries.dairy_eggs.yogurt_fermented.greek_yogurt.flavoured",
                    "kg", "5", "3", date(2026, 7, day))
        for day in (1, 2)
    ]
    repo = DashboardRepository(FakeBasketConn(rows, "6"), USER_ID, today=lambda: date(2026, 7, 27))
    basket = repo.get_personal_basket(PersonalBasketRequest(currency="CAD"))
    change, = repo._price_changes(dashboard_window(DashboardPeriod.MONTH, date(2026, 7, 27)), 10)
    assert basket.products[0].purchase_count == change.sample_size == 2


def test_confirmed_identity_with_only_raw_label_still_counts() -> None:
    rows = [
        _basket_row("red onions", "food_dining.groceries.produce.vegetables.alliums",
                    "kg", "3", "3", date(2026, 7, day))
        for day in (1, 2, 3)
    ]
    rows[2].update(normalized_name=None, raw_name="ONIONS RED")
    rows[1].update(normalized_name=None, raw_name="ONIONS RED", field_provenance={})
    repo = DashboardRepository(FakeBasketConn(rows, "9"), USER_ID, today=lambda: date(2026, 7, 27))
    basket = repo.get_personal_basket(PersonalBasketRequest(currency="CAD"))
    change, = repo._price_changes(dashboard_window(DashboardPeriod.MONTH, date(2026, 7, 27)), 10)
    assert basket.products[0].purchase_count == change.sample_size == 2
    assert change.label == "Red Onions"
    assert rows[2]["normalized_name"] is None


def test_deal_is_last_drop_and_not_a_historical_low() -> None:
    rows = [
        _basket_row("gala apples", "food_dining.groceries.produce.fruit.apples_pears",
                    "kg", price, price, date(2026, 7, day), merchant=store)
        for day, price, store in [(1, "1", "A"), (2, "5", "B"), (3, "4", "C")]
    ]
    repo = DashboardRepository(FakeBasketConn(rows), USER_ID)
    window = dashboard_window(DashboardPeriod.MONTH, date(2026, 7, 27))
    change, = repo._price_changes(window, 10)
    assert change.best_price == 1
    assert change.comparison_merchant == "B"
    assert change.savings_amount == 1 and change.savings_percent == 20
    rows.pop()
    rise, = repo._price_changes(window, 10)
    assert rise.savings_amount == rise.savings_percent == 0
    rows[1]["price"] = rows[0]["price"]
    headlines: list[tuple[Decimal, Any]] = []
    repo._price_changes(window, 10, headlines)
    assert not repo._insights([], [], headlines, 0)
    rows[1]["price"] = Decimal("0.999")
    rounding, = repo._price_changes(window, 10)
    assert rounding.savings_amount == rounding.delta_percent == 0
    assert rounding.current_price == Decimal("0.999")
    for row in rows:
        row.update(unit_price_amount=row["price"], unit_price_basis_value=1)
    printed, = repo._price_changes(window, 10)
    assert printed.delta_percent == Decimal("-0.1")


def test_basket_retains_subcent_changes_and_caps_final_weight() -> None:
    rows = [
        _basket_row(name, "food_dining.groceries.produce.fruit.apples_pears",
                    "kg", price, spend, date(2026, 7, day))
        for name, spend in [("gala", "99"), ("fuji", "1"), ("pink lady", "1")]
        for day, price in [(1, "0.004"), (2, "0.008" if name == "gala" else "0.004")]
    ]
    repo = DashboardRepository(FakeBasketConn(rows, "202"), USER_ID, today=lambda: date(2026, 7, 27))
    basket = repo.get_personal_basket(PersonalBasketRequest(currency="CAD"))
    assert basket.products[0].delta_percent == 100
    assert basket.overall_delta_percent == 35


def test_split_lines_cannot_create_a_repeat_purchase() -> None:
    rows = [
        {**_basket_row("gala", "food_dining.groceries.produce.fruit.apples_pears",
                       "kg", "1", "1", date(2026, 7, 1)), "transaction_id": tx}
        for tx in ("a", "a", "b")
    ]
    repo = DashboardRepository(FakeBasketConn(rows, "3"), USER_ID, today=lambda: date(2026, 7, 27))
    basket = repo.get_personal_basket(PersonalBasketRequest(currency="CAD"))
    assert not basket.products
    assert basket.comparison_coverage.eligible_items == 0
    assert basket.comparison_coverage.excluded_items == 3
    change, = repo._price_changes(dashboard_window(DashboardPeriod.MONTH, date(2026, 7, 27)), 10)
    assert change.sample_size == 1 and change.delta_percent is None


def test_calendar_month_window_compares_equal_month_to_date_progress() -> None:
    window = dashboard_window(DashboardPeriod.MONTH, date(2026, 7, 27))

    assert window.current_start == date(2026, 7, 1)
    assert window.current_end == date(2026, 7, 27)
    assert window.previous_start == date(2026, 6, 1)
    assert window.previous_end == date(2026, 6, 27)


def test_month_window_caps_comparison_at_shorter_previous_month() -> None:
    window = dashboard_window(DashboardPeriod.MONTH, date(2026, 3, 31))

    assert window.previous_start == date(2026, 2, 1)
    assert window.previous_end == date(2026, 2, 28)


def test_year_window_compares_equal_year_to_date_progress() -> None:
    window = dashboard_window(DashboardPeriod.YEAR, date(2026, 7, 27))

    assert window.previous_start == date(2025, 1, 1)
    assert window.previous_end == date(2025, 7, 27)


def test_dashboard_keeps_currencies_separate_and_builds_focused_insights() -> None:
    conn = FakeDashboardConn()
    response = DashboardRepository(
        conn,
        USER_ID,
        today=lambda: date(2026, 7, 27),
    ).get_dashboard(ExpenseDashboardRequest())

    assert response.display_name == "Adi"
    assert [total.currency for total in response.totals] == ["CAD", "USD"]
    assert response.totals[0].delta_percent == Decimal("16.2")
    assert response.totals[1].delta_percent is None
    # Grocery(200) + Eating Out(50) = 250, but the real CAD total is 325.40 -
    # the gap (75.40 of tax/fees/tips never attached to an item) now shows as
    # its own row and is folded into the share denominator, so grocery's true
    # share of total spend is 61.5%, not 80% of just the classified portion.
    assert response.categories[0].share_percent == Decimal("61.5")
    assert response.categories[0].taxonomy_level_name == "Group"
    cad_adjustments = next(
        c
        for c in response.categories
        if c.category_slug == "adjustments.taxes_fees" and c.currency == "CAD"
    )
    assert cad_adjustments.current_amount == Decimal("75.40")
    assert cad_adjustments.previous_amount == Decimal("60")
    assert cad_adjustments.share_percent == Decimal("23.2")
    assert response.spend_trend[-1].amount == Decimal("325.40")
    assert [daily.spend_date for daily in response.daily_spend] == [
        date(2026, 7, 10),
        date(2026, 7, 25),
    ]
    assert response.daily_spend[1].amount == Decimal("48.50")
    assert response.daily_spend[1].transaction_count == 2
    assert response.recent_transactions[0].item_count == 5
    assert response.needs_review_count == 2
    assert response.price_changes[0].normalized_unit == "kg"
    assert response.price_changes[0].identity_key == "product:honeycrisp-apples"
    assert response.price_changes[0].sample_size == 1
    assert response.price_changes[0].comparison_price is None
    assert response.price_changes[0].savings_amount == Decimal("0")
    assert response.price_changes[1].label == "Nova Red Onions"
    assert response.price_changes[1].delta_amount is None
    assert response.price_changes[1].recent_prices == [Decimal("3.67")]
    assert response.price_changes[2].identity_key == "product:gala-apples"
    assert len(response.insights) == 3
    for sql, params in conn.calls:
        assert params.get("user_id", params.get("user")) == USER_ID
        if "dashboard:totals" in sql or "dashboard:categories" in sql:
            assert "t.status = 'confirmed'" in sql
        if "dashboard:categories" in sql:
            assert "category.stable_key not like 'unclassified.%%'" in sql
        if "dashboard:review" in sql:
            assert "node.stable_key = 'unclassified.needs_review'" in sql
        if "dashboard:price-changes" in sql:
            assert "t.transaction_date <= %(current_end)s" in sql
            assert "i.normalized_price_is_estimated" in sql


def test_dashboard_drops_categories_with_no_current_period_spend() -> None:
    conn = FakeDashboardConnWithZeroCategory()
    response = DashboardRepository(
        conn,
        USER_ID,
        today=lambda: date(2026, 7, 27),
    ).get_dashboard(ExpenseDashboardRequest())

    slugs = [category.category_slug for category in response.categories]
    # The zero-current "subscriptions" row is still dropped - it's empty and
    # doesn't count toward the share denominator either way. The two
    # "adjustments.taxes_fees" rows are the CAD and USD reconciliation gaps
    # (real total minus what actually got attached to a category).
    assert slugs == ["grocery", "adjustments.taxes_fees", "adjustments.taxes_fees"]
    assert response.categories[0].share_percent == Decimal("61.5")
    cad_adjustments = response.categories[1]
    assert cad_adjustments.currency == "CAD"
    assert cad_adjustments.current_amount == Decimal("125.40")
    assert cad_adjustments.share_percent == Decimal("38.5")
    usd_adjustments = response.categories[2]
    assert usd_adjustments.currency == "USD"
    assert usd_adjustments.current_amount == Decimal("40")
    assert usd_adjustments.share_percent == Decimal("100.0")


def test_merchant_breakdown_computes_deltas_and_drops_zero_current_rows() -> None:
    rows = [
        {
            "merchant_name": "Farm Boy",
            "current_amount": Decimal("120"),
            "previous_amount": Decimal("100"),
            "visit_count": 4,
        },
        {
            "merchant_name": "No Frills",
            "current_amount": Decimal("80"),
            "previous_amount": Decimal("100"),
            "visit_count": 2,
        },
        {
            "merchant_name": "Pizzeria Libretto",
            "current_amount": Decimal("40"),
            "previous_amount": Decimal("0"),
            "visit_count": 1,
        },
        {
            "merchant_name": "TTC",
            "current_amount": Decimal("20"),
            "previous_amount": Decimal("20"),
            "visit_count": 1,
        },
        {
            "merchant_name": "Old Gym",
            "current_amount": Decimal("0"),
            "previous_amount": Decimal("60"),
            "visit_count": 0,
        },
    ]
    conn = FakeMerchantConn(rows)
    response = DashboardRepository(
        conn,
        USER_ID,
        today=lambda: date(2026, 7, 27),
    ).get_merchant_breakdown(
        MerchantBreakdownRequest(currency="cad", period=DashboardPeriod.MONTH)
    )

    names = [merchant.merchant_name for merchant in response.merchants]
    assert names == ["Farm Boy", "No Frills", "Pizzeria Libretto", "TTC"]
    assert "Old Gym" not in names

    farm_boy, no_frills, pizzeria, ttc = response.merchants
    assert farm_boy.delta_percent == Decimal("20.0")
    assert farm_boy.average_amount == Decimal("30.00")
    assert farm_boy.share_percent == Decimal("46.2")

    assert no_frills.delta_percent == Decimal("-20.0")
    assert no_frills.share_percent == Decimal("30.8")

    # No prior-period spend at all - genuinely "New," not a computed 0%.
    assert pizzeria.delta_percent is None
    assert pizzeria.share_percent == Decimal("15.4")

    # Spent the same both periods - a real computed tie, distinct from "New."
    assert ttc.delta_percent == Decimal("0.0")
    assert ttc.share_percent == Decimal("7.7")

    assert response.currency == "CAD"
    for sql, params in conn.calls:
        if "spending:coverage" in sql:
            continue
        assert params["currency"] == "CAD"
        assert "t.status = 'confirmed'" in sql


def test_merchant_breakdown_respects_the_requested_limit() -> None:
    rows = [
        {
            "merchant_name": f"Merchant {index}",
            "current_amount": Decimal(str(100 - index)),
            "previous_amount": Decimal("0"),
            "visit_count": 1,
        }
        for index in range(5)
    ]
    conn = FakeMerchantConn(rows)
    response = DashboardRepository(conn, USER_ID, today=lambda: date(2026, 7, 27)).get_merchant_breakdown(
        MerchantBreakdownRequest(currency="CAD", period=DashboardPeriod.MONTH, limit=2)
    )

    assert [merchant.merchant_name for merchant in response.merchants] == [
        "Merchant 0",
        "Merchant 1",
    ]


def test_price_history_excludes_unverified_legacy_purchase() -> None:
    conn = FakeDashboardConn()
    response = DashboardRepository(conn, USER_ID).get_item_price_history(
        ItemPriceHistoryRequest(identity_key="product:apples", currency="cad")
    )

    assert response.series == []
    sql, params = conn.calls[-1]
    assert params["currency"] == "CAD"


def test_item_price_history_basket_identity_never_falls_back_to_family() -> None:
    conn = FakeDashboardConn()
    response = DashboardRepository(conn, USER_ID).get_item_price_history(
        ItemPriceHistoryRequest(
            identity_key="basket:honeycrisp-apples@kg@store:fresh-market", currency="cad"
        )
    )

    assert response.series == []


class FakeDashboardConnTwoUnits(FakeDashboardConn):
    """A 'product' identity that spans two units (e.g. croissants sold both by
    weight and by count) - Deals' taxonomy-leaf identity doesn't fold unit
    into the key, so both rows share identity_key "product:croissants"."""

    def execute(self, sql: str, params: dict[str, Any]) -> FakeResult:
        if "select raw_name_normalized" in sql:
            return FakeResult([])
        if "dashboard:item-price-history" in sql:
            self.calls.append((sql, params))
            rows = [
                    {
                        "transaction_id": TRANSACTION_ID,
                        "transaction_item_id": ITEM_ID,
                        "transaction_date": date(2026, 7, 20),
                        "merchant_name": "TD Office",
                        "display_name": "Croissants",
                        "normalized_name": "croissants",
                        "brand": None,
                        "concept_id": None,
                        "variant_id": None,
                        "taxonomy_key": "food_dining.groceries.bread_bakery.pastries.croissants",
                        "taxonomy_name": "Croissants",
                        "currency": "CAD",
                        "normalized_unit": "each",
                        "normalized_unit_price_amount": Decimal("2.48"),
                        "quantity": None,
                        "unit": None,
                        "measured_value": None,
                        "measured_unit": None,
                        "package_value": None,
                        "package_unit": None,
                        "line_total_amount": Decimal("2.48"),
                    },
                    {
                        "transaction_id": TRANSACTION_ID,
                        "transaction_item_id": ITEM_ID,
                        "transaction_date": date(2026, 7, 18),
                        "merchant_name": "FreshCo",
                        "display_name": "Croissants",
                        "normalized_name": "croissants",
                        "brand": None,
                        "concept_id": None,
                        "variant_id": None,
                        "taxonomy_key": "food_dining.groceries.bread_bakery.pastries.croissants",
                        "taxonomy_name": "Croissants",
                        "currency": "CAD",
                        "normalized_unit": "kg",
                        "normalized_unit_price_amount": Decimal("20.37"),
                        "quantity": None,
                        "unit": None,
                        "measured_value": Decimal("0.3"),
                        "measured_unit": "kg",
                        "package_value": None,
                        "package_unit": None,
                        "line_total_amount": Decimal("6.11"),
                    },
                ]
            for row in rows:
                row.update(_evidence(
                    "croissants", str(row["normalized_unit"]), measured=row["normalized_unit"] == "kg"
                ))
                if row["normalized_unit"] == "each":
                    row["unit"] = "each"
                row["product_identity_key"] = "croissants"
            return FakeResult(rows)
        return super().execute(sql, params)


def test_item_price_history_disambiguates_a_product_that_spans_two_units() -> None:
    conn = FakeDashboardConnTwoUnits()

    both = DashboardRepository(conn, USER_ID).get_item_price_history(
        ItemPriceHistoryRequest(identity_key="product:croissants", currency="cad")
    )
    assert {series.normalized_unit for series in both.series} == {"each", "kg"}

    each_only = DashboardRepository(conn, USER_ID).get_item_price_history(
        ItemPriceHistoryRequest(
            identity_key="product:croissants", currency="cad", normalized_unit="each"
        )
    )
    assert len(each_only.series) == 1
    assert each_only.series[0].normalized_unit == "each"
    assert each_only.series[0].points[0].merchant_name == "TD Office"

    kg_only = DashboardRepository(conn, USER_ID).get_item_price_history(
        ItemPriceHistoryRequest(
            identity_key="product:croissants", currency="cad", normalized_unit="kg"
        )
    )
    assert len(kg_only.series) == 1
    assert kg_only.series[0].normalized_unit == "kg"
    assert kg_only.series[0].points[0].merchant_name == "FreshCo"


class FakeDashboardConnKnownItems(FakeDashboardConn):
    def execute(self, sql: str, params: dict[str, Any]) -> FakeResult:
        if "select raw_name_normalized" in sql:
            return FakeResult([])
        if "dashboard:search-known-items" in sql:
            self.calls.append((sql, params))
            return FakeResult(
                [
                    {
                        "normalized_name": "Sealtest Partly Skimmed Milk 4 L",
                        "brand": "Sealtest",
                        "taxonomy_key": "food_dining.groceries.dairy_eggs.milk.cows_milk.fresh_milk",
                        "taxonomy_name": "Milk",
                        "purchase_count": 2,
                        "last_purchased": date(2026, 8, 11),
                        "last_merchant": "FreshCo",
                    },
                    {
                        "normalized_name": "Natrel 2% Milk 4L",
                        "brand": "Natrel",
                        "taxonomy_key": "food_dining.groceries.dairy_eggs.milk.cows_milk.fresh_milk",
                        "taxonomy_name": "Milk",
                        "purchase_count": 1,
                        "last_purchased": date(2026, 7, 25),
                        "last_merchant": "FreshCo",
                    },
                ]
            )
        return super().execute(sql, params)


def test_search_known_items_returns_every_variant_matching_a_short_query() -> None:
    # This is the fix for get_item_price_history's "name:" identity match
    # being useless for discovery: it requires the exact stored text, so a
    # receipt-processing agent guessing "milk" gets nothing back from it even
    # when matching purchases exist under different wording ("Sealtest
    # Partly Skimmed Milk 4 L", "Natrel 2% Milk 4L"). search_known_items does
    # a real substring search so both are surfaced for reuse.
    conn = FakeDashboardConnKnownItems()
    response = DashboardRepository(conn, USER_ID).search_known_items(
        SearchKnownItemsRequest(query="milk")
    )

    assert response.query == "milk"
    assert [item.normalized_name for item in response.items] == [
        "Sealtest Partly Skimmed Milk 4 L",
        "Natrel 2% Milk 4L",
    ]
    assert response.items[0].purchase_count == 2
    assert response.items[0].brand == "Sealtest"


def test_search_known_items_escapes_sql_wildcards_in_the_query() -> None:
    # A literal "%" or "_" in the owner's query must not act as a SQL
    # wildcard - otherwise "50% milk" would match everything, not just
    # products containing a literal percent sign.
    conn = FakeDashboardConnKnownItems()
    DashboardRepository(conn, USER_ID).search_known_items(
        SearchKnownItemsRequest(query="50% milk_shake")
    )

    _, params = conn.calls[-1]
    assert params["pattern"] == "%50\\% milk\\_shake%"


def test_personal_basket_separates_exact_products_and_weights_by_spend() -> None:
    rows = [
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "5.00",
            "6.00",
            date(2026, 5, 10),
        ),
        _basket_row(
            "greek yogurt",
            "food_dining.groceries.dairy_eggs.yogurt_fermented.yogurt",
            "kg",
            "8.00",
            "8.00",
            date(2026, 5, 5),
        ),
        _basket_row(
            "gala apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "4.50",
            "4.50",
            date(2026, 6, 1),
        ),
        _basket_row(
            "ground coffee",
            "food_dining.groceries.beverages.coffee",
            "kg",
            "5.00",
            "5.00",
            date(2026, 7, 1),
        ),
        _basket_row(
            "greek yogurt",
            "food_dining.groceries.dairy_eggs.yogurt_fermented.yogurt",
            "kg",
            "7.00",
            "7.00",
            date(2026, 7, 15),
        ),
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "6.00",
            "7.20",
            date(2026, 7, 20),
        ),
    ]
    conn = FakeBasketConn(rows, total_tracked_spend="50.00")
    index = DashboardRepository(conn, USER_ID, today=lambda: date(2026, 7, 27)).get_personal_basket(
        PersonalBasketRequest(currency="cad")
    )

    assert index.currency == "CAD"
    assert index.window_days == 180
    assert index.product_count == 2
    labels = {product.label for product in index.products}
    assert labels == {"Test Market Honeycrisp Apples", "Greek Yogurt"}
    # total_tracked_spend comes from an independent query over ALL confirmed
    # spend across the trackable categories, not just rows with a normalized
    # name/unit price - it can be (and here is) larger than what the tracked
    # products themselves add up to, so coverage honestly reflects
    # untracked/unnormalized spend too.
    assert index.total_tracked_spend == Decimal("50.00")
    assert index.covered_spend == Decimal("28.20")
    assert index.coverage_percent == Decimal("56.4")
    # Yogurt has more raw spend (15.00) than apples (13.20), but the 35% cap
    # equalizes their influence, so the overall figure is the simple average
    # of their two deltas: (20.0 + -12.5) / 2 = 3.75, rounded to 3.8.
    assert index.overall_delta_percent == Decimal("3.8")
    assert index.confidence == "low"

    apples = next(p for p in index.products if p.label == "Test Market Honeycrisp Apples")
    assert apples.delta_percent == Decimal("20.0")
    assert apples.purchase_count == 2
    assert apples.spend_amount == Decimal("13.20")
    # Sorted by spend share: yogurt (15.00) leads apples (13.20).
    assert [p.label for p in index.products] == ["Greek Yogurt", "Test Market Honeycrisp Apples"]

    for _sql, params in conn.calls:
        assert params["currency"] == "CAD"
        assert params["window_start"] == date(2026, 1, 29)
        assert params["window_end"] == date(2026, 7, 27)


def test_personal_basket_smooths_baseline_and_current_across_multiple_purchases() -> None:
    rows = [
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "10.00",
            "10.00",
            date(2026, 1, 29),
        ),
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "10.00",
            "10.00",
            date(2026, 2, 15),
        ),
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "10.00",
            "10.00",
            date(2026, 3, 15),
        ),
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "10.00",
            "10.00",
            date(2026, 5, 15),
        ),
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "15.00",
            "15.00",
            date(2026, 6, 15),
        ),
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            # A single one-off spike on the very last purchase - smoothing
            # exists specifically so this doesn't dominate the trend.
            "40.00",
            "40.00",
            date(2026, 7, 20),
        ),
    ]
    conn = FakeBasketConn(rows, total_tracked_spend="120.00")
    index = DashboardRepository(conn, USER_ID, today=lambda: date(2026, 7, 27)).get_personal_basket(
        PersonalBasketRequest(currency="cad")
    )

    assert index.product_count == 1
    apples = index.products[0]
    assert apples.purchase_count == 6
    # Baseline = average of the first 3 purchases (10, 10, 10) = 10.00.
    assert apples.baseline_price == Decimal("10.00")
    # Current = average of the last 3 purchases (10, 15, 40) = 21.67 - not the
    # raw 40.00 spike on the single latest receipt, which alone would read as
    # a 200% increase instead of the smoothed 116.7%.
    assert apples.current_price == Decimal("65") / 3
    assert apples.delta_percent == Decimal("116.7")
    assert apples.baseline_date == date(2026, 1, 29)
    assert apples.current_date == date(2026, 7, 20)


def test_personal_basket_confidence_is_high_with_broad_coverage() -> None:
    rows = []
    for index in range(8):
        rows.append(
            _basket_row(
                f"vegetable {index}",
                "food_dining.groceries.produce.vegetables.alliums",
                "kg",
                "2.00",
                "2.00",
                date(2026, 5, 1),
            )
        )
        rows.append(
            _basket_row(
                f"vegetable {index}",
                "food_dining.groceries.produce.vegetables.alliums",
                "kg",
                "2.20",
                "2.20",
                date(2026, 7, 20),
            )
        )
    conn = FakeBasketConn(rows, total_tracked_spend="33.60")
    result = DashboardRepository(conn, USER_ID, today=lambda: date(2026, 7, 27)).get_personal_basket(
        PersonalBasketRequest(currency="cad")
    )

    assert result.product_count == 8
    assert result.coverage_percent == Decimal("100.0")
    assert result.confidence == "high"


def test_personal_basket_with_no_qualifying_products_is_honest_about_it() -> None:
    rows = [
        _basket_row(
            "honeycrisp apples",
            "food_dining.groceries.produce.fruit.apples_pears",
            "kg",
            "5.00",
            "5.00",
            date(2026, 7, 20),
        ),
    ]
    conn = FakeBasketConn(rows, total_tracked_spend="5.00")
    result = DashboardRepository(conn, USER_ID, today=lambda: date(2026, 7, 27)).get_personal_basket(
        PersonalBasketRequest(currency="cad")
    )

    assert result.product_count == 0
    assert result.overall_delta_percent is None
    assert result.confidence == "low"
    assert result.covered_spend == Decimal("0")


def test_personal_basket_compares_confirmed_product_across_merchants() -> None:
    rows = [
        _basket_row(
            "liquid detergent",
            "housing_utilities.household_operations.laundry_supplies",
            "each",
            "12.00",
            "12.00",
            date(2026, 5, 1),
            merchant="Costco",
            brand="Tide",
        ),
        _basket_row(
            "liquid detergent",
            "housing_utilities.household_operations.laundry_supplies",
            "each",
            "13.00",
            "13.00",
            date(2026, 7, 1),
            merchant="Costco",
            brand="Tide",
        ),
        _basket_row(
            "liquid detergent",
            "housing_utilities.household_operations.laundry_supplies",
            "each",
            "14.00",
            "14.00",
            date(2026, 5, 15),
            merchant="Walmart",
            brand="Tide",
        ),
        _basket_row(
            "liquid detergent",
            "housing_utilities.household_operations.laundry_supplies",
            "each",
            "15.50",
            "15.50",
            date(2026, 7, 10),
            merchant="Walmart",
            brand="Tide",
        ),
    ]
    conn = FakeBasketConn(rows, total_tracked_spend="60.00")
    result = DashboardRepository(conn, USER_ID, today=lambda: date(2026, 7, 27)).get_personal_basket(
        PersonalBasketRequest(currency="cad")
    )

    assert result.product_count == 1
    assert result.products[0].label == "Tide Liquid Detergent"
    assert result.products[0].purchase_count == 4


def test_personal_basket_excludes_estimated_unit_prices_from_the_query() -> None:
    # Same class of bug as Price Watch: a multi-count pack priced as "1 each" because its
    # package size was never captured shouldn't be able to swing the inflation index.
    conn = FakeBasketConn([], total_tracked_spend="0")
    DashboardRepository(conn, USER_ID, today=lambda: date(2026, 7, 27)).get_personal_basket(
        PersonalBasketRequest(currency="cad")
    )

    sql, _ = next(call for call in conn.calls if "dashboard:personal-basket" in call[0])
    assert "i.normalized_price_is_estimated" in sql


def test_headlines_rank_before_paging_without_changing_price_history() -> None:
    rows = [
        dict(_basket_row(name, "food_dining.groceries.produce.fruit.apples_pears", "kg", price, price,
                         date(2026, 7, day)), measured_unit="kg")
        for name, prices in [("gala apples", ["20", "26"]), ("fuji apples", ["0.1", "0.4"]),
                             ("pink apples", ["25", "20"]), ("red apples", ["30", "35"]),
                             ("green apples", ["30", "35"]), ("yellow apples", ["30", "34.999"])]
        for day, price in enumerate(prices, 1)
    ]
    repo = DashboardRepository(FakeBasketConn(rows), USER_ID)
    window = dashboard_window(DashboardPeriod.MONTH, date(2026, 7, 12))
    headlines: list[tuple[Decimal, Any]] = []
    page = repo._price_changes(window, 1, headlines)
    assert page == repo._price_changes(window, 100)[:1]
    assert page[0].delta_percent == 300
    assert len(headlines) == 4
    dashboard = DashboardRepository(FakeDashboardConn(), USER_ID, today=lambda: date(2026, 7, 27))
    response = dashboard.get_dashboard(ExpenseDashboardRequest())
    mixed = repo._insights(response.totals, response.categories, headlines, 1)
    assert [item.kind for item in mixed] == ["review", "price", "price"]
    insights = repo._insights([], [], headlines, 0)
    assert [item.title for item in insights] == ["Gala Apples", "Green Apples", "Pink Apples"]
    assert "6.00 more" in insights[0].detail and "5.00 less" in insights[2].detail


def test_headline_requires_real_quantity_in_price_unit() -> None:
    from app.dashboard import _headline_impact

    evidence = {key: {"source": "observed_receipt"} for key in ("quantity", "package_count", "package_size")}
    row: dict[str, Any] = dict(currency="CAD", normalized_unit="kg", quantity=2, unit="each",
                               package_value=340, package_unit="g", field_provenance=evidence)
    row["line_total_amount"] = Decimal("6.80")
    assert _headline_impact(row, dict(row, line_total_amount=Decimal("13.60"))) == Decimal("-6.8")
    liquid = dict(row, package_unit="ml", normalized_unit="L")
    assert _headline_impact(liquid, dict(liquid, line_total_amount=0)) == Decimal("6.8")
    count = dict(row, package_value=None, normalized_unit="each", line_total_amount=10)
    assert _headline_impact(count, dict(count, line_total_amount=5)) == 5
    assert _headline_impact(count, dict(count, line_total_amount=Decimal("5.0001"))) is None
    assert _headline_impact(dict(count, quantity=2000, line_total_amount=2006),
                            dict(count, quantity=1, line_total_amount=1)) is None
    invalid: dict[str, Any]
    for invalid in (dict(row, currency="USD"), dict(row, quantity=0), dict(row, normalized_unit="L"),
                    dict(row, quantity=None, unit_price_basis_value=1), dict(row, normalized_price_is_estimated=True),
                    dict(row, field_provenance={}), dict(row, quantity=-1), dict(row, unallocated_discount=True)):
        assert _headline_impact(invalid, dict(row, line_total_amount=100)) is None


def test_headlines_compare_net_costs_without_changing_printed_price_history() -> None:
    rows = [
        dict(_basket_row("gala apples", "food_dining.groceries.produce.fruit.apples_pears",
                         "kg", printed, paid, date(2026, 7, day)),
             measured_unit="kg", unit_price_amount=Decimal(printed), unit_price_basis_value=Decimal(1),
             line_subtotal_amount=Decimal(printed), line_discount_amount=Decimal(printed) - Decimal(paid))
        for day, printed, paid in [(1, "10", "10"), (2, "16", "8")]
    ]
    repo = DashboardRepository(FakeBasketConn(rows), USER_ID)
    window = dashboard_window(DashboardPeriod.MONTH, date(2026, 7, 12))
    headlines: list[tuple[Decimal, Any]] = []
    change, = repo._price_changes(window, 1, headlines)
    assert change.current_price == 16 and change.delta_amount == 6
    assert change.recent_prices == [10, 16] and change.savings_amount == 0
    assert not headlines  # Paid 2 less, below the floor, never 6 more.

    # Same printed price, different quantities, discounts on both purchases.
    rows[0].update(price=Decimal(16), unit_price_amount=Decimal(16), line_subtotal_amount=Decimal(32),
                   line_discount_amount=Decimal(6), line_total_amount=Decimal(26), measured_value=Decimal(2))
    rows[1].update(line_subtotal_amount=None, line_total_amount=Decimal(10),
                   line_tax_amount=Decimal(1), line_fee_amount=Decimal(1))
    steady, = repo._price_changes(window, 1, headlines)
    assert steady.delta_amount == 0 and steady.savings_amount == 0
    assert headlines == [(Decimal(-5), steady)]  # 8 per kg vs 13, discount already included in total.
    assert "5.00 less" in repo._insights([], [], headlines, 0)[0].detail
