"""Phase 6 race scenarios. Each runs REPEAT times on fresh data with real threads and its own connections.

Dialects: SQLite (file, WAL) always; PostgreSQL when TEST_POSTGRES_URL is set. See docs/phase-6 for the expected
outcome of every scenario per dialect.
"""
import json

import pytest
from sqlalchemy import func, select, text

from app import main as app_main
from app import rate_limit, services, webhooks
from app.models import AuthSession, Payment, ProviderEvent, Tenant
from app.provider import REFUNDED, SUCCEEDED, ParsedEvent, PaymentEventData
from app.rate_limit import consume_rate_limit
from tests.concurrency_harness import (
    FIXED_NOW, PASSWORD, assert_invariants, audit_count, deliver, outcome, payload, provider_payment,
    rendezvous, repeat, run_parallel, statuses, webhook_body,
)

pytestmark = pytest.mark.concurrency
N = 12


def create(client, tenant, key, **changes):
    return outcome(client.post("/api/payments", json=payload(**changes), headers={**tenant.headers, "Idempotency-Key": key}))


def payment_rows(env, tenant):
    with env.db() as db:
        return db.scalars(select(Payment).where(Payment.tenant_id == tenant.id).order_by(Payment.id)).all()


def event_for(payment_ref, type, event_id, amount=4500):
    data = PaymentEventData(payment_ref=payment_ref, amount_paise=amount, currency="INR")
    return ParsedEvent(event_id, type, data)


def test_identical_creates_with_one_key_make_one_payment_and_replay(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(N)]
        with pytest.MonkeyPatch.context() as mp:
            rendezvous(mp, services, "post_capture", N)  # all workers have checked "no such key" before any inserts
            results = run_parallel(N, lambda w: create(clients[w], tenant, f"k-{i}"))
        assert statuses(results) == [201] * N, results
        assert len({body["payment_id"] for _, body in results}) == 1
        assert sorted(body["idempotent_replay"] for _, body in results) == [False] + [True] * (N - 1)
        assert len(payment_rows(env, tenant)) == 1
        assert_invariants(env, tenant)

    repeat("identical_creates", env, scenario)


def test_same_key_with_different_payloads_409s_everyone_but_the_winners_replays(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(N)]
        amounts = [rng.choice(["45.00", "46.00"]) for _ in range(N)]
        with pytest.MonkeyPatch.context() as mp:
            rendezvous(mp, services, "post_capture", N)
            results = run_parallel(N, lambda w: create(clients[w], tenant, f"k-{i}", amount=amounts[w]))
        (winner,) = payment_rows(env, tenant)
        won = f"{winner.amount_paise / 100:.2f}"
        for amount, (status, body) in zip(amounts, results):
            assert status == (201 if amount == won else 409), (amount, won, status, body)
        assert_invariants(env, tenant)

    repeat("same_key_different_payload", env, scenario)


def test_provider_creates_with_one_key_make_one_pending_payment(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(N)]
        headers = {**tenant.headers, "Idempotency-Key": f"p-{i}"}
        with pytest.MonkeyPatch.context() as mp:
            rendezvous(mp, services, "record_event", N)
            results = run_parallel(N, lambda w: outcome(clients[w].post("/api/provider-payments", json=payload(), headers=headers)))
        assert statuses(results) == [201] * N, results
        assert len({body["provider_payment_ref"] for _, body in results}) == 1
        assert len(payment_rows(env, tenant)) == 1
        assert_invariants(env, tenant)

    repeat("provider_creates", env, scenario)


def test_concurrent_refunds_reverse_exactly_once_and_all_callers_see_refunded(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(8)]
        paid = outcome(clients[0].post("/api/payments", json=payload(), headers=tenant.headers))[1]["payment_id"]
        results = run_parallel(8, lambda w: outcome(clients[w].post(f"/api/payments/{paid}/refund", headers=tenant.headers)))
        # Refund is idempotent by design: the losers re-read the refunded row and return it (200), not 409.
        assert statuses(results) == [200] * 8, results
        assert {body["status"] for _, body in results} == {"refunded"}
        assert audit_count(env, tenant, "payment.refund") == 1
        assert_invariants(env, tenant)

    repeat("concurrent_refunds", env, scenario)


def test_webhook_duplicate_storm_is_processed_once(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(10)]
        ref = provider_payment(env, tenant)["provider_payment_ref"]
        body = webhook_body(ref)
        results = run_parallel(10, lambda w: [deliver(clients[w], body) for _ in range(5)])
        flat = [r for batch in results for r in batch]
        assert len(flat) == 50 and all(isinstance(r, tuple) for r in flat), results
        answers = [r[1].get("status") if r[0] == 200 else r[0] for r in flat]
        assert answers.count("processed") == 1, answers
        # Overlapping deliveries may get a retryable 500; nothing else and never a second effect.
        assert set(answers) <= {"processed", "duplicate", 500}, answers
        assert deliver(clients[0], body)[1] == {"status": "duplicate"}
        with env.db() as db:
            assert db.scalar(select(func.count()).select_from(ProviderEvent).where(ProviderEvent.payment_ref == ref)) == 1
        assert payment_rows(env, tenant)[0].status == "succeeded"
        assert_invariants(env, tenant)

    repeat("webhook_storm", env, scenario)


def test_two_workers_inside_one_event_only_one_applies_and_the_loser_retries_cleanly(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client(), env.client()]
        ref = provider_payment(env, tenant)["provider_payment_ref"]
        body = webhook_body(ref)
        with pytest.MonkeyPatch.context() as mp:
            rendezvous(mp, webhooks, "_step", 2)  # both workers hold the same 'received' row and a pending payment
            results = run_parallel(2, lambda w: deliver(clients[w], body))
        assert statuses(results) == [200, 500], results
        assert [r for r in results if r[0] == 500][0][1] == {"detail": "Webhook could not be processed."}
        assert deliver(clients[0], body) == (200, {"status": "duplicate"})
        assert_invariants(env, tenant)

    repeat("two_workers_one_event", env, scenario)


def test_success_and_refund_events_racing_for_one_payment_settle_to_refunded(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client(), env.client()]
        ref = provider_payment(env, tenant)["provider_payment_ref"]
        bodies = [webhook_body(ref, SUCCEEDED), webhook_body(ref, REFUNDED)]
        with pytest.MonkeyPatch.context() as mp:
            rendezvous(mp, webhooks, "_step", 2)
            results = run_parallel(2, lambda w: deliver(clients[w], bodies[w]))
        for w, result in enumerate(results):
            assert result[0] in (200, 500), results
            if result[0] == 500:  # the provider retries a 500; the retry must now settle
                assert deliver(clients[w], bodies[w])[0] == 200
        assert payment_rows(env, tenant)[0].status == "refunded"
        assert_invariants(env, tenant)

    repeat("out_of_order_events", env, scenario)


def test_provider_refund_event_racing_the_service_refund_reverses_once(env):
    def scenario(rng, i):
        tenant = env.register()
        ref = provider_payment(env, tenant)["provider_payment_ref"]
        assert deliver(env.client(), webhook_body(ref))[1] == {"status": "processed"}
        payment = payment_rows(env, tenant)[0]
        event, event_id = event_for(ref, REFUNDED, f"evt_race_{i}"), f"evt_race_{i}"

        def service_refund():
            with env.db() as db:
                return services.refund_payment(db, db.get(Payment, payment.id), tenant.id, tenant.user_id).status

        def webhook():
            with env.db() as db:
                try:
                    return webhooks.process_webhook(db, "mock", event, "h" * 64)
                except webhooks.ConcurrentUpdate:
                    db.rollback()
                    return "conflict"

        work = [service_refund, webhook]
        order = rng.sample(range(2), 2)
        results = run_parallel(2, lambda w: work[order[w]]())
        assert not [r for r in results if isinstance(r, BaseException)], results
        if "conflict" in results:  # the redelivery of the same event must now be a harmless stale transition
            with env.db() as db:
                assert webhooks.process_webhook(db, "mock", event, "h" * 64) == "ignored"
        # The route never lets a provider payment take the service refund path; if it wins here, our refunded status
        # outruns the provider's last processed event and reconciliation rightly flags that one divergence.
        assert_invariants(env, tenant, allow_mismatches=("provider_status_mismatch",))
        assert payment_rows(env, tenant)[0].status == "refunded"

    repeat("webhook_vs_service_refund", env, scenario)


def test_reconciliation_follows_processing_order_not_receipt_order(env):
    tenant = env.register()
    ref = provider_payment(env, tenant)["provider_payment_ref"]
    refund, success = event_for(ref, REFUNDED, "evt_first_in"), event_for(ref, SUCCEEDED, "evt_second_in")
    with env.db() as db:
        webhooks._store(db, "mock", refund, "a" * 64)  # received first, so it gets the lower row id ...
    for event in (success, refund):  # ... but is applied last, as when two workers overtake each other
        with env.db() as db:
            assert webhooks.process_webhook(db, "mock", event, "a" * 64 if event is refund else "b" * 64) == "processed"
    assert_invariants(env, tenant)


def test_concurrent_registrations_with_one_email_create_one_tenant(env):
    def scenario(rng, i):
        env.reset_rate_limits()
        email, clients = f"same-{i}@example.com", [env.client() for _ in range(8)]
        with env.db() as db:
            before = db.scalar(select(func.count()).select_from(Tenant))
        results = run_parallel(8, lambda w: outcome(clients[w].post("/api/auth/register", json={
            "tenant_name": f"Store {w}", "full_name": "Owner", "email": email, "password": PASSWORD})))
        assert statuses(results) == [201] + [409] * 7, results
        with env.db() as db:  # the losers' half-built tenants (and ledger accounts) rolled back with them
            assert db.scalar(select(func.count()).select_from(Tenant)) == before + 1
            assert db.scalar(select(func.count()).select_from(AuthSession)) >= 1

    repeat("registrations", env, scenario)


def test_rate_limit_counter_is_atomic_across_connections(env, monkeypatch):
    monkeypatch.setitem(rate_limit.POLICIES, "refund", (7, 60))

    def scenario(rng, i):
        identity = f"burst-{env.dialect}-{i}"

        def worker(w):
            with env.db() as db:
                return [consume_rate_limit(db, "refund", identity, now=FIXED_NOW)[0] for _ in range(3)]

        results = run_parallel(12, worker)
        allowed = sum(sum(r) for r in results)
        assert allowed == 7, f"{allowed} requests admitted for a limit of 7: {results}"
        with env.db() as db:
            count = db.scalar(text("SELECT request_count FROM rate_limit_buckets WHERE bucket_key = :k"),
                              {"k": rate_limit._bucket_digest("refund", identity)})
        assert count == 36, "an increment was lost"

    repeat("rate_limit_atomic", env, scenario)


def test_http_burst_never_admits_more_than_the_limit(env, monkeypatch):
    monkeypatch.setitem(rate_limit.POLICIES, "payment_create", (6, 60))
    monkeypatch.setattr(rate_limit, "time", lambda: FIXED_NOW)  # one fixed window: tolerance is exactly zero

    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(12)]
        results = run_parallel(12, lambda w: create(clients[w], tenant, f"burst-{i}-{w}"))
        assert statuses(results) == [201] * 6 + [429] * 6, results
        assert len(payment_rows(env, tenant)) == 6
        assert_invariants(env, tenant)

    repeat("http_burst", env, scenario)


def test_login_budget_holds_under_a_concurrent_guessing_burst(env, monkeypatch):
    monkeypatch.setitem(rate_limit.POLICIES, "login_account", (3, 900))
    monkeypatch.setattr(rate_limit, "time", lambda: FIXED_NOW)

    def scenario(rng, i):
        email = f"victim-{i}@example.com"
        env.register(email=email)
        clients = [env.client() for _ in range(10)]
        results = run_parallel(10, lambda w: outcome(clients[w].post(
            "/api/auth/login", json={"email": email, "password": f"wrong-password-{w}"})))
        assert statuses(results) == [401] * 3 + [429] * 7, results
        # The budget also locks out the real owner: documented trade-off of per-account throttling.
        assert outcome(clients[0].post("/api/auth/login", json={"email": email, "password": PASSWORD}))[0] == 429

    repeat("login_burst", env, scenario)


def test_audit_export_during_writes_is_bounded_and_consistent(env):
    def scenario(rng, i):
        tenant = env.register()
        clients = [env.client() for _ in range(5)]

        def worker(w):
            if w == 0:
                return [clients[0].get("/api/audit-events/export", headers=tenant.headers) for _ in range(4)]
            return [create(clients[w], tenant, f"x-{i}-{w}-{n}") for n in range(3)]

        results = run_parallel(5, worker)
        known = {p.payment_id for p in payment_rows(env, tenant)}
        assert len(known) == 12
        for response in results[0]:
            assert response.status_code == 200 and response.headers["X-Export-Truncated"] == "false"
            rows = [json.loads(line) for line in response.text.splitlines()]
            ids = [r["id"] for r in rows]
            assert ids == sorted(set(ids), reverse=True) and len(rows) <= 5000
            assert {r["tenant_id"] for r in rows} == {tenant.id}
            # No audit row may describe a payment the database does not have.
            assert {r["target_id"] for r in rows if r["action"] == "payment.create"} <= known
        assert_invariants(env, tenant)

    repeat("audit_export", env, scenario)


def test_concurrent_logouts_audit_one_revocation(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(2)]
        with pytest.MonkeyPatch.context() as mp:
            rendezvous(mp, app_main, "update", 2)  # both have read the live session before either revokes it
            results = run_parallel(2, lambda w: clients[w].post("/api/auth/logout", headers=tenant.headers).status_code)
        assert results == [204, 204]
        assert audit_count(env, tenant, "auth.logout") == 1
        assert clients[0].get("/api/auth/me", headers=tenant.headers).status_code == 401

    repeat("double_logout", env, scenario)


def test_requests_racing_a_logout_never_error(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(6)]
        results = run_parallel(6, lambda w: clients[w].post("/api/auth/logout", headers=tenant.headers).status_code
                               if w == 0 else clients[w].get("/api/auth/me", headers=tenant.headers).status_code)
        assert set(results) <= {200, 204, 401}, results
        assert clients[1].get("/api/auth/me", headers=tenant.headers).status_code == 401

    repeat("logout_vs_requests", env, scenario)


def test_seeded_mixed_workload_keeps_the_ledger_balanced(env):
    def scenario(rng, i):
        tenant, clients = env.register(), [env.client() for _ in range(8)]
        seeded = [create(clients[0], tenant, f"seed-{i}-{n}", amount=f"{10 + n}.00")[1]["payment_id"] for n in range(4)]
        plan = [(rng.choice(["create", "refund", "refund"]), rng.choice(seeded)) for _ in range(16)]

        def worker(w):
            out = []
            for n, (op, pid) in enumerate(plan[w * 2:w * 2 + 2]):
                if op == "create":
                    out.append(create(clients[w], tenant, f"mix-{i}-{w}-{n}", amount=f"{20 + w}.00")[0])
                else:
                    out.append(outcome(clients[w].post(f"/api/payments/{pid}/refund", headers=tenant.headers))[0])
            return out

        results = run_parallel(8, worker)
        assert {s for batch in results for s in batch} == {200, 201}, results
        assert_invariants(env, tenant)

    repeat("mixed_workload", env, scenario)


def test_migrations_round_trip_with_data_present(env, tmp_path, monkeypatch):
    from alembic import command
    from tests.concurrency_harness import _postgres_env, _sqlite_env
    from tests.test_migrations import migration_config

    fresh, drop = _postgres_env() if env.dialect == "postgresql" else _sqlite_env(tmp_path)
    config = migration_config(fresh.url, monkeypatch)
    try:
        command.upgrade(config, "0004_audit_events")
        with fresh.engine.begin() as connection:
            for pid, amount, status in (("pay_a", 1000, "succeeded"), ("pay_b", 2500, "refunded"), ("pay_c", 99, "declined")):
                connection.execute(text(
                    "INSERT INTO payments (tenant_id, payment_id, customer_name, customer_email, amount_paise, currency,"
                    " method, status, description, created_at) VALUES (1, :p, 'C', 'c@example.com', :a, 'INR', 'UPI',"
                    " :s, '', CURRENT_TIMESTAMP)"), {"p": pid, "a": amount, "s": status})

        def snapshot():
            with fresh.engine.connect() as connection:
                return connection.execute(text(
                    "SELECT e.source_id, e.event, e.origin, l.debit_paise, l.credit_paise FROM journal_lines l"
                    " JOIN journal_entries e ON e.id = l.entry_id ORDER BY e.source_id, e.event, l.debit_paise")).all()

        for _ in range(2):  # upgrade -> downgrade -> upgrade with the payments still present
            command.upgrade(config, "head")
            command.upgrade(config, "head")  # a second upgrade is a no-op
            rows = snapshot()
            assert len(rows) == 6 and {r[2] for r in rows} == {"backfill"}
            command.downgrade(config, "0004_audit_events")
        command.upgrade(config, "head")
        assert snapshot() == rows
        with fresh.engine.connect() as connection:
            assert connection.scalar(text("SELECT COUNT(*) FROM payments")) == 3
    finally:
        drop()
