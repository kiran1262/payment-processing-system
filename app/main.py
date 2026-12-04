import csv
import io
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from hashlib import sha256
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from .auth import (
    bearer_scheme, create_tenant_owner, get_current_user, hash_password,
    issue_session, require_owner, token_digest, verify_password,
)
from .audit import REQUEST_ID_HEADER, record_event, record_rejection, request_id_var, resolve_request_id
from .database import get_db
from .models import AuditEvent, AuthSession, Payment, Tenant, User
from .schemas import LoginRequest, MemberCreate, PaymentCreate, RegisterRequest
from .ledger import LedgerError, account_balances, list_entries, reconcile
from .services import IdempotencyConflictError, create_payment, dashboard_stats, refund_payment, request_provider_refund
from .provider import PaymentProvider, WebhookRejected, get_provider, load_settings
from .webhooks import ConcurrentUpdate, EventConflict, process_webhook
from .rate_limit import enforce_rate_limit, login_network_identity, rate_limit_ip, rate_limit_user
from .proxy import resolve_forwarded_client_ip, resolve_vercel_client_ip
from .config import TRUSTED_PROXY_NETWORKS

logger = logging.getLogger(__name__)
load_settings()  # fail at startup, not on the first webhook, when the provider path is misconfigured
AUDIT_EXPORT_MAX_ROWS = 5000
AUDIT_EXPORT_COLUMNS = ("id", "created_at", "tenant_id", "actor_user_id", "action", "target_type",
                        "target_id", "outcome", "request_id", "metadata")
BASE = Path(__file__).resolve().parent.parent
app = FastAPI(title="Payment Processing System", version="1.2.0")
app.mount("/static", StaticFiles(directory=BASE / "frontend"), name="static")


@app.middleware("http")
async def request_id_middleware(request, call_next):
    """Bind a validated request ID to audit events and echo it on the response."""
    request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
    token = request_id_var.set(request_id)
    try:
        response = await call_next(request)
    finally:
        request_id_var.reset(token)
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


@app.middleware("http")
async def trusted_proxy_middleware(request, call_next):
    """Resolve client IPs using the active hosting platform's trust boundary."""
    peer = request.client

    # Vercel documents that it overwrites X-Forwarded-For with the public client
    # IP. Do not apply the self-hosted TRUSTED_PROXY_IPS list to Vercel's proxy.
    if os.environ.get("VERCEL") == "1":
        resolved = resolve_vercel_client_ip(request.headers.get("x-forwarded-for"))
        if resolved is None:
            # Public IP rate limits must fail closed rather than share a runtime IP.
            request.scope["client"] = None
        else:
            request.scope["client"] = (resolved, peer.port if peer else 0)
        return await call_next(request)

    # For self-hosted deployments, trust forwarded headers only from an explicitly
    # configured immediate proxy. Uvicorn proxy-header parsing stays disabled.
    if peer is not None and TRUSTED_PROXY_NETWORKS:
        resolved = resolve_forwarded_client_ip(
            peer.host, request.headers.get("x-forwarded-for"), TRUSTED_PROXY_NETWORKS
        )
        if resolved != peer.host:
            request.scope["client"] = (resolved, peer.port)
    return await call_next(request)


def enabled_provider(provider_name: str) -> PaymentProvider:
    """404 for a disabled or unknown provider, identical to a missing route."""
    provider = get_provider(provider_name)
    if provider is None:
        raise HTTPException(404, "Not found")
    return provider


def configured_provider() -> PaymentProvider:
    settings = load_settings()
    return enabled_provider(settings.name if settings else "")


async def read_limited_body(request: Request) -> bytes:
    """Read the raw body (the signature covers its exact bytes), refusing anything over the size limit."""
    limit = load_settings().max_body_bytes
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, "Payload too large")
        chunks.append(chunk)
    return b"".join(chunks)


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(BASE / "frontend" / "index.html")


@app.get("/api/health")
def health():
    """Liveness only: confirms that the process can answer HTTP."""
    return {"status": "healthy", "probe": "liveness", "service": "Payment demo"}


@app.get("/api/ready")
def readiness(db: Session = Depends(get_db)):
    """Readiness: confirms the configured database can answer a simple query."""
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        logger.warning("Readiness check failed: database unavailable")
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ready", "database": "available"}


@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterRequest,
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_ip("register")),
):
    try:
        tenant, user, token, expires_at = create_tenant_owner(
            db, payload.tenant_name, payload.full_name, str(payload.email), payload.password
        )
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="An account with this email already exists") from exc
    return {
        "access_token": token, "token_type": "bearer", "expires_at": expires_at.isoformat(),
        "tenant": {"id": tenant.id, "name": tenant.name}, "user": user_json(user, db),
    }


@app.post("/api/auth/login")
def login(
    payload: LoginRequest,
    request: Request,
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_ip("login")),
):
    normalized_email = str(payload.email).strip().lower()
    peer_host = request.client.host if request.client is not None else ""
    enforce_rate_limit(db, "login_network", login_network_identity(peer_host))
    enforce_rate_limit(db, "login_account", f"email:{normalized_email}")
    user = db.scalar(select(User).where(User.email == normalized_email))
    if user is None or not user.is_active or not verify_password(payload.password, user.password_hash):
        record_rejection(
            db, throttle_identity=f"ip:{peer_host}", action="auth.login", outcome="failed",
            tenant_id=user.tenant_id if user else None, actor_user_id=user.id if user else None,
            target_type="user" if user else None, target_id=str(user.id) if user else None,
            metadata={"reason": "invalid_credentials"})
        raise HTTPException(401, "Invalid email or password", headers={"WWW-Authenticate": "Bearer"})
    record_event(db, action="auth.login", tenant_id=user.tenant_id, actor_user_id=user.id,
                 target_type="user", target_id=str(user.id))
    token, expires_at = issue_session(db, user)
    return {
        "access_token": token, "token_type": "bearer", "expires_at": expires_at.isoformat(),
        "tenant": {"id": user.tenant_id}, "user": user_json(user, db),
    }


@app.get("/api/auth/me")
def me(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("read")),
):
    return user_json(user, db)


@app.post("/api/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    session = db.scalar(select(AuthSession).where(
        AuthSession.token_hash == token_digest(credentials.credentials),
        AuthSession.user_id == user.id,
    ))
    # Conditional update: of two concurrent logouts only the one that revokes the session is audited.
    if session and session.revoked_at is None and db.execute(update(AuthSession).where(
            AuthSession.id == session.id, AuthSession.revoked_at.is_(None)
    ).values(revoked_at=datetime.now(timezone.utc))).rowcount:
        record_event(db, action="auth.logout", tenant_id=user.tenant_id, actor_user_id=user.id,
                     target_type="user", target_id=str(user.id))
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/api/tenant/members", status_code=status.HTTP_201_CREATED)
def create_member(
    payload: MemberCreate,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("member_create")),
):
    member = User(
        tenant_id=owner.tenant_id, full_name=payload.full_name.strip(),
        email=str(payload.email).lower(), password_hash=hash_password(payload.password),
        role="member",
    )
    db.add(member)
    try:
        db.flush()
        record_event(db, action="member.create", tenant_id=owner.tenant_id, actor_user_id=owner.id,
                     target_type="user", target_id=str(member.id), metadata={"role": member.role})
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "An account with this email already exists") from exc
    db.refresh(member)
    return user_json(member, db)


@app.get("/api/dashboard")
def dashboard(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("read")),
):
    return dashboard_stats(db, user.tenant_id)


@app.get("/api/payments")
def list_payments(
    limit: int = Query(default=100, ge=1, le=250),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("read")),
):
    rows = db.scalars(select(Payment).where(Payment.tenant_id == user.tenant_id)
        .order_by(Payment.id.desc()).limit(limit)).all()
    return [payment_json(payment) for payment in rows]


@app.post("/api/payments", status_code=201)
def new_payment(
    payload: PaymentCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=1, max_length=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("payment_create")),
):
    return _create_payment(db, payload, idempotency_key, user)


@app.post("/api/provider-payments", status_code=201)
def new_provider_payment(
    payload: PaymentCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=1, max_length=100),
    provider: PaymentProvider = Depends(configured_provider),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("payment_create")),
):
    """Additive provider path: the payment stays pending until a verified provider event settles it."""
    return _create_payment(db, payload, idempotency_key, user, provider)


def _create_payment(db: Session, payload: PaymentCreate, idempotency_key: str | None, user: User,
                    provider: PaymentProvider | None = None):
    try:
        payment, replayed = create_payment(db, payload, idempotency_key, user.tenant_id, user.id, provider)
        return {**payment_json(payment), "idempotent_replay": replayed}
    except IdempotencyConflictError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        logger.exception("Database error while creating payment")
        raise HTTPException(500, detail="Payment could not be processed.") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Unexpected error while creating payment")
        raise HTTPException(500, detail="An internal error occurred.") from exc


@app.get("/api/payments/{payment_id}")
def get_payment(
    payment_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("read")),
):
    payment = db.scalar(select(Payment).where(
        Payment.payment_id == payment_id, Payment.tenant_id == user.tenant_id
    ))
    if payment is None:
        raise HTTPException(404, detail="Payment not found")
    return payment_json(payment)


@app.post("/api/payments/{payment_id}/refund")
def refund(
    payment_id: str,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("refund")),
):
    payment = db.scalar(select(Payment).where(
        Payment.payment_id == payment_id, Payment.tenant_id == owner.tenant_id
    ))
    if payment is None:
        raise HTTPException(404, detail="Payment not found")
    if payment.provider is not None:
        return _refund_through_provider(db, payment, owner)
    try:
        return payment_json(refund_payment(db, payment, owner.tenant_id, owner.id))
    except ValueError as exc:
        record_rejection(
            db, throttle_identity=f"user:{owner.id}", action="payment.refund", outcome="failed",
            tenant_id=owner.tenant_id, actor_user_id=owner.id, target_type="payment", target_id=payment_id,
            metadata={"reason": "not_refundable"})
        raise HTTPException(409, detail=str(exc)) from exc
    except (SQLAlchemyError, LedgerError) as exc:
        db.rollback()
        logger.exception("Database error while refunding payment %s", payment_id)
        raise HTTPException(500, detail="Refund could not be processed.") from exc


@app.post("/api/webhooks/{provider_name}")
def provider_webhook(
    request: Request,
    provider: PaymentProvider = Depends(enabled_provider),
    _rate_limit: None = Depends(rate_limit_ip("webhook_ingress")),
    body: bytes = Depends(read_limited_body),
    db: Session = Depends(get_db),
):
    """Provider callback: authenticated by the signature over the raw body, not by a user session."""
    throttle = f"webhook:{request.client.host}"
    audit = dict(throttle_identity=throttle, action="webhook.verify", tenant_id=None,
                 target_type="provider", target_id=provider.name)
    try:
        event = provider.parse_webhook(body, request.headers.getlist(provider.signature_header), now=int(time.time()))
        outcome = process_webhook(db, provider.name, event, sha256(body).hexdigest())
    except WebhookRejected as exc:
        record_rejection(db, outcome=exc.outcome, metadata={"reason": exc.reason}, **audit)
        raise HTTPException(400, "Webhook rejected") from exc
    except EventConflict as exc:
        record_rejection(db, outcome="denied", metadata={"reason": "event_id_reuse"}, **audit)
        raise HTTPException(409, "Webhook rejected") from exc
    except (SQLAlchemyError, LedgerError, ConcurrentUpdate) as exc:
        db.rollback()
        logger.error("Webhook processing failed (%s)", type(exc).__name__)
        raise HTTPException(500, "Webhook could not be processed.") from exc
    return {"status": outcome}


def _refund_through_provider(db: Session, payment: Payment, owner: User):
    provider = get_provider(payment.provider)
    if provider is None:
        raise HTTPException(409, detail="The payment provider is not enabled")
    try:
        request_provider_refund(db, payment, provider, owner.tenant_id, owner.id)
    except ValueError as exc:
        record_rejection(
            db, throttle_identity=f"user:{owner.id}", action="payment.refund", outcome="failed",
            tenant_id=owner.tenant_id, actor_user_id=owner.id, target_type="payment", target_id=payment.payment_id,
            metadata={"reason": "not_refundable"})
        raise HTTPException(409, detail=str(exc)) from exc
    return JSONResponse(payment_json(payment), status_code=202)


@app.get("/api/ledger/accounts")
def ledger_accounts(
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("read")),
):
    return {"items": account_balances(db, owner.tenant_id)}


@app.get("/api/ledger/entries")
def ledger_entries(
    limit: int = Query(default=50, ge=1, le=200),
    before_id: int | None = Query(default=None, ge=1),
    source_id: str | None = Query(default=None, max_length=64),
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("read")),
):
    items, next_before_id = list_entries(db, owner.tenant_id, limit, before_id, source_id)
    return {"items": items, "next_before_id": next_before_id}


@app.get("/api/ledger/reconciliation")
def ledger_reconciliation(
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("ledger_reconcile")),
):
    report = reconcile(db, owner.tenant_id)
    record_event(db, action="ledger.reconcile", tenant_id=owner.tenant_id, actor_user_id=owner.id,
                 metadata={"status": report["status"], "mismatches": len(report["mismatches"]),
                           "truncated": report["truncated"]})
    db.commit()
    return report


def _audit_filters(owner: User, action, target_type, target_id, outcome, since, until):
    query = select(AuditEvent).where(AuditEvent.tenant_id == owner.tenant_id)
    for column, value in ((AuditEvent.action, action), (AuditEvent.target_type, target_type),
                          (AuditEvent.target_id, target_id), (AuditEvent.outcome, outcome)):
        if value is not None:
            query = query.where(column == value)
    if since is not None:
        query = query.where(AuditEvent.created_at >= _as_utc(since))
    if until is not None:
        query = query.where(AuditEvent.created_at < _as_utc(until))
    return query


def _as_utc(value: datetime):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@app.get("/api/audit-events")
def list_audit_events(
    limit: int = Query(default=50, ge=1, le=200),
    before_id: int | None = Query(default=None, ge=1),
    action: str | None = Query(default=None, max_length=64),
    target_type: str | None = Query(default=None, max_length=32),
    target_id: str | None = Query(default=None, max_length=64),
    outcome: Literal["success", "denied", "failed"] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("read")),
):
    query = _audit_filters(owner, action, target_type, target_id, outcome, since, until)
    if before_id is not None:
        query = query.where(AuditEvent.id < before_id)
    rows = db.scalars(query.order_by(AuditEvent.id.desc()).limit(limit + 1)).all()
    page = rows[:limit]
    return {"items": [audit_json(row) for row in page],
            "next_before_id": page[-1].id if len(rows) > limit else None}


@app.get("/api/audit-events/export")
def export_audit_events(
    format: Literal["csv", "ndjson"] = "ndjson",
    action: str | None = Query(default=None, max_length=64),
    target_type: str | None = Query(default=None, max_length=32),
    target_id: str | None = Query(default=None, max_length=64),
    outcome: Literal["success", "denied", "failed"] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_user("audit_export")),
):
    query = _audit_filters(owner, action, target_type, target_id, outcome, since, until)
    rows = db.scalars(query.order_by(AuditEvent.id.desc()).limit(AUDIT_EXPORT_MAX_ROWS + 1)).all()
    truncated = len(rows) > AUDIT_EXPORT_MAX_ROWS
    items = [audit_json(row) for row in rows[:AUDIT_EXPORT_MAX_ROWS]]
    record_event(db, action="audit.export", tenant_id=owner.tenant_id, actor_user_id=owner.id,
                 metadata={"format": format, "rows": len(items), "truncated": truncated})
    db.commit()
    if format == "ndjson":
        body = "".join(json.dumps(item) + "\n" for item in items)
        media_type = "application/x-ndjson"
    else:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(AUDIT_EXPORT_COLUMNS)
        for item in items:
            writer.writerow([_csv_safe(json.dumps(item[c]) if c == "metadata" else item[c])
                             for c in AUDIT_EXPORT_COLUMNS])
        body, media_type = buffer.getvalue(), "text/csv"
    return PlainTextResponse(body, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="audit-events.{format}"',
        "X-Export-Truncated": str(truncated).lower()})


def _csv_safe(value):
    """Neutralize spreadsheet formula injection in exported cells."""
    return f"'{value}" if isinstance(value, str) and value[:1] in ("=", "+", "-", "@") else value


def audit_json(event: AuditEvent):
    return {
        "id": event.id, "created_at": event.created_at.isoformat(), "tenant_id": event.tenant_id,
        "actor_user_id": event.actor_user_id, "action": event.action, "target_type": event.target_type,
        "target_id": event.target_id, "outcome": event.outcome, "request_id": event.request_id,
        "metadata": event.details,
    }


def user_json(user: User, db: Session | None = None):
    tenant = db.get(Tenant, user.tenant_id) if db is not None else None
    return {
        "id": user.id,
        "tenant_id": user.tenant_id,
        "tenant_name": tenant.name if tenant is not None else None,
        "full_name": user.full_name,
        "email": user.email,
        "role": user.role,
    }


def payment_json(payment: Payment):
    return {
        "payment_id": payment.payment_id, "customer_name": payment.customer_name,
        "customer_email": payment.customer_email, "amount": payment.amount_paise / 100,
        "currency": payment.currency, "method": payment.method, "status": payment.status,
        "description": payment.description,
        "provider": payment.provider, "provider_payment_ref": payment.provider_payment_ref,
        "created_at": payment.created_at.isoformat() if payment.created_at else None,
    }
