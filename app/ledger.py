"""Simulation-grade double-entry ledger: posting, reversal and reconciliation.

Entries are written on the caller's session so they commit or roll back with the
payment change and its audit event. Amounts are integer paise; nothing here is a
certified accounting system.
"""
from sqlalchemy import and_, case, exists, func, literal, or_, select
from sqlalchemy.orm import Session

from .models import JournalEntry, JournalLine, LedgerAccount, Payment, ProviderEvent
from .provider import EVENT_STATUS, REFUNDED

GATEWAY_CLEARING = "gateway_clearing"
CUSTOMER_PAYMENTS = "customer_payments"
LEDGER_CURRENCIES = ("INR",)
SOURCE_PAYMENT = "payment"
CAPTURE, REFUND = "capture", "refund"
RECONCILIATION_MAX_MISMATCHES = 200
EVENT_RANK_STRIDE = 1 << 32  # keeps a provider event row id below it, so rank and id share one integer


class LedgerError(RuntimeError):
    """A posting could not be made; the caller's transaction must be rolled back."""


def open_tenant_accounts(db: Session, tenant_id: int) -> None:
    for currency in LEDGER_CURRENCIES:
        for code in (GATEWAY_CLEARING, CUSTOMER_PAYMENTS):
            db.add(LedgerAccount(tenant_id=tenant_id, code=code, currency=currency))


def _account_ids(db: Session, tenant_id: int, currency: str) -> dict[str, int]:
    rows = db.execute(select(LedgerAccount.code, LedgerAccount.id).where(
        LedgerAccount.tenant_id == tenant_id, LedgerAccount.currency == currency)).all()
    return dict(rows)


def post_entry(db: Session, *, tenant_id: int, currency: str, source_id: str, event: str,
               lines: list[tuple[str, int, int]], reverses: JournalEntry | None = None) -> JournalEntry:
    """Stage one balanced entry; returns the existing entry if this business event was already posted."""
    existing = db.scalar(select(JournalEntry).where(
        JournalEntry.tenant_id == tenant_id, JournalEntry.source_type == SOURCE_PAYMENT,
        JournalEntry.source_id == source_id, JournalEntry.event == event))
    if existing is not None:
        return existing
    if len(lines) < 2 or sum(d for _, d, _ in lines) != sum(c for _, _, c in lines):
        raise LedgerError("Journal entry must have at least two lines and balance")
    if any(d < 0 or c < 0 or (d > 0) == (c > 0) for _, d, c in lines):
        raise LedgerError("Each journal line needs exactly one positive side")
    accounts = _account_ids(db, tenant_id, currency)
    if any(code not in accounts for code, _, _ in lines):
        raise LedgerError("Ledger account missing for tenant and currency")
    entry = JournalEntry(
        tenant_id=tenant_id, currency=currency, source_type=SOURCE_PAYMENT, source_id=source_id,
        event=event, reverses_entry_id=reverses.id if reverses else None)
    db.add(entry)
    db.flush()
    db.add_all(JournalLine(entry_id=entry.id, account_id=accounts[code], debit_paise=d, credit_paise=c)
               for code, d, c in lines)
    return entry


def post_capture(db: Session, payment: Payment) -> JournalEntry:
    return post_entry(
        db, tenant_id=payment.tenant_id, currency=payment.currency, source_id=payment.payment_id, event=CAPTURE,
        lines=[(GATEWAY_CLEARING, payment.amount_paise, 0), (CUSTOMER_PAYMENTS, 0, payment.amount_paise)])


def post_refund(db: Session, payment: Payment) -> JournalEntry:
    """Reverse the capture entry line by line; a refund never edits the original posting."""
    capture = db.scalar(select(JournalEntry).where(
        JournalEntry.tenant_id == payment.tenant_id, JournalEntry.source_type == SOURCE_PAYMENT,
        JournalEntry.source_id == payment.payment_id, JournalEntry.event == CAPTURE))
    if capture is None:
        raise LedgerError("Cannot refund a payment that has no capture entry")
    code_by_id = {v: k for k, v in _account_ids(db, payment.tenant_id, capture.currency).items()}
    original = db.execute(select(JournalLine.account_id, JournalLine.debit_paise, JournalLine.credit_paise)
                          .where(JournalLine.entry_id == capture.id)).all()
    return post_entry(
        db, tenant_id=payment.tenant_id, currency=capture.currency, source_id=payment.payment_id, event=REFUND,
        lines=[(code_by_id[a], c, d) for a, d, c in original], reverses=capture)


def account_balances(db: Session, tenant_id: int) -> list[dict]:
    rows = db.execute(
        select(LedgerAccount.code, LedgerAccount.currency,
               func.coalesce(func.sum(JournalLine.debit_paise), 0), func.coalesce(func.sum(JournalLine.credit_paise), 0))
        .outerjoin(JournalLine, JournalLine.account_id == LedgerAccount.id)
        .where(LedgerAccount.tenant_id == tenant_id)
        .group_by(LedgerAccount.id, LedgerAccount.code, LedgerAccount.currency)
        .order_by(LedgerAccount.id)).all()
    return [{"code": code, "currency": currency, "debit_paise": debit, "credit_paise": credit,
             "balance_paise": debit - credit} for code, currency, debit, credit in rows]


def list_entries(db: Session, tenant_id: int, limit: int, before_id: int | None, source_id: str | None):
    query = select(JournalEntry).where(JournalEntry.tenant_id == tenant_id)
    if before_id is not None:
        query = query.where(JournalEntry.id < before_id)
    if source_id is not None:
        query = query.where(JournalEntry.source_id == source_id)
    rows = db.scalars(query.order_by(JournalEntry.id.desc()).limit(limit + 1)).all()
    page = rows[:limit]
    lines = db.execute(
        select(JournalLine.entry_id, LedgerAccount.code, JournalLine.debit_paise, JournalLine.credit_paise)
        .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .where(JournalLine.entry_id.in_([e.id for e in page])).order_by(JournalLine.id)).all()
    by_entry: dict[int, list[dict]] = {}
    for entry_id, code, debit, credit in lines:
        by_entry.setdefault(entry_id, []).append({"account": code, "debit_paise": debit, "credit_paise": credit})
    items = [{"id": e.id, "created_at": e.created_at.isoformat(), "currency": e.currency,
              "source_type": e.source_type, "source_id": e.source_id, "event": e.event, "origin": e.origin,
              "reverses_entry_id": e.reverses_entry_id, "lines": by_entry.get(e.id, [])} for e in page]
    return items, (page[-1].id if len(rows) > limit else None)


def reconcile(db: Session, tenant_id: int) -> dict:
    """Recompute from entry lines and compare with payment state; never writes."""
    mismatches: list[dict] = []

    def add(kind: str, rows, **detail_from):
        for row in rows:
            mismatches.append({"kind": kind, **{k: getattr(row, v) for k, v in detail_from.items()}})

    cap = RECONCILIATION_MAX_MISMATCHES + 1
    totals = (select(JournalLine.entry_id.label("entry_id"),
                     func.count(JournalLine.id).label("n"),
                     func.sum(JournalLine.debit_paise).label("debit"),
                     func.sum(JournalLine.credit_paise).label("credit"))
              .group_by(JournalLine.entry_id).subquery())
    entry_total = func.coalesce(totals.c.debit, 0)

    add("unbalanced_entry", db.execute(
        select(JournalEntry.id.label("entry_id"), entry_total.label("debit_paise"),
               func.coalesce(totals.c.credit, 0).label("credit_paise"))
        .outerjoin(totals, totals.c.entry_id == JournalEntry.id)
        .where(JournalEntry.tenant_id == tenant_id,
               or_(totals.c.n.is_(None), totals.c.n < 2, totals.c.debit != totals.c.credit))
        .order_by(JournalEntry.id).limit(cap)).all(),
        entry_id="entry_id", debit_paise="debit_paise", credit_paise="credit_paise")

    add("account_mismatch", db.execute(
        select(JournalLine.id.label("line_id"), JournalLine.entry_id.label("entry_id"))
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .where(JournalEntry.tenant_id == tenant_id,
               or_(LedgerAccount.tenant_id != JournalEntry.tenant_id, LedgerAccount.currency != JournalEntry.currency))
        .order_by(JournalLine.id).limit(cap)).all(), entry_id="entry_id", line_id="line_id")

    def has_entry(event):
        return exists().where(JournalEntry.tenant_id == Payment.tenant_id, JournalEntry.source_type == SOURCE_PAYMENT,
                              JournalEntry.source_id == Payment.payment_id, JournalEntry.event == event)

    for event, statuses in ((CAPTURE, ("succeeded", "refunded")), (REFUND, ("refunded",))):
        add("missing_entry", db.execute(
            select(Payment.payment_id.label("payment_id"), Payment.status.label("status"), literal(event).label("event"))
            .where(Payment.tenant_id == tenant_id, Payment.status.in_(statuses), ~has_entry(event))
            .order_by(Payment.id).limit(cap)).all(), payment_id="payment_id", status="status", event="event")

    entry_payment = (select(JournalEntry.id.label("entry_id"), JournalEntry.source_id.label("payment_id"),
                            JournalEntry.event.label("event"), JournalEntry.currency.label("entry_currency"),
                            Payment.status.label("status"), Payment.amount_paise.label("amount_paise"),
                            Payment.currency.label("currency"), entry_total.label("entry_paise"))
                     .select_from(JournalEntry)
                     .outerjoin(Payment, and_(Payment.tenant_id == JournalEntry.tenant_id,
                                              Payment.payment_id == JournalEntry.source_id))
                     .outerjoin(totals, totals.c.entry_id == JournalEntry.id)
                     .where(JournalEntry.tenant_id == tenant_id, JournalEntry.source_type == SOURCE_PAYMENT))
    expected_status = case((JournalEntry.event == CAPTURE, Payment.status.in_(("succeeded", "refunded"))),
                           else_=Payment.status == "refunded")
    add("orphan_entry", db.execute(entry_payment.where(Payment.id.is_(None)).order_by(JournalEntry.id).limit(cap)).all(),
        entry_id="entry_id", payment_id="payment_id")
    add("unexpected_entry", db.execute(entry_payment.where(Payment.id.is_not(None), ~expected_status)
                                       .order_by(JournalEntry.id).limit(cap)).all(),
        entry_id="entry_id", payment_id="payment_id", event="event", status="status")
    add("amount_mismatch", db.execute(entry_payment.where(
        Payment.id.is_not(None), expected_status,
        or_(entry_total != Payment.amount_paise, JournalEntry.currency != Payment.currency))
        .order_by(JournalEntry.id).limit(cap)).all(),
        entry_id="entry_id", payment_id="payment_id", entry_paise="entry_paise", amount_paise="amount_paise")

    ledger_net = db.scalar(
        select(func.coalesce(func.sum(JournalLine.credit_paise - JournalLine.debit_paise), 0))
        .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .where(LedgerAccount.tenant_id == tenant_id, LedgerAccount.code == CUSTOMER_PAYMENTS))
    payments_net = db.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .where(Payment.tenant_id == tenant_id, Payment.status == "succeeded"))
    if ledger_net != payments_net:
        mismatches.append({"kind": "balance_drift", "ledger_net_paise": ledger_net, "payments_net_paise": payments_net})

    # Provider comparison uses our stored, verified events only (never a live provider call): the furthest
    # processed event per provider payment is "what the provider said". A refund outranks everything, then the
    # newest row; row order alone is receipt order, and concurrent events may be processed out of that order.
    latest = (select(ProviderEvent.provider.label("provider"), ProviderEvent.payment_ref.label("ref"),
                     func.max(case((ProviderEvent.event_type == REFUNDED, EVENT_RANK_STRIDE), else_=0)
                              + ProviderEvent.id).label("event_key"))
              .where(ProviderEvent.tenant_id == tenant_id, ProviderEvent.status == "processed",
                     ProviderEvent.payment_ref.is_not(None))
              .group_by(ProviderEvent.provider, ProviderEvent.payment_ref).subquery())
    provider_payments = (select(Payment.payment_id.label("payment_id"), Payment.status.label("status"),
                                Payment.amount_paise.label("amount_paise"), Payment.currency.label("currency"),
                                ProviderEvent.amount_paise.label("provider_paise"),
                                ProviderEvent.currency.label("provider_currency"))
                         .select_from(Payment)
                         .outerjoin(latest, and_(latest.c.provider == Payment.provider,
                                                 latest.c.ref == Payment.provider_payment_ref))
                         .outerjoin(ProviderEvent, ProviderEvent.id == latest.c.event_key % EVENT_RANK_STRIDE)
                         .where(Payment.tenant_id == tenant_id, Payment.provider.is_not(None)))
    provider_status = case(*[(ProviderEvent.event_type == event, status) for event, status in EVENT_STATUS.items()])
    add("provider_missing", db.execute(provider_payments.where(
        latest.c.event_key.is_(None), Payment.status != "pending").order_by(Payment.id).limit(cap)).all(),
        payment_id="payment_id", status="status")
    add("provider_status_mismatch", db.execute(provider_payments.where(
        latest.c.event_key.is_not(None), provider_status != Payment.status).order_by(Payment.id).limit(cap)).all(),
        payment_id="payment_id", status="status")
    add("provider_amount_mismatch", db.execute(provider_payments.where(
        latest.c.event_key.is_not(None),
        or_(ProviderEvent.amount_paise != Payment.amount_paise, ProviderEvent.currency != Payment.currency))
        .order_by(Payment.id).limit(cap)).all(),
        payment_id="payment_id", amount_paise="amount_paise", provider_paise="provider_paise")

    return {
        "status": "mismatched" if mismatches else "clean",
        "payments_checked": db.scalar(select(func.count(Payment.id)).where(Payment.tenant_id == tenant_id)),
        "entries_checked": db.scalar(select(func.count(JournalEntry.id)).where(JournalEntry.tenant_id == tenant_id)),
        "ledger_net_paise": ledger_net, "payments_net_paise": payments_net,
        "mismatches": mismatches[:RECONCILIATION_MAX_MISMATCHES],
        "truncated": len(mismatches) > RECONCILIATION_MAX_MISMATCHES,
    }
