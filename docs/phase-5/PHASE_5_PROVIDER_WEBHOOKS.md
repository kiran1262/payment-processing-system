# Phase 5: Provider adapter and verified webhooks

Status: implemented and tested on SQLite with a **local mock provider only**. A real provider adapter is not built, no real network call is made, no real money moves, and PCI scope is untouched because no card data is handled. The PostgreSQL trigger test runs only in CI (`TEST_POSTGRES_URL`). Stacked on Phase 4 (migration `0005_ledger`); merge Phases 3 and 4 first.

## What exists

| Piece | Where |
|---|---|
| Adapter protocol (`create_payment_intent`, `refund`, `parse_webhook`) and the mock (`MockProvider`) | `app/provider.py` |
| Ingress `POST /api/webhooks/{provider}` | `app/main.py` |
| Idempotent processing | `app/webhooks.py` |
| `provider_events` table, `payments.provider` + `payments.provider_payment_ref`, migration `0006_provider_events` | `app/models.py`, `alembic/versions/0006_provider_events.py` |
| Provider comparison in the reconciliation report | `app/ledger.py` |
| Dev signing helper | `python -m scripts.sign_webhook` |
| Additive payment path `POST /api/provider-payments` | `app/main.py`, `app/services.py` |

The synchronous simulated flow (`POST /api/payments`) is unchanged. The provider path is **off by default**: with `PAYMENT_PROVIDER` unset, `/api/webhooks/*` and `/api/provider-payments` return 404.

## Configuration (environment only; no secret is in the repo)

| Variable | Meaning |
|---|---|
| `PAYMENT_PROVIDER` | empty = off (default); `mock` = on. Any other value fails startup. `mock` is refused when `APP_ENV=production`. |
| `MOCK_PROVIDER_WEBHOOK_SECRETS` | 1 or 2 comma-separated secrets, each at least 16 characters, newest first. Both verify; rotate by adding the new one in front, then dropping the old one. |
| `WEBHOOK_TOLERANCE_SECONDS` | timestamp window, default 300, range 1-3600 |
| `WEBHOOK_MAX_BODY_BYTES` | body limit, default 65536, range 1-1048576 |
| `RATE_LIMIT_WEBHOOK_INGRESS_LIMIT` / `_WINDOW_SECONDS` | ingress budget per client IP, default 300 per 60 s; separate from every user limit. `/api/health` and `/api/ready` stay exempt. |

A bad value stops the app at startup (when the provider is on) instead of failing on the first webhook.

## Signature check (mock follows the Stripe pattern)

Header `X-Mock-Signature: t=<unix seconds>,v1=<hex>`; `v1` is HMAC-SHA256 with a secret over `"<t>." + raw body bytes`. Order of checks, cheapest first and before any JSON parsing:

1. provider on and known, else 404 (same as a missing route);
2. ingress rate limit (429), counted before verification so spam is throttled too;
3. body size (413) from `Content-Length` and while streaming;
4. exactly one header; one `t` (digits only) and one to four `v1` values of 64 lowercase hex characters; anything else (missing, repeated, unknown scheme, odd length, uppercase) is rejected;
5. `|now - t| <= tolerance` (stale and future both rejected);
6. constant-time compare (`hmac.compare_digest`) of every candidate against every active secret;
7. only then strict JSON (UTF-8, no duplicate keys, no NaN/Infinity) and pydantic validation (strict types, bounded ids and amounts).

Every failure returns the same `400 {"detail": "Webhook rejected"}`; the reason is stored only in the audit trail (`webhook.verify`, `denied`, or `failed` for a signed but invalid payload) and is throttled by the Phase 3 `audit_rejection` budget per client IP. Secrets, signatures and payloads are never logged or stored; only a SHA-256 of the body is kept.

## Events, tenant and money

- Mock event: `{"id", "type", "created", "data": {"payment_ref", "amount_paise", "currency"}}`; types `payment.succeeded`, `payment.failed`, `payment.refunded`. Other types are stored and ignored. `created` is not used for ordering.
- **Tenant is resolved only from our stored `payments.provider_payment_ref`.** A tenant or amount claim in the payload never selects data. An unknown reference creates nothing (event stored as ignored, `tenant_id` NULL).
- Amount and currency must equal our stored payment, else the event is stored `failed` (`amount_mismatch`), audited as `failed`, nothing changes, and the response is 200 `rejected` (a retry could never succeed).
- `provider_events` (unique `(provider, provider_event_id)`): `payload_sha256`, `payment_ref`, `amount_paise`, `currency`, `tenant_id`, `status` (`received`, `processed`, `ignored`, `failed`), `reason`, `received_at`, `processed_at`. Never deleted; identity columns immutable; `processed` and `ignored` rows are frozen (SQLite and PostgreSQL triggers).

## Processing and idempotency

1. The event row is committed first (durable acceptance).
2. Then one transaction does the conditional status update, the Phase 4 ledger entries, the Phase 3 audit event and marks the event row. Any failure rolls all of it back, answers 500 and leaves the row `received`, so the provider's retry completes it.
3. A delivery of a `processed` or `ignored` event id returns 200 `duplicate` and changes nothing. The same id with different content returns 409 and is audited.

Transitions: `pending -> succeeded` (capture posted), `pending -> failed` (nothing posted), `succeeded -> refunded` (reversing entry), and the out-of-order case `pending -> refunded` (a verified refund proves success, so capture then reversal are applied together). A late success after that is ignored as `stale_transition`, as is any event that would move a payment backwards or sideways. Status updates are conditional (`WHERE status = <expected>`); a lost race rolls back with 500 and a retry re-reads the state.

## Provider-backed payments

`POST /api/provider-payments` (same body and `Idempotency-Key` rules as `/api/payments`) creates a `pending` payment with the provider reference from `create_payment_intent`; nothing is posted until a verified event arrives. An owner refund of such a payment calls the adapter and returns 202 with the status unchanged; the refund and ledger reversal happen only when the verified `payment.refunded` event arrives.

## Reconciliation additions

Compared against the newest `processed` event per provider payment (stored events only, no live provider call):

| Kind | Meaning |
|---|---|
| `provider_missing` | payment is succeeded/failed/refunded but no processed provider event exists |
| `provider_status_mismatch` | status implied by the newest processed event differs from the payment status |
| `provider_amount_mismatch` | event amount or currency differs from the payment |

## Local replay

    $env:PAYMENT_PROVIDER = "mock"
    $env:MOCK_PROVIDER_WEBHOOK_SECRETS = "<any 16+ character local secret>"
    .\.venv\Scripts\python.exe -m scripts.sign_webhook body.json --url http://127.0.0.1:8000/api/webhooks/mock

Without `--url` it prints the header value. `--url` accepts localhost only.

## Not done / limits

- No real provider adapter (Stripe test mode is the planned first one); the mock's field names and event types are ours, not a provider's.
- Out-of-order policy and idempotent intent creation (passing our key to the provider) need re-checking against the real provider's documented semantics.
- Fees, settlement files, partial refunds, disputes, provider timeouts/retries on outbound calls and an operator workflow for `failed` events are not built. Provider-report reconciliation compares only events this system stored.
- An intent created at the provider whose local commit then fails is orphaned (a real adapter must send our idempotency key).
- Concurrency on PostgreSQL (two workers, same event) is protected by the unique key and conditional update but is exercised in Phase 6.
