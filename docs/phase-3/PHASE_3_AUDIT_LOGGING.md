# Phase 3: Audit logging

Status: implemented and tested on SQLite; PostgreSQL trigger behavior is covered by a CI-only test (`TEST_POSTGRES_URL`). This is a demo-grade audit trail, not a compliance-grade one (see "Not enforced").

## Model

Table `audit_events` (migration `0004_audit_events`, model `app.models.AuditEvent`): `id`, `created_at` (UTC), `tenant_id` (nullable FK, RESTRICT), `actor_user_id` (plain integer, no FK so events survive user removal), `action`, `target_type`, `target_id`, `outcome` (`success`, `denied`, `failed`, DB CHECK), `request_id`, `details` (JSON). Index `(tenant_id, id)`.

## What is recorded

| Action | Outcome | Written |
|---|---|---|
| `tenant.register`, `payment.create`, `payment.refund`, `member.create`, `auth.login`, `auth.logout` | success | In the same transaction/commit as the state change, so a rolled-back change leaves no event |
| `auth.login` | failed | Invalid credentials; stores a reason only, never the email or password |
| `auth.session` | denied | HTTP 401 for a presented but invalid/expired/revoked bearer token (requests with no credentials are not recorded) |
| `authorization.owner_required` | denied | HTTP 403 for a member calling an owner-only route |
| `payment.refund` | failed | Refund of a payment that is not refundable (HTTP 409) |
| `audit.export` | success | Each export, with format, row count and truncation flag |

Not recorded: idempotent replays (no state change), duplicate-registration and duplicate-member conflicts, 429 responses, reads. There is no role-change or permission-change endpoint yet; when one is added it must call `record_event` before its commit.

Denied/failed events are committed on their own (the request is being rejected) and are budgeted per identity (`audit_rejection`, default 30 per 15 minutes per IP or user) so unauthenticated traffic cannot grow the table without bound. Events over the budget are dropped with a warning log; this is a deliberate availability-over-completeness tradeoff. Events for an unknown email or token have `tenant_id` NULL and are not visible through the tenant API; operators read them in the database.

Metadata is built explicitly at each call site and then passed through an allowlist scrub (`app.audit._safe_metadata`): scalar values only, max 20 keys, strings cut to 200 chars, any key matching password/token/secret/authorization/card/cvv/pin/otp/key dropped. Payment events store amount, currency, method and status only; never customer name/email, description or the request body.

## Request IDs

Middleware accepts an inbound `X-Request-ID` only if it matches `[A-Za-z0-9._-]{1,64}`; otherwise it generates a 32-char hex ID. The ID is stored on every event and echoed in the `X-Request-ID` response header (not on unhandled 500s raised outside the middleware).

## Reading and export

Owner-only, tenant-scoped, rate-limited.

- `GET /api/audit-events?limit=50&before_id=<cursor>&action=&target_type=&target_id=&outcome=&since=&until=` returns `{items, next_before_id}` newest first. `limit` 1-200; follow `next_before_id` as `before_id`. `since` is inclusive, `until` exclusive; naive datetimes are treated as UTC.
- `GET /api/audit-events/export?format=ndjson|csv` plus the same filters. Hard cap of 5000 rows (`AUDIT_EXPORT_MAX_ROWS`); `X-Export-Truncated: true` means more rows match, narrow the filters. CSV cells starting with `= + - @` are prefixed with `'`. Limit `audit_export` defaults to 5 per hour per user; tune with `RATE_LIMIT_AUDIT_EXPORT_*`. Reads use the `read` policy.

## Append-only and tamper resistance

Enforced:
- No application code updates or deletes events (a test scans `app/` for this); the ORM raises on update/delete of an `AuditEvent`.
- Migration 0004 installs database triggers rejecting UPDATE and DELETE (SQLite and PostgreSQL) and TRUNCATE (PostgreSQL). Downgrade removes the triggers and drops the table; DROP TABLE is not blocked.
- The tenant FK is RESTRICT, so a tenant with events cannot be deleted.

Not enforced (recommendations):
- A database superuser or table owner can drop the triggers or the table. Run the application with a role that owns neither the table nor the trigger and has only INSERT and SELECT on `audit_events`.
- Rows are not hash-chained or signed, so removal by a privileged actor is undetectable from the data alone. Ship events to external write-once storage (for example object-lock storage or a SIEM) if tamper evidence is required.
- Tables created by `Base.metadata.create_all` (test fixtures) have no triggers; production schema comes only from Alembic.

## Retention

No automatic deletion: the trigger deliberately blocks it. Recommended: keep at least the period your payment/compliance regime requires (commonly 1 year hot, longer archived), export before archiving, and when partitioning is needed, partition by month on PostgreSQL and detach old partitions as an owner-run operation. Until that exists, the table grows with business activity; budget for it.

## Access control

Only an owner of the tenant can read or export its events. Members and anonymous callers get 403 and 401. Cross-tenant reads are impossible through the API (filter is derived from the session). Exports are themselves audited.

## Operational notes

- Run `python -m alembic upgrade head` before deploying this version.
- For Phase 4: ledger postings should call `record_event` in the same transaction as the posting.
