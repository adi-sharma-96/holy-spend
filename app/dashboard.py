from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from app.catalogue import merchant as merchant_label
from app.catalogue import resolve
from app.models import TransactionSummary
from app.normalization import product_text
from app.personal_basket import exact_basket_identity
from app.plugin_models import (
    BasketProduct,
    CategorySpend,
    ComparisonCoverage,
    CurrencySpend,
    DailySpend,
    DashboardInsight,
    DashboardPeriod,
    DashboardWindow,
    ExpenseDashboard,
    ExpenseDashboardRequest,
    ItemPriceHistory,
    ItemPriceHistoryRequest,
    ItemPricePoint,
    ItemPriceSeries,
    KnownItemMatch,
    MerchantBreakdownRequest,
    MerchantBreakdownResponse,
    MerchantSpend,
    PersonalBasketIndex,
    PersonalBasketRequest,
    PriceChange,
    SearchKnownItemsRequest,
    SearchKnownItemsResponse,
    SpendingBucket,
    SpendingClassification,
    SpendTrendPoint,
)
from app.price_watch import TRACKABLE_PREFIXES, canonical_price_watch_identity
from app.product_evidence import ItemEvidence, decide_comparison, readiness_reasons
from app.purchase_quantity import purchase_measurement
from app.repeat_products import check_aliases, match_repeats
from app.spending import SPENDING_REVIEW_JOIN, SpendingRepository, compare_spending, coverage_for_dates

PERCENT_QUANTUM = Decimal("0.1")
SPENDING_CLASSIFICATIONS: tuple[SpendingClassification, ...] = ("ordinary", "exceptional", "unreviewed")
BASKET_WINDOW_DAYS = 180
BASKET_MAX_PRODUCT_WEIGHT_SHARE = Decimal("0.35")
BASKET_HIGH_CONFIDENCE_MIN_PRODUCTS = 8
BASKET_HIGH_CONFIDENCE_MIN_COVERAGE = Decimal("50")
BASKET_TREND_SAMPLE_SIZE = 3


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value or 0))


_REPEAT_COLUMNS = """
    i.item_role, i.evidence_revision,
    (select d.decision from product_review_decisions d
     where d.user_id = i.user_id and d.item_id = i.id and d.issue_key = 'product_data'
       and d.evidence_revision = i.evidence_revision
     order by d.created_at desc, d.id desc limit 1) as review_decision,
"""


def _add_coverage(coverage: ComparisonCoverage, row: Any, reasons: tuple[str, ...]) -> None:
    spend = abs(_decimal(row.get("line_total_amount") or 0))
    if reasons:
        coverage.excluded_items += 1
        coverage.excluded_spend += spend
        for reason in reasons:
            coverage.reasons[reason] = coverage.reasons.get(reason, 0) + 1
    else:
        coverage.eligible_items += 1
        coverage.eligible_spend += spend


def _price_observations(rows: list[dict[str, Any]], coverage: ComparisonCoverage) -> list[dict[str, Any]]:
    """A split receipt line cannot establish a second purchase or a price trend."""
    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        return (row.get("transaction_id"), row.get("product_identity_key"),
                row.get("normalized_unit"), row.get("currency"))

    counts = Counter(key(row) for row in rows if row.get("transaction_id") and row.get("product_identity_key"))
    # Reuse a display name only within the same reviewed product and basis.
    # Keep conflicting names and unverified labels out of the lookup.
    def series(row: dict[str, Any]) -> tuple[Any, ...]:
        return (*key(row)[1:], row.get("product_type_key"), row.get("taxonomy_key"))

    names: dict[tuple[Any, ...], set[str]] = defaultdict(set)
    for row in rows:
        if (row.get("product_identity_key") and not row.get("_repeat_match")
                and row.get("normalized_name") and not readiness_reasons(row)):
            names[series(row)].add(row["normalized_name"])
    observations = []
    for row in rows:
        if counts[key(row)] > 1:
            _add_coverage(coverage, row, ("multiple_lines_same_purchase",))
        else:
            # Product review can confirm an identity but cannot change the
            # normalized display name. Preserve all original evidence gates.
            if (not row.get("normalized_name") and row.get("product_identity_key")
                    and not readiness_reasons(row)):
                labels = names[series(row)]
                label = next(iter(labels)) if len(labels) == 1 else row.get("raw_name")
                row = {**row, "normalized_name": label}
            observations.append(row)
    return observations


def _price_label(row: dict[str, Any], fallback: str) -> str:
    if "fuel" in (row.get("taxonomy_key") or ""):
        row = {**row, "brand": None}
    return resolve(row, fallback).label


def _quantity_label(row: Any) -> str | None:
    def display(value: Any) -> str:
        number = _decimal(value)
        return format(number.normalize(), "f")

    measured_value = row.get("measured_value")
    measured_unit = row.get("measured_unit")
    if measured_value and measured_unit:
        return f"{display(measured_value)} {measured_unit}"

    package_value = row.get("package_value")
    package_unit = row.get("package_unit")
    quantity = row.get("quantity")
    if package_value and package_unit:
        if quantity and _decimal(quantity) > 1:
            return f"{display(quantity)} × {display(package_value)} {package_unit}"
        return f"{display(package_value)} {package_unit}"

    unit = row.get("unit")
    if quantity and unit and str(unit).lower() not in {"each", "ea", "item", "unit"}:
        return f"{display(quantity)} {unit}"
    return None


HEADLINE_FLOORS = {"CAD": Decimal(5)}


def _headline_purchase(row: dict[str, Any]) -> tuple[Decimal, Decimal] | None:
    """Return pre-tax net cost and trusted quantity, independent of printed price history."""
    if row.get("normalized_price_is_estimated") or row.get("unallocated_discount"):
        return None
    quantity, unit, error = purchase_measurement(row, ItemEvidence.model_validate(row.get("field_provenance") or {}))
    if error or not quantity or unit != row["normalized_unit"]:
        return None
    if row.get("line_subtotal_amount") is not None:
        paid = _decimal(row["line_subtotal_amount"]) - _decimal(row.get("line_discount_amount"))
    elif row.get("line_total_amount") is not None:
        # The recorded total already includes allocated discounts.
        paid = (_decimal(row["line_total_amount"]) - _decimal(row.get("line_tax_amount"))
                - _decimal(row.get("line_fee_amount")))
    else:
        return None
    return (paid, quantity) if paid.is_finite() and paid >= 0 else None


def _headline_impact(row: dict[str, Any], previous: dict[str, Any]) -> Decimal | None:
    floor = HEADLINE_FLOORS.get(row["currency"])
    if floor is None:
        return None
    latest = _headline_purchase(row)
    prior = _headline_purchase(previous)
    if not latest or not prior:
        return None
    paid, quantity = latest
    previous_paid, previous_quantity = prior
    # Scale the previous net cost before division. Avoid rounding either unit rate.
    impact = paid - previous_paid * quantity / previous_quantity
    # Each receipt total can carry half a cent of rounding, even with a printed rate.
    noise = Decimal("0.005") * (1 + quantity / previous_quantity)
    return impact if abs(impact) >= floor and abs(impact) > noise else None


def _rounding_margin(row: dict[str, Any]) -> Decimal:
    # A scale total is rounded to the nearest cent before division by weight.
    # A printed unit price is already independently observed.
    if row.get("unit_price_amount") is not None and row.get("unit_price_basis_value") is not None:
        return Decimal(0)
    total = abs(_decimal(row.get("line_total_amount")))
    if not total or row.get("normalized_unit") not in {"kg", "L"}:
        return Decimal(0)
    return Decimal("0.005") * _decimal(row["price"]) / total


def _percent_delta(current: Decimal, previous: Decimal) -> Decimal | None:
    if previous == 0:
        return None
    return (((current - previous) / abs(previous)) * Decimal("100")).quantize(
        PERCENT_QUANTUM,
        rounding=ROUND_HALF_UP,
    )


def _basket_change(products: list[BasketProduct]) -> Decimal | None:
    """Redistribute excess weight until the final shares respect the cap."""
    ranked = sorted((p for p in products if p.spend_amount > 0),
                    key=lambda p: p.spend_amount, reverse=True)
    if not ranked:
        return None
    remaining = Decimal(1)
    spend = sum((p.spend_amount for p in ranked), Decimal(0))
    cap = max(BASKET_MAX_PRODUCT_WEIGHT_SHARE, remaining / len(ranked))
    total = Decimal(0)
    for product in ranked:
        weight = min(cap, remaining * product.spend_amount / spend)
        assert product.current_price is not None and product.baseline_price is not None
        change = (product.current_price - product.baseline_price) / product.baseline_price
        total += weight * change * 100
        remaining -= weight
        spend -= product.spend_amount
    return total.quantize(PERCENT_QUANTUM, rounding=ROUND_HALF_UP)


def dashboard_window(period: DashboardPeriod, today: date) -> DashboardWindow:
    if period == DashboardPeriod.MONTH:
        current_start = today.replace(day=1)
        previous_month_end = current_start - timedelta(days=1)
        previous_start = previous_month_end.replace(day=1)
        elapsed_days = (today - current_start).days
        previous_end = min(
            previous_start + timedelta(days=elapsed_days),
            previous_month_end,
        )
        label = today.strftime("%B")
    elif period == DashboardPeriod.THIRTY_DAYS:
        current_start = today - timedelta(days=29)
        previous_end = current_start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=29)
        label = "Last 30 days"
    elif period == DashboardPeriod.NINETY_DAYS:
        current_start = today - timedelta(days=89)
        previous_end = current_start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=89)
        label = "Last 90 days"
    else:
        current_start = today.replace(month=1, day=1)
        previous_start = current_start.replace(year=current_start.year - 1)
        try:
            previous_end = today.replace(year=today.year - 1)
        except ValueError:
            # February 29 compares through February 28 in a non-leap prior year.
            previous_end = today.replace(year=today.year - 1, day=28)
        label = str(today.year)
    return DashboardWindow(
        label=label,
        current_start=current_start,
        current_end=today,
        previous_start=previous_start,
        previous_end=previous_end,
    )


class DashboardRepository:
    def __init__(
        self,
        conn: Any,
        user_id: UUID,
        *,
        today: Callable[[], date] = date.today,
        fallback_currency: str = "CAD",
        match_receipt_repeats: bool = True,
    ) -> None:
        self.conn = conn
        self.user_id = user_id
        self.today = today
        self.fallback_currency = fallback_currency
        self.price_coverage = ComparisonCoverage()
        # Hosted readers cannot check rejected decisions or conflicting aliases.
        # Omit those joins and retain only the explicit identity path there.
        self._repeat_columns = _REPEAT_COLUMNS if match_receipt_repeats else ""

    def get_dashboard(self, request: ExpenseDashboardRequest) -> ExpenseDashboard:
        window = dashboard_window(request.period, self.today())
        params: dict[str, Any] = {
            "user_id": self.user_id,
            "current_start": window.current_start,
            "current_end": window.current_end,
            "previous_start": window.previous_start,
            "previous_end": window.previous_end,
        }
        profile = self.conn.execute(
            """
            /* dashboard:profile */
            select display_name, default_currency
            from profiles
            where id = %(user_id)s
            """,
            {"user_id": self.user_id},
        ).fetchone()

        first_month_year, first_month = divmod(window.current_end.year * 12 + window.current_end.month - 6, 12)
        first_chart_date = date(first_month_year, first_month + 1, 1)
        declarations = SpendingRepository(self.conn, self.user_id).declarations(
            min(window.previous_start, first_chart_date), window.current_end,
        )
        total_rows = self.conn.execute(
            f"""
            /* dashboard:totals */
            select t.currency, coalesce(spending_review.classification, 'unreviewed') as classification,
                   count(distinct t.id) filter (
                       where t.transaction_date between %(current_start)s and %(current_end)s
                   ) as current_count,
                   count(distinct t.id) filter (
                       where t.transaction_date between %(previous_start)s and %(previous_end)s
                   ) as previous_count,
                   coalesce(sum(case
                       when t.transaction_date between %(current_start)s and %(current_end)s
                           and t.transaction_type = 'expense' then t.total_amount
                       when t.transaction_date between %(current_start)s and %(current_end)s
                           and t.transaction_type = 'refund' then -abs(t.total_amount)
                       else 0
                   end), 0) as current_amount,
                   coalesce(sum(case
                       when t.transaction_date between %(previous_start)s and %(previous_end)s
                           and t.transaction_type = 'expense' then t.total_amount
                       when t.transaction_date between %(previous_start)s and %(previous_end)s
                           and t.transaction_type = 'refund' then -abs(t.total_amount)
                       else 0
                   end), 0) as previous_amount
            from transactions t
            {SPENDING_REVIEW_JOIN}
            where t.user_id = %(user_id)s
              and t.status = 'confirmed'
              and (t.transaction_date between %(previous_start)s and %(previous_end)s
                   or t.transaction_date between %(current_start)s and %(current_end)s)
              and t.transaction_type in ('expense', 'refund')
            group by t.currency, classification
            order by t.currency
            """,
            params,
        ).fetchall()
        by_currency: dict[str, dict[str, SpendingBucket]] = defaultdict(dict)
        for row in total_rows:
            bucket = SpendingBucket.model_validate(row)
            by_currency[row["currency"]][bucket.classification] = bucket
        default_currency = profile["default_currency"] if profile else self.fallback_currency
        totals = []
        for currency in sorted(set(by_currency) | {default_currency}):
            recorded = by_currency[currency]
            buckets = [
                recorded.get(classification) or SpendingBucket(
                    classification=classification, current_amount=Decimal(0), previous_amount=Decimal(0),
                    current_count=0, previous_count=0,
                )
                for classification in SPENDING_CLASSIFICATIONS
            ]
            ordinary, _, unreviewed = buckets
            current = sum((bucket.current_amount for bucket in buckets), Decimal(0))
            previous = sum((bucket.previous_amount for bucket in buckets), Decimal(0))
            comparison = compare_spending(
                window, currency, current, previous,
                sum(bucket.current_count for bucket in buckets), sum(bucket.previous_count for bucket in buckets),
                declarations,
            )
            ordinary_comparison = compare_spending(
                window, currency, ordinary.current_amount, ordinary.previous_amount,
                ordinary.current_count, ordinary.previous_count, declarations,
                unreviewed=unreviewed.current_count + unreviewed.previous_count,
            )
            totals.append(CurrencySpend(
                currency=currency, current_amount=current, previous_amount=previous,
                delta_amount=current - previous, delta_percent=comparison.delta_percent, comparison=comparison,
                buckets=buckets, ordinary_comparison=ordinary_comparison,
            ))

        category_rows = self.conn.execute(
            """
            /* dashboard:categories */
            select reporting_category.stable_key as category_slug,
                   reporting_category.name as category_name,
                   reporting_category.level as taxonomy_level,
                   reporting_version.level_names ->> (reporting_category.level - 1)
                       as taxonomy_level_name,
                   exists (
                       select 1
                       from taxonomy_nodes child
                       where child.version_id = reporting_category.version_id
                         and child.parent_id = reporting_category.id
                   ) as has_children,
                   t.currency,
                   count(distinct t.id) filter (
                       where t.transaction_date between %(current_start)s and %(current_end)s
                   ) as current_count,
                   count(distinct t.id) filter (
                       where t.transaction_date between %(previous_start)s and %(previous_end)s
                   ) as previous_count,
                   coalesce(sum(case
                       when t.transaction_date between %(current_start)s and %(current_end)s
                           and t.transaction_type = 'expense' then i.line_total_amount
                       when t.transaction_date between %(current_start)s and %(current_end)s
                           and t.transaction_type = 'refund' then -abs(i.line_total_amount)
                       else 0
                   end), 0) as current_amount,
                   coalesce(sum(case
                       when t.transaction_date between %(previous_start)s and %(previous_end)s
                           and t.transaction_type = 'expense' then i.line_total_amount
                       when t.transaction_date between %(previous_start)s and %(previous_end)s
                           and t.transaction_type = 'refund' then -abs(i.line_total_amount)
                       else 0
                   end), 0) as previous_amount
            from transactions t
            join transaction_items i on i.transaction_id = t.id and i.user_id = t.user_id
            join taxonomy_nodes category on category.id = i.taxonomy_node_id
            join taxonomy_node_closure reporting_path
              on reporting_path.version_id = category.version_id
             and reporting_path.descendant_id = category.id
            join taxonomy_nodes reporting_category
              on reporting_category.id = reporting_path.ancestor_id
             and reporting_category.level = least(2, category.level)
            join taxonomy_versions reporting_version
              on reporting_version.id = reporting_category.version_id
            where t.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.transaction_date between %(previous_start)s and %(current_end)s
              and t.transaction_type in ('expense', 'refund')
              and category.stable_key not like 'unclassified.%%'
            group by reporting_category.id, reporting_category.stable_key,
                     reporting_category.name, reporting_category.level,
                     reporting_category.version_id, reporting_version.level_names,
                     t.currency
            order by t.currency, current_amount desc, reporting_category.name
            """,
            params,
        ).fetchall()
        category_totals: dict[str, Decimal] = defaultdict(Decimal)
        category_previous_totals: dict[str, Decimal] = defaultdict(Decimal)
        for row in category_rows:
            category_totals[row["currency"]] += _decimal(row["current_amount"])
            category_previous_totals[row["currency"]] += _decimal(row["previous_amount"])

        # Category rows only sum item line amounts; a transaction's total also
        # includes tax, fees, tips, deposits, discounts, and rounding, none of
        # which are attached to any single item/category. Left alone, that
        # residual silently vanishes from "where did my money go" - the
        # category list would sum to less than the real total with no
        # indication why. Folding it into a synthetic row (and into the
        # denominator below) means every share_percent reflects the true
        # total, not just the classified portion of it.
        adjustments_current: dict[str, Decimal] = {}
        adjustments_previous: dict[str, Decimal] = {}
        for spend in totals:
            residual_current = spend.current_amount - category_totals.get(spend.currency, Decimal("0"))
            if residual_current > 0:
                adjustments_current[spend.currency] = residual_current
                adjustments_previous[spend.currency] = max(
                    spend.previous_amount - category_previous_totals.get(spend.currency, Decimal("0")),
                    Decimal("0"),
                )
                category_totals[spend.currency] += residual_current

        category_counts: dict[str, int] = defaultdict(int)
        categories = []
        for row in category_rows:
            currency = row["currency"]
            current = _decimal(row["current_amount"])
            if current == 0:
                # No spend here this period - a $0 row carries no information and
                # otherwise reads as misleadingly "new" when it's just empty.
                continue
            if category_counts[currency] >= request.category_limit:
                continue
            previous = _decimal(row["previous_amount"])
            denominator = category_totals[currency]
            share = (
                ((current / denominator) * Decimal("100")).quantize(
                    PERCENT_QUANTUM,
                    rounding=ROUND_HALF_UP,
                )
                if denominator
                else Decimal("0")
            )
            comparison = compare_spending(
                window, currency, current, previous, row["current_count"], row["previous_count"], declarations,
            )
            categories.append(
                CategorySpend(
                    category_slug=row["category_slug"],
                    category_name=row["category_name"],
                    taxonomy_level=int(row["taxonomy_level"]),
                    taxonomy_level_name=row["taxonomy_level_name"],
                    has_children=bool(row["has_children"]),
                    currency=currency,
                    current_amount=current,
                    previous_amount=previous,
                    delta_percent=comparison.delta_percent,
                    comparison=comparison,
                    share_percent=share,
                )
            )
            category_counts[currency] += 1

        # Always shown, never counted against category_limit - this is a
        # reconciliation figure, not a competing spending category, so it
        # shouldn't be able to push a real category out of a capped list.
        for currency, amount in adjustments_current.items():
            denominator = category_totals[currency]
            share = (
                ((amount / denominator) * Decimal("100")).quantize(
                    PERCENT_QUANTUM,
                    rounding=ROUND_HALF_UP,
                )
                if denominator
                else Decimal("0")
            )
            previous = adjustments_previous[currency]
            categories.append(
                CategorySpend(
                    category_slug="adjustments.taxes_fees",
                    category_name="Taxes, Fees & Adjustments",
                    taxonomy_level=2,
                    taxonomy_level_name="Group",
                    has_children=False,
                    currency=currency,
                    current_amount=amount,
                    previous_amount=previous,
                    share_percent=share,
                )
            )

        trend_rows = self.conn.execute(
            """
            /* dashboard:spend-trend */
            with months as (
                select generate_series(
                    date_trunc('month', %(current_end)s::date) - interval '5 months',
                    date_trunc('month', %(current_end)s::date),
                    interval '1 month'
                )::date as period_start
            ),
            currencies as (
                select distinct currency
                from transactions
                where user_id = %(user_id)s
                  and status = 'confirmed'
                  and transaction_date <= %(current_end)s
                  and transaction_type in ('expense', 'refund')
            )
            select months.period_start,
                   least(%(current_end)s::date, (months.period_start + interval '1 month - 1 day')::date) as period_end,
                   count(t.id) as transaction_count,
                   to_char(months.period_start, 'Mon') as label,
                   currencies.currency,
                   coalesce(sum(case
                       when t.transaction_type = 'expense' then t.total_amount
                       when t.transaction_type = 'refund' then -abs(t.total_amount)
                       else 0
                   end), 0) as amount
            from months
            cross join currencies
            left join transactions t
              on t.user_id = %(user_id)s
             and t.currency = currencies.currency
             and t.status = 'confirmed'
             and t.transaction_type in ('expense', 'refund')
             and t.transaction_date >= months.period_start
             and t.transaction_date < (months.period_start + interval '1 month')
             and t.transaction_date <= %(current_end)s
            group by months.period_start, currencies.currency
            order by currencies.currency, months.period_start
            """,
            {
                "user_id": self.user_id,
                "current_end": window.current_end,
            },
        ).fetchall()
        spend_trend = []
        for row in trend_rows:
            point = SpendTrendPoint.model_validate(row)
            if point.period_end is not None:
                point.unknown_days, point.coverage_basis = coverage_for_dates(
                    point.period_start, point.period_end,
                    (entry for entry in declarations if entry.currency == point.currency),
                )
            spend_trend.append(point)

        daily_rows = self.conn.execute(
            """
            /* dashboard:daily-spend */
            select t.transaction_date as spend_date, t.currency,
                   sum(case
                       when t.transaction_type = 'expense' then t.total_amount
                       when t.transaction_type = 'refund' then -abs(t.total_amount)
                       else 0
                   end) as amount,
                   count(*)::integer as transaction_count
            from transactions t
            where t.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.transaction_type in ('expense', 'refund')
              and t.transaction_date <= %(current_end)s
              and t.transaction_date >= (
                  date_trunc('month', %(current_end)s::date) - interval '11 months'
              )
            group by t.transaction_date, t.currency
            order by t.transaction_date, t.currency
            """,
            {
                "user_id": self.user_id,
                "current_end": window.current_end,
            },
        ).fetchall()
        daily_spend = [DailySpend.model_validate(row) for row in daily_rows]

        review_row = self.conn.execute(
            """
            /* dashboard:review */
            select count(*)::integer as needs_review_count
            from transactions transaction
            where transaction.user_id = %(user_id)s
              and (
                  transaction.status = 'draft'
                  or (
                      transaction.status = 'confirmed'
                      and exists (
                          select 1
                          from transaction_items item
                          join taxonomy_nodes node on node.id = item.taxonomy_node_id
                          where item.transaction_id = transaction.id
                            and item.user_id = transaction.user_id
                            and node.stable_key = 'unclassified.needs_review'
                      )
                  )
              )
            """,
            {"user_id": self.user_id},
        ).fetchone()
        needs_review_count = int(review_row["needs_review_count"]) if review_row else 0

        recent_rows = self.conn.execute(
            """
            /* dashboard:recent */
            select t.id, t.transaction_type, t.source_type, t.classification_mode,
                   t.ingestion_method, t.purchase_channel, t.provider_key,
                   t.status, t.transaction_date,
                   t.merchant_name_raw, t.merchant_name_normalized, t.currency,
                   t.total_amount, t.confirmed_at,
                   (
                       select count(*)
                       from transaction_items recent_item
                       where recent_item.transaction_id = t.id
                         and recent_item.user_id = t.user_id
                   )::integer as item_count
            from transactions t
            where t.user_id = %(user_id)s and t.status <> 'void'
            order by t.transaction_date desc, t.updated_at desc, t.id desc
            limit %(recent_limit)s
            """,
            {"user_id": self.user_id, "recent_limit": request.recent_limit},
        ).fetchall()
        recent = [TransactionSummary.model_validate(row) for row in recent_rows]

        headlines: list[tuple[Decimal, PriceChange]] = []
        price_changes = self._price_changes(window, request.price_change_limit, headlines)
        insights = self._insights(totals, categories, headlines, needs_review_count)
        return ExpenseDashboard(
            display_name=profile["display_name"] if profile else None,
            default_currency=default_currency,
            window=window,
            totals=totals,
            categories=categories,
            spend_trend=spend_trend,
            daily_spend=daily_spend,
            insights=insights,
            recent_transactions=recent,
            needs_review_count=needs_review_count,
            price_changes=price_changes,
            price_coverage=self.price_coverage,
        )

    def get_merchant_breakdown(self, request: MerchantBreakdownRequest) -> MerchantBreakdownResponse:
        window = dashboard_window(request.period, self.today())
        params: dict[str, Any] = {
            "user_id": self.user_id,
            "currency": request.currency,
            "current_start": window.current_start,
            "current_end": window.current_end,
            "previous_start": window.previous_start,
            "previous_end": window.previous_end,
        }
        declarations = SpendingRepository(self.conn, self.user_id).declarations(
            window.previous_start, window.current_end,
        )
        rows = self.conn.execute(
            """
            /* dashboard:merchants */
            select coalesce(t.merchant_name_normalized, t.merchant_name_raw, 'Unknown merchant')
                       as merchant_name,
                   count(distinct t.id) filter (
                       where t.transaction_date between %(current_start)s and %(current_end)s
                   ) as current_count,
                   count(distinct t.id) filter (
                       where t.transaction_date between %(previous_start)s and %(previous_end)s
                   ) as previous_count,
                   coalesce(sum(case
                       when t.transaction_date between %(current_start)s and %(current_end)s
                           and t.transaction_type = 'expense' then t.total_amount
                       when t.transaction_date between %(current_start)s and %(current_end)s
                           and t.transaction_type = 'refund' then -abs(t.total_amount)
                       else 0
                   end), 0) as current_amount,
                   coalesce(sum(case
                       when t.transaction_date between %(previous_start)s and %(previous_end)s
                           and t.transaction_type = 'expense' then t.total_amount
                       when t.transaction_date between %(previous_start)s and %(previous_end)s
                           and t.transaction_type = 'refund' then -abs(t.total_amount)
                       else 0
                   end), 0) as previous_amount,
                   count(*) filter (
                       where t.transaction_date between %(current_start)s and %(current_end)s
                         and t.transaction_type = 'expense'
                   ) as visit_count
            from transactions t
            where t.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.currency = %(currency)s
              and t.transaction_date between %(previous_start)s and %(current_end)s
              and t.transaction_type in ('expense', 'refund')
            group by merchant_name
            order by current_amount desc, merchant_name
            """,
            params,
        ).fetchall()

        total_current = sum((_decimal(row["current_amount"]) for row in rows), Decimal("0"))
        merchants: list[MerchantSpend] = []
        for row in rows:
            current = _decimal(row["current_amount"])
            if current == 0:
                # No visits this period - not "new," just empty; don't list it.
                continue
            if len(merchants) >= request.limit:
                break
            previous = _decimal(row["previous_amount"])
            visit_count = int(row["visit_count"])
            share = (
                ((current / total_current) * Decimal("100")).quantize(
                    PERCENT_QUANTUM,
                    rounding=ROUND_HALF_UP,
                )
                if total_current
                else Decimal("0")
            )
            average_amount = (
                (current / visit_count).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if visit_count
                else Decimal("0")
            )
            comparison = compare_spending(
                window, request.currency, current, previous, row["current_count"], row["previous_count"], declarations,
            )
            merchants.append(
                MerchantSpend(
                    merchant_name=row["merchant_name"],
                    currency=request.currency,
                    current_amount=current,
                    previous_amount=previous,
                    delta_percent=comparison.delta_percent,
                    comparison=comparison,
                    share_percent=share,
                    visit_count=visit_count,
                    average_amount=average_amount,
                )
            )
        return MerchantBreakdownResponse(window=window, currency=request.currency, merchants=merchants)

    def _price_changes(
        self, window: DashboardWindow, limit: int, headlines: list[tuple[Decimal, PriceChange]] | None = None,
    ) -> list[PriceChange]:
        if limit == 0:
            return []
        # normalized_price_is_estimated rows came from the bare "each" fallback with no
        # captured package size - excluded here so a multi-count pack with an
        # under-captured size can't surface as a false per-unit price swing.
        rows = self.conn.execute(
            f"""
            /* dashboard:price-changes */
            select {self._repeat_columns} pv.canonical_name as variant_name,
                   i.raw_name, i.concept_id, i.variant_id, t.id as transaction_id, i.brand,
                   i.normalized_name, node.stable_key as taxonomy_key,
                   node.name as taxonomy_name, t.currency, i.normalized_unit,
                   i.normalized_unit_price_amount as price, t.transaction_date,
                   coalesce(t.merchant_name_normalized, t.merchant_name_raw) as merchant,
                   i.quantity, i.unit, i.measured_value, i.measured_unit,
                   i.package_value, i.package_unit,
                   i.updated_at, i.id, i.product_identity_key, i.product_type_key,
                   i.field_provenance, i.classification_review_status, i.normalized_price_is_estimated,
                   i.unit_price_amount, i.unit_price_basis_value,
                   i.line_total_amount, i.line_subtotal_amount, i.line_discount_amount,
                   i.line_tax_amount, i.line_fee_amount,
                   (coalesce(t.discount_amount, 0) > 0 and t.discount_amount > (
                       select coalesce(sum(d.line_discount_amount), 0) from transaction_items d
                       where d.user_id = t.user_id and d.transaction_id = t.id
                   )) or exists (
                       select 1 from transaction_adjustments a
                       where a.user_id = t.user_id and a.transaction_id = t.id and a.affects_total
                         and a.type in ('discount', 'coupon') and (a.item_id is null or a.item_id = i.id)
                       group by a.item_id
                       having a.item_id is null or sum(abs(a.amount)) > coalesce(i.line_discount_amount, 0)
                   ) as unallocated_discount,
                   exists(select 1 from transaction_adjustments a
                          where a.item_id = i.id and a.type = 'refund') as has_refund
            from transaction_items i
            join transactions t on t.id = i.transaction_id and t.user_id = i.user_id
            left join product_variants pv on pv.id = i.variant_id
            left join taxonomy_nodes node on node.id = i.taxonomy_node_id
            where i.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.transaction_type = 'expense'
              and i.item_role = 'purchase'
              and t.transaction_date <= %(current_end)s
              and node.stable_key like any(%(trackable_prefixes)s)
            order by t.transaction_date desc, t.created_at desc, t.id desc, i.id desc
            """,
            {
                "user_id": self.user_id,
                "current_end": window.current_end,
                "trackable_prefixes": [f"{prefix}%" for prefix in TRACKABLE_PREFIXES],
            },
        ).fetchall()
        rows = self._resolve_price_rows(rows)

        self.price_coverage = ComparisonCoverage()
        grouped: dict[tuple[str, str, str], list[Any]] = defaultdict(list)
        labels: dict[str, str] = {}
        taxonomy_keys: dict[str, str] = {}
        for row in _price_observations(rows, self.price_coverage):
            identity = exact_basket_identity(
                row["normalized_name"], row.get("brand"), row["taxonomy_key"],
                row["normalized_unit"], row["merchant"],
            )
            reasons = ("awaiting_repeat",) if row.get("_awaiting_repeat") else readiness_reasons(row)
            if identity is None:
                reasons = (*reasons, "unsupported_product_class")
            if reasons:
                _add_coverage(self.price_coverage, row, tuple(dict.fromkeys(reasons)))
                continue
            assert identity is not None
            exact_key = f"product:{row['product_identity_key']}"
            labels.setdefault(exact_key, _price_label(row, identity.label))
            taxonomy_keys.setdefault(exact_key, row["taxonomy_key"])
            group = grouped[(exact_key, row["currency"], row["normalized_unit"])]
            if not group or decide_comparison(group[0], row).eligible:
                group.append(row)
                _add_coverage(self.price_coverage, row, ())
            else:
                _add_coverage(self.price_coverage, row, decide_comparison(group[0], row).reasons)

        changes: list[PriceChange] = []
        for (identity_key, currency, normalized_unit), product_rows in grouped.items():
            current_row = product_rows[0]
            previous_row = product_rows[1] if len(product_rows) > 1 else None
            best_row = min(product_rows, key=lambda row: _decimal(row["price"]))
            current = _decimal(current_row["price"])
            previous = _decimal(previous_row["price"]) if previous_row else None
            best = _decimal(best_row["price"])
            # Savings describe the last two purchases. An all-time minimum
            # can be years old and is only a historical reference.
            delta = _percent_delta(current, previous) if previous is not None else None
            movement = current - previous if previous is not None else None
            if (
                previous_row and movement is not None and previous
                and abs(movement) <= _rounding_margin(current_row) + _rounding_margin(previous_row)
            ):
                movement = delta = Decimal(0)
            changes.append(
                PriceChange(
                    identity_key=identity_key,
                    label=labels[identity_key],
                    taxonomy_key=taxonomy_keys.get(identity_key),
                    currency=currency,
                    normalized_unit=normalized_unit,
                    current_price=current,
                    previous_price=previous,
                    delta_amount=movement,
                    delta_percent=delta,
                    current_date=current_row["transaction_date"],
                    previous_date=previous_row["transaction_date"] if previous_row else None,
                    current_merchant=current_row["merchant"],
                    previous_merchant=previous_row["merchant"] if previous_row else None,
                    best_price=best,
                    best_date=best_row["transaction_date"],
                    best_merchant=best_row["merchant"],
                    best_quantity_label=_quantity_label(best_row),
                    comparison_price=previous,
                    comparison_merchant=previous_row["merchant"] if previous_row else None,
                    savings_amount=max(-(movement or Decimal(0)), Decimal(0)),
                    savings_percent=max(-(delta or Decimal(0)), Decimal(0)),
                    sample_size=len(product_rows),
                    # Oldest-to-newest so sparklines read left to right.
                    recent_prices=[
                        _decimal(row["price"]) for row in reversed(product_rows[:6])
                    ],
                )
            )
            if headlines is not None and previous_row is not None:
                impact = _headline_impact(current_row, previous_row)
                if impact is not None:
                    headlines.append((impact, changes[-1]))
        changes.sort(
            key=lambda change: (
                change.previous_price is not None,
                change.current_date,
                abs(change.delta_percent or Decimal("0")),
                change.identity_key,
            ),
            reverse=True,
        )
        return changes[:limit]

    def _resolve_price_rows(
        self, rows: list[dict[str, Any]], start: date | None = None,
    ) -> list[dict[str, Any]]:
        # SQL bounds evidence by owner and end date. Resolve once per batch
        # before trimming observations, so older decisions still apply.
        for row in rows:
            field = "merchant_name" if "merchant_name" in row else "merchant"
            if row.get(field):
                row[field] = merchant_label(None, row[field])[0]
        if self._repeat_columns:
            check_aliases(self.conn, self.user_id, rows)
            rows = match_repeats(rows)
        if start is not None:
            return [row for row in rows if row["transaction_date"] >= start]
        return rows

    def get_personal_basket(self, request: PersonalBasketRequest) -> PersonalBasketIndex:
        """A personal price trend for comparable products. For each
        confirmed identity bought at least twice within a 180-day window,
        compares the average of its earliest purchases against the average
        of its most recent ones (up to BASKET_TREND_SAMPLE_SIZE each side,
        degrading to a plain earliest-vs-latest comparison when only two
        purchases exist) — smoothing out a single promotion, store switch,
        or data-entry outlier. Products are then averaged into one headline
        figure weighted by spend, with any single product's influence capped
        so one expensive item can't dominate the number.
        """
        window_end = self.today()
        window_start = window_end - timedelta(days=BASKET_WINDOW_DAYS - 1)
        query_params = {
            "user_id": self.user_id,
            "currency": request.currency,
            "window_start": window_start,
            "window_end": window_end,
            "trackable_prefixes": [f"{prefix}%" for prefix in TRACKABLE_PREFIXES],
        }
        if request.mode:
            from app.price_trends import build_index, read_purchases

            purchases = read_purchases(self.conn, query_params, self._repeat_columns)
            return build_index(self._resolve_price_rows(purchases, window_start), request.mode,
                               request.currency, window_end, BASKET_HIGH_CONFIDENCE_MIN_PRODUCTS,
                               BASKET_HIGH_CONFIDENCE_MIN_COVERAGE, channel=request.channel)
        total_row = self.conn.execute(
            """
            /* dashboard:tracked-total */
            select coalesce(sum(i.line_total_amount), 0) as total
            from transaction_items i
            join transactions t on t.id = i.transaction_id and t.user_id = i.user_id
            left join taxonomy_nodes node on node.id = i.taxonomy_node_id
            where i.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.transaction_type = 'expense'
              and i.item_role = 'purchase'
              and t.currency = %(currency)s
              and t.transaction_date >= %(window_start)s
              and t.transaction_date <= %(window_end)s
              and node.stable_key like any(%(trackable_prefixes)s)
            """,
            {
                **query_params,
                "trackable_prefixes": [f"{prefix}%" for prefix in TRACKABLE_PREFIXES],
            },
        ).fetchone()
        total_tracked_spend = _decimal(total_row["total"]) if total_row else Decimal("0")

        rows = self.conn.execute(
            f"""
            /* dashboard:personal-basket */
            select {self._repeat_columns} pv.canonical_name as variant_name,
                   i.raw_name, i.concept_id, i.variant_id, t.id as transaction_id,
                   i.normalized_name, i.brand, node.stable_key as taxonomy_key,
                   node.name as taxonomy_name, i.normalized_unit, i.normalized_unit_price_amount as price,
                   i.line_total_amount, t.transaction_date,
                   coalesce(t.merchant_name_normalized, t.merchant_name_raw) as merchant,
                   t.currency, i.product_identity_key, i.product_type_key,
                   i.field_provenance, i.classification_review_status, i.normalized_price_is_estimated,
                   i.unit_price_amount, i.unit_price_basis_value,
                   i.quantity, i.unit, i.measured_value, i.measured_unit, i.package_value, i.package_unit,
                   exists(select 1 from transaction_adjustments a
                          where a.item_id = i.id and a.type = 'refund') as has_refund
            from transaction_items i
            join transactions t on t.id = i.transaction_id and t.user_id = i.user_id
            left join product_variants pv on pv.id = i.variant_id
            left join taxonomy_nodes node on node.id = i.taxonomy_node_id
            where i.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.transaction_type = 'expense'
              and i.item_role = 'purchase'
              and t.currency = %(currency)s
              {"" if self._repeat_columns else "and t.transaction_date >= %(window_start)s"}
              and t.transaction_date <= %(window_end)s
              and node.stable_key like any(%(trackable_prefixes)s)
            order by t.transaction_date asc, t.created_at asc, t.id asc, i.id asc
            """,
            query_params,
        ).fetchall()
        rows = self._resolve_price_rows(rows, window_start)

        grouped: dict[str, list[Any]] = defaultdict(list)
        labels: dict[str, str] = {}
        comparison_coverage = ComparisonCoverage()
        for row in _price_observations(rows, comparison_coverage):
            identity = exact_basket_identity(
                row["normalized_name"],
                row["brand"],
                row["taxonomy_key"],
                row["normalized_unit"],
                row["merchant"],
            )
            reasons = ("awaiting_repeat",) if row.get("_awaiting_repeat") else readiness_reasons(row)
            if identity is None:
                reasons = (*reasons, "unsupported_product_class")
            if reasons:
                _add_coverage(comparison_coverage, row, tuple(dict.fromkeys(reasons)))
                continue
            assert identity is not None
            exact_key = f"{row['product_identity_key']}@{row['normalized_unit']}"
            group = grouped[exact_key]
            if not group or decide_comparison(group[0], row).eligible:
                group.append(row)
                labels[exact_key] = _price_label(row, identity.label)
            else:
                _add_coverage(comparison_coverage, row, decide_comparison(group[0], row).reasons)

        products: list[BasketProduct] = []
        for identity_key, item_rows in grouped.items():
            sample_size = len(item_rows)
            if sample_size < 2:
                _add_coverage(comparison_coverage, item_rows[0], ("awaiting_repeat",))
                continue
            take = max(1, min(BASKET_TREND_SAMPLE_SIZE, sample_size // 2))
            baseline_group = item_rows[:take]
            current_group = item_rows[-take:]
            baseline_price = (
                sum((_decimal(row["price"]) for row in baseline_group), Decimal("0")) / take
            )
            current_price = (
                sum((_decimal(row["price"]) for row in current_group), Decimal("0")) / take
            )
            if baseline_price <= 0:
                for item in item_rows:
                    _add_coverage(comparison_coverage, item, ("zero_baseline",))
                continue
            for item in item_rows:
                _add_coverage(comparison_coverage, item, ())
            delta_percent = (
                ((current_price - baseline_price) / baseline_price) * Decimal("100")
            ).quantize(PERCENT_QUANTUM, rounding=ROUND_HALF_UP)
            spend_amount = sum(
                (_decimal(item_row["line_total_amount"]) for item_row in item_rows),
                Decimal("0"),
            )
            products.append(
                BasketProduct(
                    identity_key=identity_key,
                    label=labels[identity_key],
                    merchant_name=(item_rows[0]["merchant"] if len({r["merchant"] for r in item_rows}) == 1 else None),
                    currency=request.currency,
                    normalized_unit=str(item_rows[0]["normalized_unit"]),
                    baseline_price=baseline_price,
                    baseline_date=baseline_group[0]["transaction_date"],
                    current_price=current_price,
                    current_date=current_group[-1]["transaction_date"],
                    delta_percent=delta_percent,
                    spend_amount=spend_amount,
                    purchase_count=sample_size,
                )
            )
        products.sort(key=lambda product: product.spend_amount, reverse=True)

        covered_spend = sum((product.spend_amount for product in products), Decimal("0"))
        overall_delta_percent: Decimal | None = None
        if products and covered_spend > 0:
            overall_delta_percent = _basket_change(products)

        coverage_percent = (
            (covered_spend / total_tracked_spend * Decimal("100")).quantize(
                PERCENT_QUANTUM, rounding=ROUND_HALF_UP
            )
            if total_tracked_spend > 0
            else Decimal("0")
        )
        confidence = (
            "high"
            if len(products) >= BASKET_HIGH_CONFIDENCE_MIN_PRODUCTS
            and coverage_percent >= BASKET_HIGH_CONFIDENCE_MIN_COVERAGE
            else "low"
        )

        return PersonalBasketIndex(
            currency=request.currency,
            window_days=BASKET_WINDOW_DAYS,
            overall_delta_percent=overall_delta_percent,
            product_count=len(products),
            total_tracked_spend=total_tracked_spend,
            covered_spend=covered_spend,
            coverage_percent=coverage_percent,
            confidence=confidence,
            products=products,
            comparison_coverage=comparison_coverage,
        )

    @staticmethod
    def _insights(
        totals: list[CurrencySpend],
        categories: list[CategorySpend],
        headlines: list[tuple[Decimal, PriceChange]],
        needs_review_count: int,
    ) -> list[DashboardInsight]:
        insights: list[DashboardInsight] = []
        if needs_review_count:
            insights.append(
                DashboardInsight(
                    kind="review",
                    title=f"{needs_review_count} expense{'s' if needs_review_count != 1 else ''} need review",
                    detail="Drafts stay out of spending totals until they are validated and confirmed.",
                    tone="attention",
                )
            )
        ranked = sorted(headlines, key=lambda pair: (
            -abs(pair[0]), pair[1].currency, pair[1].identity_key, pair[1].normalized_unit,
        ))
        for impact, change in ranked[:3]:
            amount = abs(impact).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            direction = "more" if impact > 0 else "less"
            insights.append(DashboardInsight(
                kind="price", title=change.label,
                detail=f"About {change.currency} {amount} {direction} at this quantity than last time.",
                tone="negative" if impact > 0 else "positive",
            ))
        if categories:
            category = max(categories, key=lambda candidate: candidate.current_amount)
            insights.append(
                DashboardInsight(
                    kind="category",
                    title=f"{category.category_name} leads {category.currency} spending",
                    detail=(
                        f"{category.share_percent:.1f}% of total spend in this period."
                    ),
                )
            )
        if len(insights) < 3 and totals:
            total = max(totals, key=lambda candidate: abs(candidate.current_amount))
            comparison = total.comparison
            title = f"{total.currency} {total.current_amount:.2f} this period"
            if comparison and not comparison.current_count and comparison.current_unknown_days:
                title = f"No {total.currency} records this period"
            if total.delta_percent is None and comparison:
                dates = comparison.window
                if comparison.recorded_delta_percent is not None:
                    detail = f"{comparison.recorded_delta_percent:+.1f}% recorded · tracking incomplete."
                elif comparison.previous_count:
                    detail = f"Previous recorded amount · {total.currency} {total.previous_amount:.2f}"
                else:
                    detail = f"Recorded from {dates.current_start} to {dates.current_end}."
            elif total.delta_percent is None:
                detail = "Tracking coverage is unavailable."
            elif total.delta_percent == 0:
                detail = "Unchanged from the previous period."
            else:
                direction = "more" if total.delta_amount > 0 else "less"
                detail = f"{abs(total.delta_percent):.1f}% {direction} than the previous period."
            insights.append(
                DashboardInsight(
                    kind="period",
                    title=title,
                    detail=detail,
                    tone="neutral" if total.delta_percent is None else "attention",
                )
            )
        return insights[:3]

    def get_item_price_history(self, request: ItemPriceHistoryRequest) -> ItemPriceHistory:
        identity_type, identity_value = request.identity_key.split(":", 1)
        identity_uuid = UUID(identity_value) if identity_type in {"variant", "concept"} else None
        end = self.today()
        history_filter = "and t.transaction_date <= %(end)s"
        query_params: dict[str, Any] = {"end": end}
        basket_start = end - timedelta(days=BASKET_WINDOW_DAYS - 1) if identity_type == "basket" else None
        if basket_start is not None and not self._repeat_columns:
            history_filter += " and t.transaction_date >= %(start)s"
            query_params["start"] = basket_start
        if request.currency is not None:
            history_filter += " and t.currency = %(currency)s"
            query_params["currency"] = request.currency

        rows = self.conn.execute(
            f"""
            /* dashboard:item-price-history */
            select {self._repeat_columns} pv.canonical_name as variant_name,
                   i.raw_name,
                   t.id as transaction_id, i.id as transaction_item_id,
                   t.transaction_date, t.purchase_channel,
                   coalesce(t.merchant_name_normalized, t.merchant_name_raw) as merchant_name,
                   i.normalized_name, i.brand, i.concept_id, i.variant_id,
                   node.stable_key as taxonomy_key, node.name as taxonomy_name,
                   coalesce(
                       pv.canonical_name,
                       pc.canonical_name,
                       i.normalized_name,
                       i.interpreted_name,
                       i.raw_name
                   ) as display_name,
                   t.currency, i.normalized_unit, i.normalized_unit_price_amount,
                   i.normalized_price_is_estimated,
                   i.normalized_price_is_estimated as is_estimated,
                   i.quantity, i.unit, i.measured_value, i.measured_unit,
                   i.package_value, i.package_unit, i.line_total_amount,
                   i.product_identity_key, i.product_type_key, i.field_provenance,
                   i.classification_review_status,
                   i.unit_price_amount, i.unit_price_basis_value,
                   exists(select 1 from transaction_adjustments a
                          where a.item_id = i.id and a.type = 'refund') as has_refund
            from transaction_items i
            join transactions t on t.id = i.transaction_id and t.user_id = i.user_id
            left join product_concepts pc on pc.id = i.concept_id
            left join product_variants pv on pv.id = i.variant_id
            left join taxonomy_nodes node on node.id = i.taxonomy_node_id
            where i.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.transaction_type = 'expense'
              and i.item_role = 'purchase'
              {history_filter}
            order by t.transaction_date desc, t.created_at desc, t.id desc, i.id desc
            """,
            {
                "user_id": self.user_id,
                **query_params,
            },
        ).fetchall()
        rows = self._resolve_price_rows(rows, basket_start)

        target_product_key = identity_value if identity_type == "product" else None

        def requested(row: dict[str, Any]) -> bool:
            if identity_type == "name":
                return product_text(row["normalized_name"], row["brand"]) == product_text(identity_value, row["brand"])
            return ((identity_type == "variant" and row["variant_id"] == identity_uuid)
                    or (identity_type == "concept" and row["concept_id"] == identity_uuid))

        if identity_type not in {"product", "basket"}:
            targets = {r["product_identity_key"] for r in rows if requested(r) and not readiness_reasons(r)}
            if len(targets) == 1:
                target_product_key = targets.pop()

        selected_rows: list[dict[str, Any]] = []
        product_label: str | None = None
        comparison_coverage = ComparisonCoverage()
        for row in _price_observations(rows, comparison_coverage):
            canonical = canonical_price_watch_identity(
                row["normalized_name"],
                row["taxonomy_key"],
                row["taxonomy_name"],
                row["normalized_unit"],
            )
            # Basket and Price Watch both require the same confirmed identity.
            basket_identity = exact_basket_identity(
                row["normalized_name"],
                row["brand"],
                row["taxonomy_key"],
                row["normalized_unit"],
                row["merchant_name"],
            )
            matches_product = (
                target_product_key is not None
                and row["product_identity_key"] == target_product_key
            )
            matches_basket = (
                identity_type == "basket"
                and f"{row['product_identity_key']}@{row['normalized_unit']}" == identity_value
            )
            matches_requested_name = target_product_key is None and requested(row) and bool(readiness_reasons(row))
            if not (matches_product or matches_basket or matches_requested_name):
                continue
            reasons = readiness_reasons(row)
            if reasons:
                _add_coverage(comparison_coverage, row, reasons)
                continue
            if request.normalized_unit is not None and str(
                row["normalized_unit"] or ""
            ).strip().lower() != request.normalized_unit.strip().lower():
                # A "product" identity_key can span more than one unit (e.g.
                # croissants sold both by weight and by count) - without this,
                # two same-product-different-unit cards collide into whichever
                # unit's series happens to be returned first, regardless of
                # which card was actually clicked.
                continue
            same_basis = next((prior for prior in selected_rows
                               if prior["currency"] == row["currency"]
                               and prior["normalized_unit"] == row["normalized_unit"]), None)
            if same_basis is not None and not decide_comparison(same_basis, row).eligible:
                _add_coverage(comparison_coverage, row, decide_comparison(same_basis, row).reasons)
                continue
            if product_label is None:
                if identity_type == "basket" and basket_identity and not row.get("_repeat_match"):
                    product_label = _price_label(row, basket_identity.label)
                else:
                    product_label = _price_label(row, canonical.label if canonical else row["display_name"])
            selected_rows.append(row)
            _add_coverage(comparison_coverage, row, ())
            if len(selected_rows) >= request.limit:
                break

        points = [ItemPricePoint.model_validate(row) for row in selected_rows]
        grouped: dict[tuple[str, str], list[ItemPricePoint]] = defaultdict(list)
        for point in points:
            grouped[(point.currency, point.normalized_unit)].append(point)
        series = [
            ItemPriceSeries(currency=currency, normalized_unit=unit, points=series_points)
            for (currency, unit), series_points in sorted(grouped.items())
        ]
        label = product_label or (points[0].display_name if points else identity_value)
        return ItemPriceHistory(identity_key=request.identity_key, label=label, series=series,
                                comparison_coverage=comparison_coverage)

    def search_known_items(self, request: SearchKnownItemsRequest) -> SearchKnownItemsResponse:
        # get_item_price_history's "name" identity match is an exact,
        # case-insensitive string comparison - useless for "have I bought
        # something like this before" since that requires already knowing
        # the stored text verbatim. This does a real substring search so a
        # receipt-processing agent can check "milk" and see every existing
        # normalized_name/brand variant before inventing a new one.
        escaped = request.query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        rows = self.conn.execute(
            """
            /* dashboard:search-known-items */
            select
                (array_agg(i.normalized_name order by t.transaction_date desc,i.id))[1] as normalized_name,
                (array_agg(i.field_provenance order by t.transaction_date desc,i.id))[1] as field_provenance,
                (array_agg(i.product_identity_key order by t.transaction_date desc,i.id))[1] as product_identity_key,
                (array_agg(i.raw_name order by t.transaction_date desc,i.id))[1] as raw_name,
                (array_agg(i.package_value order by t.transaction_date desc,i.id))[1] as package_value,
                (array_agg(i.package_unit order by t.transaction_date desc,i.id))[1] as package_unit,
                i.brand,
                (array_agg(node.stable_key order by t.transaction_date desc))[1] as taxonomy_key,
                (array_agg(node.name order by t.transaction_date desc))[1] as taxonomy_name,
                count(*) as purchase_count,
                max(t.transaction_date) as last_purchased,
                (array_agg(coalesce(t.merchant_name_normalized, t.merchant_name_raw)
                    order by t.transaction_date desc))[1] as last_merchant
            from transaction_items i
            join transactions t on t.id = i.transaction_id and t.user_id = i.user_id
            left join taxonomy_nodes node on node.id = i.taxonomy_node_id
            where i.user_id = %(user_id)s
              and t.status = 'confirmed'
              and t.transaction_type = 'expense'
              and i.normalized_name is not null
              and i.normalized_name ilike %(pattern)s escape '\\'
            group by lower(i.normalized_name), i.brand, i.product_identity_key, i.variant_id
            order by count(*) desc, max(t.transaction_date) desc
            limit %(limit)s
            """,
            {
                "user_id": self.user_id,
                "pattern": pattern,
                "limit": request.limit,
            },
        ).fetchall()
        items = [
            KnownItemMatch(
                product_identity_key=row.get("product_identity_key"),
                identity_source=((row.get("field_provenance") or {}).get("identity") or {}).get("source"),
                display_name=_price_label(row, ""),
                normalized_name=row["normalized_name"],
                brand=row["brand"],
                taxonomy_key=row["taxonomy_key"],
                taxonomy_name=row["taxonomy_name"],
                purchase_count=row["purchase_count"],
                last_purchased=row["last_purchased"],
                last_merchant=row["last_merchant"],
            )
            for row in rows
        ]
        return SearchKnownItemsResponse(query=request.query, items=items)
