"""Synthetic, rollback-only P2 acceptance exercise on disposable PostgreSQL."""

from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.application import ExpenseApplicationService
from app.config import Settings
from app.dashboard import DashboardRepository
from app.errors import ConflictError
from app.plugin_models import ItemPriceHistoryRequest, SearchKnownItemsRequest
from app.product_review import ProductReviewRepository
from app.receipt_learning import Choice, MemoryChange, change_memory, inspect_memory


class Counted:
    def __init__(self, conn: Any):
        self.conn = conn
        self.queries = 0

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.queries += 1
        return self.conn.execute(*args, **kwargs)


def exercise(admin: Any, runtime: Any, owner: UUID) -> dict[str, Any]:
    """Caller supplies fresh isolated owner and rollback boundary. No production connection setup."""
    ids = []
    for n, raw in enumerate(["SOY", "FM S/B", "FM S/B", "FM S/B", "FM S/B", "SOY", "UNKNOWN", "FM S/B"]):
        tx = admin.execute(
            """
            insert into transactions(user_id,transaction_type,source_type,ingestion_method,transaction_date,
                merchant_name_raw,currency,total_amount,subtotal_amount)
            values (%s,'expense','manual','manual',current_date,%s,'CAD',11,11) returning id
        """,
            # The SQL prefilter must agree with scope() across receipt punctuation.
            (owner, "Test Mart's" if n == 1 else "Test Mart\u2019s"),
        ).fetchone()["id"]
        ids.append(tx)
        proof = {
            f: {"source": "observed_receipt"}
            for f in ("brand", "product_type", "package_size", "package_count", "quantity")
        }
        admin.execute(
            """
            insert into transaction_items(user_id,transaction_id,raw_name,line_total_amount,taxonomy_node_id,
              product_type_key,brand,package_value,package_unit,field_provenance,quantity,
              normalized_unit,normalized_unit_price_amount)
            select %s,%s,%s,11,id,'milk','Farm',%s,'L',%s,1,'L',11
            from taxonomy_nodes where stable_key='food_dining.groceries.dairy_eggs.milk.cows_milk.fresh_milk'
        """,
            (owner, tx, raw, 2 if n == 4 else 1, Jsonb(proof)),
        )
    admin.commit()
    conn = Counted(runtime)
    settings = Settings.model_validate({"owner_user_id": owner})
    service = ExpenseApplicationService(conn, owner, settings)

    def read(n: int) -> Any:
        return service.get_expense(ids[n])

    def decide(n: int, choice: Choice | None = None) -> Any:
        snap = read(n)
        return service.confirm(
            ids[n], True, snap.transaction.updated_at, None, snap.product_review["token"], [choice] if choice else []
        )

    start = perf_counter()
    first = read(0)
    anchor = decide(0, Choice(item_id=first.transaction.items[0].id, new_product="Farm Milk", remember=True)).items[0]
    assert anchor.product_identity_key and anchor.raw_name == "SOY"
    fresh = read(1)
    assert fresh.product_review["lines"][0]["state"] == "unknown"
    item = fresh.transaction.items[0]
    choice = Choice(item_id=item.id, anchor_id=anchor.id, anchor_revision=anchor.evidence_revision, remember=True)
    saved = service.save_review(ids[1], fresh.transaction.updated_at, fresh.product_review["token"], [choice])
    assert saved.transaction.status == "draft" and read(2).product_review["lines"][0]["state"] == "unknown"
    service = ExpenseApplicationService(conn, owner, settings)
    resumed = read(1)
    assert resumed.product_review["answers"] == [choice.model_dump(mode="json")]
    for token in (None, resumed.product_review["token"]):
        try:
            service.confirm(ids[1], True, resumed.transaction.updated_at, None, token, [])
        except ConflictError as exc:
            assert "reviewed product answers" in str(exc)
        else:
            raise AssertionError("Payment approval silently discarded a saved product answer")
        assert read(1).transaction.status == "draft"
    try:
        service.confirm(ids[1], True, fresh.transaction.updated_at, None, fresh.product_review["token"], [choice])
    except ConflictError:
        pass
    else:
        raise AssertionError("stale confirmation succeeded")
    chosen = decide(1, choice)
    retry = service.confirm(
        ids[1], True, resumed.transaction.updated_at, None, resumed.product_review["token"], [choice]
    )
    assert retry.id == chosen.id and read(1).transaction.items[0].product_identity_key == anchor.product_identity_key
    try:
        service.confirm(ids[1], True, resumed.transaction.updated_at, None, resumed.product_review["token"], [])
    except ConflictError:
        pass
    else:
        raise AssertionError("conflicting confirmation succeeded")
    dashboard = DashboardRepository(conn, owner)
    known = dashboard.search_known_items(SearchKnownItemsRequest(query="Farm Milk"))
    assert any(x.product_identity_key == anchor.product_identity_key for x in known.items)
    count = conn.queries
    assert read(2).product_review["clean"]
    read_queries = conn.queries - count
    inferred = decide(2).items[0]
    assert inferred.product_identity_key == anchor.product_identity_key
    assert inferred.field_provenance.identity.source == "historical_inference"
    history = dashboard.get_item_price_history(
        ItemPriceHistoryRequest(identity_key=f"product:{anchor.product_identity_key}", currency="CAD")
    )
    ids_seen = {str(p.transaction_item_id) for series in history.series for p in series.points}
    assert str(item.id) in ids_seen and str(inferred.id) not in ids_seen, ids_seen
    event = inspect_memory(conn, owner, chosen)["events"][0]
    forgotten = MemoryChange(operation_id=uuid4(), event_id=event["id"], decision="forget")
    change_memory(conn, owner, forgotten)
    assert not read(3).product_review["clean"]
    queue = ProductReviewRepository(conn, owner).queue()
    assert any(r["id"] == inferred.id and "store_match_needs_review" in r["reasons"] for r in queue)
    change_memory(conn, owner, MemoryChange(operation_id=uuid4(), event_id=forgotten.operation_id, decision="restore"))
    assert read(3).product_review["clean"]
    service.confirm(ids[4], True, read(4).transaction.updated_at)
    assert not read(4).transaction.items[0].product_identity_key
    rejected = decide(3, Choice(item_id=read(3).transaction.items[0].id, reject=True))
    assert rejected.items[0].product_identity_key is None and read(7).product_review["clean"]
    once = decide(
        6,
        Choice(item_id=read(6).transaction.items[0].id, anchor_id=anchor.id, anchor_revision=anchor.evidence_revision),
    )
    assert once.items[0].product_identity_key == anchor.product_identity_key
    assert all(read(n).transaction.total_amount == 11 for n in range(len(ids)))
    return {
        "price_history_points": len(ids_seen),
        "known_item_groups": len(known.items),
        "transactions": len(ids),
        "strong_correct": 1,
        "strong_incorrect": 0,
        "preview_queries": read_queries,
        "total_runtime_queries": conn.queries,
        "seconds": perf_counter() - start,
        "stale_rejected": True,
        "conflicting_retry_rejected": True,
        "restored": True,
        "history_reloaded": True,
    }
