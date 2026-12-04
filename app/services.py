from datetime import datetime, timezone
import logging
from uuid import uuid4
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .audit import record_event
from .ledger import post_capture, post_refund
from .models import Payment
from .provider import PaymentProvider

logger = logging.getLogger(__name__)
PAYMENT_METHODS = ("Card", "UPI", "Wallet", "Net Banking")

class IdempotencyConflictError(ValueError):
    """Raised when a key is reused for a different payment request."""

def _matches_request(payment: Payment, payload) -> bool:
    return (payment.customer_name == payload.customer_name
            and payment.customer_email == str(payload.customer_email)
            and payment.amount_paise == int(payload.amount * 100)
            and payment.currency == payload.currency
            and payment.method == payload.method
            and payment.description == payload.description)

def create_payment(db: Session, payload, idempotency_key: str | None, tenant_id: int, actor_user_id: int,
                   provider: PaymentProvider | None = None):
    if idempotency_key:
        existing = db.scalar(select(Payment).where(
            Payment.tenant_id == tenant_id, Payment.idempotency_key == idempotency_key))
        if existing:
            if not _matches_request(existing, payload):
                raise IdempotencyConflictError("This Idempotency-Key was already used with a different request.")
            return existing, True
    amount_paise = int(payload.amount * 100)
    payment_id = f"pay_{uuid4().hex[:14]}"
    payment = Payment(
        tenant_id=tenant_id, payment_id=payment_id,
        customer_name=payload.customer_name, customer_email=str(payload.customer_email),
        amount_paise=amount_paise, currency=payload.currency, method=payload.method,
        status="declined" if amount_paise % 100 == 99 else "succeeded",
        description=payload.description, idempotency_key=idempotency_key)
    if provider is not None:
        # Status stays pending until a verified provider event says otherwise; nothing is posted yet.
        payment.status, payment.provider = "pending", provider.name
        payment.provider_payment_ref = provider.create_payment_intent(
            amount_paise=amount_paise, currency=payment.currency, idempotency_key=payment_id)
    db.add(payment)
    try:
        # The unique key can be violated at the first flush (inside post_capture), not only at commit.
        if payment.status == "succeeded":
            post_capture(db, payment)
        record_event(db, action="payment.create", tenant_id=tenant_id, actor_user_id=actor_user_id,
                     target_type="payment", target_id=payment.payment_id,
                     metadata={"amount_paise": amount_paise, "currency": payment.currency,
                               "method": payment.method, "status": payment.status,
                               **({"provider": provider.name} if provider else {})})
        db.commit()
    except IntegrityError:
        db.rollback()
        if not idempotency_key:
            raise
        existing = db.scalar(select(Payment).where(
            Payment.tenant_id == tenant_id, Payment.idempotency_key == idempotency_key))
        if existing is None:
            raise
        if not _matches_request(existing, payload):
            raise IdempotencyConflictError("This Idempotency-Key was already used with a different request.")
        return existing, True
    db.refresh(payment)
    return payment, False

def refund_payment(db: Session, payment: Payment, tenant_id: int, actor_user_id: int):
    result = db.execute(update(Payment).where(
        Payment.id == payment.id, Payment.tenant_id == tenant_id, Payment.status == "succeeded"
    ).values(status="refunded", refunded_at=datetime.now(timezone.utc)))
    if result.rowcount == 0:
        db.rollback()
        db.refresh(payment)
        if payment.status == "refunded" and payment.tenant_id == tenant_id:
            return payment
        raise ValueError("Only successful payments can be refunded")
    post_refund(db, payment)
    record_event(db, action="payment.refund", tenant_id=tenant_id, actor_user_id=actor_user_id,
                 target_type="payment", target_id=payment.payment_id,
                 metadata={"amount_paise": payment.amount_paise, "currency": payment.currency})
    db.commit()
    db.refresh(payment)
    return payment

def request_provider_refund(db: Session, payment: Payment, provider: PaymentProvider, tenant_id: int, actor_user_id: int):
    """Ask the provider to refund; status and ledger change only when the verified refund event arrives."""
    if payment.status != "succeeded":
        raise ValueError("Only successful payments can be refunded")
    provider.refund(provider_ref=payment.provider_payment_ref, amount_paise=payment.amount_paise)
    record_event(db, action="payment.refund_requested", tenant_id=tenant_id, actor_user_id=actor_user_id,
                 target_type="payment", target_id=payment.payment_id, metadata={"provider": payment.provider})
    db.commit()
    return payment

def dashboard_stats(db: Session, tenant_id: int):
    total = func.count(Payment.id)
    succeeded = func.sum(case((Payment.status == "succeeded", 1), else_=0))
    refunded = func.sum(case((Payment.status == "refunded", 1), else_=0))
    declined = func.sum(case((Payment.status == "declined", 1), else_=0))
    successful_outcomes = func.sum(case((Payment.status.in_(("succeeded", "refunded")), 1), else_=0))
    revenue = func.coalesce(func.sum(case((Payment.status == "succeeded", Payment.amount_paise), else_=0)), 0)
    row = db.execute(select(
        total.label("total"), succeeded.label("succeeded"), refunded.label("refunded"),
        declined.label("declined"), successful_outcomes.label("successful_outcomes"),
        revenue.label("revenue")
    ).where(Payment.tenant_id == tenant_id)).one()
    method_rows = db.execute(select(Payment.method, func.count(Payment.id))
        .where(Payment.tenant_id == tenant_id).group_by(Payment.method)).all()
    methods = {method: 0 for method in PAYMENT_METHODS}
    methods.update({method: count for method, count in method_rows})
    count = row.total or 0
    return {
        "total_transactions": count, "successful": row.succeeded or 0,
        "failed": row.declined or 0, "refunded": row.refunded or 0,
        "revenue_paise": row.revenue or 0,
        "success_rate": round((row.successful_outcomes or 0) / count * 100, 1) if count else 0,
        "methods": methods,
    }
