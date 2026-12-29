"""Purchase-date price comparisons. The legacy index and Deals retain printed rates."""

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.catalogue import MULTIPLIER, SIZE, compare, resolve, variant_conflict
from app.measurements import normalize_unit
from app.personal_basket import exact_basket_identity
from app.plugin_models import BasketChannel, BasketMode, BasketProduct, PersonalBasketIndex, PriceDay, PriceTrend
from app.product_evidence import ItemEvidence, decide_comparison, readiness_reasons
from app.promotions import allocate
from app.purchase_quantity import purchase_measurement

Row = dict[str, Any]
ZERO = Decimal(0)
CAP = Decimal("0.35")


def read_purchases(conn: Any, params: Row, repeat: str) -> list[Row]:
    rows = list(
        conn.execute(
            f"""
        /* dashboard:price-trends */
        select {repeat} i.id, i.raw_name, i.normalized_name, i.brand, i.concept_id, i.variant_id,
               pv.canonical_name as variant_name, i.product_identity_key, i.product_type_key,
               i.field_provenance, i.classification_review_status, i.normalized_price_is_estimated,
               i.unit_price_amount, i.unit_price_basis_value, i.unit_price_basis_unit, i.normalized_unit,
               i.normalized_unit_price_amount as price, i.quantity, i.unit, i.measured_value,
               i.measured_unit, i.package_value, i.package_unit, i.line_total_amount,
               i.line_subtotal_amount, i.line_discount_amount, i.line_tax_amount, i.line_fee_amount,
               node.stable_key as taxonomy_key, node.name as taxonomy_name,
               t.id as transaction_id, t.transaction_date, t.currency, t.purchase_channel, t.provider_key,
               coalesce(t.merchant_name_normalized,t.merchant_name_raw) as merchant,
               t.merchant_name_raw as observed_store,
               t.discount_amount, t.subtotal_amount as receipt_subtotal, t.fee_amount as receipt_fees,
               (select coalesce(sum(a.amount),0) from transaction_adjustments a
                where a.user_id=t.user_id and a.transaction_id=t.id and a.item_id is null
                and a.affects_total and a.type='fee' and a.subtype='delivery_fee') as delivery_fee,
               (select coalesce(sum(d.line_discount_amount),0) from transaction_items d
                where d.user_id=t.user_id and d.transaction_id=t.id) as line_savings,
               (select jsonb_agg(jsonb_build_object('item_id',a.item_id,'amount',a.amount::text,
                       'subtype',a.subtype,'proof',a.metadata->'price_promotion'))
                from transaction_adjustments a where a.user_id=t.user_id and a.transaction_id=t.id
                and (a.affects_total or (a.metadata->>'normalization'='summary_discount_authoritative'
                     and a.metadata ? 'price_promotion')) and a.type in ('discount','coupon')) as discounts,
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

    if rows:
        aliases = conn.execute(
            """select observed, retailer, branch from price_store_aliases where user_id=%(user_id)s""", params
        ).fetchall()
        resolve_stores(rows, aliases)
    for row in rows:
        row["unallocated_discount"] = discount_unknown(row)
    scoped = {r["transaction_id"] for r in rows if any(e.get("proof") for e in r.get("discounts") or [])}
    if scoped:
        # Include even ineligible and non-trackable purchases in the denominator.
        details = conn.execute("""
            select transaction_id, id, raw_name, item_role, quantity, line_total_amount,
                   line_discount_amount, line_tax_amount, line_fee_amount
              from transaction_items where user_id=%s and transaction_id=any(%s)
        """, (params["user_id"], list(scoped))).fetchall()
        snapshots: dict[Any, dict[str, list[str]]] = defaultdict(dict)
        for item in details:
            snapshots[item["transaction_id"]][str(item["id"])] = [
                item["raw_name"] or "", str(item["item_role"]), str(Decimal(item["quantity"] or 0).normalize()),
                *(format(Decimal(item[k] or 0), ".2f") for k in
                  ("line_total_amount", "line_discount_amount", "line_tax_amount", "line_fee_amount"))]
        apply_promotions(rows, snapshots)
    return rows


def apply_promotions(rows: list[Row], snapshots: dict[Any, dict[str, list[str]]]) -> None:
    plans: dict[Any, dict[str, tuple[int, int, bool]]] = {}
    for row in rows:
        tid = row["transaction_id"]
        if tid not in snapshots:
            continue
        if tid not in plans:
            try:
                plans[tid] = allocate(row, snapshots[tid])
            except (ValueError, TypeError, KeyError, ArithmeticError):
                plans[tid] = {}
        row.pop('promotion_plan', None)
        plan = plans[tid].get(str(row["id"]))
        row["unallocated_discount"] = plan is None
        if plan:
            row["promotion_plan"] = plan


def discount_unknown(row: Row) -> bool:
    """Keep an unnetted item credit local. Unknown order credits block the basket."""
    waived = linked = allocated = ZERO
    for entry in row.get("discounts") or ():
        value = abs(Decimal(entry["amount"]))
        target = entry.get("item_id")
        if target is not None:
            allocated += value
            if str(target) == str(row["id"]):
                linked += value
        elif entry.get("subtype") == "delivery_discount" and row.get("purchase_channel") == "delivery":
            if waived and value:
                return True
            waived += value
        elif value:
            return True
    header = abs(Decimal(row.get("discount_amount") or 0))
    if waived and waived > Decimal(row.get("delivery_fee") or 0):
        return True
    return (header > max(allocated, Decimal(row.get("line_savings") or 0)) + waived
            or linked > Decimal(row.get("line_discount_amount") or 0))


def store_key(label: str | None) -> str:
    return " ".join(re.findall(r"\w+", (label or "").casefold()))


def resolve_stores(rows: list[Row], aliases: list[Row]) -> None:
    targets: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for alias in aliases:
        targets[store_key(alias["observed"])].add((alias["retailer"], alias["branch"]))
    for row in rows:
        observed = store_key(row.get("observed_store"))
        matches = targets.get(observed)
        if not matches:
            continue
        if len(matches) != 1:
            row["store_conflict"] = True
            continue
        retailer, branch = next(iter(matches))
        preferred = store_key(row.get("merchant"))
        if not store_key(retailer) or not store_key(branch) or store_key(retailer) in {
            "unknown", "unknown store", "paypal", "instacart", "uber eats", "ubereats", "uber_eats"
        }:
            row["store_conflict"] = True
            continue
        if row.get("branch") and store_key(row["branch"]) != store_key(branch):
            continue
        if preferred and preferred not in {observed, store_key(retailer)} and targets.get(preferred) != matches:
            row["store_conflict"] = True
            continue
        row.update(retailer=retailer, branch=branch)


def scope(row: Row) -> tuple[str, str]:
    store = " ".join((row.get("observed_store") or row.get("merchant") or "").split())
    channel = row.get("purchase_channel")
    provider = (row.get("provider_key") or "").strip()
    branch = row.get("branch") or "Chain level"
    platforms = {"instacart", "uber eats", "ubereats", "paypal"}
    if store_key(store).replace("_", " ") in {"", "unknown", "unknown store", *platforms}:
        return "Unknown", "unknown retailer"
    if row.get("store_conflict"):
        return store, "ambiguous retailer"
    store = row.get("retailer") or store
    if channel not in ("in_store", "online", "delivery", "subscription"):
        return f"{store} · unknown channel", "unknown channel"
    if channel == "in_store" and store_key(provider).replace("_", " ") in {"instacart", "uber eats", "ubereats"}:
        return store, "conflicting provider"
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
        multipliers = list(re.finditer(r"\d+\s*[x×](?=\s*\d)", text))
        if not multipliers:
            continue
        sizes = list(SIZE.finditer(text))
        prefix = text[:sizes[0].start()] if sizes else ""
        single = MULTIPLIER.search(prefix)
        if (len(multipliers) != 1 or len(sizes) != 1 or not single or single[1] != "1"
                or not row.get("package_value") or not row.get("package_unit")
                or re.search(r"\+|\b(free|bonus|promo|for|buy|get|bogo)\b", text)):
            return "unsupported multipack"
    gross = row.get("line_subtotal_amount")
    if gross is not None and Decimal(gross) - Decimal(row.get("line_discount_amount") or 0) != row["paid"]:
        return "inconsistent discount"
    if row["paid"] <= 0:
        return "nonpositive amount"
    quantity, unit, error = purchase_measurement(
        row, ItemEvidence.model_validate(row["field_provenance"]), containers=True
    )
    if error or not quantity or unit != row["normalized_unit"]:
        return error or "incompatible quantity"
    if row.get("package_value") and row.get("unit_price_amount") is not None:
        rate = Decimal(row["unit_price_amount"])
        count = Decimal(row["quantity"])
        expected = rate * count
        if (row.get("unit_price_basis_value") is None) != (row.get("unit_price_basis_unit") is None):
            return "incompatible rate basis"
        if row.get("unit_price_basis_value") is not None:
            basis = Decimal(row["unit_price_basis_value"])
            definition = normalize_unit(row.get("unit_price_basis_unit"))
            if not definition or definition.normalized_unit != unit or basis <= 0:
                return "incompatible rate basis"
            expected = rate * quantity / (basis * definition.factor)
        if abs(expected - row["paid"] - Decimal(row.get("line_discount_amount") or 0)) > Decimal("0.01"):
            return "conflicting printed rate"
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
            estimated=any(r.get("estimated") for r in group),
            promotion=any(r.get("applied_credit") or Decimal(r.get("line_discount_amount") or 0) > 0 for r in group),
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
        change=(last / first - 1) or ZERO,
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
    channel: BasketChannel = "all",
) -> PersonalBasketIndex:
    start = end - timedelta(days=179)
    index = PersonalBasketIndex(
        version=2,
        mode=mode,
        channel=channel,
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
            index.estimated_lines += int(row["estimated"])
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
        if channel == "in_store" and source.get("purchase_channel") != "in_store":
            continue
        if channel == "online" and source.get("purchase_channel") not in ("delivery", "online"):
            continue
        seen.add(source["id"])
        row: Row = dict(source, paid=amount(source))
        row["scope"], problem = scope(row)
        row["scope_problem"] = problem
        reason = exclusion(row) or (problem if mode == "my_inflation" else "")
        # Validate printed arithmetic before applying any additional order credit.
        product_credit, basket_credit, shared = row.get("promotion_plan", (0, 0, False))
        pooled = mode == "what_i_paid"
        credit = product_credit + (basket_credit if pooled else 0)
        row["paid"] -= Decimal(credit) / 100
        row["estimated"] = bool((shared and product_credit) or (pooled and basket_credit))
        row["applied_credit"] = credit
        index.total_tracked_spend += row["paid"]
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
        # A zero multiplied by a fractional weight may otherwise serialize as 0E-29.
        pp = weight * change * 100 or ZERO
        headline += pp
        category = (
            "grocery"
            if row["taxonomy_key"].startswith("food_dining.groceries.")
            else "fuel"
            if "fuel" in row["taxonomy_key"]
            else "other"
        )
        index.contributions_pp[category] = (index.contributions_pp.get(category, ZERO) + pp) or ZERO
        index.products.append(
            BasketProduct(
                identity_key=f"{row['product_identity_key']}@{row['normalized_unit']}",
                label=product_label(lines),
                taxonomy_key=row.get("taxonomy_key"),
                currency=currency,
                normalized_unit=row["normalized_unit"],
                trends=series,
                weight=weight,
                contribution_pp=pp,
                delta_percent=change * 100 or ZERO,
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
    # Decimal(0) / Decimal("2.00") emits 0E+2, invalid in MCP's decimal schema.
    if index.total_tracked_spend > 0 and index.covered_spend:
        index.coverage_percent = index.covered_spend * 100 / index.total_tracked_spend
    reasons = index.confidence_reasons
    if len(shares) < min_products:
        reasons.append("few products")
    if index.coverage_percent < min_coverage:
        reasons.append("limited coverage")
    if any(w >= CAP for w in shares.values()):
        reasons.append("concentrated basket")
    reasons.extend(k for k, v in risks.items() if v > Decimal("0.5"))
    if index.estimated_lines:
        reasons.append("estimated promotion shares")
    index.confidence = "low" if reasons else "high"
    title = "My Inflation" if mode == "my_inflation" else "What I Paid"
    result = "Insufficient repeat history" if seen else "No purchases"
    if shares:
        index.overall_delta_percent = headline.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) or ZERO
        result = f"{index.overall_delta_percent:.1f}% · {len(shares)} products · {index.coverage_percent:.1f}% covered"
        result += f" · {index.confidence} confidence"
    if index.estimated_lines:
        result += f" · {index.estimated_lines} estimated promo allocations"
    if channel != "all":
        title += " · In store" if channel == "in_store" else " · Online + delivery"
    if len(shares) == 1:
        result = result.replace("1 products", "1 product") + " · Single product only"
    index.summary = f"{title} · {currency} · {start} to {end} · {result}"
    return index
