import importlib.util
import os
import threading
import uuid
from decimal import Decimal

import pytest
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app import ledger
from app.auth import create_tenant_owner
from app.database import get_db
from app.ledger import LedgerError, post_entry, reconcile
from app.main import app
from app.models import AuditEvent, JournalEntry, JournalLine, LedgerAccount, Payment
from app.rate_limit import POLICIES
from app.schemas import PaymentCreate
from app.services import create_payment, refund_payment
from tests.test_audit import fail_commit_with_audit_event, make_member  # noqa: F401 (fixture)
from tests.test_auth_tenants import auth, payment_payload, register
from tests.test_migrations import ROOT, migration_config


def session(client):
    return next(app.dependency_overrides[get_db]())


def counts(client):
    db = session(client)
    try:
        return tuple(db.scalar(select(func.count()).select_from(m)) for m in (JournalEntry, JournalLine))
    finally:
        db.close()


def run_sql(client, statement):
    db = session(client)
    try:
        db.execute(text(statement))
        db.commit()
    finally:
        db.close()


def report(client):
    response = client.get("/api/ledger/reconciliation")
    assert response.status_code == 200
    return response.json()


def kinds(client):
    return sorted(m["kind"] for m in report(client)["mismatches"])


def balances(client):
    return {a["code"]: a for a in client.get("/api/ledger/accounts").json()["items"]}


def test_every_posted_entry_balances_and_declined_posts_nothing(client):
    client.post("/api/payments", json=payment_payload())
    client.post("/api/payments", json=payment_payload(amount="10.99"))
    entries = client.get("/api/ledger/entries").json()["items"]
    assert len(entries) == 1
    lines = entries[0]["lines"]
    assert sum(l["debit_paise"] for l in lines) == sum(l["credit_paise"] for l in lines) == 4500
    assert entries[0]["event"] == "capture" and entries[0]["origin"] == "live"
    assert report(client)["status"] == "clean"


def test_payment_and_refund_net_to_zero_on_customer_side(client):
    payment = client.post("/api/payments", json=payment_payload()).json()
    assert balances(client)["customer_payments"]["balance_paise"] == -4500
    assert client.post(f"/api/payments/{payment['payment_id']}/refund").status_code == 200
    after = balances(client)
    assert after["customer_payments"]["balance_paise"] == 0
    assert after["gateway_clearing"]["balance_paise"] == 0
    capture, refund = sorted(client.get("/api/ledger/entries").json()["items"], key=lambda e: e["id"])
    assert refund["event"] == "refund" and refund["reverses_entry_id"] == capture["id"]
    assert report(client)["status"] == "clean"


def test_failed_payment_commit_leaves_no_ledger_line_and_no_event(client, fail_commit_with_audit_event):
    assert client.post("/api/payments", json=payment_payload()).status_code == 500
    assert counts(client) == (0, 0)
    db = session(client)
    assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "payment.create")) == 0
    db.close()


def test_failed_refund_commit_leaves_no_refund_entry_and_no_event(client, monkeypatch):
    payment = client.post("/api/payments", json=payment_payload()).json()
    original = Session.commit

    def failing_commit(self):
        if any(isinstance(obj, AuditEvent) for obj in self.new):
            raise IntegrityError("UPDATE", {}, Exception("injected commit failure"))
        return original(self)

    monkeypatch.setattr(Session, "commit", failing_commit)
    assert client.post(f"/api/payments/{payment['payment_id']}/refund").status_code == 500
    monkeypatch.setattr(Session, "commit", original)
    assert counts(client) == (1, 2)
    db = session(client)
    assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "payment.refund")) == 0
    assert db.scalar(select(Payment.status)) == "succeeded"
    db.close()


def test_replays_never_double_post(client):
    headers = {"Idempotency-Key": "ledger-replay"}
    payment = client.post("/api/payments", json=payment_payload(), headers=headers).json()
    assert client.post("/api/payments", json=payment_payload(), headers=headers).json()["idempotent_replay"]
    assert counts(client) == (1, 2)
    for _ in range(2):
        assert client.post(f"/api/payments/{payment['payment_id']}/refund").status_code == 200
    assert counts(client) == (2, 4)
    db = session(client)
    row = db.scalar(select(Payment))
    first = post_entry(db, tenant_id=row.tenant_id, currency="INR", source_id=row.payment_id, event="capture",
                       lines=[("gateway_clearing", 1, 0), ("customer_payments", 0, 1)])
    assert first.event == "capture" and not db.new
    db.close()


def test_posting_rejects_unbalanced_one_sided_or_unknown_account_lines(client):
    db = session(client)
    tenant_id = db.scalar(select(LedgerAccount.tenant_id))
    post = lambda lines: post_entry(db, tenant_id=tenant_id, currency="INR", source_id="p", event="capture", lines=lines)
    for bad in ([("gateway_clearing", 5, 0), ("customer_payments", 0, 4)],
                [("gateway_clearing", 5, 0)],
                [("gateway_clearing", 5, 5), ("customer_payments", 0, 0)],
                [("gateway_clearing", -5, 0), ("customer_payments", 0, -5)],
                [("gateway_clearing", 5, 0), ("nonexistent", 0, 5)]):
        with pytest.raises(LedgerError):
            post(bad)
    assert not db.new
    db.close()


def test_database_rejects_a_line_with_both_or_no_side(client):
    db = session(client)
    entry = post_entry(db, tenant_id=db.scalar(select(LedgerAccount.tenant_id)), currency="INR", source_id="x",
                       event="capture", lines=[("gateway_clearing", 1, 0), ("customer_payments", 0, 1)])
    db.flush()
    account_id = db.scalar(select(LedgerAccount.id))
    for debit, credit in ((1, 1), (0, 0), (-1, 0)):
        with pytest.raises(IntegrityError):
            db.execute(text("INSERT INTO journal_lines (entry_id, account_id, debit_paise, credit_paise) "
                            "VALUES (:e, :a, :d, :c)"), {"e": entry.id, "a": account_id, "d": debit, "c": credit})
        db.rollback()
    db.close()


def test_orm_exposes_no_mutation_path_for_ledger_rows(client):
    client.post("/api/payments", json=payment_payload())
    db = session(client)
    for model, column in ((LedgerAccount, "code"), (JournalEntry, "source_id"), (JournalLine, "debit_paise")):
        row = db.scalar(select(model))
        setattr(row, column, "zz" if isinstance(getattr(row, column), str) else 99)
        with pytest.raises(RuntimeError, match="append-only"):
            db.flush()
        db.rollback()
        db.delete(db.scalar(select(model)))
        with pytest.raises(RuntimeError, match="append-only"):
            db.flush()
        db.rollback()
    db.close()


def test_tenants_only_see_their_own_ledger(client):
    mine = client.post("/api/payments", json=payment_payload()).json()
    other = register(client, "Other Store", "Other Owner", "other@example.com")
    theirs = auth(other["access_token"])
    assert client.post("/api/payments", json=payment_payload(amount="7.00"), headers=theirs).status_code == 201
    mine_entries = client.get("/api/ledger/entries").json()["items"]
    their_entries = client.get("/api/ledger/entries", headers=theirs).json()["items"]
    assert {e["source_id"] for e in mine_entries} == {mine["payment_id"]}
    assert mine["payment_id"] not in {e["source_id"] for e in their_entries}
    assert client.get(f"/api/ledger/entries?source_id={mine['payment_id']}", headers=theirs).json()["items"] == []
    assert [a["credit_paise"] for a in client.get("/api/ledger/accounts", headers=theirs).json()["items"]
            if a["code"] == "customer_payments"] == [700]
    assert client.get("/api/ledger/reconciliation", headers=theirs).json()["status"] == "clean"
    assert report(client)["payments_checked"] == 1


def inject_missing(client):
    run_sql(client, "INSERT INTO payments (tenant_id, payment_id, customer_name, customer_email, amount_paise, currency,"
                    " method, status, description, created_at) SELECT tenant_id, 'pay_missing', 'N', 'n@example.com', 500,"
                    " 'INR', 'UPI', 'succeeded', '', created_at FROM payments LIMIT 1")


MISMATCHES = {
    "missing_entry": (lambda c: inject_missing(c), ["balance_drift", "missing_entry"]),
    "amount_mismatch": (lambda c: run_sql(c, "UPDATE payments SET amount_paise = 9999"), ["amount_mismatch", "balance_drift"]),
    "orphan_entry": (lambda c: run_sql(c, "DELETE FROM payments"), ["balance_drift", "orphan_entry"]),
    "unexpected_entry": (lambda c: run_sql(c, "UPDATE payments SET status = 'declined'"), ["balance_drift", "unexpected_entry"]),
    "missing_refund_entry": (lambda c: run_sql(c, "UPDATE payments SET status = 'refunded'"), ["balance_drift", "missing_entry"]),
}


@pytest.mark.parametrize("kind", ["missing_entry", "amount_mismatch", "orphan_entry", "unexpected_entry",
                                  "missing_refund_entry"])
def test_reconciliation_detects_each_injected_mismatch(client, kind):
    client.post("/api/payments", json=payment_payload())
    assert report(client)["status"] == "clean"
    inject, expected = MISMATCHES[kind]
    inject(client)
    result = report(client)
    assert result["status"] == "mismatched"
    assert sorted(m["kind"] for m in result["mismatches"]) == expected


def test_reconciliation_detects_unbalanced_and_cross_tenant_lines(client):
    client.post("/api/payments", json=payment_payload())
    other = register(client, "Other Store", "Other Owner", "other@example.com")
    run_sql(client, "INSERT INTO journal_entries (tenant_id, currency, source_type, source_id, event, origin, created_at) "
                    "SELECT tenant_id, 'INR', 'payment', 'pay_x', 'capture', 'live', created_at FROM payments")
    run_sql(client, "INSERT INTO journal_lines (entry_id, account_id, debit_paise, credit_paise) "
                    "SELECT (SELECT MAX(id) FROM journal_entries), MAX(id), 5, 0 FROM ledger_accounts")
    assert kinds(client) == ["account_mismatch", "orphan_entry", "unbalanced_entry"]
    # the stray line debits the other tenant's account, so that tenant sees the drift but none of A's entries
    theirs = client.get("/api/ledger/reconciliation", headers=auth(other["access_token"])).json()
    assert [m["kind"] for m in theirs["mismatches"]] == ["balance_drift"]


def test_reconciliation_detects_two_line_entry_with_unequal_sides(client):
    client.post("/api/payments", json=payment_payload())
    run_sql(client, "INSERT INTO journal_entries (tenant_id, currency, source_type, source_id, event, origin, created_at) "
                    "SELECT tenant_id, 'INR', 'payment', 'pay_y', 'capture', 'live', created_at FROM payments")
    for debit, credit in ((5, 0), (0, 3)):
        run_sql(client, "INSERT INTO journal_lines (entry_id, account_id, debit_paise, credit_paise) "
                        f"SELECT (SELECT MAX(id) FROM journal_entries), MIN(id), {debit}, {credit} FROM ledger_accounts")
    assert "unbalanced_entry" in kinds(client)


def test_reconciliation_mismatch_list_is_capped(client, monkeypatch):
    monkeypatch.setattr(ledger, "RECONCILIATION_MAX_MISMATCHES", 2)
    for _ in range(3):
        client.post("/api/payments", json=payment_payload())
    run_sql(client, "UPDATE payments SET status = 'declined'")
    result = report(client)
    assert len(result["mismatches"]) == 2 and result["truncated"] is True


def test_ledger_endpoints_are_owner_only(client):
    _, member_token = make_member(client)
    for path in ("/api/ledger/accounts", "/api/ledger/entries", "/api/ledger/reconciliation"):
        assert client.get(path, headers=auth(member_token)).status_code == 403
        assert client.get(path, headers={"Authorization": ""}).status_code == 401


def test_entry_pagination_is_bounded_and_complete(client):
    for _ in range(5):
        client.post("/api/payments", json=payment_payload())
    for bad in ("limit=0", "limit=201", "before_id=0", f"source_id={'x' * 65}"):
        assert client.get(f"/api/ledger/entries?{bad}").status_code == 422
    seen, cursor = [], None
    while True:
        page = client.get("/api/ledger/entries?limit=2" + (f"&before_id={cursor}" if cursor else "")).json()
        assert len(page["items"]) <= 2
        seen += [e["id"] for e in page["items"]]
        cursor = page["next_before_id"]
        if cursor is None:
            break
    assert seen == sorted(seen, reverse=True) and len(seen) == len(set(seen)) == 5


def test_reconciliation_is_audited_and_rate_limited(client, monkeypatch):
    monkeypatch.setitem(POLICIES, "ledger_reconcile", (1, 3600))
    assert report(client)["status"] == "clean"
    db = session(client)
    event_ = db.scalar(select(AuditEvent).where(AuditEvent.action == "ledger.reconcile"))
    assert event_.outcome == "success" and event_.details == {"status": "clean", "mismatches": 0, "truncated": False}
    db.close()
    assert client.get("/api/ledger/reconciliation").status_code == 429


def alembic_engine(tmp_path, monkeypatch, name="ledger.db"):
    url = f"sqlite:///{tmp_path / name}"
    config = migration_config(url, monkeypatch)
    return config, create_engine(url)


def insert_payment(connection, tenant_id, payment_id, amount, status):
    connection.execute(text(
        "INSERT INTO payments (tenant_id, payment_id, customer_name, customer_email, amount_paise, currency, method,"
        " status, description, created_at, refunded_at) VALUES (:t, :p, 'N', 'n@example.com', :a, 'INR', 'UPI', :s, '',"
        " '2026-01-01 00:00:00', CASE WHEN :s = 'refunded' THEN '2026-01-02 00:00:00' END)"),
        {"t": tenant_id, "p": payment_id, "a": amount, "s": status})


def test_migration_0005_backfills_history_and_is_reversible(tmp_path, monkeypatch):
    config, engine = alembic_engine(tmp_path, monkeypatch)
    command.upgrade(config, "0004_audit_events")
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO tenants (id, name, created_at) VALUES (2, 'Second', CURRENT_TIMESTAMP)"))
        for tenant, pid, amount, status in ((1, "pay_ok", 1000, "succeeded"), (1, "pay_ref", 2500, "refunded"),
                                            (1, "pay_dec", 99, "declined"), (2, "pay_t2", 700, "succeeded")):
            insert_payment(connection, tenant, pid, amount, status)
    command.upgrade(config, "head")
    command.check(config)
    spec = importlib.util.spec_from_file_location("m0005", ROOT / "alembic" / "versions" / "0005_ledger.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def snapshot():
        with engine.connect() as connection:
            return connection.execute(text(
                "SELECT e.source_id, e.event, e.origin, e.reverses_entry_id IS NOT NULL, a.code, l.debit_paise, l.credit_paise"
                " FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id"
                " JOIN ledger_accounts a ON a.id = l.account_id ORDER BY e.id, l.id")).all()

    rows = snapshot()
    assert {(r[0], r[1]) for r in rows} == {("pay_ok", "capture"), ("pay_ref", "capture"), ("pay_ref", "refund"),
                                            ("pay_t2", "capture")}
    assert {r[2] for r in rows} == {"backfill"}
    assert ("pay_ref", "refund", "backfill", True, "customer_payments", 2500, 0) in rows
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT COUNT(*) FROM ledger_accounts")) == 4
    with engine.begin() as connection:  # re-running the backfill posts nothing new
        with Operations.context(MigrationContext.configure(connection)):
            migration._backfill()
    assert snapshot() == rows
    with Session(engine) as db:
        assert [reconcile(db, t)["status"] for t in (1, 2)] == ["clean", "clean"]
    with engine.begin() as connection:
        for statement in ("UPDATE journal_lines SET debit_paise = 1", "DELETE FROM journal_entries",
                          "UPDATE ledger_accounts SET code = 'x'", "DELETE FROM journal_lines"):
            with pytest.raises(DBAPIError, match="append-only"):
                connection.execute(text(statement))
    command.downgrade(config, "0004_audit_events")
    assert not {"ledger_accounts", "journal_entries", "journal_lines"} & set(inspect(engine).get_table_names())
    command.upgrade(config, "head")
    assert snapshot() == rows
    engine.dispose()


def run_workers(target, count):
    errors = []

    def wrapped(index):
        try:
            target(index)
        except Exception as exc:  # surfaced after join so a worker failure fails the test
            errors.append(exc)

    threads = [threading.Thread(target=wrapped, args=(i,)) for i in range(count)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []


@pytest.fixture(params=["sqlite", "postgres"])
def concurrent_engine(request, tmp_path, monkeypatch):
    if request.param == "postgres":
        admin_url = os.environ.get("TEST_POSTGRES_URL")
        if not admin_url:
            pytest.skip("TEST_POSTGRES_URL is not configured")
        name = f"ledger_{uuid.uuid4().hex[:12]}"
        admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        url = admin.url.set(database=name).render_as_string(hide_password=False)
        engine = create_engine(url)
    else:
        url = f"sqlite:///{tmp_path / 'concurrent.db'}"
        engine = create_engine(url, connect_args={"timeout": 30, "check_same_thread": False})

        # SQLite has one writer: take the write lock at BEGIN so contention queues instead of failing with
        # "database is locked". This test therefore shows serialised correctness, not PostgreSQL row-lock behaviour.
        @event.listens_for(engine, "connect")
        def _manual_begin(dbapi_connection, _):
            dbapi_connection.isolation_level = None

        @event.listens_for(engine, "begin")
        def _begin_immediate(connection):
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    command.upgrade(migration_config(url, monkeypatch), "head")
    yield engine
    engine.dispose()
    if request.param == "postgres":
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_concurrent_create_and_refund_keep_ledger_consistent(concurrent_engine):
    factory = sessionmaker(bind=concurrent_engine, autoflush=False, autocommit=False)
    with factory() as db:
        _, user, _, _ = create_tenant_owner(db, "Race Store", "Race Owner", "race@example.com", "race-password-123")
        tenant_id, user_id = user.tenant_id, user.id
    payload = PaymentCreate(customer_name="Racer", customer_email="r@example.com", amount=Decimal("12.00"),
                            method="UPI")
    shared = {}

    def create_and_refund(_):
        with factory() as db:
            payment, _ = create_payment(db, payload, None, tenant_id, user_id)
            refund_payment(db, payment, tenant_id, user_id)

    run_workers(create_and_refund, 6)
    with factory() as db:
        shared["id"] = create_payment(db, payload, None, tenant_id, user_id)[0].id

    def refund_shared(_):
        with factory() as db:
            try:
                refund_payment(db, db.get(Payment, shared["id"]), tenant_id, user_id)
            except ValueError:
                pass  # losing racer on a refund that already completed

    run_workers(refund_shared, 6)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(JournalEntry)) == 14  # 7 payments x (capture + refund)
        result = reconcile(db, tenant_id)
        assert result["status"] == "clean" and result["ledger_net_paise"] == 0
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "payment.refund")) == 7


def test_postgres_rejects_unbalanced_entry_at_commit_and_mutation(tmp_path, monkeypatch):
    admin_url = os.environ.get("TEST_POSTGRES_URL")
    if not admin_url:
        pytest.skip("TEST_POSTGRES_URL is not configured")
    name = f"ledger_trg_{uuid.uuid4().hex[:12]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = admin.url.set(database=name)
    engine = create_engine(url)
    try:
        command.upgrade(migration_config(url.render_as_string(hide_password=False), monkeypatch), "head")
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO tenants (name, created_at) VALUES ('T', now())"))
            tenant_id = connection.scalar(text("SELECT MAX(id) FROM tenants"))
            connection.execute(text("INSERT INTO ledger_accounts (tenant_id, code, currency) VALUES (:t, 'a', 'INR')"),
                               {"t": tenant_id})
        with pytest.raises(DBAPIError, match="not balanced"), engine.begin() as connection:
            entry_id = connection.scalar(text(
                "INSERT INTO journal_entries (tenant_id, currency, source_type, source_id, event, origin, created_at) "
                "VALUES (:t, 'INR', 'payment', 'p', 'capture', 'live', now()) RETURNING id"), {"t": tenant_id})
            connection.execute(text("INSERT INTO journal_lines (entry_id, account_id, debit_paise, credit_paise) "
                                    "SELECT :e, id, 5, 0 FROM ledger_accounts LIMIT 1"), {"e": entry_id})
        with engine.begin() as connection:
            entry_id = connection.scalar(text(
                "INSERT INTO journal_entries (tenant_id, currency, source_type, source_id, event, origin, created_at) "
                "VALUES (:t, 'INR', 'payment', 'q', 'capture', 'live', now()) RETURNING id"), {"t": tenant_id})
            connection.execute(text("INSERT INTO journal_lines (entry_id, account_id, debit_paise, credit_paise) "
                                    "SELECT :e, id, 5, 0 FROM ledger_accounts LIMIT 1"), {"e": entry_id})
            connection.execute(text("INSERT INTO journal_lines (entry_id, account_id, debit_paise, credit_paise) "
                                    "SELECT :e, id, 0, 5 FROM ledger_accounts LIMIT 1"), {"e": entry_id})
        for statement in ("UPDATE journal_lines SET debit_paise = 6 WHERE debit_paise = 5", "DELETE FROM journal_entries",
                          "TRUNCATE journal_lines", "UPDATE ledger_accounts SET code = 'z'"):
            with pytest.raises(DBAPIError, match="append-only"), engine.begin() as connection:
                connection.execute(text(statement))
        command.downgrade(migration_config(url.render_as_string(hide_password=False), monkeypatch), "0004_audit_events")
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
