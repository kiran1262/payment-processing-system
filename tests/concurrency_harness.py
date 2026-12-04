"""Shared machinery for the Phase 6 concurrency and failure-injection tests.

Every worker gets its own database connection (file-backed SQLite in WAL mode, or PostgreSQL through
TEST_POSTGRES_URL), so races are real. SQLite runs pysqlite's default deferred transactions: reads take no lock,
the first write queues behind the single writer (30 s busy timeout) and then sees the winner's committed rows.
That matches PostgreSQL READ COMMITTED for the paths tested here; the one difference is that PostgreSQL waits on
the conflicting row or unique key instead of the whole database. Expected outcomes are therefore the same on
both dialects unless a test says otherwise.
"""
import json
import os
import random
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app import rate_limit
from app.database import enable_sqlite_foreign_keys, get_db
from app.ledger import CAPTURE, REFUND, reconcile
from app.main import app
from app.models import AuditEvent, JournalEntry, Payment, ProviderEvent
from app.provider import sign_payload
from tests.test_migrations import migration_config

REPEAT = int(os.environ.get("CONCURRENCY_REPEAT", "3"))
SECRET = "whsec_concurrency_0123456789"
FIXED_NOW = 2_000_000_000
PASSWORD = "another-secure-password"


@dataclass
class Tenant:
    id: int
    user_id: int
    headers: dict


class Env:
    def __init__(self, dialect, engine, url):
        self.dialect, self.engine, self.url = dialect, engine, url
        self.sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def db(self) -> Session:
        return self.sessions()

    def client(self) -> TestClient:
        return TestClient(app, raise_server_exceptions=False)

    def reset_rate_limits(self):
        with self.engine.begin() as connection:
            connection.execute(text("DELETE FROM rate_limit_buckets"))

    def register(self, email=None, tenant_name="Race Store") -> Tenant:
        self.reset_rate_limits()
        response = self.client().post("/api/auth/register", json={
            "tenant_name": tenant_name, "full_name": "Race Owner",
            "email": email or f"owner-{uuid.uuid4().hex[:10]}@example.com", "password": PASSWORD})
        assert response.status_code == 201, response.text
        body = response.json()
        return Tenant(body["tenant"]["id"], body["user"]["id"], {"Authorization": f"Bearer {body['access_token']}"})


def _sqlite_env(directory):
    url = f"sqlite:///{directory / 'concurrency.db'}"
    engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30}, pool_size=24, max_overflow=0)
    enable_sqlite_foreign_keys(engine)

    @event.listens_for(engine, "connect")
    def _wal(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA journal_mode=WAL")
        dbapi_connection.execute("PRAGMA synchronous=NORMAL")

    return Env("sqlite", engine, url), lambda: engine.dispose()


def _postgres_env():
    admin_url = os.environ.get("TEST_POSTGRES_URL")
    if not admin_url:
        pytest.skip("TEST_POSTGRES_URL is not configured")
    name = f"concurrency_{uuid.uuid4().hex[:12]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = admin.url.set(database=name).render_as_string(hide_password=False)
    engine = create_engine(url, pool_size=24, max_overflow=0)

    def drop():
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()

    return Env("postgresql", engine, url), drop


def build_env(dialect, directory) -> tuple[Env, callable]:
    env, drop = _postgres_env() if dialect == "postgres" else _sqlite_env(directory)
    patch = pytest.MonkeyPatch()
    command.upgrade(migration_config(env.url, patch), "head")

    def override_db():
        db = env.db()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    patch.setenv("PAYMENT_PROVIDER", "mock")
    patch.setenv("MOCK_PROVIDER_WEBHOOK_SECRETS", SECRET)
    # Scenarios that exercise a limit set their own; the rest must never be throttled by accident.
    for action, (_, window) in list(rate_limit.POLICIES.items()):
        patch.setitem(rate_limit.POLICIES, action, (1_000_000, window))

    def close():
        app.dependency_overrides.pop(get_db, None)
        patch.undo()
        drop()

    return env, close


def run_parallel(count, work, timeout=90):
    """Run work(i) in `count` threads released by one barrier; return results or the raised exception per index."""
    barrier = threading.Barrier(count)
    results = [None] * count

    def target(index):
        try:
            barrier.wait(timeout)
            results[index] = work(index)
        except BaseException as exc:  # reported to the caller, which asserts on it
            results[index] = exc

    threads = [threading.Thread(target=target, args=(i,), daemon=True) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout)
    assert not any(thread.is_alive() for thread in threads), "worker threads did not finish (deadlock?)"
    return results


def rendezvous(monkeypatch, owner, name, parties, timeout=15):
    """Make the first `parties` callers of owner.name meet before any proceeds: a deterministic overlap, no sleeps."""
    barrier, lock, arrived = threading.Barrier(parties), threading.Lock(), [0]
    original = getattr(owner, name)

    def wrapper(*args, **kwargs):
        with lock:
            arrived[0] += 1
            first = arrived[0] <= parties
        if first:
            try:
                barrier.wait(timeout)
            except threading.BrokenBarrierError:
                pass
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, wrapper)


def repeat(name, env, scenario):
    """Run scenario(rng, i) REPEAT times; a failure names the seed so the exact run can be replayed."""
    for i in range(REPEAT):
        seed = f"{name}:{i}"
        try:
            scenario(random.Random(seed), i)
        except BaseException as exc:
            raise AssertionError(f"[{name}] dialect={env.dialect} iteration={i}/{REPEAT} seed={seed!r}: {exc}") from exc


@contextmanager
def fault(engine, fragment, exc=None, skip=0, times=1, hook="before_cursor_execute"):
    """Raise on the (skip+1)th statement containing `fragment`; hook='commit' fails the COMMIT itself."""
    state = {"seen": 0, "fired": 0}

    def fail(statement, params):
        raise exc or OperationalError(statement, params, Exception("database is locked"))

    def on_statement(connection, cursor, statement, parameters, context, executemany):
        if fragment in statement:
            state["seen"] += 1
            if state["seen"] > skip and state["fired"] < times:
                state["fired"] += 1
                fail(statement, parameters)

    def on_commit(connection):
        state["seen"] += 1
        if state["seen"] > skip and state["fired"] < times:
            state["fired"] += 1
            fail("COMMIT", None)

    listener = on_commit if hook == "commit" else on_statement
    event.listen(engine, hook, listener)
    try:
        yield state
    finally:
        event.remove(engine, hook, listener)


@contextmanager
def lose_response_after_commit(env, model, **match):
    """The commit succeeds, then the caller sees an error: the client never learns the outcome and retries."""
    state = {"fired": 0}

    def after_flush(session, _):
        session.info["armed"] = session.info.get("armed") or any(
            isinstance(obj, model) and all(getattr(obj, k) == v for k, v in match.items()) for obj in session.new)

    def after_commit(session):
        if session.info.pop("armed", False) and not state["fired"]:
            state["fired"] = 1
            raise OperationalError("COMMIT", None, Exception("connection lost after commit"))

    event.listen(env.sessions, "after_flush", after_flush)
    event.listen(env.sessions, "after_commit", after_commit)
    try:
        yield state
    finally:
        event.remove(env.sessions, "after_flush", after_flush)
        event.remove(env.sessions, "after_commit", after_commit)


def payload(**changes):
    data = {"customer_name": "Taylor Reed", "customer_email": "taylor@example.com", "amount": "45.00",
            "currency": "INR", "method": "UPI", "description": "Concurrency test"}
    return {**data, **changes}


def outcome(response):
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.text


def statuses(results):
    return sorted(r[0] if isinstance(r, tuple) else type(r).__name__ for r in results)


def webhook_body(ref, type="payment.succeeded", event_id=None, amount=4500):
    return json.dumps({"id": event_id or f"evt_{uuid.uuid4().hex[:12]}", "type": type, "created": int(time.time()),
                       "data": {"payment_ref": ref, "amount_paise": amount, "currency": "INR"}}).encode()


def deliver(client, body):
    header = sign_payload(body, SECRET, int(time.time()))
    return outcome(client.post("/api/webhooks/mock", content=body, headers={"X-Mock-Signature": header}))


def provider_payment(env, tenant, key=None, amount="45.00"):
    headers = {**tenant.headers, **({"Idempotency-Key": key} if key else {})}
    response = env.client().post("/api/provider-payments", json=payload(amount=amount), headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def audit_count(env, tenant, action, outcome_="success"):
    with env.db() as db:
        return db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.tenant_id == tenant.id, AuditEvent.action == action, AuditEvent.outcome == outcome_))


def assert_invariants(env, tenant, allow_mismatches=()):
    """The cross-cutting truths that must hold after every scenario, whatever the interleaving was."""
    with env.db() as db:
        report = reconcile(db, tenant.id)
        unexpected = [m for m in report["mismatches"] if m["kind"] not in allow_mismatches]
        assert not unexpected, f"ledger does not reconcile: {unexpected}"
        payments = db.scalars(select(Payment).where(Payment.tenant_id == tenant.id)).all()
        keys = [p.idempotency_key for p in payments if p.idempotency_key]
        assert len(keys) == len(set(keys)), "duplicate payment for one idempotency key"
        for payment in payments:
            entries = db.scalars(select(JournalEntry.event).where(
                JournalEntry.tenant_id == tenant.id, JournalEntry.source_id == payment.payment_id)).all()
            captured = payment.status in ("succeeded", "refunded")
            assert entries.count(CAPTURE) == int(captured), f"{payment.payment_id} {payment.status}: {entries}"
            assert entries.count(REFUND) == int(payment.status == "refunded"), f"{payment.payment_id}: {entries}"

        rows = db.execute(select(AuditEvent.action, AuditEvent.target_id, AuditEvent.details).where(
            AuditEvent.tenant_id == tenant.id, AuditEvent.target_type == "payment",
            AuditEvent.outcome == "success")).all()
        for payment in payments:
            mine = [(action, details) for action, target, details in rows if target == payment.payment_id]
            moved = [d for a, d in mine if a == "payment.provider_event"]
            captures = sum(1 for a, d in mine if a == "payment.create" and d["status"] == "succeeded") + sum(
                1 for d in moved if d["from"] == "pending" and d["to"] in ("succeeded", "refunded"))
            reversals = sum(1 for a, _ in mine if a == "payment.refund") + sum(1 for d in moved if d["to"] == "refunded")
            assert (captures, reversals) == (int(payment.status in ("succeeded", "refunded")),
                                             int(payment.status == "refunded")), \
                f"audit trail {mine} does not explain {payment.payment_id} ({payment.status})"
        assert sum(1 for a, _, _ in rows if a == "payment.create") == len(payments), "create audit events != payments"
        processed = db.scalar(select(func.count()).select_from(ProviderEvent).where(
            ProviderEvent.tenant_id == tenant.id, ProviderEvent.status == "processed"))
        assert processed == sum(1 for a, _, _ in rows if a == "payment.provider_event"), "provider events != audit"
        known = {p.payment_id for p in payments}
        targets = {target for _, target, _ in rows}
        assert targets <= known, f"audit event for a payment that does not exist: {targets - known}"
