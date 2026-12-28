"""Purchase-date price comparisons. The legacy index and Deals retain printed rates."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.catalogue import MULTIPLIER, SIZE, compare, resolve, variant_conflict
from app.personal_basket import exact_basket_identity
from app.plugin_models import BasketMode, BasketProduct, PersonalBasketIndex, PriceDay, PriceTrend
from app.product_evidence import ItemEvidence, decide_comparison, readiness_reasons
from app.purchase_quantity import purchase_measurement

Row = dict[str, Any]
ZERO = Decimal(0)
CAP = Decimal("0.35")


def read_purchases(conn: Any, params: Row, repeat: str) -> list[Row]:
    return list(
        conn.execute(
            f"""
        /* dashboard:price-trends */
        select {repeat} i.id, i.raw_name, i.normalized_name, i.brand, i.concept_id, i.variant_id,
               pv.canonical_name as variant_name, i.product_identity_key, i.product_type_key,
               i.field_provenance, i.classification_review_status, i.normalized_price_is_estimated,
               i.unit_price_amount, i.unit_price_basis_value, i.normalized_unit,
               i.normalized_unit_price_amount as price, i.quantity, i.unit, i.measured_value,
               i.measured_unit, i.package_value, i.package_unit, i.line_total_amount,
               i.line_subtotal_amount, i.line_discount_amount, i.line_tax_amount, i.line_fee_amount,
               node.stable_key as taxonomy_key, node.name as taxonomy_name,
               t.id as transaction_id, t.transaction_date, t.currency, t.purchase_channel, t.provider_key,
               coalesce(t.merchant_name_normalized,t.merchant_name_raw) as merchant,
               t.merchant_name_raw as observed_store,
               coalesce(t.discount_amount,0) > (
                   select coalesce(sum(d.line_discount_amount),0) from transaction_items d
                   where d.user_id=t.user_id and d.transaction_id=t.id
               ) or exists (
                   select 1 from transaction_adjustments a where a.user_id=t.user_id and a.transaction_id=t.id
                   and a.affects_total and a.type in ('discount','coupon')
                   and (a.item_id is null or a.item_id=i.id) group by a.item_id
                   having a.item_id is null or sum(abs(a.amount)) > coalesce(i.line_discount_amount,0)
               ) as unallocated_discount,
               exists (select 1 from transaction_adjustments a
                       where a.user_id=t.user_id and a.transaction_id=t.id and a.type='refund'
                       and (a.item_id is null or a.item_id=i.id))
               or exists (select 1 from receipt_document_events e
                          where e.user_id=t.user_id and e.transaction_id=t.id
                          and e.event_kind='purchase_refund'
                          and (e.item_id is null or e.item_id=i.id or e.attribution_status='unknown')) as has_refund
        from transaction_items i join transactions t on t.user_id=i.user_id and t.id=i.transaction_id
        join taxonomy_nodes node on node.id=i.taxonomy_node_id
        left join product_variants pv on pv.id=i.variant_id
        where i.user_id=%(user_id)s and t.status='confirmed' and t.transaction_type='expense'
        and t.currency=%(currency)s and i.item_role='purchase' and t.transaction_date<=%(window_end)s
        and node.stable_key like any(%(trackable_prefixes)s)
        order by t.transaction_date,t.created_at,t.id,i.id
    """,
            params,
        ).fetchall()
    )


def scope(row: Row) -> tuple[str, str]:
    store = " ".join((row.get("observed_store") or row.get("merchant") or "").split())
    channel = row.get("purchase_channel")
    provider = (row.get("provider_key") or "").strip()
    branch = row.get("branch") or "Chain level"
    if store.casefold() in {"", "unknown", "unknown store", "instacart", "uber eats", "paypal"}:
        return "Unknown", "unknown retailer"
    if channel not in ("in_store", "online", "delivery", "subscription"):
        return f"{store} · unknown channel", "unknown channel"
    if channel == "delivery":
        if provider.casefold() in {"", "unknown"}:
            return f"{store} · delivery", "unknown provider"
        channel += f" · {provider}"
    return f"{store} · {branch} · {channel.replace('_', ' ')}", ""


def amount(row: Row) -> Decimal:
    return (
        Decimal(row["line_total_amount"])
        - Decimal(row.get("line_tax_amount") or 0)
        - Decimal(row.get("line_fee_amount") or 0)
    )


def exclusion(row: Row) -> str:
    if row.get("unallocated_discount"):
        return "unallocated discount"
    if row.get("review_decision") in ("rejected", "deferred"):
        return "review unresolved"
    reasons = readiness_reasons(row)
    if reasons:
        return reasons[0]
    if not exact_basket_identity(
        row.get("normalized_name") or row.get("raw_name"),
        row.get("brand"),
        row["taxonomy_key"],
        row["normalized_unit"],
        row.get("merchant"),
    ):
        return "unsupported class"
    if variant_conflict(row):
        return "variant conflict"
    for field in ("raw_name", "normalized_name", "variant_name"):
        text = compare(row.get(field))
        if any(MULTIPLIER.search(text[: match.start()]) for match in SIZE.finditer(text)):
            return "unsupported multipack"
    gross = row.get("line_subtotal_amount")
    if gross is not None and Decimal(gross) - Decimal(row.get("line_discount_amount") or 0) != row["paid"]:
        return "inconsistent discount"
    if row["paid"] <= 0:
        return "nonpositive amount"
    quantity, unit, error = purchase_measurement(row, ItemEvidence.model_validate(row["field_provenance"]))
    if error or not quantity or unit != row["normalized_unit"]:
        return error or "incompatible quantity"
    row["basis"] = quantity
    row["pack"] = (quantity / Decimal(row["quantity"])).normalize() if row.get("package_value") else None
    return ""


def sample(lines: list[Row], label: str) -> PriceTrend:
    by_date: dict[date, list[Row]] = defaultdict(list)
    for line in lines:
        by_date[line["transaction_date"]].append(line)
    days = [
        PriceDay(
            day=day,
            quantity=sum((r["basis"] for r in group), ZERO),
            paid=sum((r["paid"] for r in group), ZERO),
            visits=len({r["transaction_id"] for r in group}),
            stores=sorted({r["scope"] for r in group}),
            promotion=any(Decimal(r.get("line_discount_amount") or 0) > 0 for r in group),
        )
        for day, group in sorted(by_date.items())
    ]
    k = min(3, len(days) // 2)
    first = sum((d.paid / d.quantity for d in days[:k]), ZERO) / k
    last = sum((d.paid / d.quantity for d in days[-k:]), ZERO) / k
    early, recent = days[:k], days[-k:]
    complete = all(not r["scope_problem"] for d in early + recent for r in by_date[d.day])
    early_stores = {s.casefold() for d in early for s in d.stores}
    recent_stores = {s.casefold() for d in recent for s in d.stores}
    return PriceTrend(
        scope=label,
        store_mix_changed=(early_stores != recent_stores) if complete else None,
        days=days,
        sample_size=k,
        baseline=first,
        current=last,
        reference=sum((d.paid for d in days[:k]), ZERO),
        change=last / first - 1,
    )


def weights(spend: dict[str, Decimal]) -> dict[str, Decimal]:
    if not spend:
        return {}
    remaining = Decimal(1)
    cap = max(CAP, remaining / len(spend))
    total = sum(spend.values(), ZERO)
    result = {}
    for key in sorted(spend, key=lambda key: (-spend[key], key)):
        result[key] = min(cap, remaining * spend[key] / total)
        remaining -= result[key]
        total -= spend[key]
    return result


def product_label(lines: list[Row]) -> str:
    # Fuel receipts often repeat the station name in the brand field.
    if any("fuel" in r["taxonomy_key"] for r in lines):
        return resolve({**lines[0], "brand": None}).label
    return resolve(lines[0]).label


def build_index(
    rows: list[Row],
    mode: BasketMode,
    currency: str,
    end: date,
    min_products: int = 8,
    min_coverage: Decimal = Decimal(50),
    audit: list[Row] | None = None,
) -> PersonalBasketIndex:
    start = end - timedelta(days=179)
    index = PersonalBasketIndex(
        version=2,
        mode=mode,
        currency=currency,
        window_days=180,
        window_start=start,
        window_end=end,
        product_count=0,
        total_tracked_spend=ZERO,
        covered_spend=ZERO,
        coverage_percent=ZERO,
        confidence="low",
    )
    coverage = index.comparison_coverage
    groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
    included: dict[str, list[Row]] = defaultdict(list)
    trends: dict[str, list[PriceTrend]] = defaultdict(list)
    visits = set()
    sampled = ZERO

    def account(row: Row, reason: str) -> None:
        if reason:
            coverage.excluded_items += 1
            coverage.excluded_spend += row["paid"]
            coverage.reasons[reason] = coverage.reasons.get(reason, 0) + 1
        else:
            coverage.eligible_items += 1
            coverage.eligible_spend += row["paid"]
            visits.add(row["transaction_id"])
        if audit is not None:
            audit.append({**row, "reason": reason})

    if len({r.get("user_id") for r in rows}) > 1:
        raise ValueError("Mixed owners")
    seen = set()
    for source in sorted(rows, key=lambda r: (r["transaction_date"], str(r["id"]))):
        if (
            source.get("status", "confirmed") != "confirmed"
            or source.get("item_role", "purchase") != "purchase"
            or source.get("transaction_type", "expense") != "expense"
        ):
            continue
        if source["currency"] != currency or not start <= source["transaction_date"] <= end or source["id"] in seen:
            continue
        seen.add(source["id"])
        row: Row = dict(source, paid=amount(source))
        index.total_tracked_spend += row["paid"]
        row["scope"], problem = scope(row)
        row["scope_problem"] = problem
        reason = exclusion(row) or (problem if mode == "my_inflation" else "")
        if reason:
            account(row, reason)
            continue
        key = f"{row['product_identity_key']}@{row['normalized_unit']}"
        product = repr((key, row["product_type_key"], row.get("variant_id"), row["pack"]))
        row["product"] = product
        groups[product, row["scope"].casefold() if mode == "my_inflation" else ""].append(row)

    for (product, store), lines in sorted(groups.items()):
        if len({r["transaction_date"] for r in lines}) < 2:
            for r in lines:
                account(r, "one purchase date")
            continue
        if any(not decide_comparison(lines[0], r).eligible for r in lines):
            for r in lines:
                account(r, "incompatible evidence")
            continue
        trend = sample(lines, lines[0]["scope"] if store else "Across stores")
        trends[product].append(trend)
        included[product].extend(lines)
        sampled += trend.reference + sum((d.paid for d in trend.days[-trend.sample_size :]), ZERO)
        for r in lines:
            account(r, "")

    reference = {key: sum((t.reference for t in series), ZERO) for key, series in trends.items()}
    shares = weights(reference)
    risks: dict[str, Decimal] = defaultdict(Decimal)
    headline = ZERO
    for product, weight in shares.items():
        series = trends[product]
        lines = included[product]
        row = lines[0]
        change = ZERO
        for t in series:
            fraction = t.reference / reference[product]
            change += fraction * t.change
            if t.sample_size == 1:
                risks["single-date samples"] += weight * fraction
            if (t.days[-1].day - t.days[0].day).days < 30:
                risks["short spans"] += weight * fraction
            if (end - t.days[-1].day).days > 60:
                risks["older prices"] += weight * fraction
        pp = weight * change * 100
        headline += pp
        category = (
            "grocery"
            if row["taxonomy_key"].startswith("food_dining.groceries.")
            else "fuel"
            if "fuel" in row["taxonomy_key"]
            else "other"
        )
        index.contributions_pp[category] = index.contributions_pp.get(category, ZERO) + pp
        index.products.append(
            BasketProduct(
                identity_key=f"{row['product_identity_key']}@{row['normalized_unit']}",
                label=product_label(lines),
                currency=currency,
                normalized_unit=row["normalized_unit"],
                trends=series,
                weight=weight,
                contribution_pp=pp,
                delta_percent=change * 100,
                baseline_price=series[0].baseline if len(series) == 1 else None,
                current_price=series[0].current if len(series) == 1 else None,
                baseline_date=min(t.days[0].day for t in series),
                current_date=max(t.days[-1].day for t in series),
                spend_amount=sum((r["paid"] for r in lines), ZERO),
                purchase_count=len({r["transaction_id"] for r in lines}),
            )
        )
    index.product_count = len(shares)
    index.series_count = sum(map(len, trends.values()))
    index.visits = len(visits)
    index.sampled_spend = sampled
    index.covered_spend = coverage.eligible_spend
    if index.total_tracked_spend > 0:
        index.coverage_percent = index.covered_spend * 100 / index.total_tracked_spend
    reasons = index.confidence_reasons
    if len(shares) < min_products:
        reasons.append("few products")
    if index.coverage_percent < min_coverage:
        reasons.append("limited coverage")
    if any(w >= CAP for w in shares.values()):
        reasons.append("concentrated basket")
    reasons.extend(k for k, v in risks.items() if v > Decimal("0.5"))
    index.confidence = "low" if reasons else "high"
    title = "My Inflation" if mode == "my_inflation" else "What I Paid"
    result = "Insufficient repeat history" if seen else "No purchases"
    if shares:
        index.overall_delta_percent = headline.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) or ZERO
        result = f"{index.overall_delta_percent:.1f}% · {len(shares)} products · {index.coverage_percent:.1f}% covered"
        result += f" · {index.confidence} confidence"
    index.summary = f"{title} · {currency} · {start} to {end} · {result}"
    return index
