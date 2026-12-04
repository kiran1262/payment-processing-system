"""Idempotent processing of verified provider events.

Order of effects: the event row is committed first (durable acceptance), then the payment status change, the
ledger entries, the audit event and the event's final status commit together or not at all.

Out-of-order rule: a verified refund event proves the payment succeeded, so it applies both steps (capture,
then reversing refund); a later success event is then ignored as stale. A payment never moves backwards.
"""
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .audit import record_event
from .ledger import post_capture, post_refund
from .models import Payment, ProviderEvent
from .provider import EVENT_STATUS, ParsedEvent

# (current status, target status) -> the status steps to apply; anything else is a stale or impossible move.
TRANSITIONS = {
    ("pending", "succeeded"): ("succeeded",),
    ("pending", "failed"): ("failed",),
    ("pending", "refunded"): ("succeeded", "refunded"),
    ("succeeded", "refunded"): ("refunded",),
}
FINAL = ("processed", "ignored")


class EventConflict(Exception):
    """A known event ID arrived again with different content."""


class ConcurrentUpdate(Exception):
    """The payment changed under us; roll back and let the provider retry."""


def _store(db: Session, provider: str, event: ParsedEvent, body_hash: str) -> tuple[ProviderEvent, bool]:
    """Commit the event row before processing; returns (row, already_final)."""
    row = ProviderEvent(
        provider=provider, provider_event_id=event.id, event_type=event.type, payload_sha256=body_hash,
        payment_ref=event.payment.payment_ref if event.payment else None,
        amount_paise=event.payment.amount_paise if event.payment else None,
        currency=event.payment.currency if event.payment else None)
    db.add(row)
    try:
        db.commit()
        return row, False
    except IntegrityError:
        db.rollback()
        row = db.scalar(select(ProviderEvent).where(
            ProviderEvent.provider == provider, ProviderEvent.provider_event_id == event.id))
        if row is None:
            raise
        if row.payload_sha256 != body_hash:
            raise EventConflict
        return row, row.status in FINAL


def _finish(row: ProviderEvent, status: str, reason: str | None = None, tenant_id: int | None = None) -> None:
    row.status, row.reason, row.tenant_id = status, reason, tenant_id
    row.processed_at = datetime.now(timezone.utc)


def _step(db: Session, payment: Payment, current: str, new: str) -> None:
    values = {"status": new}
    if new == "refunded":
        values["refunded_at"] = datetime.now(timezone.utc)
    result = db.execute(update(Payment).where(
        Payment.id == payment.id, Payment.tenant_id == payment.tenant_id, Payment.status == current).values(**values))
    if result.rowcount == 0:
        raise ConcurrentUpdate
    if new == "succeeded":
        post_capture(db, payment)
    elif new == "refunded":
        post_refund(db, payment)
    db.flush()  # a following step in the same event reads these lines back


def process_webhook(db: Session, provider: str, event: ParsedEvent, body_hash: str) -> str:
    """Apply one verified event and return 'duplicate', 'ignored', 'rejected' or 'processed'."""
    row, final = _store(db, provider, event, body_hash)
    if final:
        return "duplicate"
    if event.payment is None:
        _finish(row, "ignored", "unknown_type")
        db.commit()
        return "ignored"
    # The tenant comes only from our own stored reference, never from anything the payload claims.
    payment = db.scalar(select(Payment).where(
        Payment.provider == provider, Payment.provider_payment_ref == event.payment.payment_ref))
    if payment is None:
        _finish(row, "ignored", "unknown_payment")
        db.commit()
        return "ignored"
    audit = dict(action="payment.provider_event", tenant_id=payment.tenant_id, target_type="payment",
                 target_id=payment.payment_id)
    if event.payment.amount_paise != payment.amount_paise or event.payment.currency != payment.currency:
        _finish(row, "failed", "amount_mismatch", payment.tenant_id)
        record_event(db, outcome="failed", metadata={"event_type": event.type, "reason": "amount_mismatch"}, **audit)
        db.commit()
        return "rejected"
    target = EVENT_STATUS[event.type]
    steps = TRANSITIONS.get((payment.status, target))
    if steps is None:
        _finish(row, "ignored", "stale_transition", payment.tenant_id)
        db.commit()
        return "ignored"
    previous = current = payment.status
    for step in steps:
        _step(db, payment, current, step)
        current = step
    record_event(db, metadata={"event_type": event.type, "from": previous, "to": target}, **audit)
    _finish(row, "processed", None, payment.tenant_id)
    db.commit()
    return "processed"
