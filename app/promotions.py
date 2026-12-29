"""Allocate documented, additional merchandise savings without changing receipt amounts."""

from collections import Counter
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.models import TransactionItem, TransactionItemCreate

Row = dict[str, Any]


class Promotion(BaseModel):
    """Only the actual additional credit. Omit for unknown scope or savings already in line totals."""

    model_config = ConfigDict(extra="forbid")
    scope: Literal["product", "basket", "fee"]
    evidence: str = Field(min_length=1, max_length=500, pattern=r"\S")
    eligible: list[StrictInt] = Field(default_factory=list, description="All eligible zero-based purchase line indices")


def signature(item: TransactionItem | TransactionItemCreate) -> list[str]:
    return [
        str(item.raw_name or ""),
        str(item.item_role),
        str(Decimal(item.quantity or 0).normalize()),
        str(item.line_total_amount.quantize(Decimal("0.01"))),
        str(Decimal(item.line_discount_amount or 0).quantize(Decimal("0.01"))),
        str(Decimal(item.line_tax_amount or 0).quantize(Decimal("0.01"))),
        str(Decimal(item.line_fee_amount or 0).quantize(Decimal("0.01"))),
    ]


def bind(promo: Promotion, draft: list[TransactionItemCreate], saved: list[TransactionItem]) -> Row:
    # Database order is not evidence of receipt position. Reject indistinguishable partial targets.
    inputs = [tuple(signature(i)) for i in draft]
    actual = {str(i.id): signature(i) for i in saved}
    chosen = Counter(inputs[i] for i in promo.eligible)
    counts = Counter(inputs)
    if counts != Counter(map(tuple, actual.values())) or any(chosen[k] != counts[k] for k in chosen):
        raise ValueError("Ambiguous discount targets")
    return {
        "scope": promo.scope,
        "evidence": promo.evidence,
        "lines": actual,
        "targets": [k for k, v in actual.items() if tuple(v) in chosen],
    }


def cents(value: Any) -> int:
    number = Decimal(str(value or 0)) * 100
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError("Invalid monetary value")
    return int(number)


def split(value: int, bases: dict[str, int]) -> dict[str, int]:
    """Largest remainder in cents, with a stable tie break."""
    total = sum(bases.values())
    if not 0 < value < total or min(bases.values()) <= 0:
        raise ValueError("Invalid promotion base")
    shares = {k: value * v // total for k, v in bases.items()}
    order = sorted(bases, key=lambda k: (-(value * bases[k] % total), k))
    for k in order[: value - sum(shares.values())]:
        shares[k] += 1
    return shares


def allocate(row: Row, lines: dict[str, list[str]]) -> dict[str, tuple[int, int, bool]]:
    """Return product and basket credits in cents and whether a product credit was shared."""
    base = {k: cents(v[3]) - cents(v[5]) - cents(v[6]) for k, v in lines.items() if v[1] == "purchase"}
    if (
        not row.get("receipt_subtotal")
        or len(base) != len(lines)
        or sum(base.values()) != cents(row["receipt_subtotal"])
    ):
        raise ValueError("Unreconciled or already net receipt")
    fees = credits = delivery = 0
    groups: list[tuple[str, int, list[str]]] = []
    for entry in row["discounts"]:
        value = abs(cents(entry["amount"]))
        credits += value
        proof = entry.get("proof")
        if entry.get("subtype") == "delivery_discount":
            if (
                delivery
                or entry.get("item_id")
                or (proof and (not isinstance(proof, dict) or proof.get("scope") != "fee"))
            ):
                raise ValueError("Conflicting delivery discounts")
            delivery = value
            if row.get("purchase_channel") != "delivery" or value > cents(row.get("delivery_fee")):
                raise ValueError("Unverified delivery waiver")
            fees += value
            continue
        if (
            not isinstance(proof, dict)
            or proof.get("lines") != lines
            or not proof.get("evidence")
            or proof.get("credit_cents") != value
        ):
            raise ValueError("Unknown or stale promotion")
        scope, targets = proof["scope"], proof["targets"]
        if entry.get("item_id") or not isinstance(targets, list) or len(set(targets)) != len(targets):
            raise ValueError("Conflicting targets")
        if scope == "fee" and not targets:
            fees += value
        elif scope in ("basket", "product") and targets and set(targets) <= base.keys():
            groups.append((scope, value, targets))
        else:
            raise ValueError("Unsupported scope")
    if fees > cents(row.get("receipt_fees")) or credits != cents(row["discount_amount"]):
        raise ValueError("Unexplained credit")
    product: Counter[str] = Counter()
    basket: Counter[str] = Counter()
    estimated: set[str] = set()
    # Product offers precede basket credits. Within a tier, use the same starting base.
    for scope, value, targets in sorted(groups, key=lambda g: g[0] == "basket"):
        if scope == "product":
            product.update(split(value, {i: base[i] for i in targets}))
            if len(targets) > 1:
                estimated.update(targets)
        else:
            basket.update(split(value, {i: base[i] - product[i] for i in targets}))
    if any(product[k] + basket[k] >= base[k] for k in base):
        raise ValueError("Overlapping credits exhaust line")
    return {k: (product[k], basket[k], k in estimated) for k in base}
