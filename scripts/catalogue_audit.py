"""Run with python -m scripts.catalogue_audit DIRECTORY OWNER_SCOPE YYYY-MM-DD."""

import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.catalogue import compare, merchant, resolve, resolved_percentage, unsupported_variant, variant_conflict
from app.models import AdjustmentType, TransactionDetail
from app.product_evidence import readiness_reasons
from app.reconciliation import item_gross_total, summary_component
from scripts.catalogue_collisions import collisions
from scripts.catalogue_parity import scenario, server_comparison
from scripts.catalogue_replay import Row, observations, replay


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def listing(value: Any) -> Row:
    return index(value if isinstance(value, list) else value.get("pages", [value]))


def index(pages: list[Row]) -> Row:
    if not pages or any(p["limit"] <= 0 for p in pages):
        raise ValueError("missing pages")
    result: Row = {}
    total = pages[0]["total"]
    for p in pages:
        if (
            p["total"] != total
            or p["offset"] != len(result)
            or len(p["transactions"]) != min(total - p["offset"], p["limit"])
        ):
            raise ValueError("page drift")
        for t in p["transactions"]:
            if t["id"] in result:
                raise ValueError("duplicate transaction")
            result[t["id"]] = t
    if len(result) != total:
        raise ValueError("missing pages")
    return result


def verify(data: Row, closing: Row) -> None:
    headers = index(data["pages"])
    if headers != index(closing["pages"]) or closing["checks"] != dict.fromkeys(headers, True):
        raise ValueError("snapshot drift")
    ids = set()
    for entry in data["details"]:
        t = entry["transaction"]
        h = headers.pop(t["id"])
        if len(t["items"]) != h["item_count"] or any(t[k] != v for k, v in h.items() if k != "item_count"):
            raise ValueError("inconsistent detail")
        for i in t["items"]:
            if not i["id"] or i["id"] in ids:
                raise ValueError("duplicate item")
            ids.add(i["id"])
    if headers:
        raise ValueError("missing details")


def finances(details: list[Row]) -> Row:
    totals: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    zero = []
    checks = {}
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for entry in details:
        t = entry["transaction"]
        b = totals[" ".join(t[k] for k in ("currency", "status", "transaction_type"))]
        b["transactions"] += 1
        model = TransactionDetail.model_validate(t)
        gross = item_gross_total(model)
        base = model.subtotal_amount if model.subtotal_amount is not None else gross
        extras = sum(
            summary_component(getattr(model, k + "_amount"), model, {AdjustmentType(k)})
            for k in ("tax", "fee", "tip", "deposit")
        )
        discount = summary_component(
            model.discount_amount, model, {AdjustmentType.DISCOUNT, AdjustmentType.REFUND, AdjustmentType.COUPON}
        )
        rounding = model.rounding_amount
        if rounding is None:
            rounding = sum(
                (a.amount for a in model.adjustments if a.affects_total and a.type == "rounding"), Decimal(0)
            )
        checks[t["id"]] = {
            "currency": t["currency"],
            "gross_lines": gross,
            "base": base,
            "extras": extras,
            "discount": discount,
            "rounding": rounding,
            "header_delta": model.total_amount - base - extras + discount - rounding,
            "line_delta": model.total_amount - gross - extras + discount - rounding,
        }

        if not t["items"]:
            zero.append(t["id"])
        for k in (
            "source_type",
            "ingestion_method",
            "purchase_channel",
            "classification_mode",
            "merchant_name_normalized",
        ):
            counts[k][str(t[k])] += 1
        if entry.get("receipt"):
            b["documents"] += len(entry["receipt"]["files"])
        for label, records in [("header", [t]), ("line", t["items"])]:
            for record in records:
                for k, v in record.items():
                    if k.endswith("_amount") and "price" not in k:
                        b[label + " " + k] += Decimal(v or 0)
                        if v is None:
                            counts["missing"][k] += 1
        for a in t["adjustments"]:
            name = f"adjustment {a['type']} affects_total={a.get('affects_total')}"
            counts["adjustments"][name] += 1
            b[name] += Decimal(a["amount"])
        for i in t["items"]:
            counts["roles"][i["item_role"]] += 1
            counts["taxonomy"][i["taxonomy_node_key"]] += 1
            counts["revisions"][str(i["evidence_revision"])] += 1
            for k in ("brand", "normalized_name", "variant_id", "product_identity_key", "package_value", "raw_name"):
                if not i.get(k):
                    counts["missing"][k] += 1
    return {"reconciliation": checks, "totals": totals, "zero_items": zero, "counts": counts}


def scan(
    rows: list[Row], baseline: Row, registry: Row | None = None, *, hypothetical: bool = False
) -> tuple[list[Row], list[Row], Row]:
    registry = {} if registry is None else registry
    groups: dict[tuple[Any, ...], list[Row]] = defaultdict(list)
    variants: dict[tuple[Any, ...], set[Any]] = defaultdict(set)
    aliases: dict[tuple[Any, ...], set[Any]] = defaultdict(set)
    names: dict[tuple[Any, ...], set[Any]] = defaultdict(set)
    signatures = {}
    contradictions: set[str] = set()
    unsafe_keys: set[tuple[str, str]] = set()
    for r in rows:
        product = resolve(r)
        sig = (
            r["user_id"],
            r["currency"],
            r["normalized_unit"],
            r["taxonomy_key"],
            r["product_type_key"],
            compare(r["brand"]),
            compare(r["normalized_name"]),
            r["package_value"],
            r["package_unit"],
            r["variant_id"],
            r["concept_id"],
        )
        signatures[r["id"]] = sig
        alias = (r["user_id"], compare(r["merchant"]), compare(r["raw_name"]))
        aliases[alias].add(sig)
        names[(r["user_id"], compare(product.label))].add(baseline["series_candidates"].get(r["id"]))
        if product.reference:
            variants[product.reference].add(sig)
        evidence = r.get("field_provenance") or {}
        if (evidence.get("identity") or {}).get("source") == "user_confirmed" and variant_conflict(r):
            if not (product.conflicts == ("receipt percentage differs",) and resolved_percentage(r, product.label)):
                contradictions.add(r["id"])
            if r["product_identity_key"]:
                unsafe_keys.add((r["user_id"], r["product_identity_key"]))
            continue
        if (
            r["status"] == "confirmed"
            and r["transaction_type"] == "expense"
            and r["item_role"] == "purchase"
            and not r.get("review_decision")
            and (
                (
                    r.get("supporting_evidence_available") is True
                    and "review_decision" in r
                    and r.get("alias_targets") is not None
                )
                or hypothetical
            )
            and (r.get("alias_targets") is None or 0 <= r["alias_targets"] <= 1)
            and r["raw_name"]
            and r["brand"]
            and r["normalized_name"]
            and r["package_value"]
            and r["package_unit"]
            and r["product_type_key"]
            and not product.conflicts
            and not set(readiness_reasons(r)) - {"unresolved_identity"}
            and all(
                evidence.get(k, {}).get("source") == "user_confirmed"
                for k in ("identity", "product_type", "brand", "package_size")
            )
            and (r["variant_id"] or evidence["identity"].get("source_text"))
        ):
            # A description is mutable. Match a stored variant or an exact, independently
            # confirmed assertion, never the current label or a receipt abbreviation.
            assertion = compare(evidence["identity"].get("source_text"))
            if assertion.startswith("owner confirmed") and ":" in assertion:
                assertion = assertion.split(":", 1)[1].strip()
            if not r["variant_id"] and compare(r["brand"]) not in assertion:
                continue
            target = (
                *sig[:6],
                r["variant_id"] or assertion,
                Decimal(str(r["package_value"])).normalize(),
                compare(r["package_unit"]),
                r["concept_id"],
            )
            if unsupported_variant(r):
                contradictions.add(r["id"])
                if r["product_identity_key"]:
                    unsafe_keys.add((r["user_id"], r["product_identity_key"]))
                continue
            groups[target].append(r)
    proposals = {}
    # Never reuse a key also observed on an incompatible basis, even when the
    # other observation lacked sufficient evidence to enter a proposal group.
    bases: dict[tuple[str, str], set[tuple[Any, ...]]] = defaultdict(set)
    for row in rows:
        if row["product_identity_key"]:
            sig = signatures[row["id"]]
            scope = (row["user_id"], row["product_identity_key"])
            if (
                row.get("review_decision") in {"rejected", "deferred", "reversed"}
                or (row.get("alias_targets") or 0) > 1
            ):
                unsafe_keys.add(scope)
            if not hypothetical and not row.get("supporting_evidence_available"):
                unsafe_keys.add(scope)
            bases[scope].add((*sig[:6], *sig[7:]))
    for target, group in groups.items():
        if len({r["transaction_id"] for r in group}) != len(group):
            continue
        fingerprint = digest(target)
        existing = {r["product_identity_key"] for r in group if r["product_identity_key"]}
        if fingerprint in registry:
            existing.add(registry[fingerprint])
        if len(existing) > 1:
            continue
        if not existing and len({compare(r["raw_name"]) for r in group}) < 2:
            continue
        if not group[0]["variant_id"] and any(
            compare(r["normalized_name"]) not in target[6]
            for r in group
            if not r["product_identity_key"] and not registry.get(fingerprint)
        ):
            continue
        key = next(iter(existing), "catalogue-" + fingerprint[:32])
        scope = (group[0]["user_id"], key)
        if scope in unsafe_keys or len(bases[scope]) > 1:
            continue
        # The persisted target itself can have been reassigned or renamed.
        # Do not borrow it from a different pack, owner decision or variant.
        basis = signatures[group[0]["id"]]
        if bases[scope] and (*basis[:6], *basis[7:]) not in bases[scope]:
            continue
        if any(variant_conflict({**r, "product_identity_key": key}) for r in group):
            continue
        registry[fingerprint] = key
        for r in group:
            if not r["product_identity_key"]:
                proposals[r["id"]] = key
    changes = []
    diff = []
    questions: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        i = r["id"]
        p = resolve(r)
        flags = list(p.conflicts)
        alias = (r["user_id"], compare(r["merchant"]), compare(r["raw_name"]))
        if alias[-1] and len(aliases[alias]) > 1:
            flags.append("multiple observed alias targets")
        if p.reference and len(variants[p.reference]) > 1:
            flags.append("identity spans different descriptions or packs")
        if len(names[(r["user_id"], compare(p.label))]) > 1:
            flags.append("multiple series or unresolved observations")
        if not r["normalized_name"]:
            flags.append("missing description")
        if not r["taxonomy_key"] or r["taxonomy_key"].startswith("unclassified"):
            flags.append("missing leaf")
        if r["item_role"] != "purchase" or r["status"] != "confirmed" or r["transaction_type"] != "expense":
            action = "outside product scope"
            reason = r["item_role"] + " " + r["status"] + " " + r["transaction_type"]
        elif r.get("review_decision") in {"deferred", "rejected", "reversed"}:
            action = "unchanged"
            reason = "preserve prior owner decision"
        elif i in proposals:
            action = "proposed link"
            reason = "same explicitly confirmed description, type, brand and pack across receipt spellings"
        elif (r.get("alias_targets") or 0) > 1:
            action = "manual review"
            reason = "multiple server alias targets"
        elif i in contradictions or (
            p.conflicts and not (p.conflicts == ("receipt percentage differs",) and resolved_percentage(r, p.label))
        ):
            action = "manual review"
            reason = ", ".join(flags) if p.conflicts else "contradictory product evidence"
        elif p.label != r["normalized_name"]:
            action = "display-only fix"
            reason = "render label without changing evidence"
        else:
            action = "unchanged"
            reason = (
                "preserve existing series"
                if baseline["series_candidates"].get(i)
                else "retain unlinked observation without upgrading evidence"
            )
        row = {
            "item": i,
            "transaction": r["transaction_id"],
            "before": r["normalized_name"],
            "after": p.label,
            "supporting_evidence_available": r.get("supporting_evidence_available", False),
            "alias_targets": r.get("alias_targets"),
            "review_decision": r.get("review_decision"),
            "display_changed": p.label != r["normalized_name"],
            "raw": r["raw_name"],
            "flags": flags,
            "action": action,
            "reason": reason,
            "basis": signatures[i],
            "old_series": baseline["series_candidates"].get(i),
        }
        diff.append(row)
        if action in ("manual review", "proposed link"):
            decision_group = proposals.get(i) or digest((alias, reason, signatures[i]))
            questions[f"{action} | {reason} | {p.label} | {decision_group[-10:]}"].append(i)
        if action == "proposed link" or row["display_changed"]:
            change_action = action if i in proposals else "display-only fix"
            before = r["product_identity_key"] if i in proposals else row["before"]
            after = proposals.get(i, p.label)
            changes.append(
                {
                    **row,
                    "action": change_action,
                    "owner": r["user_id"],
                    "revision": r["evidence_revision"],
                    "change_id": digest(
                        (r["user_id"], i, change_action, before, after, r["evidence_revision"], digest(r))
                    ),
                    "previous": before,
                    "proposed": after,
                    "reverse": before,
                    "evidence": r["field_provenance"],
                    "approval": "blocked pending review and alias evidence",
                    "precondition": digest(r),
                }
            )
    if {d["item"] for d in diff} != {r["id"] for r in rows} or len(diff) != len(rows):
        raise ValueError("disposition mismatch")
    return diff, changes, questions


def metrics(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: metrics(v) for k, v in value.items() if k != "label"}
    if isinstance(value, list):
        return [metrics(v) for v in value]
    return value


def run(folder: Path, owner: str, end: date) -> None:
    def read(name: str) -> Any:
        return json.loads((folder / (name + ".json")).read_text(encoding="utf8"))

    def save(name: str, obj: Any) -> None:
        (folder / (name + ".json")).write_text(json.dumps(obj, default=str, indent=2, sort_keys=True), encoding="utf8")

    data = read("inventory")
    if (folder / "server.json").exists():
        # Check the second capture before comparing it to the frozen snapshot.
        frozen = index(data["pages"])
        if listing(read("server")["listing"]) != frozen or listing(read("end")) != frozen:
            raise ValueError("server listing drift")
        if read("details") != {v["transaction"]["id"]: v for v in data["details"]}:
            raise ValueError("server detail drift")
    verify(data, read("closing"))
    rows = observations(data["details"], owner)
    original = read("baseline")
    if (folder / "refresh.json").exists():
        refresh = read("refresh")
        if (
            index(refresh["pages"]) != index(data["pages"])
            or index(refresh["end"]) != index(data["pages"])
            or refresh["details"] != {v["transaction"]["id"]: v for v in data["details"]}
        ):
            raise ValueError("refresh drift")
    registry = read("targets") if (folder / "targets.json").exists() else {}
    if (folder / "queue.json").exists():
        supporting = {r["id"]: r for r in read("queue")}
        for row in rows:
            check = supporting.get(row["id"])
            if check and not row["supporting_evidence_available"]:
                if check["evidence_revision"] != row["evidence_revision"]:
                    raise ValueError("stale review evidence")
                if check.get("alias_targets") is not None and "review_decision" in check:
                    row.update(
                        alias_targets=check["alias_targets"],
                        review_decision=check["review_decision"],
                        supporting_evidence_available=True,
                    )
    display = replay(rows, end)
    if metrics(display) != metrics(original):
        raise ValueError("baseline must use the same projected evidence")
    baseline = original
    save(
        "support",
        {
            "known": [r["id"] for r in rows if r["supporting_evidence_available"]],
            "missing": [r["id"] for r in rows if not r["supporting_evidence_available"]],
        },
    )
    _, supported, _ = scan(rows, baseline, registry)
    supported_links = {c["item"]: c["proposed"] for c in supported if c["action"] == "proposed link"}
    save("supported-links", supported_links)
    # Missing evidence permits a separately labelled sensitivity run only.
    # Never learn a mapping from this simulation.
    diff, changes, questions = scan(rows, baseline, dict(registry), hypothetical=True)
    for change in changes:
        if change["action"] == "proposed link":
            change["hypothetical_only"] = supported_links.get(change["item"]) != change["proposed"]
            if change["hypothetical_only"]:
                change["approval"] = "blocked: missing mapping or decision evidence"
    save("targets", registry)
    links = {c["item"]: c["proposed"] for c in changes if c["action"] == "proposed link"}
    proposed = replay([{**r, "product_identity_key": links[r["id"]]} if r["id"] in links else r for r in rows], end)
    for d in diff:
        d["new_series"] = proposed["series_candidates"].get(d["item"])
        d["hypothetical_only"] = d["item"] in links and d["item"] not in supported_links
    save("collisions", collisions(rows, baseline))
    save("diff", diff)
    save("display-diff", [d for d in diff if d["display_changed"]])
    save(
        "rendered",
        [
            {"surface": surface, "key": old["identity_key"], "before": old["label"], "after": new["label"]}
            for surface, before, after in [
                ("prices", baseline["all_history"], display["all_history"]),
                *(
                    (currency, b["products"], display["basket"][currency]["products"])
                    for currency, b in baseline["basket"].items()
                ),
            ]
            for old, new in zip(before, after, strict=True)
            if old["label"] != new["label"]
        ],
    )
    save("manifest", changes)
    save(
        "manifest-counts",
        {
            "display_by_primary": Counter(r["action"] for r in diff if r["display_changed"]),
            "manifest_actions": Counter(c["action"] for c in changes),
            "total": len(changes),
        },
    )
    save("questions", [{"decision": k, "count": len(v), "items": v} for k, v in sorted(questions.items())])
    lines = [
        "# Review questions",
        "",
        "Each group is independent. No response applies a change.",
        f"Supporting evidence available for {sum(r['supporting_evidence_available'] for r in rows)} "
        f"of {len(rows)} lines. Conflicts may be missing outside this set.",
        "",
    ]
    for question, items in sorted(questions.items(), key=lambda q: (not q[0].startswith("proposed"), q[0])):
        prompt = (
            "Same verified pack across spellings?"
            if question.startswith("proposed")
            else "Keep unresolved or verify the exact product and pack from the receipt?"
        )
        evidence = [
            f"- {r['raw_name']} | {r['merchant']} | {r['transaction_date']} | {r['id']}"
            for r in rows
            if r["id"] in items
        ]
        impact = (
            "Simulate one shared price history or leave the purchases separate. No financial change."
            if question.startswith("proposed")
            else "Keep current history until the conflicting store mappings are checked. No new price comparison."
        )
        if any(i in links and i not in supported_links for i in items):
            impact = "Blocked simulation only. Retrieve alias counts and decisions before considering approval."
        lines.extend([f"### {prompt} ({len(items)})", "", question, "", impact, "", *evidence, ""])
    (folder / "questions.md").write_text("\n".join(lines), encoding="utf8")
    save("display", display)
    save("proposed", proposed)
    save(
        "evidence-replay",
        replay(
            [
                {**r, "product_identity_key": supported_links[r["id"]]} if r["id"] in supported_links else r
                for r in rows
            ],
            end,
        ),
    )
    sensitivity = scenario(rows, links, end)
    save("sensitivity", sensitivity)
    if (folder / "server.json").exists() and (folder / "history.json").exists():
        save("parity", server_comparison(read("server"), read("history"), rows, sensitivity["before"], end))
    save(
        "merchants",
        [
            {
                "transaction": t["id"],
                "retailer_and_conflict": merchant(t["merchant_name_raw"], t["merchant_name_normalized"]),
                "channel": t["purchase_channel"],
                "provider": t["provider_key"],
            }
            for t in index(data["pages"]).values()
        ],
    )
    save(
        "summary",
        {
            **finances(data["details"]),
            "actions": Counter(d["action"] for d in diff),
            "snapshot": end,
            "range": [min(r["transaction_date"] for r in rows), max(r["transaction_date"] for r in rows)],
        },
    )


if __name__ == "__main__":
    run(Path(sys.argv[1]), sys.argv[2], date.fromisoformat(sys.argv[3]))
