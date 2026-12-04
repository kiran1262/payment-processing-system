"""Phase 6 failure injection: a fault at every write step and at the commit must leave nothing half-done, and the
client's retry (same Idempotency-Key, same webhook delivery) must finish the work exactly once."""
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import rate_limit, webhooks
from app.models import AuditEvent, JournalEntry, Payment, ProviderEvent
from app.provider import REFUNDED, ParsedEvent, PaymentEventData
from tests.concurrency_harness import (
    FIXED_NOW, assert_invariants, audit_count, deliver, fault, lose_response_after_commit, outcome, payload,
    provider_payment, run_parallel, webhook_body,
)

pytestmark = pytest.mark.concurrency
DUP = IntegrityError("INSERT", {}, Exception("duplicate key"))
LEDGER_AND_AUDIT = {
    "entry-insert-locked": dict(fragment="INSERT INTO journal_entries"),
    "line-insert-locked": dict(fragment="INSERT INTO journal_lines"),
    "audit-insert-locked": dict(fragment="INSERT INTO audit_events"),
    "audit-insert-integrity": dict(fragment="INSERT INTO audit_events", exc=DUP),
    # skip=1: the rate limiter's own commit comes first and must succeed
    "commit-fails": dict(fragment="", hook="commit", skip=1),
}


def totals(env, tenant):
    with env.db() as db:
        count = lambda model: db.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant.id))
        return count(Payment), count(JournalEntry), count(AuditEvent), count(ProviderEvent)


def create(env, tenant, key, **changes):
    return outcome(env.client().post("/api/payments", json=payload(**changes), headers={**tenant.headers, "Idempotency-Key": key}))


def status_of(env, tenant, payment_id):
    with env.db() as db:
        return db.scalar(select(Payment.status).where(Payment.tenant_id == tenant.id, Payment.payment_id == payment_id))


@pytest.mark.parametrize("point", ["payment-insert-locked", *LEDGER_AND_AUDIT])
def test_fault_while_creating_leaves_nothing_and_the_retry_makes_one_payment(env, point):
    tenant = env.register()
    spec = {"payment-insert-locked": dict(fragment="INSERT INTO payments"), **LEDGER_AND_AUDIT}[point]
    before = totals(env, tenant)
    with fault(env.engine, **spec) as state:
        status, body = create(env, tenant, "retry-me")
    assert state["fired"] == 1 and status == 500 and body == {"detail": "Payment could not be processed."}
    assert totals(env, tenant) == before
    status, body = create(env, tenant, "retry-me")
    assert (status, body["idempotent_replay"]) == (201, False)
    assert totals(env, tenant)[0] == 1
    assert_invariants(env, tenant)


def test_lost_response_after_a_committed_create_is_replayed_not_duplicated(env):
    tenant = env.register()
    with lose_response_after_commit(env, Payment, idempotency_key="lost") as state:
        assert create(env, tenant, "lost")[0] == 500
    assert state["fired"] == 1 and totals(env, tenant)[0] == 1
    status, body = create(env, tenant, "lost")
    assert (status, body["idempotent_replay"]) == (201, True)
    assert totals(env, tenant)[0] == 1
    assert_invariants(env, tenant)


@pytest.mark.parametrize("point", ["status-update-locked", *LEDGER_AND_AUDIT])
def test_fault_while_refunding_changes_nothing_and_the_retry_reverses_once(env, point):
    tenant = env.register()
    paid = create(env, tenant, "to-refund")[1]["payment_id"]
    before = totals(env, tenant)
    spec = {"status-update-locked": dict(fragment="UPDATE payments SET"), **LEDGER_AND_AUDIT}[point]
    with fault(env.engine, **spec) as state:
        response = env.client().post(f"/api/payments/{paid}/refund", headers=tenant.headers)
    assert state["fired"] == 1 and response.status_code == 500, response.text
    assert status_of(env, tenant, paid) == "succeeded" and totals(env, tenant) == before
    assert_invariants(env, tenant)
    assert env.client().post(f"/api/payments/{paid}/refund", headers=tenant.headers).status_code == 200
    assert audit_count(env, tenant, "payment.refund") == 1
    assert_invariants(env, tenant)


@pytest.mark.parametrize("point", [
    "INSERT INTO provider_events", "UPDATE payments SET", "INSERT INTO journal_entries", "INSERT INTO journal_lines",
    "INSERT INTO audit_events", "UPDATE provider_events SET"])
def test_fault_while_processing_a_webhook_rolls_back_and_the_redelivery_completes_once(env, point):
    tenant = env.register()
    ref = provider_payment(env, tenant)["provider_payment_ref"]
    body = webhook_body(ref)
    with fault(env.engine, point) as state:
        assert deliver(env.client(), body) == (500, {"detail": "Webhook could not be processed."})
    assert state["fired"] == 1
    stored = point != "INSERT INTO provider_events"  # the event row commits before processing starts
    with env.db() as db:
        assert db.scalars(select(ProviderEvent.status).where(ProviderEvent.payment_ref == ref)).all() == (
            ["received"] if stored else [])
        assert db.scalar(select(Payment.status).where(Payment.tenant_id == tenant.id)) == "pending"
        assert db.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.tenant_id == tenant.id)) == 0
    assert deliver(env.client(), body) == (200, {"status": "processed"})
    assert deliver(env.client(), body) == (200, {"status": "duplicate"})
    assert_invariants(env, tenant)


def test_lost_response_after_a_committed_webhook_redelivers_as_duplicate(env):
    tenant = env.register()
    ref = provider_payment(env, tenant)["provider_payment_ref"]
    body = webhook_body(ref)
    with lose_response_after_commit(env, AuditEvent, action="payment.provider_event") as state:
        assert deliver(env.client(), body)[0] == 500
    assert state["fired"] == 1
    assert deliver(env.client(), body) == (200, {"status": "duplicate"})
    assert_invariants(env, tenant)


def test_racing_redeliveries_of_a_stuck_received_event_complete_it_exactly_once(env):
    tenant = env.register()
    ref = provider_payment(env, tenant)["provider_payment_ref"]
    body = webhook_body(ref)
    with fault(env.engine, "UPDATE payments SET"):
        assert deliver(env.client(), body)[0] == 500
    clients = [env.client() for _ in range(8)]
    results = run_parallel(8, lambda w: deliver(clients[w], body))
    answers = [r[1].get("status") if r[0] == 200 else r[0] for r in results]
    assert answers.count("processed") == 1 and set(answers) <= {"processed", "duplicate", 500}, answers
    assert deliver(clients[0], body)[1] == {"status": "duplicate"}
    assert_invariants(env, tenant)


def test_process_killed_between_steps_is_recovered_by_the_retry(env, monkeypatch):
    class Killed(BaseException):
        """Stands in for SIGKILL: nothing after the raise runs, not even except Exception handlers."""

    tenant = env.register()
    ref = provider_payment(env, tenant)["provider_payment_ref"]
    event = ParsedEvent("evt_killed", REFUNDED, PaymentEventData(payment_ref=ref, amount_paise=4500, currency="INR"))

    def die(*_):
        raise Killed

    with monkeypatch.context() as mp:
        mp.setattr(webhooks, "post_refund", die)  # capture is staged and flushed; the reversing step never lands
        db = env.db()
        with pytest.raises(Killed):
            webhooks.process_webhook(db, "mock", event, "h" * 64)
        db.close()  # the connection is dropped without commit, as when the worker dies
    with env.db() as db:
        assert db.scalar(select(ProviderEvent.status).where(ProviderEvent.provider_event_id == "evt_killed")) == "received"
        assert db.scalar(select(Payment.status).where(Payment.tenant_id == tenant.id)) == "pending"
    assert totals(env, tenant)[1] == 0
    with env.db() as db:
        assert webhooks.process_webhook(db, "mock", event, "h" * 64) == "processed"
    assert_invariants(env, tenant)
    with env.db() as db:
        assert db.scalar(select(Payment.status).where(Payment.tenant_id == tenant.id)) == "refunded"


def test_limiter_storage_failure_stops_the_request_before_any_business_write(env, monkeypatch):
    monkeypatch.setattr(rate_limit, "time", lambda: FIXED_NOW)
    tenant = env.register()
    before = totals(env, tenant)
    with fault(env.engine, "rate_limit_buckets") as state:
        response = env.client().post("/api/payments", json=payload(), headers=tenant.headers)
    assert state["fired"] == 1 and response.status_code == 503 and response.headers["Retry-After"] == "5"
    assert totals(env, tenant) == before
    assert env.client().post("/api/payments", json=payload(), headers=tenant.headers).status_code == 201
    assert_invariants(env, tenant)
