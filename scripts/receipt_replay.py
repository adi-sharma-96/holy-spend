"""Offline replay. Input is a private, twice-checked export, never production credentials."""

import json
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from time import perf_counter
from typing import Any

from app.receipt_learning import identifier, identity, key, resolve, scope, target
from scripts.catalogue_audit import finances, index, verify
from scripts.catalogue_parity import server_comparison
from scripts.catalogue_replay import observations, replay


def run(folder: Path, end: date) -> None:
    def save(name: str, value: Any) -> None:
        (folder / f"{name}.json").write_text(json.dumps(value, default=str, indent=2), encoding="utf8")

    data = json.loads((folder / "inventory.json").read_text(encoding="utf8"))
    closing = json.loads((folder / "closing.json").read_text(encoding="utf8"))
    verify(data, closing)
    details = data["details"]
    rows = observations(details, "00000000-0000-0000-0000-000000000001")
    before = replay(rows, end)
    baseline = folder / "p1.json"
    if not baseline.exists():
        raise ValueError("Supply an independent frozen P1 baseline for the same export and window")
    if before != json.loads(baseline.read_text(encoding="utf8")):
        raise ValueError("P1 baseline changed")
    save("before", before)
    history: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    aliases: dict[tuple[str, ...], set[str]] = defaultdict(set)
    results = []
    elapsed = 0.0
    available = 0
    opportunities = Counter()
    calls = 0
    for entry in sorted(details, key=lambda e: e["transaction"]["transaction_date"]):
        t = entry["transaction"]
        store = tuple(scope(t))
        prior = [a for a in history[store] if a["available"] < t["transaction_date"]] if store[0] else []
        available += bool(prior)
        for i in t["items"]:
            masked = {"id": i["id"], "raw_name": i["raw_name"]}
            if i["evidence_revision"] == 1:
                for field, columns in {
                    "brand": ("brand",),
                    "package_size": ("package_value", "package_unit"),
                    "measured_value": ("measured_value", "measured_unit"),
                    "product_type": ("product_type_key",),
                    "quantity": ("quantity", "unit"),
                    "package_count": ("quantity", "unit"),
                }.items():
                    proof = i["field_provenance"].get(field, {})
                    if proof.get("source") == "observed_receipt":
                        masked.update({column: i[column] for column in columns})
                        masked.setdefault("field_provenance", {})[field] = proof
                if identity(i).get("source") == "observed_receipt" and identifier(i):
                    masked.setdefault("field_provenance", {})["identity"] = {
                        "source": "observed_receipt",
                        "source_ref": identifier(i),
                    }
                opportunities["observed_fields"] += len(masked.get("field_provenance", {}))
            else:
                opportunities["timing_unavailable"] += 1
            opportunities["lines_with_prior_history"] += bool(prior)
            calls += 1
            start = perf_counter()
            line = resolve(masked, prior)
            elapsed += perf_counter() - start
            opportunities["lines_with_options"] += bool(line["options"])
            opportunities["candidates_offered"] += len(line["options"])
            results.append(
                {
                    **line,
                    "transaction": t["id"],
                    "revision": i["evidence_revision"],
                    "scope": store,
                    "amount": i["line_total_amount"],
                    "currency": t["currency"],
                    "transaction_revision": t.get("updated_at"),
                    "prior_candidates": len(prior),
                    "before": i["product_identity_key"],
                    "after": i["product_identity_key"],
                    "action": "no change",
                }
            )
            if i["product_identity_key"] or i["variant_id"]:
                aliases[(*store, key(i["raw_name"]))].add(target(i))
                if (
                    identity(i).get("source") == "user_confirmed"
                    and not str(identity(i).get("source_ref") or "").startswith("choice:")
                    and t["status"] == "confirmed"
                    and t["transaction_type"] == "expense"
                    and t.get("updated_at")
                    and t.get("confirmed_at")
                ):
                    history[store].append({**i, "available": max(t["updated_at"], t["confirmed_at"])[:10]})
    # The read-only catalogue is compared with the independent P1 artifact.
    # Never count a second execution on the same rows as a learning experiment.
    after = before
    save("before", json.loads(baseline.read_text(encoding="utf8")))
    save("after", after)
    check = server_comparison(data, json.loads((folder / "history.json").read_text(encoding="utf8")), rows, after, end)
    save("membership", check)
    membership = {item: c["server"] for c in check["checks"] if c["verified"] for item in c["items"]}
    questions: dict[str, list[Any]] = defaultdict(list)
    for result in results:
        result["verified_cad_series"] = membership.get(result["item_id"])
        result["before_candidate"] = before["series_candidates"].get(result["item_id"])
        result["after_candidate"] = after["series_candidates"].get(result["item_id"])
        if result["state"] != "strong":
            questions[result["transaction"]].append(
                {
                    "item": result["item_id"],
                    "raw": result["raw"],
                    "question": result["reason"],
                    "choices": [o["label"] for o in result["options"]] + ["Other", "Unknown"],
                }
            )
    save("lines", results)
    collisions = [{"scope": k, "targets": sorted(v)} for k, v in aliases.items() if len(v) > 1]
    save("collisions", collisions)
    save("seed", [])
    save("questions", questions)
    save("financial", finances(details))
    save(
        "summary",
        {
            "end": end,
            "transactions": len(index(data["pages"])),
            "items": len(rows),
            "states": Counter(lin["state"] for lin in results),
            "seconds": elapsed,
            "resolver_calls": calls,
            "opportunities": opportunities,
            "frozen_parity": "verified against independent P1 and live membership",
            "historical_rules": "unavailable; no fabricated remember events",
            "synthetic_controls": "run tests/test_rls_integration.py::test_receipt_storage_controls separately",
            "consolidated_question_sets": len(questions),
            "collisions": len(collisions),
            "reviewed_truth": 0,
            "strong_correct": None,
            "strong_incorrect": None,
            "limits": "Raw and initial observed fields only. No historical consent or independent truth. No seeds.",
            "receipts_with_prior_candidates": available,
            "receipts_with_questions": len(questions),
            "mean_questions_per_receipt": sum(map(len, questions.values())) / len(details) if details else 0,
            "membership": {k: v for k, v in check.items() if k != "checks"},
            "empty_marker_missing": sum(
                i.get("stored_evidence_empty") is None for d in details for i in d["transaction"]["items"]
            ),
            "basket": {k: v for k, v in data["basket"].items() if k != "products"},
        },
    )


if __name__ == "__main__":
    run(Path(sys.argv[1]), date.fromisoformat(sys.argv[2]))
