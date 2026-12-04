import json
import os
import re
import uuid
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.audit import record_event, resolve_request_id
from app.database import get_db
from app.main import app
from app.models import AuditEvent, Payment, User
from app.rate_limit import POLICIES
from tests.test_auth_tenants import auth, payment_payload, register
from tests.test_migrations import migration_config

ROOT = Path(__file__).resolve().parents[1]
MEMBER_PASSWORD = "member-secure-password"


def stored_events(client):
    db = next(app.dependency_overrides[get_db]())
    try:
        return db.scalars(select(AuditEvent).order_by(AuditEvent.id)).all()
    finally:
        db.close()


def actions(client, **match):
    return [e.action for e in stored_events(client) if all(getattr(e, k) == v for k, v in match.items())]


def make_member(client):
    response = client.post("/api/tenant/members", json={
        "full_name": "Plain Member", "email": "member@example.com", "password": MEMBER_PASSWORD})
    assert response.status_code == 201
    login = client.post("/api/auth/login", json={"email": "member@example.com", "password": MEMBER_PASSWORD})
    return response.json(), login.json()["access_token"]


@pytest.fixture()
def fail_commit_with_audit_event(monkeypatch):
    """Fail the commit that would persist a business change together with its audit event."""
    original = Session.commit

    def failing_commit(self):
        if any(isinstance(obj, AuditEvent) for obj in self.new):
            raise IntegrityError("INSERT", {}, Exception("injected commit failure"))
        return original(self)

    monkeypatch.setattr(Session, "commit", failing_commit)


def test_privileged_actions_create_attributable_events(client):
    payment = client.post("/api/payments", json=payment_payload()).json()
    assert client.post(f"/api/payments/{payment['payment_id']}/refund").status_code == 200
    member, member_token = make_member(client)
    assert client.post("/api/auth/logout", headers=auth(member_token)).status_code == 204

    events = stored_events(client)
    assert [e.action for e in events] == [
        "tenant.register", "payment.create", "payment.refund", "member.create", "auth.login", "auth.logout"]
    owner_id = events[0].actor_user_id
    by_action = {e.action: e for e in events}
    assert {e.outcome for e in events} == {"success"}
    assert {e.tenant_id for e in events} == {events[0].tenant_id}
    assert by_action["payment.create"].actor_user_id == owner_id
    assert by_action["payment.create"].target_type == "payment"
    assert by_action["payment.create"].target_id == payment["payment_id"]
    assert by_action["payment.create"].details == {
        "amount_paise": 4500, "currency": "INR", "method": "UPI", "status": "succeeded"}
    assert by_action["payment.refund"].target_id == payment["payment_id"]
    assert by_action["member.create"].target_id == str(member["id"])
    assert by_action["member.create"].details == {"role": "member"}
    assert by_action["auth.logout"].actor_user_id == member["id"]
    assert all(e.request_id and e.created_at for e in events)


def test_idempotent_replay_does_not_add_a_second_event(client):
    headers = {"Idempotency-Key": "audit-replay"}
    client.post("/api/payments", json=payment_payload(), headers=headers)
    assert client.post("/api/payments", json=payment_payload(), headers=headers).json()["idempotent_replay"]
    assert actions(client).count("payment.create") == 1


def test_failed_payment_commit_leaves_no_success_event(client, fail_commit_with_audit_event):
    assert client.post("/api/payments", json=payment_payload()).status_code == 500
    assert "payment.create" not in actions(client)
    db = next(app.dependency_overrides[get_db]())
    assert db.scalar(select(func.count(Payment.id))) == 0
    db.close()


def test_failed_refund_commit_leaves_no_success_event(client, monkeypatch):
    payment = client.post("/api/payments", json=payment_payload()).json()
    original = Session.commit

    def failing_commit(self):
        if any(isinstance(obj, AuditEvent) for obj in self.new):
            raise IntegrityError("UPDATE", {}, Exception("injected commit failure"))
        return original(self)

    monkeypatch.setattr(Session, "commit", failing_commit)
    assert client.post(f"/api/payments/{payment['payment_id']}/refund").status_code == 500
    monkeypatch.setattr(Session, "commit", original)
    assert "payment.refund" not in actions(client)
    assert client.get(f"/api/payments/{payment['payment_id']}").json()["status"] == "succeeded"


def test_failed_member_commit_leaves_no_success_event(client, fail_commit_with_audit_event):
    response = client.post("/api/tenant/members", json={
        "full_name": "Ghost Member", "email": "ghost@example.com", "password": MEMBER_PASSWORD})
    assert response.status_code == 409
    assert "member.create" not in actions(client)
    db = next(app.dependency_overrides[get_db]())
    assert db.scalar(select(User).where(User.email == "ghost@example.com")) is None
    db.close()


def test_failed_login_is_recorded_without_credentials(client):
    client.headers.pop("Authorization")
    bad = client.post("/api/auth/login", json={"email": "owner@example.com", "password": "wrong-password-zz"})
    unknown = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong-password-yy"})
    assert bad.status_code == unknown.status_code == 401
    failed = [e for e in stored_events(client) if e.action == "auth.login"]
    assert [e.outcome for e in failed] == ["failed", "failed"]
    assert failed[0].tenant_id is not None and failed[0].actor_user_id is not None
    assert failed[1].tenant_id is None and failed[1].actor_user_id is None
    dump = json.dumps([[e.details, e.target_id, e.request_id] for e in failed])
    for secret in ("wrong-password", "owner@example.com", "nobody@example.com"):
        assert secret not in dump


def test_denied_requests_are_recorded_without_tokens(client):
    _, member_token = make_member(client)
    payment = client.post("/api/payments", json=payment_payload()).json()
    forbidden = client.post(f"/api/payments/{payment['payment_id']}/refund", headers=auth(member_token))
    bad_token = "not-a-real-token-1234567890"
    unauthorized = client.get("/api/payments", headers=auth(bad_token))
    missing = client.get("/api/payments", headers={"Authorization": ""})
    assert (forbidden.status_code, unauthorized.status_code, missing.status_code) == (403, 401, 401)

    denied = [e for e in stored_events(client) if e.outcome == "denied"]
    assert [e.action for e in denied] == ["authorization.owner_required", "auth.session"]
    assert denied[0].actor_user_id is not None and denied[0].tenant_id is not None
    assert denied[0].details["status"] == 403
    assert denied[1].tenant_id is None and denied[1].details["status"] == 401
    assert bad_token not in json.dumps([e.details for e in denied])


def test_unrefundable_payment_records_failed_refund(client):
    declined = client.post("/api/payments", json=payment_payload(amount="10.99")).json()
    assert declined["status"] == "declined"
    assert client.post(f"/api/payments/{declined['payment_id']}/refund").status_code == 409
    event = [e for e in stored_events(client) if e.action == "payment.refund"][0]
    assert (event.outcome, event.target_id) == ("failed", declined["payment_id"])


def test_rejection_events_are_budgeted_per_identity(client, monkeypatch):
    monkeypatch.setitem(POLICIES, "audit_rejection", (2, 900))
    for _ in range(5):
        assert client.get("/api/payments", headers=auth("bad-token-value-abcdef")).status_code == 401
    assert actions(client).count("auth.session") == 2


def test_owner_reads_only_own_tenant_events(client):
    client.post("/api/payments", json=payment_payload())
    other = register(client, "Second Store", "Second Owner", "second@example.com")
    client.post("/api/payments", json=payment_payload(), headers=auth(other["access_token"]))
    mine = client.get("/api/audit-events").json()["items"]
    theirs = client.get("/api/audit-events", headers=auth(other["access_token"])).json()["items"]
    assert {e["tenant_id"] for e in mine} == {mine[0]["tenant_id"]}
    assert {e["tenant_id"] for e in theirs} == {other["tenant"]["id"]}
    assert not {e["id"] for e in mine} & {e["id"] for e in theirs}
    export = client.get("/api/audit-events/export", headers=auth(other["access_token"])).text
    assert {json.loads(line)["tenant_id"] for line in export.splitlines()} == {other["tenant"]["id"]}


def test_member_and_anonymous_cannot_read_or_export(client):
    _, member_token = make_member(client)
    for path in ("/api/audit-events", "/api/audit-events/export"):
        assert client.get(path, headers=auth(member_token)).status_code == 403
        assert client.get(path, headers={"Authorization": ""}).status_code == 401


def test_pagination_is_bounded_and_cursor_walks_every_event(client):
    for index in range(5):
        client.post("/api/payments", json=payment_payload(description=f"order {index}"))
    for bad in ("limit=0", "limit=201", "before_id=0", "outcome=bogus", "since=not-a-date"):
        assert client.get(f"/api/audit-events?{bad}").status_code == 422
    seen, cursor = [], None
    while True:
        page = client.get("/api/audit-events", params={"limit": 2, **({"before_id": cursor} if cursor else {})}).json()
        assert len(page["items"]) <= 2
        seen += [e["id"] for e in page["items"]]
        cursor = page["next_before_id"]
        if cursor is None:
            break
    assert seen == sorted(seen, reverse=True) and len(seen) == len(set(seen)) == len(stored_events(client))


def test_filters_by_action_target_outcome_and_date(client):
    payment = client.post("/api/payments", json=payment_payload()).json()
    client.post("/api/payments", json=payment_payload(amount="10.99"))
    items = lambda query: client.get(f"/api/audit-events?{query}").json()["items"]
    assert {e["action"] for e in items("action=payment.create")} == {"payment.create"}
    assert [e["target_id"] for e in items(f"target_id={payment['payment_id']}")] == [payment["payment_id"]]
    assert {e["target_type"] for e in items("target_type=payment")} == {"payment"}
    assert items("outcome=denied") == []
    assert len(items("since=2000-01-01T00:00:00Z")) == len(stored_events(client))
    assert items("since=2000-01-01T00:00:00Z&until=2000-01-02T00:00:00Z") == []
    assert items("until=2999-01-01T00:00:00") != []


def test_export_has_hard_row_cap_and_records_itself(client, monkeypatch):
    for _ in range(3):
        client.post("/api/payments", json=payment_payload())
    monkeypatch.setattr("app.main.AUDIT_EXPORT_MAX_ROWS", 2)
    response = client.get("/api/audit-events/export")
    assert len(response.text.splitlines()) == 2
    assert response.headers["x-export-truncated"] == "true"
    event = [e for e in stored_events(client) if e.action == "audit.export"][0]
    assert event.details == {"format": "ndjson", "rows": 2, "truncated": True}


def test_csv_export_neutralizes_formula_cells(client):
    client.post("/api/payments", json=payment_payload(), headers={"X-Request-ID": "-cmd-1"})
    response = client.get("/api/audit-events/export?format=csv")
    assert response.headers["content-type"].startswith("text/csv")
    assert response.text.splitlines()[0].startswith("id,created_at,tenant_id")
    assert "'-cmd-1" in response.text


def test_export_is_rate_limited(client, monkeypatch):
    monkeypatch.setitem(POLICIES, "audit_export", (1, 3600))
    assert client.get("/api/audit-events/export").status_code == 200
    limited = client.get("/api/audit-events/export")
    assert limited.status_code == 429 and "retry-after" in limited.headers


def test_request_id_is_validated_echoed_and_stored(client):
    ok = client.post("/api/payments", json=payment_payload(), headers={"X-Request-ID": "req-123.abc_XYZ"})
    assert ok.headers["x-request-id"] == "req-123.abc_XYZ"
    for bad in ("has space", "a" * 65, "semi;colon", "<script>", b"caf\xe9", ""):
        response = client.get("/api/health", headers={"X-Request-ID": bad})
        assert re.fullmatch(r"[0-9a-f]{32}", response.headers["x-request-id"]), bad
    generated = client.get("/api/health").headers["x-request-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", generated)
    assert [e.request_id for e in stored_events(client) if e.action == "payment.create"] == ["req-123.abc_XYZ"]
    assert resolve_request_id("a" * 64) == "a" * 64


def test_stored_metadata_never_holds_secrets_or_payment_payloads(client):
    client.post("/api/payments", json=payment_payload(
        description="card 4111111111111111 cvv 123 upi pin 4321", customer_email="secret.person@example.com"))
    db = next(app.dependency_overrides[get_db]())
    try:
        record_event(db, action="test.scrub", tenant_id=None, metadata={
            "password": "pw-1", "access_token": "tok-1", "cvv": "123", "card_number": "4111",
            "upi_pin": "4321", "Authorization": "Bearer x", "nested": {"a": 1}, "ok": "fine", "n": 3,
            "long": "x" * 1000})
        db.commit()
        scrubbed = db.scalar(select(AuditEvent).where(AuditEvent.action == "test.scrub")).details
    finally:
        db.close()
    assert set(scrubbed) == {"ok", "n", "long"} and len(scrubbed["long"]) == 200
    rows = json.dumps([[e.details, e.target_id, e.action, e.request_id] for e in stored_events(client)])
    for secret in ("4111111111111111", "cvv", "4321", "secret.person", "correct-horse-battery", "Bearer"):
        assert secret not in rows


def test_orm_exposes_no_mutation_path(client):
    db = next(app.dependency_overrides[get_db]())
    try:
        event = db.scalars(select(AuditEvent)).first()
        event.outcome = "failed"
        with pytest.raises(RuntimeError, match="append-only"):
            db.commit()
        db.rollback()
        db.delete(db.scalars(select(AuditEvent)).first())
        with pytest.raises(RuntimeError, match="append-only"):
            db.commit()
        db.rollback()
    finally:
        db.close()
    mutating = re.compile(r"(update|delete)\(\s*AuditEvent|AuditEvent\.__table__\.(update|delete)")
    offenders = [p.name for p in (ROOT / "app").glob("*.py") if mutating.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


def test_migration_0004_upgrades_blocks_mutation_and_downgrades(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    config = migration_config(url, monkeypatch)
    command.upgrade(config, "head")
    command.check(config)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO audit_events (created_at, action, outcome, request_id, details) "
                "VALUES (CURRENT_TIMESTAMP, 'x', 'success', 'r1', '{}')"))
        for statement in ("UPDATE audit_events SET action = 'y'", "DELETE FROM audit_events"):
            with pytest.raises(DBAPIError, match="append-only"), engine.begin() as connection:
                connection.execute(text(statement))
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO audit_events (created_at, action, outcome, request_id, details) "
                "VALUES (CURRENT_TIMESTAMP, 'x', 'bogus', 'r1', '{}')"))
        command.downgrade(config, "0003_rate_limit_buckets")
        assert "audit_events" not in inspect(engine).get_table_names()
        command.upgrade(config, "head")
        assert "audit_events" in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_postgres_triggers_block_update_delete_truncate(monkeypatch):
    admin_url = os.environ.get("TEST_POSTGRES_URL")
    if not admin_url:
        pytest.skip("TEST_POSTGRES_URL is not configured")
    name = f"audit_mig_{uuid.uuid4().hex[:12]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    url = admin.url.set(database=name)
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(url)
    try:
        config = migration_config(url.render_as_string(hide_password=False), monkeypatch)
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO audit_events (created_at, action, outcome, request_id, details) "
                "VALUES (now(), 'x', 'success', 'r1', '{}')"))
        for statement in ("UPDATE audit_events SET action = 'y'", "DELETE FROM audit_events",
                          "TRUNCATE audit_events"):
            with pytest.raises(DBAPIError, match="append-only"), engine.begin() as connection:
                connection.execute(text(statement))
        command.downgrade(config, "0003_rate_limit_buckets")
        assert "audit_events" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
