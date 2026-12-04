"""Append-only audit events written in the caller's database transaction."""
import logging
import re
from contextvars import ContextVar
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .models import AuditEvent

logger = logging.getLogger(__name__)
REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SENSITIVE_KEY = re.compile(r"pass|token|secret|authorization|card|cvv|pin|otp|key", re.IGNORECASE)
MAX_METADATA_KEYS = 20
MAX_METADATA_STRING = 200
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


def resolve_request_id(inbound: str | None) -> str:
    """Keep a well-formed inbound ID; otherwise generate one."""
    if inbound is not None and _REQUEST_ID_PATTERN.fullmatch(inbound):
        return inbound
    return uuid4().hex


def _safe_metadata(metadata: dict | None) -> dict:
    """Keep scalar values only and drop any key that looks sensitive."""
    safe = {}
    for key, value in (metadata or {}).items():
        if len(safe) == MAX_METADATA_KEYS or _SENSITIVE_KEY.search(str(key)):
            continue
        if isinstance(value, str):
            value = value[:MAX_METADATA_STRING]
        if value is None or isinstance(value, (str, int, float, bool)):
            safe[str(key)[:64]] = value
    return safe


def record_event(
    db: Session, *, action: str, tenant_id: int | None, actor_user_id: int | None = None,
    target_type: str | None = None, target_id: str | None = None,
    outcome: str = "success", metadata: dict | None = None,
) -> AuditEvent:
    """Stage an event on the session; it commits or rolls back with the business change."""
    event = AuditEvent(
        tenant_id=tenant_id, actor_user_id=actor_user_id, action=action,
        target_type=target_type, target_id=target_id, outcome=outcome,
        request_id=request_id_var.get(), details=_safe_metadata(metadata),
    )
    db.add(event)
    return event


def record_rejection(db: Session, *, throttle_identity: str, **event_fields) -> None:
    """Commit a denied/failed event on its own; never raises, and drops events past the per-identity budget."""
    # Imported here because rate_limit imports auth, which records 401/403 events.
    from .rate_limit import consume_rate_limit
    try:
        allowed, _ = consume_rate_limit(db, "audit_rejection", throttle_identity)
        if not allowed:
            logger.warning("Audit rejection event dropped: budget exceeded")
            return
        record_event(db, **event_fields)
        db.commit()
    except (SQLAlchemyError, RuntimeError):
        db.rollback()
        logger.warning("Audit rejection event could not be stored", exc_info=True)
