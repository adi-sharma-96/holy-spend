"""WS4 acceptance fixtures on disposable PostgreSQL with production-shaped grants."""

import asyncio
import html
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout
from test_receipt_workflows_integration import MemoryStorage, draft, receipt

import app.db as db
import app.hosted_tracker as hosted
import app.main as main
import app.mcp_server as mcp
from app.config import Settings, get_settings
from app.dashboard import DashboardRepository
from app.errors import ConflictError
from app.models import TransactionItemUpdate
from app.nutrition_repository import NutritionRepository
from app.object_storage import NoOpUploadRateLimiter
from app.plugin_models import (
    CoverageInput,
    ExpenseDashboardRequest,
    NutritionResultInput,
    NutritionSummaryRequest,
    PersonalBasketRequest,
    ProteinLabel,
    SpendingReviewInput,
)
from app.receipt_downloads import RemoteReceiptDownloader
from app.repositories import TransactionRepository
from app.security import generate_pat, hash_pat
from app.spending import SpendingRepository

ADMIN_URL = os.getenv("TEST_ADMIN_DATABASE_URL")
RUNTIME_URL = os.getenv("TEST_DATABASE_URL")
READER_URL = os.getenv("TEST_TRACKER_READER_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not (ADMIN_URL and RUNTIME_URL and READER_URL), reason="Requires disposable WS4 PostgreSQL roles",
)
TODAY = date(2026, 7, 12)
ORIGIN = "https://tracker.example.test"
LEAF = "food_dining.groceries.produce.fruit.apples_pears.apples"


@dataclass(frozen=True)
class Ledger:
    owner: UUID
    other: UUID
    ordinary: UUID
    apple: UUID
    other_transaction: UUID


def transaction(
    conn: Any, owner: UUID, day: date, amount: int, *,
    kind: str = "expense", currency: str = "CAD", status: str = "confirmed",
    merchant: str = "Synthetic market",
) -> UUID:
    row = conn.execute(
        """insert into transactions
           (user_id, transaction_type, source_type, ingestion_method, transaction_date, currency,
            total_amount, status, confirmed_at, merchant_name_raw)
           values (%s, %s, 'manual', 'manual', %s, %s, %s, %s, now(), %s) returning id""",
        (owner, kind, day, currency, amount, status, merchant),
    ).fetchone()
    return cast(UUID, row["id"])


def item(conn: Any, owner: UUID, tx: UUID, amount: int) -> UUID:
    row = conn.execute(
        """insert into transaction_items
           (user_id, transaction_id, raw_name, normalized_name, taxonomy_node_id,
            measured_value, measured_unit, line_total_amount, product_identity_key, field_provenance)
           select %s, %s, 'Synthetic apple', 'Synthetic apple', id, 500, 'g', %s, 'synthetic.apple',
               '{"identity":{"source":"user_confirmed"},"measured_value":{"source":"observed_receipt"}}'::jsonb
           from taxonomy_nodes where stable_key = %s returning id""",
        (owner, tx, amount, LEAF),
    ).fetchone()
    return cast(UUID, row["id"])


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> Iterator[Ledger]:
    assert ADMIN_URL and RUNTIME_URL
    owner, other = uuid4(), uuid4()
    with psycopg.connect(ADMIN_URL, row_factory=dict_row) as admin:
        for principal in (owner, other):
            admin.execute(
                "insert into auth.users (id, email) values (%s, %s)", (principal, f"{principal}@example.test"),
            )
            admin.execute("insert into profiles (id, default_currency) values (%s, 'CAD')", (principal,))
        ordinary = transaction(admin, owner, TODAY, 6)
        apple = item(admin, owner, ordinary, 6)
        other_transaction = transaction(admin, other, TODAY, 9999, merchant="Separate owner")
    with ConnectionPool(conninfo=RUNTIME_URL, kwargs={"row_factory": dict_row}, min_size=1, max_size=6) as pool:
        monkeypatch.setattr(db, "get_pool", lambda: pool)
        monkeypatch.setattr(hosted, "local_today", lambda _settings: TODAY)
        monkeypatch.setattr(mcp, "local_today", lambda _settings: TODAY)
        with db.user_transaction(owner) as conn:
            nutrition = NutritionRepository(conn, owner)
            lookup = nutrition.get_queue(10).items[0]
            nutrition.save_result(NutritionResultInput(
                item_id=lookup.id, matched=True, product_name="Synthetic apple",
                source="synthetic label", source_ref="synthetic:fixture", protein_label=ProteinLabel(
                    basis="per_100g", protein_g=Decimal(20), product_identity_key="synthetic.apple",
                ),
            ))
        try:
            yield Ledger(owner, other, ordinary, apple, other_transaction)
        finally:
            with psycopg.connect(ADMIN_URL) as admin:
                admin.execute("delete from auth.users where id in (%s, %s)", (owner, other))


def test_spending_windows_wallet_exclusions_and_audited_classifications(ledger: Ledger) -> None:
    owner = ledger.owner
    with db.user_transaction(owner) as conn:
        ordinary = ledger.ordinary
        prior = transaction(conn, owner, date(2026, 6, 11), 2)
        exceptional = transaction(conn, owner, TODAY, 1000)
        refund = transaction(conn, owner, TODAY, 2, kind="refund")
        transaction(conn, owner, TODAY, 8, currency="USD")
        transaction(conn, owner, TODAY, 999, status="draft")
        transaction(conn, owner, TODAY, 999, kind="transfer")
        transaction(conn, owner, date(2026, 6, 25), 777)
        for source in ("first wallet entry", "duplicate wallet entry"):
            conn.execute(
                """insert into receipt_document_events (user_id, transaction_id, source_key, event_kind,
                amount, currency) values (%s, %s, %s, 'wallet_use', 8000, 'CAD')""",
                (owner, exceptional, source),
            )
        dashboard = DashboardRepository(conn, owner, today=lambda: TODAY)
        request = ExpenseDashboardRequest(price_change_limit=0)
        result = dashboard.get_dashboard(request)
        cad, usd = result.totals
        assert cad.current_amount == Decimal(1004) and cad.previous_amount == Decimal(2)
        assert cad.delta_percent is None
        assert cad.comparison and cad.comparison.reasons == ["coverage_unknown"]
        assert cad.comparison.recorded_delta_percent == Decimal("50100.0")
        assert usd.current_amount == Decimal(8) and usd.delta_percent is None
        assert usd.comparison and usd.comparison.recorded_delta_percent is None

        repo = SpendingRepository(conn, owner)
        repo.declare(CoverageInput(
            currency="CAD", start_date=date(2026, 6, 1), kind="tracking", reason="Synthetic tracking",
        ))
        rows = repo.transactions(date(2026, 6, 1), TODAY, "CAD", 100, 0)
        assert all(row.recurrence == [] for row in rows)
        rows_by_id = {row.id: row for row in rows}
        assert ledger.other_transaction not in rows_by_id
        for transaction_id in (ordinary, prior, exceptional, refund):
            row = rows_by_id[transaction_id]
            payload = SpendingReviewInput(
                transaction_id=transaction_id, expected_revision=row.revision, expected_review_id=None,
                classification="exceptional" if transaction_id == exceptional else "ordinary",
                reason="Owner reviewed synthetic transaction", explicit_approval=True,
            )
            reviewed = repo.classify(payload)
            assert reviewed.transaction_id == transaction_id
            with pytest.raises(ConflictError, match="classification changed"):
                repo.classify(payload)
        cad = dashboard.get_dashboard(request).totals[0]
        assert cad.delta_percent == Decimal("50100.0")
        assert cad.ordinary_comparison and cad.ordinary_comparison.delta_percent == Decimal("100.0")
        assert [row.current_amount for row in cad.buckets] == [Decimal(4), Decimal(1000), Decimal(0)]
        assert [row.current_count for row in cad.buckets] == [2, 1, 0]
        conn.execute("update transactions set total_amount=7 where id=%s", (ordinary,))
        revised = dashboard.get_dashboard(request).totals[0]
        assert revised.current_amount == Decimal(1005)
        assert revised.buckets[2].current_amount == Decimal(7)
        assert revised.ordinary_comparison and "unreviewed_spend" in revised.ordinary_comparison.reasons


def test_protein_evidence_repeats_corrections_currency_and_refund_allocation(ledger: Ledger) -> None:
    owner = ledger.owner
    with db.user_transaction(owner) as conn:
        second = transaction(conn, owner, TODAY, 10, status="draft")
        second_item = item(conn, owner, second, 10)
        usd_transaction = transaction(conn, owner, TODAY, 4, currency="USD", status="draft")
        item(conn, owner, usd_transaction, 4)
        conn.execute("update transactions set status='confirmed' where id in (%s, %s)", (second, usd_transaction))
        nutrition = NutritionRepository(conn, owner)
        cad = NutritionSummaryRequest(currency="CAD")
        usd = NutritionSummaryRequest(currency="USD")
        summary = nutrition.get_summary(cad, today=lambda: TODAY).protein_cost
        assert summary and summary.groups[0].eligible_count == 2
        assert summary.groups[0].cost_per_100g == Decimal("8.00")
        summary = nutrition.get_summary(usd, today=lambda: TODAY).protein_cost
        assert summary and summary.groups[0].cost_per_100g == Decimal("4.00")

        TransactionRepository(conn, owner).update_item(
            second, second_item,
            TransactionItemUpdate(line_total_amount=Decimal(14), correction_reason="Review amount"),
        )
        summary = nutrition.get_summary(cad, today=lambda: TODAY).protein_cost
        assert summary and summary.groups[0].cost_per_100g == Decimal("6.00")
        assert summary.reasons == {"unverified_measurement": 1}
        assert summary.excluded_spend == Decimal(14)
        conn.execute(
            """insert into receipt_document_events (user_id, transaction_id, source_key, event_kind, amount, currency)
            values (%s, %s, 'synthetic partial refund', 'purchase_refund', 3, 'CAD')""",
            (owner, second),
        )
        summary = nutrition.get_summary(cad, today=lambda: TODAY).protein_cost
        assert summary and summary.reasons == {"refund_allocation_unknown": 1}
        assert summary.groups[0].cost_per_100g == Decimal("6.00")
        assert summary.excluded_spend == Decimal(14)


def settings_for(ledger: Ledger, origin: str = ORIGIN, **overrides: Any) -> Settings:
    return Settings.model_validate({
        "owner_user_id": ledger.owner, "hosted_tracker_origin": origin, "database_url": RUNTIME_URL,
        **overrides,
    })


def test_protein_cost_excludes_discount_adjustments_missing_from_line_fields(ledger: Ledger) -> None:
    with db.user_transaction(ledger.owner) as conn:
        tx = transaction(conn, ledger.owner, TODAY, 4, status="draft")
        product = item(conn, ledger.owner, tx, 6)
        conn.execute(
            """insert into transaction_adjustments
               (user_id, transaction_id, item_id, type, amount, affects_total)
               values (%s, %s, %s, 'coupon', 2, true)""", (ledger.owner, tx, product),
        )
        conn.execute("update transactions set status='confirmed' where id=%s", (tx,))
        summary = NutritionRepository(conn, ledger.owner).get_summary(
            NutritionSummaryRequest(currency="CAD"), today=lambda: TODAY,
        ).protein_cost
        assert summary is not None
        assert summary.reasons == {"discount_allocation_unknown": 1}
        assert summary.groups[0].eligible_count == 1


def exchange(client: Any, token: str, origin: str = ORIGIN) -> httpx.Response:
    return cast(httpx.Response, client.post(
        "/tracker/session/exchange", content=token,
        headers={"Origin": origin, "Content-Type": "text/plain;charset=UTF-8"},
    ))


def mint(settings: Settings, owner: UUID) -> str:
    return hosted.mint_tracker_launch(owner, settings).split("#", 1)[1]


def test_tracker_launch_cannot_expire_during_lock_wait(ledger: Ledger) -> None:
    assert ADMIN_URL
    token = mint(settings_for(ledger), ledger.owner)
    digest = hosted._digest(token)
    assert digest is not None
    with psycopg.connect(ADMIN_URL, row_factory=dict_row, autocommit=True) as admin:
        row = admin.execute(
            """update tracker_launch_credentials set expires_at = clock_timestamp() + interval '3 seconds'
               where digest = %s returning expires_at""", (digest,),
        ).fetchone()
        assert row is not None
        with ThreadPoolExecutor(max_workers=1) as executor:
            with admin.transaction():
                admin.execute("select digest from tracker_launch_credentials where digest = %s for update", (digest,))
                pending = executor.submit(hosted._redeem, digest, None, ledger.owner, ORIGIN)
                waiting = False
                for _ in range(300):
                    admin.execute("select pg_stat_clear_snapshot()")
                    activity = admin.execute(
                        """select exists(select from pg_stat_activity where datname=current_database()
                           and wait_event_type='Lock'
                           and query like 'delete from tracker_launch_credentials%') as waiting""",
                    ).fetchone()
                    waiting = bool(activity and activity["waiting"])
                    if waiting:
                        break
                    time.sleep(0.01)
                assert waiting, "Redemption did not reach the row lock"
                for _ in range(500):
                    clock = admin.execute("select clock_timestamp() >= %s as expired", (row["expires_at"],)).fetchone()
                    if clock and clock["expired"]:
                        break
                    time.sleep(0.01)
                else:
                    pytest.fail("Local database clock did not reach expiry")
            with pytest.raises(HTTPException) as rejected:
                pending.result(timeout=10)
            assert rejected.value.status_code == 401
        count = admin.execute(
            "select count(*) as n from tracker_browser_sessions where user_id=%s", (ledger.owner,),
        ).fetchone()
        assert count is not None and count["n"] == 0
        assert admin.execute(
            "select digest from tracker_launch_credentials where digest=%s", (digest,),
        ).fetchone() is not None


def reader_app(ledger: Ledger) -> FastAPI:
    settings = settings_for(ledger, hosted_tracker_read_database_url=READER_URL)
    app = FastAPI()
    hosted.install_hosted_tracker(app, settings)
    return app


def test_runtime_pool_keeps_two_sessions_and_reuses_them(monkeypatch: pytest.MonkeyPatch) -> None:
    assert RUNTIME_URL
    settings = Settings.model_validate({"database_url": RUNTIME_URL})
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    monkeypatch.setattr(db, "_pool", None)
    pool = db.get_pool()
    try:
        pool.wait(timeout=10)
        assert pool.get_stats()["pool_available"] == 2
        with db.connection() as first, db.connection() as second:
            sessions = {first.info.backend_pid, second.info.backend_pid}
            assert len(sessions) == 2
            with pytest.raises(PoolTimeout), pool.connection(timeout=0.1):
                pytest.fail("unexpected third session")
        with db.connection() as reused:
            assert reused.info.backend_pid in sessions
            assert reused.execute("select 1 as ok").fetchone() == {"ok": 1}
    finally:
        db.close_pool()


def test_reader_grants_and_owner_context(ledger: Ledger) -> None:
    assert READER_URL
    with psycopg.connect(READER_URL, row_factory=dict_row) as conn:
        row = conn.execute("""
            select current_user as role, current_setting('transaction_read_only') as readonly,
                   has_table_privilege(current_user, 'transactions', 'insert,update,delete') as writes,
                   has_table_privilege(current_user, 'tracker_launch_credentials', 'select') as can_read_launch,
                   has_table_privilege(current_user, 'tracker_browser_sessions', 'insert,update,delete')
                       as session_writes,
                   has_function_privilege(current_user, 'app.authenticate_pat(text)', 'execute') as can_authenticate
            """).fetchone()
        for table in ("product_review_decisions", "user_product_aliases"):
            assert conn.execute(
                "select has_table_privilege(current_user, %s, 'select,insert,update,delete') as broad",
                (table,),
            ).fetchone() == {"broad": False}
        assert row == {"role": "expense_tracker_reader", "readonly": "on", "writes": False,
                       "can_read_launch": False, "session_writes": False, "can_authenticate": False}
        conn.execute("select set_config('app.current_user_id', %s, true)", (str(ledger.owner),))
        assert conn.execute("select id from transactions where id=%s", (ledger.other_transaction,)).fetchone() is None
        assert conn.execute("select id from transactions where id=%s", (ledger.ordinary,)).fetchone()


def test_hosted_price_modes_match_runtime(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosted, "local_today", lambda settings: TODAY)
    with TestClient(reader_app(ledger), base_url=ORIGIN) as client, db.user_transaction(ledger.owner) as conn:
        assert exchange(client, mint(settings_for(ledger), ledger.owner)).status_code == 204
        repo = DashboardRepository(conn, ledger.owner, today=lambda: TODAY)
        for mode in ("my_inflation", "what_i_paid"):
            params = {"currency": "CAD", "mode": mode}
            expected = repo.get_personal_basket(PersonalBasketRequest.model_validate(params))
            assert expected.mode == mode and expected.total_tracked_spend > 0
            response = client.get("/tracker/read/basket", params=params)
            assert response.status_code == 200
            assert response.json() == expected.model_dump(mode="json")


def test_tracker_actual_routes_atomic_exchange_redaction_and_logout(ledger: Ledger) -> None:
    assert ADMIN_URL
    app = reader_app(ledger)
    settings = settings_for(ledger)
    admin_row = """
        update {table} set expires_at = clock_timestamp() - interval '1 second'
        where user_id = %s and digest = %s
    """
    with TestClient(app, base_url=ORIGIN) as client:
        token = mint(settings, ledger.owner)
        assert client.get("/tracker/read/dashboard").status_code == 401
        assert client.get("/tracker/session/exchange").status_code == 405
        page = client.get("/tracker")
        assert page.status_code == 200
        assert token not in page.text and page.headers["Referrer-Policy"] == "no-referrer"
        assert "no-store" in page.headers["Cache-Control"]
        assert client.get("/tracker", headers={"Host": "other.example.test"}).status_code == 403
        assert exchange(client, token, "https://other.example.test").status_code == 403
        wrong_audience = mint(settings_for(ledger, "https://other.example.test"), ledger.owner)
        assert exchange(client, wrong_audience).status_code == 401
        wrong_owner = settings.model_copy(update={"owner_user_id": ledger.other})
        assert exchange(client, mint(wrong_owner, ledger.other)).status_code == 401
        expired = mint(settings, ledger.owner)
        with psycopg.connect(ADMIN_URL) as admin:
            admin.execute(admin_row.format(table="tracker_launch_credentials"), (ledger.owner, hosted._digest(expired)))
        assert exchange(client, expired).status_code == 401

        invalid = client.post(
            "/tracker/session/exchange", content=token + " surplus", headers={
                "Origin": ORIGIN, "Content-Type": "text/plain",
            },
        )
        assert invalid.status_code == 400 and token not in invalid.text
        assert client.get("/tracker/read/nutrition", params={"currency": token}).status_code == 401

    def attempt() -> tuple[int, str | None]:
        with TestClient(app, base_url=ORIGIN) as candidate:
            response = exchange(candidate, token)
            return response.status_code, response.cookies.get(hosted.COOKIE)

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = [future.result() for future in [executor.submit(attempt) for _ in range(2)]]
    assert sorted(status for status, _ in outcomes) == [204, 401]
    session = next(cookie for status, cookie in outcomes if status == 204)
    assert session and session != token
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(hosted.COOKIE, session)
        assert client.get(f"/tracker/read/transactions/{ledger.other_transaction}").status_code == 404
        assert client.get(f"/tracker/read/transactions/{ledger.ordinary}").status_code == 200
        nutr = client.get("/tracker/read/nutrition", params={"currency": "CAD"})
        assert nutr.status_code == 200
        assert nutr.json()["protein_cost"]["groups"][0]["cost_per_100g"] == "6.00"
        for path in ("dashboard", "transactions", "basket?currency=CAD", "merchants?currency=CAD",
                     "categories?currency=CAD&parent=food_dining&level=3", "spending?currency=CAD",
                     "prices?identity_key=product:synthetic.apple&currency=CAD"):
            assert client.get(f"/tracker/read/{path}").status_code == 200, path
        mutation = client.patch(f"/tracker/read/transactions/{ledger.ordinary}", json={"total_amount": 12})
        assert mutation.status_code == 405
        assert client.post("/tracker/session/logout", headers={"Origin": "https://other.test"}).status_code == 403
        assert exchange(client, token).status_code == 401

        # A successful fresh exchange replaces the cookie and revokes its predecessor.
        response = exchange(client, mint(settings, ledger.owner))
        assert response.status_code == 204
        new_session = response.cookies.get(hosted.COOKIE)
        assert new_session and new_session != session
        assert all(attribute in response.headers["Set-Cookie"] for attribute in (
            "HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=1800",
        ))
        assert "Domain=" not in response.headers["Set-Cookie"]
        with TestClient(app, base_url=ORIGIN, cookies={hosted.COOKIE: session}) as old:
            assert old.get("/tracker/read/dashboard").status_code == 401

        client.cookies.clear()
        client.cookies.set(hosted.COOKIE, new_session)
        assert client.post("/tracker/session/logout", headers={"Origin": ORIGIN}).status_code == 204
        with TestClient(app, base_url=ORIGIN, cookies={hosted.COOKIE: new_session}) as replay:
            assert replay.get("/tracker/read/dashboard").status_code == 401

        response = exchange(client, mint(settings, ledger.owner))
        with psycopg.connect(ADMIN_URL) as admin:
            admin.execute(admin_row.format(table="tracker_browser_sessions"),
                          (ledger.owner, hosted._digest(response.cookies.get(hosted.COOKIE))))
        assert client.get("/tracker/read/dashboard").status_code == 401


def make_tls(tmp_path: Path) -> tuple[Path, Path]:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    openssl = shutil.which("openssl")
    assert openssl is not None, "OpenSSL is required for the local HTTPS fixture"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    return cert, key


def listener() -> socket.socket:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


def start_server(app: FastAPI, sock: socket.socket, tls: tuple[Path, Path] | None = None) -> tuple[Any, Any]:
    server = uvicorn.Server(uvicorn.Config(
        app, log_config=None, access_log=True,
        ssl_certfile=str(tls[0]) if tls else None, ssl_keyfile=str(tls[1]) if tls else None,
    ))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    for _ in range(150):
        if server.started:
            return server, thread
        time.sleep(0.05)
    raise AssertionError("Disposable HTTP server did not start")


async def call_mcp(origin: str, pat: str, name: str, arguments: dict[str, Any]) -> Any:
    async with (
        httpx.AsyncClient(verify=False, headers={"Authorization": f"Bearer {pat}"}) as client,
        streamable_http_client(f"{origin}/mcp", http_client=client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(name, arguments=arguments)
    assert not result.isError, f"Test MCP tool failed: {name}"
    return result


@contextmanager
def authenticated_mcp(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, auto: bool = False,
) -> Iterator[tuple[str, str, Settings]]:
    assert ADMIN_URL
    servers = []
    try:
        with listener() as upstream, listener() as web:
            origin = f"https://127.0.0.1:{web.getsockname()[1]}"
            upstream_url = f"http://127.0.0.1:{upstream.getsockname()[1]}/mcp"
            private = settings_for(ledger, origin, mcp_enabled=True, mcp_allowed_hosts="127.0.0.1:*")
            if auto:
                private.routine_receipt_auto_confirm_owner = ledger.owner
            monkeypatch.setattr(main, "get_settings", lambda: private)
            servers.append(start_server(main.create_app(), upstream))
            gateway = settings_for(
                ledger, origin, auth_mode="pat", mcp_gateway_upstream_url=upstream_url,
                hosted_tracker_read_database_url=READER_URL,
            )
            monkeypatch.setattr(main, "get_settings", lambda: gateway)
            app = main.create_app()
            app.dependency_overrides[get_settings] = lambda: gateway
            servers.append(start_server(app, web, make_tls(tmp_path)))
            pat, other_pat = generate_pat(), generate_pat()
            with psycopg.connect(ADMIN_URL) as admin:
                for principal, secret in ((ledger.owner, pat), (ledger.other, other_pat)):
                    admin.execute(
                        "insert into personal_access_tokens (user_id, token_hash, name, scopes) values (%s,%s,%s,%s)",
                        (principal, hash_pat(secret, gateway), "synthetic disposable", ["*"]),
                    )
            with httpx.Client(verify=False) as client:
                assert client.post(f"{origin}/mcp").status_code == 401
                assert client.post(f"{origin}/mcp", headers={"Authorization": f"Bearer {other_pat}"}).status_code == 403
            yield origin, pat, private
    finally:
        for server, thread in reversed(servers):
            server.should_exit = True
            thread.join(timeout=10)


def test_real_https_mcp_browser_embedded_and_logout(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    assert ADMIN_URL and hosted.WIDGET_BUILD.exists(), "Build the widget before the hosted browser test"
    browser_api = pytest.importorskip("playwright.sync_api")
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    with authenticated_mcp(ledger, tmp_path, monkeypatch) as (origin, pat, private):
        dashboard = asyncio.run(call_mcp(origin, pat, "get_expense_dashboard", {}))
        assert dashboard.structuredContent["totals"][0]["delta_percent"] is None
        assert "coverage_unknown" in dashboard.structuredContent["totals"][0]["comparison"]["reasons"]
        nutrition = asyncio.run(call_mcp(origin, pat, "get_nutrition_summary", {"request": {"currency": "CAD"}}))
        assert nutrition.structuredContent["protein_cost"]["groups"][0]["cost_per_100g"] == "6.00"
        widget = asyncio.run(call_mcp(origin, pat, "open_expense_tracker", {}))
        assert widget.structuredContent["route"] == "/overview"
        assert widget.meta["ui"]["resourceUri"] == mcp.WIDGET_URI
        launch = asyncio.run(call_mcp(origin, pat, "open_hosted_tracker", {"explicit_approval": True}))
        url = launch.content[0].text.split("(", 1)[1].split(")", 1)[0]
        token = url.split("#", 1)[1]

        with browser_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=os.getenv("TEST_TRACKER_BROWSER_CHANNEL") or None)
            context = browser.new_context(ignore_https_errors=True, viewport={"width": 1280, "height": 800})
            page = context.new_page()
            requests: list[str] = []
            page.on("request", lambda request: requests.append(request.url))
            page.goto(url)
            page.get_by_role("heading", name="Open your tracker").wait_for()
            assert page.url == f"{origin}/tracker"
            assert context.cookies() == []
            assert not any("/session/exchange" in request for request in requests)

            page.get_by_role("button", name="Open tracker", exact=True).click()
            page.get_by_role("tab", name="Overview").wait_for()
            page.get_by_text("Recorded spend · tracking incomplete", exact=False).first.wait_for()
            breakdown = page.get_by_text("Spending breakdown and coverage", exact=True)
            breakdown.press("Enter")
            for theme in ("light", "dark"):
                page.emulate_media(color_scheme=theme)
                for width in (320, 375, 430, 1280):
                    page.set_viewport_size({"width": width, "height": 812})
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    if os.getenv("SAVE_SYNTHETIC_UI"):
                        page.screenshot(path=f"output/b-overview-{theme}-{width}.png", full_page=True)
            breakdown.press("Space")
            page.get_by_role("button", name="Included transactions").click()
            page.get_by_text("Recurrence unknown", exact=False).wait_for()
            page.get_by_role("button", name="Close", exact=True).click()
            page.get_by_role("tab", name="Activity", exact=False).click()
            page.get_by_text("Synthetic market", exact=True).wait_for()
            assert page.get_by_role("button", name="Add", exact=True).count() == 0
            page.get_by_text("Synthetic market", exact=True).click()
            page.get_by_label("Transaction details", exact=True).wait_for()
            assert page.get_by_role("button", name="More actions").count() == 0
            page.get_by_role("button", name="Close transaction details").click()

            page.set_viewport_size({"width": 375, "height": 812})
            page.get_by_role("tab", name="Nutrition", exact=False).click()
            # The browser can format Canadian dollars as CA$ or $.
            protein = page.locator("details.data-footnote").filter(has_text="Protein ·")
            protein.filter(has_text="$6.00 per 100 g").wait_for()
            protein.locator("summary").press("Enter")
            protein.get_by_text("Exact labels", exact=False).wait_for()
            for theme in ("light", "dark"):
                page.emulate_media(color_scheme=theme)
                for width in (320, 375, 430, 1280):
                    page.set_viewport_size({"width": width, "height": 812})
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    if os.getenv("SAVE_SYNTHETIC_UI"):
                        page.screenshot(path=f"output/b-protein-{theme}-{width}.png", full_page=True)
            assert page.get_by_text("Purchase evidence and exclusions").count() == 0
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page.evaluate("document.cookie") == ""
            assert page.evaluate("localStorage.length + sessionStorage.length") == 0
            assert not any(token in request for request in requests)
            invalid_url = f"{origin}/tracker?unexpected={token}"
            assert context.request.get(invalid_url).status == 400
            assert "/tracker/session/exchange" in caplog.text
            assert token not in caplog.text

            page.get_by_role("button", name="Sign out").click()
            page.get_by_role("heading", name="Signed out").wait_for()
            assert context.cookies() == []
            assert context.request.get(f"{origin}/tracker/read/dashboard").status == 401
            page.goto(url)
            page.get_by_role("button", name="Open tracker", exact=True).click()
            page.get_by_role("heading", name="Open a fresh tracker link").wait_for()
            assert page.url == f"{origin}/tracker"

            frame_page = context.new_page()
            bootstrap = json.dumps({"displayMode": "inline", "toolOutput": widget.structuredContent})
            srcdoc = hosted.WIDGET_BUILD.read_text(encoding="utf-8").replace(
                "</head>", f"<script>window.openai={bootstrap};</script></head>", 1,
            )
            frame_page.set_content(f'<iframe title="Embedded tracker" srcdoc="{html.escape(srcdoc)}"></iframe>')
            embedded = frame_page.frame_locator("iframe")
            embedded.get_by_role("heading", name="Good to see you, there.").wait_for()
            embedded.get_by_role("button", name="Add expense").wait_for()
            embedded.get_by_text("Tracking coverage is incomplete or undeclared.", exact=False).wait_for()
            browser.close()


@pytest.mark.parametrize("auto", [False, True])
def test_routine_capture(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auto: bool,
) -> None:
    storage = MemoryStorage()
    monkeypatch.setattr(mcp, "get_object_storage", lambda: storage)
    monkeypatch.setattr(mcp, "get_upload_rate_limiter", NoOpUploadRateLimiter)
    monkeypatch.setattr(RemoteReceiptDownloader, "download", lambda self, file: receipt(int(file.file_id)))

    async def exercise(origin: str, pat: str, private: Settings) -> None:
        async with (
            httpx.AsyncClient(verify=False, timeout=45, headers={"Authorization": f"Bearer {pat}"}) as client,
            streamable_http_client(f"{origin}/mcp", http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = (await session.list_tools()).tools
            widget = Path(__file__).resolve().parents[1] / "widget" / "src"
            callers = {
                name for path in widget.rglob("*.ts*") if ".test." not in path.name
                for name in re.findall(r"""\bcallTool\(\s*["'](\w+)["']""", path.read_text(encoding="utf-8"))
            }
            assert callers and callers <= {t.name for t in tools
                                           if "app" in (t.meta or {}).get("ui", {}).get("visibility", ["app"])}
            names = {t.name for t in tools}
            assert {
                "capture_receipt", "create_receipt_draft_from_file", "start_receipt_batch",
                "get_receipt_batch", "record_receipt_progress", "confirm_receipt_batch_attachment",
                "get_receipt_recovery_work", "get_receipt_document_timeline", "retry_receipt_cleanup",
                "check_email_processed", "check_emails_processed", "claim_email_for_processing",
                "record_email_processed", "get_nutrition_queue", "save_nutrition_result",
                "get_nutrition_summary", "nutrition_lookup_usda", "nutrition_lookup_off",
                "open_expense_tracker", "open_hosted_tracker", "get_personal_basket_index",
            } <= names
            for tool in tools:
                meta = tool.meta or {}
                assert meta.get("openai/visibility") != "private"
                assert "model" in meta.get("ui", {}).get("visibility", ["model"])
            for profile in ("chat", "text", "full"):
                async with (
                    streamable_http_client(f"{origin}/mcp?profile={profile}", http_client=client) as (tr, tw, _),
                    ClientSession(tr, tw) as legacy,
                ):
                    await legacy.initialize()
                    assert (await legacy.list_tools()).tools == tools
            assert not (await session.call_tool("open_expense_tracker", arguments={})).isError
            for mode in ("my_inflation", "what_i_paid"):
                comparison = await session.call_tool(
                    "get_personal_basket_index", arguments={"request": {"currency": "CAD", "mode": mode}},
                )
                assert not comparison.isError and comparison.structuredContent
                assert comparison.structuredContent["mode"] == mode
                assert "CAD" in comparison.structuredContent["summary"]
            args: dict[str, Any] = {
                "file": {"file_id": "1", "download_url": "https://example.test"},
                "receipt": {
                    "merchant_name_raw": "Example Market", "transaction_date": "2026-07-01", "currency": "CAD",
                    "items": [{"raw_name": "Synthetic packet", "product_type": "Apples", "line_total_amount": "10"}],
                    "subtotal_amount": "10", "total_amount": "10",
                },
            }
            async def capture() -> dict[str, Any]:
                result = await session.call_tool("capture_receipt", arguments=args)
                assert not result.isError and result.structuredContent
                return result.structuredContent

            assert ADMIN_URL
            def pending_count() -> int:
                with db.user_transaction(ledger.owner) as conn:
                    return int(conn.execute(
                        "select count(*) as n from nutrition_lookups where identity_key='stale-fixture'"
                    ).fetchone()["n"])

            with db.user_transaction(ledger.owner) as conn:
                conn.execute(
                    """insert into nutrition_lookups (owner_user_id, identity_key, product_name, category_slug)
                       values (%s, 'stale-fixture', 'Removed fixture', %s)""", (ledger.owner, LEAF),
                )
            restricted = generate_pat()
            with psycopg.connect(ADMIN_URL) as admin:
                admin.execute(
                    "insert into personal_access_tokens (user_id, token_hash, name, scopes) values (%s,%s,%s,%s)",
                    (ledger.owner, hash_pat(restricted, private), "read only", ["transactions:read", "analytics:read"]),
                )
            async with (
                httpx.AsyncClient(verify=False, timeout=45, headers={
                    "Authorization": f"Bearer {restricted}", "x-spend-scopes": "*",
                }) as limited,
                streamable_http_client(f"{origin}/mcp?profile=full", http_client=limited) as (r, w, _),
                ClientSession(r, w) as reader,
            ):
                await reader.initialize()
                inventory = (await reader.list_tools()).tools
                assert "retry_receipt_cleanup" in {t.name for t in inventory}
                for tool in inventory:
                    assert tool.annotations
                    assert ("transactions:write" in mcp.tool_scopes(tool.name)) == (not tool.annotations.readOnlyHint)
                assert not (await reader.call_tool("list_expenses", arguments={})).isError
                assert (await reader.call_tool("get_nutrition_queue", arguments={})).isError
                assert (await reader.call_tool("open_hosted_tracker", arguments={"explicit_approval": True})).isError
                assert (await reader.call_tool("capture_receipt", arguments=args)).isError
                assert not storage.objects
            assert pending_count() == 1
            assert not (await session.call_tool("get_nutrition_queue", arguments={})).isError
            assert pending_count() == 0
            first = await capture()
            tx = first["expense"]["transaction"]
            # A category alone is not a strong product match even with standing consent.
            assert tx["status"] == "draft"
            assert not first["expense"]["product_review"]["clean"]
            assert tx["items"][0]["taxonomy_node_key"] == LEAF
            confirm = {"transaction_id": tx["id"], "explicit_approval": True,
                       "expected_revision": first["validation"]["reviewed_revision"]}
            assert not (await session.call_tool("confirm_expense", arguments=confirm)).isError
            replay = await capture()
            assert replay["idempotent_replay"] and replay["expense"]["transaction"]["id"] == tx["id"]
            assert replay["expense"]["transaction"]["status"] == "confirmed" and storage.uploads == 1
            if auto:
                args["file"]["file_id"] = "3"
                args["receipt"]["transaction_date"] = "1988-01-01"
                warning = await capture()
                assert warning["expense"]["transaction"]["status"] == "draft"
                assert warning["validation"]["warning_digest"]
                approval = {"transaction_id": warning["expense"]["transaction"]["id"], "explicit_approval": True,
                            "expected_revision": warning["validation"]["reviewed_revision"]}
                assert (await session.call_tool("confirm_expense", arguments=approval)).isError
                args["receipt"]["transaction_date"] = "2026-07-01"
            args["file"]["file_id"] = "2"
            assert (await session.call_tool("capture_receipt", arguments=args)).isError
            args["receipt"]["merchant_name_raw"] = "Different store"
            args["receipt"]["items"][0].pop("product_type")
            args["receipt"]["items"][0]["raw_name"] = "Unknown line"
            private.routine_receipt_auto_confirm_owner = None if auto else ledger.other
            args["receipt"]["auto_confirm"] = True
            assert (await session.call_tool("capture_receipt", arguments=args)).isError
            del args["receipt"]["auto_confirm"]
            held = await capture()
            assert held["expense"]["transaction"]["status"] == "draft"
            assert held["expense"]["transaction"]["items"][0]["taxonomy_node_key"] == "unclassified.needs_review"
            private.routine_receipt_auto_confirm_owner = ledger.owner
            assert (await capture())["expense"]["transaction"]["status"] == "draft"
            args["file"]["file_id"] = "4"
            args["receipt"]["merchant_name_raw"] = "Unknown store"
            args["receipt"]["items"][0]["raw_name"] = "MISC 42"
            del args["receipt"]["subtotal_amount"]
            args["receipt"]["items"][0]["line_subtotal_amount"] = "10"
            args["receipt"]["items"][0]["line_total_amount"] = "13"
            conflicting = await capture()
            assert conflicting["expense"]["transaction"]["status"] == "draft"
            assert not conflicting["validation"]["confirmation_eligible"]
            if auto:
                args["file"]["file_id"] = "5"
                args["receipt"]["merchant_name_raw"] = "Scale Market"
                args["receipt"]["items"] = [{
                    "raw_name": "Pears", "measured_value": "2", "measured_unit": "kg",
                    "unit_price_amount": "8", "unit_price_basis_value": "1", "unit_price_basis_unit": "kg",
                    "line_total_amount": "10",
                }]
                weighted = await capture()
                assert weighted["expense"]["transaction"]["status"] == "draft"
                assert weighted["validation"]["warning_digest"]
                assert "line_price_conflict" in {i["code"] for i in weighted["validation"]["issues"]}
                for file_id, measurement in (
                    ("6", {"measured_value": "3", "measured_unit": "each", "quantity": "2", "unit": "each"}),
                    ("7", {"measured_value": "2", "measured_unit": "L"}),
                ):
                    args["file"]["file_id"] = file_id
                    args["receipt"]["merchant_name_raw"] = f"Package Market {file_id}"
                    args["receipt"]["items"] = [{
                        **measurement, "raw_name": "Package", "package_value": "500", "package_unit": "g",
                        "unit_price_amount": "5", "unit_price_basis_value": "1",
                        "unit_price_basis_unit": measurement["measured_unit"], "line_total_amount": "10",
                    }]
                    held = await capture()
                    assert held["expense"]["transaction"]["status"] == "draft"
                    assert held["validation"]["warning_digest"]
                    assert "line_price_conflict" in {i["code"] for i in held["validation"]["issues"]}
            if auto:
                args["receipt"] = {
                    "merchant_name_raw":"Learning Market", "transaction_date":"2026-07-01",
                    "currency":"CAD","subtotal_amount":"10","total_amount":"10",
                    "items":[{"raw_name":"AP PKT","product_type":"Apples","line_total_amount":"10",
                              "package_value":"500","package_unit":"g","quantity":"1",
                              "field_provenance":{field:{"source":"observed_receipt"}
                                                  for field in ("package_size","package_count","product_type")}}],
                }
                args["file"]["file_id"]="31"
                initial=await capture()
                line=initial["expense"]["transaction"]["items"][0]
                assert initial["expense"]["transaction"]["status"]=="draft"
                approved=await session.call_tool("confirm_expense",arguments={
                    "transaction_id":initial["expense"]["transaction"]["id"],"explicit_approval":True,
                    "review_token":initial["expense"]["product_review"]["token"],
                    "expected_revision":initial["validation"]["reviewed_revision"],
                    "choices":[{"item_id":line["id"],"new_product":"Apple packet","remember":True}],
                })
                assert not approved.isError,approved.content
                args["file"]["file_id"]="32"
                args["receipt"]["transaction_date"]="2026-07-02"
                repeated=await capture()
                assert repeated["expense"]["transaction"]["status"]=="confirmed"
                assert repeated["expense"]["product_review"] is None
                args["file"]["file_id"]="33"
                args["receipt"]["transaction_date"]="2026-07-03"
                proof=args["receipt"]["items"][0]["field_provenance"]
                proof["identity"]={"source":"historical_inference"}
                assert (await capture())["expense"]["transaction"]["status"]=="draft"
                del proof["identity"]
                args["file"]["file_id"]="34"
                args["receipt"]["transaction_date"]="2026-07-04"
                args["receipt"]["items"][0].update(measured_unit="g",measured_value="250")
                assert (await capture())["expense"]["transaction"]["status"]=="draft"
            await exercise_batch_and_email(session)
            assert not (await session.call_tool("get_receipt_document_timeline",
                                                arguments={"transaction_id": tx["id"]})).isError

    with authenticated_mcp(ledger, tmp_path, monkeypatch, auto=auto) as connection:
        asyncio.run(exercise(*connection))


async def exercise_batch_and_email(session: ClientSession) -> None:
    async def call(name: str, **args: Any) -> dict[str, Any]:
        result = await session.call_tool(name, arguments=args)
        assert not result.isError and result.structuredContent, result.content
        return result.structuredContent

    message = {"message_id": f"mail-{uuid4()}"}
    assert (await call("claim_email_for_processing", request=message))["claimed"]
    assert not (await call("claim_email_for_processing", request=message))["claimed"]
    payload = {
        "client_batch_id": str(uuid4()), "authorization_source": "Draft both receipts",
        "attachments": [{"client_attachment_id": str(uuid4()), "operation_id": str(uuid4())} for _ in range(2)],
    }
    batch = await call("start_receipt_batch", payload=payload)
    assert len(batch["attachments"]) == 2
    saved = []
    for index, attachment in enumerate(batch["attachments"], start=10):
        await call("record_receipt_progress", payload={
            "batch_id": batch["id"], "attachment_id": attachment["id"], "status": "extracting",
        })
        result = await call(
            "create_receipt_draft_from_file", batch_id=batch["id"], attachment_id=attachment["id"],
            operation_id=attachment["operation_id"], draft=draft(index).model_dump(mode="json", exclude_none=True),
            file={"file_id": str(index), "download_url": "https://example.test"},
        )
        assert result["expense"]["transaction"]["status"] == "draft"
        saved.append(result["expense"]["transaction"]["id"])
    assert len(set(saved)) == 2
    resumed = await call("get_receipt_batch", batch_id=batch["id"])
    assert resumed["counts"]["draft_saved"] == 2
    reviews = {r["transaction_id"]:r for r in resumed["product_reviews"]}
    first=reviews[saved[0]]
    partial={"transaction_id":saved[0],"explicit_approval":False,"expected_revision":first["revision"],
             "review_token":first["token"],"choices":[{"item_id":first["lines"][0]["item_id"],"reject":True}]}
    for _ in range(2):
        assert (await call("confirm_expense",**partial))["transaction"]["status"]=="draft"
    reopened=await call("get_receipt_batch",batch_id=batch["id"])
    reviews={r["transaction_id"]:r for r in reopened["product_reviews"]}
    assert reviews[saved[0]]["answers"][0]["reject"] and not reviews[saved[1]]["answers"]
    partial.update(review_token=reviews[saved[0]]["token"],choices=[])
    assert not (await call("confirm_expense",**partial))["product_review"]["answers"]
    assert (await call("start_receipt_batch", payload=payload))["id"] == batch["id"]
    await call("record_email_processed", request={**message, "status": "drafted", "transaction_id": saved[0]})
    checked = await call("check_emails_processed", request={"message_ids": [message["message_id"]]})
    assert checked["results"][0]["record"]["transaction_id"] == saved[0]


def test_price_store_aliases_are_owner_scoped_read_only(ledger: Ledger) -> None:
    assert ADMIN_URL and READER_URL and RUNTIME_URL
    with psycopg.connect(ADMIN_URL) as admin:
        for owner, branch in ((ledger.owner, "North"), (ledger.other, "South")):
            admin.execute(
                """insert into price_store_aliases(user_id, observed, retailer, branch)
                   values (%s, 'Synthetic market', 'Market', %s)""", (owner, branch),
            )
    for url in (READER_URL, RUNTIME_URL):
        with psycopg.connect(url) as conn:
            assert conn.execute("select branch from price_store_aliases").fetchall() == []
            conn.execute("select set_config('app.current_user_id', %s, true)", (str(ledger.owner),))
            assert conn.execute("select branch from price_store_aliases").fetchall() == [("North",)]
            assert conn.execute(
                "select has_table_privilege(current_user,'price_store_aliases','insert,update,delete,truncate')"
            ).fetchone() == (False,)
