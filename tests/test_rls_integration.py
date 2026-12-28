import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.analytics import AnalyticsRepository
from app.errors import NotFoundError
from app.models import (
    AdjustmentType,
    AnalyticsQueryRequest,
    TransactionAdjustmentCreate,
    TransactionListFilters,
)
from app.receipt_files import ReceiptRepository
from app.repositories import TransactionRepository

TEST_ADMIN_DATABASE_URL = os.getenv("TEST_ADMIN_DATABASE_URL")
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_ADMIN_DATABASE_URL or not TEST_DATABASE_URL,
    reason="Set TEST_ADMIN_DATABASE_URL and TEST_DATABASE_URL to run database/RLS integration tests.",
)

USER_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
USER_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


@pytest.fixture
def admin_conn() -> Iterator[Any]:
    assert TEST_ADMIN_DATABASE_URL is not None
    with psycopg.connect(TEST_ADMIN_DATABASE_URL, row_factory=dict_row) as connection:
        yield connection


@pytest.fixture
def runtime_conn() -> Iterator[Any]:
    assert TEST_DATABASE_URL is not None
    with psycopg.connect(TEST_DATABASE_URL, row_factory=dict_row) as connection:
        yield connection


@pytest.fixture
def seeded_transactions(admin_conn: Any) -> Iterator[tuple[UUID, UUID]]:
    cleanup_test_data(admin_conn)
    seed_auth_user(admin_conn, USER_A, "a@example.test")
    seed_auth_user(admin_conn, USER_B, "b@example.test")
    tx_a = seed_transaction(admin_conn, USER_A, "11.00")
    tx_b = seed_transaction(admin_conn, USER_B, "22.00")
    admin_conn.commit()
    yield tx_a, tx_b
    cleanup_test_data(admin_conn)
    admin_conn.commit()


def cleanup_test_data(conn: Any) -> None:
    user_ids = [USER_A, USER_B]
    conn.execute("delete from audit_events where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from user_corrections where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from validation_issues where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from user_product_aliases where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from transaction_adjustments where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from transaction_item_themes where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from transaction_items where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from receipt_files where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from receipts where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from transactions where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from oauth_refresh_tokens where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from personal_access_tokens where user_id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from profiles where id = any(%(user_ids)s)", {"user_ids": user_ids})
    conn.execute("delete from auth.users where id = any(%(user_ids)s)", {"user_ids": user_ids})


def seed_auth_user(conn: Any, user_id: UUID, email: str) -> None:
    conn.execute(
        """
        insert into auth.users (id, aud, role, email, created_at, updated_at)
        values (%(id)s, 'authenticated', 'authenticated', %(email)s, now(), now())
        on conflict (id) do nothing
        """,
        {"id": user_id, "email": email},
    )
    conn.execute(
        """
        insert into profiles (id, display_name, default_currency)
        values (%(id)s, %(display_name)s, 'CAD')
        on conflict (id) do nothing
        """,
        {"id": user_id, "display_name": email},
    )


def seed_transaction(conn: Any, user_id: UUID, total: str) -> UUID:
    row = conn.execute(
        """
        insert into transactions (
            user_id, transaction_type, source_type, ingestion_method, transaction_date, currency, total_amount
        )
        values (%(user_id)s, 'expense', 'manual', 'manual', current_date, 'CAD', %(total)s)
        returning id
        """,
        {"user_id": user_id, "total": total},
    ).fetchone()
    return cast(UUID, cast(dict[str, Any], row)["id"])


def set_local_user(conn: Any, user_id: UUID) -> None:
    conn.execute(
        "select set_config('app.current_user_id', %(user_id)s, true)",
        {"user_id": str(user_id)},
    )


def test_user_a_can_access_user_a_data(
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    tx_a, _ = seeded_transactions
    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        rows = runtime_conn.execute(
            "select id from transactions where id = %(id)s",
            {"id": tx_a},
        ).fetchall()

    assert [row["id"] for row in rows] == [tx_a]


def test_user_a_cannot_access_user_b_data(
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    _, tx_b = seeded_transactions
    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        rows = runtime_conn.execute(
            "select id from transactions where id = %(id)s",
            {"id": tx_b},
        ).fetchall()

    assert rows == []


def test_user_can_permanently_delete_only_an_owned_receipt_transaction(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    tx_a, tx_b = seeded_transactions
    receipt_id = admin_conn.execute(
        "insert into receipts (user_id, transaction_id) values (%(user_id)s, %(tx_id)s) returning id",
        {"user_id": USER_A, "tx_id": tx_a},
    ).fetchone()["id"]
    admin_conn.execute(
        """
        insert into receipt_files (
            user_id, receipt_id, object_key, original_filename, mime_type
        )
        values (%(user_id)s, %(receipt_id)s, %(object_key)s, 'delete-test.png', 'image/png')
        """,
        {
            "user_id": USER_A,
            "receipt_id": receipt_id,
            "object_key": f"users/{USER_A}/receipts/{receipt_id}/delete-test.png",
        },
    )
    admin_conn.commit()

    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        repository = ReceiptRepository(runtime_conn, USER_A)
        with pytest.raises(NotFoundError, match="Transaction not found"):
            repository.delete_transaction(tx_b)
        repository.delete_transaction(tx_a)
        transaction_count = runtime_conn.execute(
            "select count(*) as count from transactions where id = %(id)s",
            {"id": tx_a},
        ).fetchone()["count"]
        receipt_count = runtime_conn.execute(
            "select count(*) as count from receipts where id = %(id)s",
            {"id": receipt_id},
        ).fetchone()["count"]

    assert transaction_count == 0
    assert receipt_count == 0


def test_transaction_listing_returns_only_current_user_data(
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    tx_a, _ = seeded_transactions
    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        result = TransactionRepository(runtime_conn, USER_A).list_transactions(
            TransactionListFilters(limit=10)
        )

    assert [transaction.id for transaction in result.transactions] == [tx_a]
    assert result.total == 1


def test_confirmed_adjustment_removal_creates_correction_and_audit_records(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    tx_a, _ = seeded_transactions
    admin_conn.execute(
        "update transactions set status = 'confirmed', confirmed_at = now() where id = %(id)s",
        {"id": tx_a},
    )
    admin_conn.commit()

    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        repository = TransactionRepository(runtime_conn, USER_A)
        adjustment = repository.add_adjustment(
            tx_a,
            TransactionAdjustmentCreate(
                type=AdjustmentType.DISCOUNT,
                amount=Decimal("0.58"),
                description="Duplicate promotion detail",
                correction_reason="Add receipt promotion detail",
            ),
        )
        repository.delete_adjustment(
            tx_a,
            adjustment.id,
            correction_reason="Remove duplicate promotion detail",
        )
        adjustment_count = runtime_conn.execute(
            "select count(*) as count from transaction_adjustments where transaction_id = %(id)s",
            {"id": tx_a},
        ).fetchone()["count"]
        correction_count = runtime_conn.execute(
            "select count(*) as count from user_corrections where transaction_id = %(id)s",
            {"id": tx_a},
        ).fetchone()["count"]
        audit_count = runtime_conn.execute(
            """
            select count(*) as count
            from audit_events
            where entity_type = 'transaction_adjustment'
              and entity_id = %(id)s
              and action in ('created', 'deleted')
            """,
            {"id": adjustment.id},
        ).fetchone()["count"]

    assert adjustment_count == 0
    assert correction_count == 2
    assert audit_count == 2


def test_analytics_excludes_drafts_and_other_users(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    tx_a, tx_b = seeded_transactions
    admin_conn.execute(
        "update transactions set status = 'confirmed', confirmed_at = now() where id = any(%(ids)s)",
        {"ids": [tx_a, tx_b]},
    )
    seed_transaction(admin_conn, USER_A, "99.00")
    admin_conn.commit()

    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        result = AnalyticsRepository(runtime_conn, USER_A).query(
            AnalyticsQueryRequest(metrics=["total_spend", "purchase_count"])
        )

    assert result.rows[0].metrics["total_spend"] == 11
    assert result.rows[0].metrics["purchase_count"] == 1


def test_expense_approval_never_teaches_aliases(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    tx_a, _ = seeded_transactions
    category_id = admin_conn.execute(
        "select id from categories where slug = 'grocery.food.dairy_eggs_alternatives.milk'",
    ).fetchone()["id"]
    taxonomy_node_id = admin_conn.execute(
        "select id from taxonomy_nodes where stable_key = "
        "'food_dining.groceries.dairy_eggs.milk.cows_milk.fresh_milk'"
    ).fetchone()["id"]
    admin_conn.execute(
        """
        insert into transaction_items (
            user_id, transaction_id, raw_name, category_id, taxonomy_node_id, line_total_amount
        )
        values (%(user_id)s, %(transaction_id)s, 'TEST MILK', %(category_id)s,
                %(taxonomy_node_id)s, 11.00)
        """,
        {"user_id": USER_A, "transaction_id": tx_a, "category_id": category_id,
         "taxonomy_node_id": taxonomy_node_id},
    )
    admin_conn.commit()

    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        before = runtime_conn.execute(
            "select count(*) as count from user_product_aliases where user_id = %(user_id)s",
            {"user_id": USER_A},
        ).fetchone()["count"]
        repo = TransactionRepository(runtime_conn, USER_A)
        repo.confirm_transaction(tx_a)
        repo.confirm_transaction(tx_a)
        after = runtime_conn.execute(
            """
            select confirmed_count
            from user_product_aliases
            where user_id = %(user_id)s and raw_name_normalized = 'test milk'
            """,
            {"user_id": USER_A},
        ).fetchone()

    assert before == 0
    assert after is None


def test_pooled_connections_do_not_retain_current_user_id() -> None:
    assert TEST_DATABASE_URL is not None
    with ConnectionPool(
        TEST_DATABASE_URL,
        min_size=1,
        max_size=1,
        kwargs={"row_factory": dict_row},
    ) as pool:
        with pool.connection() as conn, conn.transaction():
            set_local_user(conn, USER_A)
            current_row = conn.execute("select app.current_user_id() as user_id").fetchone()
            current = cast(dict[str, Any], current_row)["user_id"]
            assert current == USER_A

        with pool.connection() as conn, conn.transaction():
            current_row = conn.execute("select app.current_user_id() as user_id").fetchone()
            current = cast(dict[str, Any], current_row)["user_id"]
            assert current is None


def test_runtime_role_has_no_bypassrls(runtime_conn: Any) -> None:
    row = runtime_conn.execute(
        "select rolbypassrls from pg_roles where rolname = current_user"
    ).fetchone()

    assert row["rolbypassrls"] is False


def test_runtime_role_cannot_directly_read_personal_access_tokens(runtime_conn: Any) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        runtime_conn.execute("select id from personal_access_tokens limit 1").fetchall()


def test_revoked_pat_cannot_authenticate(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    del seeded_transactions
    token_hash = "a" * 64
    token_id = admin_conn.execute(
        """
        insert into personal_access_tokens (user_id, token_hash, name, scopes)
        values (%(user_id)s, %(token_hash)s, 'integration test', array['taxonomy:read'])
        returning id
        """,
        {"user_id": USER_A, "token_hash": token_hash},
    ).fetchone()["id"]
    admin_conn.commit()

    before = runtime_conn.execute(
        "select user_id from app.authenticate_pat(%(token_hash)s)",
        {"token_hash": token_hash},
    ).fetchone()
    assert before["user_id"] == USER_A
    runtime_conn.commit()

    admin_conn.execute(
        "update personal_access_tokens set revoked_at = now() where id = %(token_id)s",
        {"token_id": token_id},
    )
    admin_conn.commit()
    after = runtime_conn.execute(
        "select user_id from app.authenticate_pat(%(token_hash)s)",
        {"token_hash": token_hash},
    ).fetchone()

    assert after is None


def test_runtime_role_cannot_directly_read_oauth_refresh_tokens(runtime_conn: Any) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        runtime_conn.execute("select id from oauth_refresh_tokens limit 1").fetchall()


def test_runtime_role_can_insert_own_oauth_refresh_token_but_not_for_another_user(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    del seeded_transactions
    pat_id = admin_conn.execute(
        """
        insert into personal_access_tokens (user_id, token_hash, name, scopes)
        values (%(user_id)s, repeat('b', 64), 'integration test oauth pat', array['taxonomy:read'])
        returning id
        """,
        {"user_id": USER_A},
    ).fetchone()["id"]
    admin_conn.commit()

    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        runtime_conn.execute(
            """
            insert into oauth_refresh_tokens (user_id, token_hash, pat_token_id, expires_at)
            values (%(user_id)s, repeat('c', 64), %(pat_id)s, now() + interval '1 day')
            """,
            {"user_id": USER_A, "pat_id": pat_id},
        )

    with pytest.raises(psycopg.errors.InsufficientPrivilege), runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        runtime_conn.execute(
            """
            insert into oauth_refresh_tokens (user_id, token_hash, pat_token_id, expires_at)
            values (%(user_id)s, repeat('d', 64), %(pat_id)s, now() + interval '1 day')
            """,
            {"user_id": USER_B, "pat_id": pat_id},
        )


def test_revoked_oauth_refresh_token_cannot_authenticate(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    del seeded_transactions
    pat_id = admin_conn.execute(
        """
        insert into personal_access_tokens (user_id, token_hash, name, scopes)
        values (%(user_id)s, repeat('e', 64), 'integration test oauth pat', array['taxonomy:read'])
        returning id
        """,
        {"user_id": USER_A},
    ).fetchone()["id"]
    refresh_token_hash = "f" * 64
    refresh_id = admin_conn.execute(
        """
        insert into oauth_refresh_tokens (user_id, token_hash, pat_token_id, expires_at)
        values (%(user_id)s, %(token_hash)s, %(pat_id)s, now() + interval '1 day')
        returning id
        """,
        {"user_id": USER_A, "token_hash": refresh_token_hash, "pat_id": pat_id},
    ).fetchone()["id"]
    admin_conn.commit()

    before = runtime_conn.execute(
        "select user_id from app.authenticate_oauth_refresh_token(%(token_hash)s)",
        {"token_hash": refresh_token_hash},
    ).fetchone()
    assert before["user_id"] == USER_A
    runtime_conn.commit()

    admin_conn.execute(
        "update oauth_refresh_tokens set revoked_at = now() where id = %(id)s",
        {"id": refresh_id},
    )
    admin_conn.commit()
    after = runtime_conn.execute(
        "select user_id from app.authenticate_oauth_refresh_token(%(token_hash)s)",
        {"token_hash": refresh_token_hash},
    ).fetchone()

    assert after is None


def test_receipt_file_rls_hides_other_users_files(
    admin_conn: Any,
    runtime_conn: Any,
    seeded_transactions: tuple[UUID, UUID],
) -> None:
    tx_a, tx_b = seeded_transactions
    receipt_a = admin_conn.execute(
        "insert into receipts (user_id, transaction_id) values (%(user_id)s, %(tx_id)s) returning id",
        {"user_id": USER_A, "tx_id": tx_a},
    ).fetchone()["id"]
    receipt_b = admin_conn.execute(
        "insert into receipts (user_id, transaction_id) values (%(user_id)s, %(tx_id)s) returning id",
        {"user_id": USER_B, "tx_id": tx_b},
    ).fetchone()["id"]
    file_a = admin_conn.execute(
        """
        insert into receipt_files (
            user_id, receipt_id, object_key, original_filename, mime_type
        )
        values (%(user_id)s, %(receipt_id)s, %(object_key)s, 'a.png', 'image/png')
        returning id
        """,
        {
            "user_id": USER_A,
            "receipt_id": receipt_a,
            "object_key": f"users/{USER_A}/receipts/{receipt_a}/a.png",
        },
    ).fetchone()["id"]
    file_b = admin_conn.execute(
        """
        insert into receipt_files (
            user_id, receipt_id, object_key, original_filename, mime_type
        )
        values (%(user_id)s, %(receipt_id)s, %(object_key)s, 'b.png', 'image/png')
        returning id
        """,
        {
            "user_id": USER_B,
            "receipt_id": receipt_b,
            "object_key": f"users/{USER_B}/receipts/{receipt_b}/b.png",
        },
    ).fetchone()["id"]
    admin_conn.commit()

    with runtime_conn.transaction():
        set_local_user(runtime_conn, USER_A)
        rows = runtime_conn.execute(
            "select id from receipt_files where id = any(%(ids)s) order by id",
            {"ids": [file_a, file_b]},
        ).fetchall()

    assert [row["id"] for row in rows] == [file_a]


def test_specific_product_backfill_uses_receipt_evidence_and_preserves_reviews(
    admin_conn: Any, seeded_transactions: tuple[UUID, UUID]
) -> None:
    """Execute the real migration with ambiguous and previously reviewed records."""
    tx_a, _ = seeded_transactions
    prefix = "food_dining.groceries."
    yogurt = "dairy_eggs.yogurt_fermented.yogurt"
    fruit = "produce.fruit.tropical.tropical_other"
    cases = [
        ("Kiwi", None, fruit, "model", "suggested", "produce.fruit.tropical.kiwis"),
        ("Greek plain yogurt", None, yogurt, "model", "suggested",
         "dairy_eggs.yogurt_fermented.greek_yogurt.plain"),
        ("Regular vanilla yogurt", None, yogurt, "model", "suggested",
         "dairy_eggs.yogurt_fermented.regular_yogurt.flavoured"),
        ("Dahi", None, yogurt, "model", "suggested", "dairy_eggs.yogurt_fermented.dahi"),
        ("Yogurt", "Greek plain yogurt", yogurt, "model", "suggested", yogurt),
        (None, "Greek plain yogurt", yogurt, "model", "suggested", yogurt),
        ("Greek plain yogurt", None, yogurt, "user", "suggested", yogurt),
        ("Greek plain yogurt", None, yogurt, "model", "reviewed", yogurt),
        ("Greek plain yogurt", None, yogurt, "model", "needs_review", yogurt),
        ("Greek dahi plain", None, yogurt, "model", "suggested", yogurt),
        ("Greek plain vanilla", None, yogurt, "model", "suggested", yogurt),
        ("Kiwi lychee", None, fruit, "model", "suggested", fruit),
        ("Kiwi juice", None, fruit, "model", "suggested", fruit),
    ]
    expected = {}
    for raw, interpreted, old, source, status, target in cases:
        row = admin_conn.execute(
            """insert into transaction_items
            (user_id, transaction_id, raw_name, interpreted_name, taxonomy_node_id,
             classification_source, classification_review_status, quantity, line_total_amount)
            select %s, %s, %s, %s, id, %s, %s, 2, 7.50 from taxonomy_nodes
            where stable_key = %s returning id""",
            (USER_A, tx_a, raw, interpreted, source, status, prefix + old),
        ).fetchone()
        expected[row["id"]] = (prefix + target, Decimal("2"), Decimal("7.50"))
    admin_conn.commit()
    migration = Path(__file__).resolve().parents[1] / "supabase/migrations/0031_backfill_specific_fruit_and_yogurt.sql"
    for _ in range(2):
        admin_conn.execute(migration.read_text(encoding="utf-8"))
        rows = admin_conn.execute(
            """select item.id, node.stable_key, item.quantity, item.line_total_amount
            from transaction_items item join taxonomy_nodes node on node.id = item.taxonomy_node_id
            where item.transaction_id = %s""", (tx_a,),
        ).fetchall()
        assert {r["id"]: (r["stable_key"], r["quantity"], r["line_total_amount"]) for r in rows} == expected
        admin_conn.commit()


def test_store_decisions_are_owner_bound_and_reversible(
    admin_conn: Any, runtime_conn: Any, seeded_transactions: tuple[UUID, UUID],
) -> None:
    from uuid import uuid4

    from app.receipt_learning import MemoryChange, change_memory

    tx_a, tx_b = seeded_transactions
    items = []
    for owner, tx in ((USER_A, tx_a), (USER_B, tx_b)):
        items.append(admin_conn.execute("""
            insert into transaction_items(user_id,transaction_id,raw_name,line_total_amount,taxonomy_node_id)
            select %s,%s,'SKU',11,id from taxonomy_nodes where stable_key='unclassified.needs_review'
            returning id
        """, (owner, tx)).fetchone()["id"])
    admin_conn.commit()
    with runtime_conn.transaction(force_rollback=True):
        set_local_user(runtime_conn, USER_A)
        sql = """
            insert into receipt_choices(user_id,item_id,evidence_revision,anchor_id,anchor_revision,
                scope,raw_name,lookup_key,target,decision,preview)
            values (%s,%s,1,%s,1,'[]','SKU','sku','test','remember','test') returning id
        """
        with pytest.raises(psycopg.errors.InsufficientPrivilege), runtime_conn.transaction():
            runtime_conn.execute(sql, (USER_A, items[0], items[1]))
        event = runtime_conn.execute(sql, (USER_A, items[0], items[0])).fetchone()["id"]
        undo = MemoryChange(operation_id=uuid4(), event_id=event, decision="forget")
        assert not change_memory(runtime_conn, USER_A, undo)
        assert change_memory(runtime_conn, USER_A, undo)
        restore = MemoryChange(operation_id=uuid4(), event_id=undo.operation_id, decision="restore")
        assert not change_memory(runtime_conn, USER_A, restore)
        assert runtime_conn.execute("select count(*) n from receipt_choices").fetchone()["n"] == 3
        set_local_user(runtime_conn, USER_B)
        assert not runtime_conn.execute("select * from receipt_choices").fetchall()
        assert not runtime_conn.execute(
            "select has_table_privilege('expense_tracker_reader','receipt_choices','select') allowed"
        ).fetchone()["allowed"]


def test_repeat_requires_separate_remember(
    admin_conn: Any, runtime_conn: Any, seeded_transactions: tuple[UUID, UUID],
) -> None:
    from app.receipt_learning import Choice, preview, record

    source, _ = seeded_transactions
    second = seed_transaction(admin_conn, USER_A, "11.00")
    third = seed_transaction(admin_conn, USER_A, "11.00")
    for tx in (source, second, third):
        admin_conn.execute("update transactions set merchant_name_raw='Test Mart' where id=%s", (tx,))
        admin_conn.execute("""
            insert into transaction_items(user_id,transaction_id,raw_name,line_total_amount,taxonomy_node_id,
              product_identity_key,product_type_key,brand,package_value,package_unit,field_provenance)
            select %s,%s,'TEST MILK',11,id,%s,'milk','Farm',1,'L',%s::jsonb
            from taxonomy_nodes where stable_key='food_dining.groceries.dairy_eggs.milk.cows_milk.fresh_milk'
        """, (USER_A, tx, 'farm-milk' if tx == source else None,
              '{"identity":{"source":"user_confirmed"},"package_size":{"source":"observed_receipt"}}'
              if tx == source else '{"package_size":{"source":"observed_receipt"}}'))
    admin_conn.commit()
    for remember in (False, True):
        with runtime_conn.transaction(force_rollback=True):
            set_local_user(runtime_conn, USER_A)
            repository = TransactionRepository(runtime_conn, USER_A)
            anchor = repository.confirm_transaction(source).items[0]
            draft = repository.get_transaction(second)
            review = preview(runtime_conn, USER_A, draft)
            assert review["lines"][0]["state"] == "suggested"
            assert preview(runtime_conn, USER_A, draft, lock=True)["token"] == review["token"]
            confirmed = repository.confirm_transaction(second)
            record(runtime_conn, USER_A, confirmed, review, [
                Choice(item_id=draft.items[0].id, anchor_id=anchor.id, remember=remember)
            ])
            repeat = preview(runtime_conn, USER_A, repository.get_transaction(third))
            assert repeat["clean"] == remember, repeat
            assert repository.get_transaction(second).items[0].product_identity_key is None


def test_receipt_storage_controls(
    admin_conn: Any, runtime_conn: Any, seeded_transactions: tuple[UUID, UUID],
) -> None:
    from scripts.receipt_controls import exercise

    with runtime_conn.transaction(force_rollback=True):
        set_local_user(runtime_conn, USER_A)
        report = exercise(admin_conn, runtime_conn, USER_A)
        assert report["strong_correct"] and not report["strong_incorrect"]
        print(report)
        set_local_user(runtime_conn, USER_B)
        assert not runtime_conn.execute("select * from receipt_review_progress").fetchall()
