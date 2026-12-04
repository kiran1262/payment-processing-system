import json
import logging
import os
import sys
import time
import uuid

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app import webhooks
from app.models import AuditEvent, Payment, ProviderEvent, Tenant
from app.provider import FAILED, REFUNDED, SIGNATURE_HEADER, SUCCEEDED, load_settings, sign_payload
from app.rate_limit import POLICIES
from tests.test_audit import fail_commit_with_audit_event  # noqa: F401 (fixture)
from tests.test_auth_tenants import auth, payment_payload, register
from tests.test_ledger import balances, counts, kinds, report, run_sql, session
from tests.test_migrations import migration_config

NEW, OLD = "whsec_new_0123456789abcdef", "whsec_old_0123456789abcdef"
URL = "/api/webhooks/mock"
REJECTED = {"detail": "Webhook rejected"}


@pytest.fixture()
def pclient(client, monkeypatch):
    monkeypatch.setenv("PAYMENT_PROVIDER", "mock")
    monkeypatch.setenv("MOCK_PROVIDER_WEBHOOK_SECRETS", f"{NEW},{OLD}")
    return client


def new_payment(client, **changes):
    response = client.post("/api/provider-payments", json=payment_payload(**changes))
    assert response.status_code == 201, response.text
    return response.json()


def body_of(ref, type=SUCCEEDED, id=None, amount=4500, **extra):
    return {"id": id or f"evt_{uuid.uuid4().hex[:12]}", "type": type, "created": int(time.time()),
            "data": {"payment_ref": ref, "amount_paise": amount, "currency": "INR"}, **extra}


def raw(body) -> bytes:
    return body if isinstance(body, bytes) else json.dumps(body).encode()


def deliver(client, body, secret=NEW, timestamp=None, header=None, headers=None):
    payload = raw(body)
    if header is None:
        header = sign_payload(payload, secret, int(time.time()) if timestamp is None else timestamp)
    # An empty Authorization proves the endpoint does not depend on a user session.
    sent = headers if headers is not None else [(SIGNATURE_HEADER, header)]
    return client.post(URL, content=payload, headers=[("Authorization", ""), *sent])


def payment_row(client, payment_id):
    db = session(client)
    try:
        return db.execute(select(Payment.status, Payment.tenant_id).where(Payment.payment_id == payment_id)).one()
    finally:
        db.close()


def rows(client, model):
    db = session(client)
    try:
        return db.scalars(select(model).order_by(model.id)).all()
    finally:
        db.close()


def untouched(client, payment, events=0):
    assert payment_row(client, payment["payment_id"]).status == "pending"
    assert counts(client) == (0, 0)
    assert len(rows(client, ProviderEvent)) == events


def test_provider_path_is_off_by_default_and_simulation_still_works(client):
    assert client.post("/api/provider-payments", json=payment_payload()).status_code == 404
    assert client.post(URL, content=b"{}").status_code == 404
    simulated = client.post("/api/payments", json=payment_payload())
    assert simulated.status_code == 201 and simulated.json()["status"] == "succeeded"
    assert simulated.json()["provider"] is None and counts(client) == (1, 2)


def test_unknown_provider_is_a_plain_404(pclient):
    assert pclient.post("/api/webhooks/stripe", content=b"{}").status_code == 404


def test_valid_signature_settles_the_payment_ledger_audit_and_event_together(pclient):
    payment = new_payment(pclient)
    assert payment["status"] == "pending" and payment["provider_payment_ref"].startswith("pi_mock_")
    assert counts(pclient) == (0, 0)
    response = deliver(pclient, body_of(payment["provider_payment_ref"]))
    assert response.status_code == 200 and response.json() == {"status": "processed"}
    row = payment_row(pclient, payment["payment_id"])
    assert row.status == "succeeded"
    assert counts(pclient) == (1, 2)
    assert balances(pclient)["customer_payments"]["balance_paise"] == -4500
    (event,) = rows(pclient, ProviderEvent)
    assert (event.status, event.tenant_id, event.reason) == ("processed", row.tenant_id, None)
    assert event.processed_at is not None and len(event.payload_sha256) == 64
    audit = [a for a in rows(pclient, AuditEvent) if a.action == "payment.provider_event"]
    assert [(a.outcome, a.tenant_id, a.target_id) for a in audit] == [("success", row.tenant_id, payment["payment_id"])]
    assert audit[0].details == {"event_type": SUCCEEDED, "from": "pending", "to": "succeeded"}
    assert report(pclient)["status"] == "clean"


TAMPERING = {
    "missing_header": dict(headers=[]),
    "wrong_secret": dict(secret="whsec_attacker_0123456789ab"),
    "stale": dict(timestamp=-301),
    "future": dict(timestamp=301),
    "garbage": dict(header="garbage"),
    "empty_parts": dict(header="t=,v1="),
    "non_numeric_timestamp": dict(header="t=abc,v1=" + "a" * 64),
    "wrong_scheme": dict(header="t=%(now)s,v0=" + "a" * 64),
    "uppercase_hex": dict(upper=True),
    "odd_length_hex": dict(trim=1),
    "truncated": dict(trim=32),
    "no_v1": dict(header="t=%(now)s"),
    "double_timestamp": dict(double_t=True),
    "double_header": dict(double_header=True),
}


@pytest.mark.parametrize("name", sorted(TAMPERING))
def test_each_signature_tampering_variant_is_rejected_without_detail_or_effect(pclient, name):
    payment = new_payment(pclient)
    payload = raw(body_of(payment["provider_payment_ref"]))
    spec, now = dict(TAMPERING[name]), int(time.time())
    timestamp = now + spec.get("timestamp", 0)
    header = spec.get("header")
    if header is None:
        header = sign_payload(payload, spec.get("secret", NEW), timestamp)
    header = header.replace("%(now)s", str(now))
    if spec.get("upper"):
        header = header.upper().replace("T=", "t=").replace("V1=", "v1=")
    if "trim" in spec:
        header = header[:-spec["trim"]]
    if spec.get("double_t"):
        header = f"t={now}," + header
    sent = [(SIGNATURE_HEADER, header)]
    if spec.get("double_header"):
        sent = [(SIGNATURE_HEADER, header), (SIGNATURE_HEADER, header)]
    if "headers" in spec:
        sent = spec["headers"]
    response = deliver(pclient, payload, header=header, headers=sent)
    assert response.status_code == 400 and response.json() == REJECTED
    untouched(pclient, payment)
    (denied,) = [a for a in rows(pclient, AuditEvent) if a.action == "webhook.verify"]
    assert denied.outcome == "denied" and denied.tenant_id is None and "reason" in denied.details


def test_body_changed_after_signing_is_rejected(pclient):
    payment = new_payment(pclient)
    ref = payment["provider_payment_ref"]
    header = sign_payload(raw(body_of(ref, id="evt_a")), NEW, int(time.time()))
    response = deliver(pclient, body_of(ref, id="evt_b"), header=header)
    assert response.status_code == 400 and response.json() == REJECTED
    untouched(pclient, payment)


def test_signature_is_checked_before_json_is_parsed(pclient):
    payment = new_payment(pclient)
    response = deliver(pclient, b"{not json", secret="whsec_attacker_0123456789ab")
    assert response.status_code == 400 and response.json() == REJECTED
    (denied,) = [a for a in rows(pclient, AuditEvent) if a.action == "webhook.verify"]
    assert denied.details["reason"] == "signature_mismatch"
    untouched(pclient, payment)


@pytest.mark.parametrize("payload", [
    b"{not json", b"\xff\xfe", b"[]", b'{"id": "e1", "id": "e2", "type": "x", "created": 1, "data": {}}',
    b'{"id": "e1", "type": "x", "created": NaN, "data": {}}', b'{"id": "e1", "type": "x", "created": 1}',
    b'{"id": "e 1", "type": "x", "created": 1, "data": {}}', b'{"id": "e1", "type": "x", "created": "1", "data": {}}',
    json.dumps(body_of("pi_x", amount=0)).encode(), json.dumps(body_of("pi_x", amount=True)).encode(),
    json.dumps(body_of("pi bad")).encode(),
])
def test_validly_signed_but_malformed_payload_is_rejected_and_audited_as_failed(pclient, payload):
    response = deliver(pclient, payload)
    assert response.status_code == 400 and response.json() == REJECTED
    assert rows(pclient, ProviderEvent) == []
    (event,) = [a for a in rows(pclient, AuditEvent) if a.action == "webhook.verify"]
    assert (event.outcome, event.details) == ("failed", {"reason": "payload_invalid"})


def test_secret_rotation_accepts_both_active_secrets_and_rejects_a_removed_one(pclient, monkeypatch):
    first, second = new_payment(pclient), new_payment(pclient)
    assert deliver(pclient, body_of(first["provider_payment_ref"]), secret=OLD).status_code == 200
    assert deliver(pclient, body_of(second["provider_payment_ref"]), secret=NEW).status_code == 200
    third = new_payment(pclient)
    monkeypatch.setenv("MOCK_PROVIDER_WEBHOOK_SECRETS", NEW)
    assert deliver(pclient, body_of(third["provider_payment_ref"]), secret=OLD).status_code == 400
    assert payment_row(pclient, third["payment_id"]).status == "pending"
    assert deliver(pclient, body_of(third["provider_payment_ref"]), secret=NEW).status_code == 200


def test_replaying_an_event_id_is_a_no_op_200(pclient):
    payment = new_payment(pclient)
    body = body_of(payment["provider_payment_ref"], id="evt_replay")
    assert deliver(pclient, body).json() == {"status": "processed"}
    before = (counts(pclient), len(rows(pclient, AuditEvent)), len(rows(pclient, ProviderEvent)))
    for _ in range(3):
        again = deliver(pclient, body)
        assert again.status_code == 200 and again.json() == {"status": "duplicate"}
    assert (counts(pclient), len(rows(pclient, AuditEvent)), len(rows(pclient, ProviderEvent))) == before
    assert payment_row(pclient, payment["payment_id"]).status == "succeeded"


def test_event_id_reused_with_different_content_is_rejected(pclient):
    payment = new_payment(pclient)
    ref = payment["provider_payment_ref"]
    assert deliver(pclient, body_of(ref, id="evt_same")).status_code == 200
    forged = deliver(pclient, body_of(ref, type=REFUNDED, id="evt_same"))
    assert forged.status_code == 409 and forged.json() == REJECTED
    assert payment_row(pclient, payment["payment_id"]).status == "succeeded"


def test_refund_before_success_is_applied_as_capture_then_reversal_and_late_success_is_stale(pclient):
    payment = new_payment(pclient)
    ref = payment["provider_payment_ref"]
    assert deliver(pclient, body_of(ref, REFUNDED)).json() == {"status": "processed"}
    assert payment_row(pclient, payment["payment_id"]).status == "refunded"
    assert counts(pclient) == (2, 4)
    assert balances(pclient)["customer_payments"]["balance_paise"] == 0
    assert report(pclient)["status"] == "clean"
    late = deliver(pclient, body_of(ref, SUCCEEDED))
    assert late.json() == {"status": "ignored"}
    assert payment_row(pclient, payment["payment_id"]).status == "refunded" and counts(pclient) == (2, 4)
    assert [(e.status, e.reason) for e in rows(pclient, ProviderEvent)] == [
        ("processed", None), ("ignored", "stale_transition")]


@pytest.mark.parametrize("first,second", [(FAILED, SUCCEEDED), (SUCCEEDED, FAILED), (SUCCEEDED, SUCCEEDED)])
def test_a_payment_never_moves_backwards_or_sideways(pclient, first, second):
    payment = new_payment(pclient)
    ref = payment["provider_payment_ref"]
    assert deliver(pclient, body_of(ref, first)).json() == {"status": "processed"}
    state = (payment_row(pclient, payment["payment_id"]).status, counts(pclient))
    assert deliver(pclient, body_of(ref, second)).json() == {"status": "ignored"}
    assert (payment_row(pclient, payment["payment_id"]).status, counts(pclient)) == state


def test_failed_payment_posts_nothing(pclient):
    payment = new_payment(pclient)
    assert deliver(pclient, body_of(payment["provider_payment_ref"], FAILED)).status_code == 200
    assert payment_row(pclient, payment["payment_id"]).status == "failed" and counts(pclient) == (0, 0)
    assert report(pclient)["status"] == "clean"


def test_unknown_event_type_is_stored_and_ignored(pclient):
    payment = new_payment(pclient)
    body = {"id": "evt_new_kind", "type": "customer.created", "created": 1, "data": {"anything": [1, {"x": 2}]}}
    assert deliver(pclient, body).json() == {"status": "ignored"}
    (event,) = rows(pclient, ProviderEvent)
    assert (event.status, event.reason, event.tenant_id) == ("ignored", "unknown_type", None)
    untouched(pclient, payment, events=1)


def test_unknown_payment_reference_creates_no_tenant_data(pclient):
    before = (len(rows(pclient, Tenant)), len(rows(pclient, Payment)), counts(pclient))
    assert deliver(pclient, body_of("pi_mock_doesnotexist")).json() == {"status": "ignored"}
    (event,) = rows(pclient, ProviderEvent)
    assert (event.status, event.reason, event.tenant_id) == ("ignored", "unknown_payment", None)
    assert (len(rows(pclient, Tenant)), len(rows(pclient, Payment)), counts(pclient)) == before


def test_tenant_comes_from_our_stored_reference_not_the_payload(pclient):
    mine = new_payment(pclient)
    other = register(pclient, "Other Store", "Other Owner", "other@example.com")
    other_headers = auth(other["access_token"])
    theirs = pclient.post("/api/provider-payments", json=payment_payload(), headers=other_headers).json()
    spoof = body_of(mine["provider_payment_ref"], tenant_id=other["tenant"]["id"])
    spoof["data"]["tenant_id"] = other["tenant"]["id"]
    assert deliver(pclient, spoof).json() == {"status": "processed"}
    assert payment_row(pclient, mine["payment_id"]).status == "succeeded"
    assert payment_row(pclient, theirs["payment_id"]).status == "pending"
    (event,) = rows(pclient, ProviderEvent)
    assert event.tenant_id == payment_row(pclient, mine["payment_id"]).tenant_id != other["tenant"]["id"]
    assert pclient.get("/api/ledger/entries", headers=other_headers).json()["items"] == []
    assert all(a.tenant_id != other["tenant"]["id"] for a in rows(pclient, AuditEvent)
               if a.action == "payment.provider_event")


@pytest.mark.parametrize("change", [dict(amount=4501), dict(currency="USD")])
def test_amount_or_currency_mismatch_is_rejected_stored_failed_and_changes_nothing(pclient, change):
    payment = new_payment(pclient)
    body = body_of(payment["provider_payment_ref"], amount=change.get("amount", 4500))
    body["data"]["currency"] = change.get("currency", "INR")
    response = deliver(pclient, body)
    assert response.status_code == 200 and response.json() == {"status": "rejected"}
    (event,) = rows(pclient, ProviderEvent)
    assert (event.status, event.reason) == ("failed", "amount_mismatch")
    assert payment_row(pclient, payment["payment_id"]).status == "pending" and counts(pclient) == (0, 0)
    (audit,) = [a for a in rows(pclient, AuditEvent) if a.action == "payment.provider_event"]
    assert audit.outcome == "failed"


def test_failed_commit_rolls_back_state_ledger_and_success_audit_and_stays_retryable(pclient, monkeypatch):
    payment = new_payment(pclient)
    body = body_of(payment["provider_payment_ref"], id="evt_atomic")
    original = Session.commit

    def failing_commit(self):
        if any(isinstance(obj, AuditEvent) for obj in self.new):
            raise IntegrityError("INSERT", {}, Exception("injected commit failure"))
        return original(self)

    monkeypatch.setattr(Session, "commit", failing_commit)
    assert deliver(pclient, body).status_code == 500
    monkeypatch.setattr(Session, "commit", original)
    assert payment_row(pclient, payment["payment_id"]).status == "pending" and counts(pclient) == (0, 0)
    assert [a for a in rows(pclient, AuditEvent) if a.action == "payment.provider_event"] == []
    (event,) = rows(pclient, ProviderEvent)
    assert (event.status, event.processed_at) == ("received", None)
    assert deliver(pclient, body).json() == {"status": "processed"}  # the provider's retry completes it
    assert payment_row(pclient, payment["payment_id"]).status == "succeeded" and counts(pclient) == (1, 2)
    assert [e.status for e in rows(pclient, ProviderEvent)] == ["processed"]


def test_concurrent_status_change_rolls_back_and_the_event_stays_unprocessed(pclient, monkeypatch):
    payment = new_payment(pclient)
    original = webhooks._step

    def racing_step(db, payment_, current, new):
        run_sql(pclient, "UPDATE payments SET status = 'failed'")  # another worker settles it first
        return original(db, payment_, current, new)

    monkeypatch.setattr(webhooks, "_step", racing_step)
    assert deliver(pclient, body_of(payment["provider_payment_ref"])).status_code == 500
    assert payment_row(pclient, payment["payment_id"]).status == "failed" and counts(pclient) == (0, 0)
    assert rows(pclient, ProviderEvent)[0].status == "received"


def test_oversized_body_is_rejected_before_verification(pclient, monkeypatch):
    monkeypatch.setenv("WEBHOOK_MAX_BODY_BYTES", "200")
    payment = new_payment(pclient)
    padded = body_of(payment["provider_payment_ref"], pad="x" * 400)
    assert deliver(pclient, padded).status_code == 413
    header = sign_payload(b"x", NEW, int(time.time()))
    chunked = pclient.post(URL, content=iter([b"y" * 150, b"y" * 150]), headers={SIGNATURE_HEADER: header})
    assert chunked.status_code == 413
    untouched(pclient, payment)
    assert [a for a in rows(pclient, AuditEvent) if a.action == "webhook.verify"] == []


def test_webhook_ingress_has_its_own_rate_limit_and_probes_stay_exempt(pclient, monkeypatch):
    monkeypatch.setitem(POLICIES, "webhook_ingress", (2, 3600))
    codes = [deliver(pclient, b"{}", header="bad").status_code for _ in range(3)]
    assert codes == [400, 400, 429]
    assert pclient.get("/api/health").status_code == 200 and pclient.get("/api/ready").status_code == 200
    assert pclient.get("/api/dashboard").status_code == 200  # user budgets are untouched


def test_verification_failures_are_recorded_with_a_throttle(pclient, monkeypatch):
    monkeypatch.setitem(POLICIES, "audit_rejection", (2, 3600))
    for _ in range(5):
        assert deliver(pclient, b"{}", header="bad").status_code == 400
    assert len([a for a in rows(pclient, AuditEvent) if a.action == "webhook.verify"]) == 2


def test_secrets_signatures_and_payloads_never_reach_logs_or_stored_rows(pclient, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    payment = new_payment(pclient)
    sentinel = "SENTINEL-CARD-4111111111111111"
    body = body_of(payment["provider_payment_ref"], customer_note=sentinel)
    good = sign_payload(raw(body), NEW, int(time.time()))
    deliver(pclient, body, header=good)
    bad = sign_payload(raw(body), "whsec_attacker_0123456789ab", int(time.time()))
    deliver(pclient, body_of("pi_x", memo=sentinel), header=bad)
    deliver(pclient, body_of(payment["provider_payment_ref"], id="evt_boom"), header=good)  # wrong sig for this body
    second = new_payment(pclient)
    original = Session.commit
    monkeypatch.setattr(Session, "commit", lambda self: (_ for _ in ()).throw(IntegrityError("x", {}, Exception("boom")))
                        if any(isinstance(o, AuditEvent) for o in self.new) else original(self))
    failing = body_of(second["provider_payment_ref"], customer_note=sentinel)
    assert deliver(pclient, failing).status_code == 500
    monkeypatch.setattr(Session, "commit", original)
    secrets = [NEW, OLD, good.partition("v1=")[2], bad.partition("v1=")[2], sentinel]
    stored = " ".join(str(vars_) for model in (AuditEvent, ProviderEvent, Payment)
                      for vars_ in [[(c.name, getattr(r, c.name)) for c in model.__table__.columns]
                                    for r in rows(pclient, model)])
    for secret in secrets:
        assert secret not in caplog.text and secret not in stored


def test_provider_refund_is_requested_then_applied_only_by_the_verified_event(pclient):
    payment = new_payment(pclient)
    ref, payment_id = payment["provider_payment_ref"], payment["payment_id"]
    assert pclient.post(f"/api/payments/{payment_id}/refund").status_code == 409  # still pending
    deliver(pclient, body_of(ref))
    requested = pclient.post(f"/api/payments/{payment_id}/refund")
    assert requested.status_code == 202 and requested.json()["status"] == "succeeded"
    assert counts(pclient) == (1, 2)
    assert "payment.refund_requested" in [a.action for a in rows(pclient, AuditEvent)]
    deliver(pclient, body_of(ref, REFUNDED))
    assert payment_row(pclient, payment_id).status == "refunded" and counts(pclient) == (2, 4)
    assert report(pclient)["status"] == "clean"


def test_provider_idempotency_key_replays_without_a_second_intent(pclient):
    headers = {"Idempotency-Key": "provider-replay"}
    first = pclient.post("/api/provider-payments", json=payment_payload(), headers=headers).json()
    second = pclient.post("/api/provider-payments", json=payment_payload(), headers=headers).json()
    assert second["idempotent_replay"] and second["provider_payment_ref"] == first["provider_payment_ref"]
    assert len(rows(pclient, Payment)) == 1


def test_reconcile_reports_provider_missing(pclient):
    new_payment(pclient)
    assert report(pclient)["status"] == "clean"  # pending without events is not a mismatch
    run_sql(pclient, "UPDATE payments SET status = 'succeeded'")
    assert [m["kind"] for m in report(pclient)["mismatches"] if m["kind"].startswith("provider")] == ["provider_missing"]


def test_reconcile_reports_provider_status_and_amount_mismatches(pclient):
    payment = new_payment(pclient)
    deliver(pclient, body_of(payment["provider_payment_ref"]))
    assert report(pclient)["status"] == "clean"
    run_sql(pclient, "UPDATE payments SET status = 'refunded'")
    assert "provider_status_mismatch" in kinds(pclient)
    run_sql(pclient, "UPDATE payments SET status = 'succeeded', amount_paise = 9999")
    result = report(pclient)["mismatches"]
    assert [m for m in result if m["kind"] == "provider_amount_mismatch"] == [
        {"kind": "provider_amount_mismatch", "payment_id": payment["payment_id"], "amount_paise": 9999,
         "provider_paise": 4500}]
    assert not any(m["kind"] in ("provider_missing", "provider_status_mismatch") for m in result)


def test_reconcile_compares_the_newest_processed_event_and_ignores_other_tenants(pclient):
    payment = new_payment(pclient)
    deliver(pclient, body_of(payment["provider_payment_ref"], REFUNDED))
    deliver(pclient, body_of(payment["provider_payment_ref"], SUCCEEDED))  # stale, ignored, must not count
    assert report(pclient)["status"] == "clean"
    other = register(pclient, "Other Store", "Other Owner", "other@example.com")
    assert pclient.get("/api/ledger/reconciliation", headers=auth(other["access_token"])).json()["status"] == "clean"


@pytest.mark.parametrize("env,message", [
    ({"PAYMENT_PROVIDER": "stripe"}, "no real provider adapter"),
    ({"PAYMENT_PROVIDER": "mock"}, "MOCK_PROVIDER_WEBHOOK_SECRETS"),
    ({"PAYMENT_PROVIDER": "mock", "MOCK_PROVIDER_WEBHOOK_SECRETS": "short"}, "at least"),
    ({"PAYMENT_PROVIDER": "mock", "MOCK_PROVIDER_WEBHOOK_SECRETS": f"{NEW},{OLD},{NEW}x"}, "1-2"),
    ({"PAYMENT_PROVIDER": "mock", "MOCK_PROVIDER_WEBHOOK_SECRETS": NEW, "WEBHOOK_TOLERANCE_SECONDS": "0"}, "1-3600"),
    ({"PAYMENT_PROVIDER": "mock", "MOCK_PROVIDER_WEBHOOK_SECRETS": NEW, "WEBHOOK_MAX_BODY_BYTES": "x"}, "integers"),
])
def test_misconfiguration_fails_loudly(monkeypatch, env, message):
    monkeypatch.delenv("MOCK_PROVIDER_WEBHOOK_SECRETS", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match=message):
        load_settings()


def test_mock_provider_is_refused_in_production(monkeypatch):
    from app import provider
    monkeypatch.setattr(provider, "APP_ENV", "production")
    monkeypatch.setenv("PAYMENT_PROVIDER", "mock")
    monkeypatch.setenv("MOCK_PROVIDER_WEBHOOK_SECRETS", NEW)
    with pytest.raises(RuntimeError, match="production"):
        load_settings()


def test_dev_signing_helper_produces_a_header_the_server_accepts(pclient, tmp_path, monkeypatch, capsys):
    from scripts import sign_webhook
    payment = new_payment(pclient)
    payload = tmp_path / "body.json"
    payload.write_bytes(raw(body_of(payment["provider_payment_ref"])))
    monkeypatch.setattr(sys, "argv", ["sign_webhook", str(payload)])
    assert sign_webhook.main() == 0
    name, _, header = capsys.readouterr().out.strip().partition(": ")
    assert name == SIGNATURE_HEADER
    assert deliver(pclient, payload.read_bytes(), header=header).json() == {"status": "processed"}
    monkeypatch.setattr(sys, "argv", ["sign_webhook", str(payload), "--url", "https://example.com/x"])
    assert sign_webhook.main() == 2


def test_migration_0006_upgrades_freezes_events_and_downgrades(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'provider.db'}"
    config = migration_config(url, monkeypatch)
    command.upgrade(config, "0005_ledger")
    command.upgrade(config, "head")
    command.check(config)
    engine = create_engine(url)
    insert = ("INSERT INTO provider_events (provider, provider_event_id, event_type, payload_sha256, status, received_at)"
              " VALUES ('mock', :e, 'payment.succeeded', 'h', :s, CURRENT_TIMESTAMP)")
    try:
        with engine.begin() as connection:
            connection.execute(text(insert), {"e": "e1", "s": "received"})
            connection.execute(text(insert), {"e": "e2", "s": "received"})
            connection.execute(text("UPDATE provider_events SET status = 'failed', reason = 'x' WHERE provider_event_id = 'e2'"))
            connection.execute(text("UPDATE provider_events SET status = 'processed' WHERE provider_event_id = 'e1'"))
        for statement in ("UPDATE provider_events SET status = 'received' WHERE provider_event_id = 'e1'",
                          "UPDATE provider_events SET reason = 'y' WHERE provider_event_id = 'e1'",
                          "UPDATE provider_events SET payload_sha256 = 'z' WHERE provider_event_id = 'e2'",
                          "UPDATE provider_events SET amount_paise = 1 WHERE provider_event_id = 'e2'",
                          "UPDATE provider_events SET received_at = '2000-01-01' WHERE provider_event_id = 'e2'",
                          "DELETE FROM provider_events"):
            with pytest.raises(DBAPIError, match="append-only|immutable"), engine.begin() as connection:
                connection.execute(text(statement))
        for statement, params in ((insert, {"e": "e1", "s": "received"}), (insert, {"e": "e3", "s": "bogus"})):
            with pytest.raises(IntegrityError), engine.begin() as connection:
                connection.execute(text(statement), params)
        command.downgrade(config, "0005_ledger")
        names = inspect(engine).get_table_names()
        assert "provider_events" not in names
        assert not {"provider", "provider_payment_ref"} & {c["name"] for c in inspect(engine).get_columns("payments")}
        command.upgrade(config, "head")
        assert "provider_events" in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_postgres_triggers_freeze_provider_events(monkeypatch):
    admin_url = os.environ.get("TEST_POSTGRES_URL")
    if not admin_url:
        pytest.skip("TEST_POSTGRES_URL is not configured")
    name = f"provider_mig_{uuid.uuid4().hex[:12]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    url = admin.url.set(database=name)
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(url)
    try:
        command.upgrade(migration_config(url.render_as_string(hide_password=False), monkeypatch), "head")
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO provider_events (provider, provider_event_id, event_type, payload_sha256, status, received_at)"
                " VALUES ('mock', 'e1', 'payment.succeeded', 'h', 'received', now())"))
            connection.execute(text("UPDATE provider_events SET status = 'processed'"))
        for statement in ("UPDATE provider_events SET status = 'received'", "DELETE FROM provider_events",
                          "TRUNCATE provider_events"):
            with pytest.raises(DBAPIError, match="append-only|immutable"), engine.begin() as connection:
                connection.execute(text(statement))
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
