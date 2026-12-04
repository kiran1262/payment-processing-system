# Phase 4: Ledger and reconciliation

Status: implemented and tested on SQLite; PostgreSQL trigger and concurrency tests run only in CI (`TEST_POSTGRES_URL`). Stacked on Phase 3 (migration `0004_audit_events`); merge Phase 3 first. This is a **simulation-grade ledger, not a certified accounting system**: there is no real provider and no real money.

## Model (migration `0005_ledger`)

| Table | Purpose |
|---|---|
| `ledger_accounts` | `tenant_id`, `code`, `currency`; unique per tenant, code and currency. Codes: `gateway_clearing` (debit-normal asset) and `customer_payments` (customer side, credit-normal). Opened at registration in the same transaction, and by the migration for every existing tenant. |
| `journal_entries` | One posting per business event: `source_type` (`payment`), `source_id` (payment ID), `event` (`capture` or `refund`), `origin` (`live` or `backfill`), `reverses_entry_id`, `currency`, `created_at`. UNIQUE `(tenant_id, source_type, source_id, event)` is the idempotency key; UNIQUE `reverses_entry_id` means an entry is reversed at most once. |
| `journal_lines` | `entry_id`, `account_id`, `debit_paise`, `credit_paise` (integers). CHECK: both non-negative and exactly one side positive. |

Posting rules: a succeeded payment is debit `gateway_clearing` / credit `customer_payments`. A refund is a **reversing entry** (every line of the capture swapped, `reverses_entry_id` set); nothing is ever edited. A declined payment moves no money and posts nothing. Customer-side balance after payment plus refund is 0.

## Enforcement

- Balance: `post_entry` rejects fewer than two lines, an unbalanced entry, or a line without exactly one positive side, always. On PostgreSQL a DEFERRED CONSTRAINT TRIGGER on `journal_lines` also checks each entry at commit (CI test only). **SQLite cannot defer a check**, so there the database does not enforce balance; the code path and the reconciliation report (`unbalanced_entry`) do.
- Append-only: ORM `before_update`/`before_delete` guards on all three tables, SQLite and PostgreSQL UPDATE/DELETE triggers, PostgreSQL TRUNCATE trigger. A database superuser or `DROP TABLE` is not blocked.
- Atomicity: `create_payment` and `refund_payment` stage the entry, its lines and the Phase 3 audit event on the same session and commit once. A failed commit leaves no payment change, no ledger line and no success audit event (tests inject the failure).
- Replays: an idempotent payment replay returns before posting; a repeated refund is stopped by the conditional status update; `post_entry` also returns the existing entry for a repeated event and the unique key is the database backstop.
- If a tenant's accounts are missing, or a refunded payment has no capture entry, posting raises `LedgerError`; the transaction rolls back and the API returns 500. This is loud on purpose.

## Backfill of existing payments

The migration derives history from `payments` with set-based SQL before the triggers exist: `capture` entries for succeeded and refunded payments, `refund` reversals for refunded ones, all flagged `origin='backfill'` so they are distinguishable from live postings. They are bookkeeping derived from simulated demo data, not evidence of real transactions. Declined payments get nothing. The statements skip anything already posted (a test re-runs them and sees no change). Large tables: one pass, no batching.

## Reconciliation

`app.ledger.reconcile(db, tenant_id)` never writes. It recomputes from entry lines and compares with `payments`:

| Kind | Meaning |
|---|---|
| `missing_entry` | Succeeded/refunded payment without its capture, or refunded payment without its refund entry |
| `orphan_entry` | Entry whose payment does not exist in the tenant |
| `unexpected_entry` | Capture for a declined payment, or refund entry for a payment that is not refunded |
| `amount_mismatch` | Entry total or currency differs from the payment |
| `unbalanced_entry` | Fewer than two lines or debits differ from credits |
| `account_mismatch` | A line uses an account of another tenant or currency |
| `balance_drift` | Net `customer_payments` (credit minus debit) differs from the sum of succeeded payments |

Result: `status` (`clean` or `mismatched`), counts, both net figures, `mismatches` (capped at 200, `truncated` flag). Duplicate postings cannot exist (unique key), so there is no duplicate kind. It checks the ledger against the simulated payment table only. Reconciliation against provider settlement reports and an operator workflow need a real provider (Phase 5) and are not built.

## API (owner-only, tenant-scoped)

`GET /api/ledger/accounts`, `GET /api/ledger/entries` (`limit` 1-200, `before_id`, `source_id`), `GET /api/ledger/reconciliation`. Reads use the `read` rate-limit policy; reconciliation has `ledger_reconcile` (default 10 per hour, env `RATE_LIMIT_LEDGER_RECONCILE_*`) and writes a `ledger.reconcile` audit event with status and mismatch count only. Members get 403, anonymous 401.

## Not done

Fees, settlement, partial refunds, authorization-versus-capture, multi-currency (only INR accounts are opened), provider-report reconciliation, operator workflow for discrepancies, a command-line reconciliation job, retention or archiving of entries. `dashboard_stats` still reads `payments`, not the ledger.

## Tests

`tests/test_ledger.py`: balance and net-zero, rollback, replay, validation, append-only, tenant isolation, each mismatch kind, cap, owner-only, bounds, audit and rate limit, migration up/down/backfill/idempotency, threaded create/refund (SQLite serialises writers, so that run shows correctness under queueing; the PostgreSQL run shows row-lock behaviour in CI), PostgreSQL trigger test.
