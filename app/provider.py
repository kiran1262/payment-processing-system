"""Provider-agnostic payment adapter and a local, offline mock provider.

The mock follows the Stripe-style signing pattern (`t=<unix>,v1=<hmac>` over `t.` + raw body) so a real
adapter is a drop-in. It makes no network calls and handles no card data; it is NOT a real payment provider.
"""
import hmac
import json
import os
import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import APP_ENV

MOCK = "mock"
SIGNATURE_HEADER = "X-Mock-Signature"
SUCCEEDED, FAILED, REFUNDED = "payment.succeeded", "payment.failed", "payment.refunded"
EVENT_STATUS = {SUCCEEDED: "succeeded", FAILED: "failed", REFUNDED: "refunded"}
MAX_SECRETS, MIN_SECRET_LENGTH, MAX_V1_VALUES = 2, 16, 4
_HEX_V1 = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(r"[0-9]{1,12}")


class WebhookRejected(Exception):
    """The delivery must not be processed. `reason` is for the audit trail only, never for the caller."""

    def __init__(self, reason: str, outcome: Literal["denied", "failed"] = "denied"):
        super().__init__(reason)
        self.reason, self.outcome = reason, outcome


class PaymentEventData(BaseModel):
    model_config = ConfigDict(strict=True)
    payment_ref: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    amount_paise: int = Field(gt=0, le=50_000_000)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class _Envelope(BaseModel):
    model_config = ConfigDict(strict=True)
    id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    type: str = Field(pattern=r"^[a-z0-9_.]{1,64}$")
    created: int = Field(ge=0)
    data: dict[str, object]


@dataclass(frozen=True)
class ParsedEvent:
    id: str
    type: str
    payment: PaymentEventData | None  # None for event types this system does not act on


@dataclass(frozen=True)
class ProviderSettings:
    name: str
    secrets: tuple[str, ...]
    tolerance_seconds: int
    max_body_bytes: int


class PaymentProvider(Protocol):
    name: str
    signature_header: str

    def create_payment_intent(self, *, amount_paise: int, currency: str, idempotency_key: str) -> str:
        """Return the provider's reference for a new, unpaid payment."""

    def refund(self, *, provider_ref: str, amount_paise: int) -> str:
        """Ask the provider to refund; the status changes only when the verified refund event arrives."""

    def parse_webhook(self, body: bytes, signature_headers: list[str], *, now: int) -> ParsedEvent:
        """Verify the signature over the raw body, then parse and validate it. Raises WebhookRejected."""


def sign_payload(body: bytes, secret: str, timestamp: int) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("ascii") + body, sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _no_duplicate_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _reject_constant(value):
    raise ValueError(f"non-finite number {value}")


class MockProvider:
    name = MOCK
    signature_header = SIGNATURE_HEADER

    def __init__(self, settings: ProviderSettings):
        self._settings = settings

    def create_payment_intent(self, *, amount_paise: int, currency: str, idempotency_key: str) -> str:
        return f"pi_mock_{uuid4().hex[:16]}"

    def refund(self, *, provider_ref: str, amount_paise: int) -> str:
        return f"re_mock_{uuid4().hex[:16]}"

    def _verify(self, body: bytes, signature_headers: list[str], now: int) -> None:
        if len(signature_headers) != 1:
            raise WebhookRejected("signature_header_missing" if not signature_headers else "signature_header_repeated")
        timestamps, candidates = [], []
        for part in signature_headers[0].split(","):
            key, separator, value = part.partition("=")
            if not separator:
                raise WebhookRejected("signature_malformed")
            if key == "t":
                timestamps.append(value)
            elif key == "v1":
                candidates.append(value)
            else:
                raise WebhookRejected("signature_scheme_unsupported")
        if (len(timestamps) != 1 or not _TIMESTAMP.fullmatch(timestamps[0])
                or not 1 <= len(candidates) <= MAX_V1_VALUES
                or not all(_HEX_V1.fullmatch(candidate) for candidate in candidates)):
            raise WebhookRejected("signature_malformed")
        timestamp = int(timestamps[0])
        if abs(now - timestamp) > self._settings.tolerance_seconds:
            raise WebhookRejected("signature_timestamp_outside_tolerance")
        # Evaluate every secret/candidate pair so timing does not reveal which one matched.
        matched = False
        for secret in self._settings.secrets:
            expected = sign_payload(body, secret, timestamp).partition("v1=")[2]
            for candidate in candidates:
                matched |= hmac.compare_digest(expected, candidate)
        if not matched:
            raise WebhookRejected("signature_mismatch")

    def parse_webhook(self, body: bytes, signature_headers: list[str], *, now: int) -> ParsedEvent:
        self._verify(body, signature_headers, now)
        try:
            raw = json.loads(body.decode("utf-8"), object_pairs_hook=_no_duplicate_keys,
                             parse_constant=_reject_constant)
            envelope = _Envelope.model_validate(raw)
            payment = PaymentEventData.model_validate(envelope.data) if envelope.type in EVENT_STATUS else None
        except (ValueError, ValidationError) as exc:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
            raise WebhookRejected("payload_invalid", "failed") from exc
        return ParsedEvent(envelope.id, envelope.type, payment)


def load_settings() -> ProviderSettings | None:
    """Read the provider switch from the environment; None means the provider path is off (the default)."""
    name = os.environ.get("PAYMENT_PROVIDER", "").strip().lower()
    if not name:
        return None
    if name != MOCK:
        raise RuntimeError("PAYMENT_PROVIDER must be empty or 'mock'; no real provider adapter exists yet")
    if APP_ENV == "production":
        raise RuntimeError("The mock payment provider must not be enabled in production.")
    secrets = tuple(s.strip() for s in os.environ.get("MOCK_PROVIDER_WEBHOOK_SECRETS", "").split(",") if s.strip())
    if not 1 <= len(secrets) <= MAX_SECRETS or any(len(s) < MIN_SECRET_LENGTH for s in secrets):
        raise RuntimeError(f"MOCK_PROVIDER_WEBHOOK_SECRETS needs 1-{MAX_SECRETS} comma-separated secrets "
                           f"of at least {MIN_SECRET_LENGTH} characters (newest first)")
    try:
        tolerance = int(os.environ.get("WEBHOOK_TOLERANCE_SECONDS", 300))
        max_body = int(os.environ.get("WEBHOOK_MAX_BODY_BYTES", 65536))
    except ValueError as exc:
        raise RuntimeError("WEBHOOK_TOLERANCE_SECONDS and WEBHOOK_MAX_BODY_BYTES must be integers") from exc
    if not 1 <= tolerance <= 3600 or not 1 <= max_body <= 1_048_576:
        raise RuntimeError("WEBHOOK_TOLERANCE_SECONDS must be 1-3600 and WEBHOOK_MAX_BODY_BYTES 1-1048576")
    return ProviderSettings(name, secrets, tolerance, max_body)


def get_provider(name: str) -> PaymentProvider | None:
    settings = load_settings()
    return MockProvider(settings) if settings is not None and name == settings.name else None
