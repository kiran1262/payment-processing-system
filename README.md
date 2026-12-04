# Payment Processing System

A full-stack educational payment-processing demo with a neon analytics dashboard, FastAPI REST API, SQLAlchemy persistence, simulated payments, idempotency, refunds, and automated tests.

## Important safety and deployment notice

This project is a **simulation**. It does not connect to a bank, card network, UPI provider, or Stripe and it never moves real money. Do not enter real card numbers, CVVs, UPI PINs, or banking credentials. A successful demo response is not a real payment authorization.

The application is intended for local learning. It now includes basic application-level authentication, owner/member authorization, and tenant-scoped demo data, but it is **not production-ready**. Phase 2 adds shared database-backed rate limiting for registration, login, member creation, payment creation, refunds, and authenticated reads. Login uses three keyed-HMAC budgets (IP, IPv4 /24 or IPv6 /64 network prefix, and normalized account) to reduce password spraying while limiting NAT collateral. Large botnets spread across many networks still require MFA, adaptive risk signals, and bot controls. Phase 3 adds an append-only, transactionally consistent audit trail (see `docs/phase-3/PHASE_3_AUDIT_LOGGING.md` for what is and is not enforced). Phase 4 adds a simulation-grade double-entry ledger and reconciliation report over the simulated payments (see `docs/phase-4/PHASE_4_LEDGER_RECONCILIATION.md`). Phase 5 adds a provider-agnostic adapter, a local **mock** provider and verified, idempotent webhook processing, off by default (see `docs/phase-5/PHASE_5_PROVIDER_WEBHOOKS.md`); no real provider adapter exists and no real network call is made. A production identity/session architecture, a real provider adapter, provider-settlement reconciliation, and secrets-management integration remain outstanding. Browser bearer tokens are held in session storage for this demo and remain exposed to browser-side compromise such as XSS. Do not expose it to the public internet or use it to process real payments.

## Features

- Responsive dark navy / neon dashboard
- Create simulated payments using Card, UPI, Wallet, or Net Banking labels
- Transaction history and SQL-aggregated dashboard metrics
- Payment detail endpoint and simulated refunds
- Registration, login, logout, expiring bearer sessions, and PBKDF2 password hashing
- Authenticated profile endpoint; workspace/user/role labels are populated from the signed-in profile
- Owner/member roles with owner-only refunds and tenant membership management
- One-time local admin bootstrap command for the migration-created legacy workspace
- SQLite foreign-key enforcement on every application connection
- Append-only audit events written in the same transaction as payment, refund, member, and session changes, plus denied/failed login and 401/403 events; request-ID middleware; owner-only paginated audit read and capped CSV/NDJSON export
- Append-only double-entry ledger (accounts, journal entries, lines in integer paise) posted in the same transaction as each successful payment and refund, with a read-only reconciliation report and owner-only read endpoints (simulation-grade, not a certified accounting system; see `docs/phase-4/PHASE_4_LEDGER_RECONCILIATION.md`)
- Optional provider path (`PAYMENT_PROVIDER=mock`, off by default): provider-backed pending payments, signed webhook ingress (raw-body HMAC, timestamp window, two rotating secrets, body limit, own rate limit), durable `provider_events` with duplicate/out-of-order handling, and provider comparison in reconciliation. Mock provider only; PCI scope untouched because no card data is handled
- Shared database-backed fixed-window rate limits with action-specific policies and HTTP 429 / Retry-After responses
- Tenant-isolated payment lists, details, refunds, dashboards, and idempotency keys
- Idempotency-Key support with request-payload conflict detection and safe browser retries
- Exact decimal-to-paise conversion and email validation
- Bounded payment listing and database-safe refund state transition
- Explicit Alembic database migrations; application startup does not create or alter tables
- FastAPI interactive API documentation at /docs
- Pytest suite for payment, validation, idempotency, refund, and migration flows

## Architecture

    Browser (HTML / CSS / JavaScript)
              |
              | HTTP / JSON
              v
    FastAPI application
      |-- REST endpoints
      |-- Payment service
      |-- Idempotency handling
      |-- Conditional refund state transition
      |-- SQL aggregate dashboard queries
              |
              v
    SQLAlchemy ORM ---- SQLite (payment.db)

## Requirements

- Python 3.11+
- Windows PowerShell (commands below) or macOS/Linux

## Run on Windows PowerShell

The commands below do **not** require virtual-environment activation. This avoids the common PowerShell execution-policy error that can block `Activate.ps1`.

    py -3.11 -m venv .venv
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    .\.venv\Scripts\python.exe -m alembic upgrade head
    .\.venv\Scripts\python.exe -m uvicorn app.main:app --reload

If the `py` launcher is not installed but Python 3.11+ is available on your PATH, create the environment with:

    python -m venv .venv

Then run the remaining commands with `.\.venv\Scripts\python.exe` as the Python executable; the path is relative to the project folder.

### Optional: activate the environment

Activation is optional. If you prefer it, run:

    Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
    .\.venv\Scripts\Activate.ps1

The execution-policy change applies only to the current PowerShell process. It does not change the machine-wide policy.

For macOS/Linux, create and activate the environment with:

    python3 -m venv .venv
    source .venv/bin/activate

Then install dependencies and run Alembic/Uvicorn with `python -m pip`, `python -m alembic`, and `python -m uvicorn` respectively.

Open http://127.0.0.1:8000 for the dashboard and http://127.0.0.1:8000/docs for API docs.

## Database migrations

Alembic is the only schema-management path used by the application. Starting FastAPI no longer runs Base.metadata.create_all() or silently changes a database schema.

- **New/empty database (PowerShell):** run `.\.venv\Scripts\python.exe -m alembic upgrade head` before starting the application.
- **Existing database created by the previous demo:** stop the application and make a verified backup first. Confirm that its payments table matches the initial migration (columns, types, nullability, primary/unique constraints, and indexes). Then run `.\.venv\Scripts\python.exe -m alembic stamp 0001_initial_schema` to record the baseline without executing table-creation SQL, followed by `.\.venv\Scripts\python.exe -m alembic upgrade head`. Migration `0002_tenants_auth` creates the legacy demo tenant and assigns every existing payment to it while replacing global idempotency uniqueness with tenant-scoped uniqueness. The stamp command does not inspect or repair the schema; do not run it against a database whose schema has not been verified.
- **Deployment database:** set `MIGRATION_DATABASE_URL` to a direct/session migration URL where appropriate and run `alembic upgrade head` as an explicit release step before deploying application code. The application runtime separately uses `DATABASE_URL`. Keep both URLs and credentials in the deployment secret manager; never commit credentials. See the Vercel + Supabase guide for the recommended connection modes.
- **Rollback:** inspect the target revision and backup before using alembic downgrade. A downgrade can remove schema objects and data. The initial migration downgrade drops the payments table and is destructive. The 0004 downgrade drops `audit_events` and permanently destroys the audit history; export it first.

Useful commands (Windows PowerShell):

    .\.venv\Scripts\python.exe -m alembic current
    .\.venv\Scripts\python.exe -m alembic history
    .\.venv\Scripts\python.exe -m alembic upgrade head
    .\.venv\Scripts\python.exe -m alembic check

The application reads `DATABASE_URL`; Alembic uses `MIGRATION_DATABASE_URL` when supplied and otherwise falls back to `DATABASE_URL`/`alembic.ini`. SQLite is the local default. SQLite-only connection options are applied only to SQLite URLs; the Supabase shared transaction pooler receives its own bounded serverless connection settings. Rate-limit identity keys use HMAC-SHA256; set `RATE_LIMIT_HASH_SECRET` to a high-entropy secret through the deployment secret manager outside local development. Set TRUSTED_PROXY_IPS to comma-separated exact proxy IPs or CIDR ranges. Startup fails when `APP_ENV=production` and the secret is missing. The built-in fallback is development-only. Tune action policies with `RATE_LIMIT_<ACTION>_LIMIT` and `RATE_LIMIT_<ACTION>_WINDOW_SECONDS` (actions: `REGISTER`, `LOGIN`, `LOGIN_NETWORK`, `LOGIN_ACCOUNT`, `MEMBER_CREATE`, `PAYMENT_CREATE`, `REFUND`, `READ`, `AUDIT_EXPORT`, `AUDIT_REJECTION`, `WEBHOOK_INGRESS`).

Provider path (off by default, Phase 5): set `PAYMENT_PROVIDER=mock`, `MOCK_PROVIDER_WEBHOOK_SECRETS` (1-2 comma-separated secrets of 16+ characters, newest first; environment only, never commit), and optionally `WEBHOOK_TOLERANCE_SECONDS` (default 300) and `WEBHOOK_MAX_BODY_BYTES` (default 65536). The mock is refused when `APP_ENV=production`. Replay locally with `python -m scripts.sign_webhook body.json --url http://127.0.0.1:8000/api/webhooks/mock`. Details: `docs/phase-5/PHASE_5_PROVIDER_WEBHOOKS.md`.

## Vercel + Supabase deployment

This branch includes a root-level Vercel FastAPI entrypoint, Supabase transaction-pooler connection handling, Vercel client-IP resolution for rate limiting, and a Supabase pg_cron cleanup script. Follow the [Vercel + Supabase deployment guide](docs/deployment/VERCEL_SUPABASE.md) for project setup, environment variables, Alembic migration steps, scheduled cleanup, and verification. Do not deploy publicly or use real payment credentials; this project remains an educational simulation.

## Run tests

Windows PowerShell:

    .\.venv\Scripts\python.exe -m pytest -v

macOS/Linux (with the virtual environment activated):

    python -m pytest -v

Concurrency and failure-injection tests (real threads, one connection each, file-backed SQLite always and PostgreSQL when `TEST_POSTGRES_URL` is set) carry the `concurrency` marker. Quick run is the default (`CONCURRENCY_REPEAT=3`); full run: `CONCURRENCY_REPEAT=25 python -m pytest -m concurrency`; skip them with `-m "not concurrency"`. See `docs/phase-6/`.

The migration tests cover a fresh database upgrade, schema drift against ORM metadata, and baselining an existing demo schema while preserving its payment row.

## API rate limits

Phase 2 uses atomic, database-backed fixed-window counters shared by application workers that use the same database. Registration uses the resolved client IP. Login uses IP, IPv4 /24 or IPv6 /64 network-prefix, and per-account budgets; account and network identities are HMAC-keyed before persistence. Authenticated limits use verified tenant and user IDs.

| Action | Default limit | Window | Scope |
|---|---:|---:|---|
| Registration | 5 | 1 hour | IP |
| Login IP | 60 | 15 minutes | IP |
| Login network | 100 | 15 minutes | IPv4 /24 or IPv6 /64 prefix (HMAC) |
| Login account | 10 | 15 minutes | HMAC of normalized email |
| Member creation | 10 | 1 hour | User + tenant |
| Payment creation | 20 | 1 minute | User + tenant |
| Refund | 5 | 1 minute | User + tenant |
| Authenticated reads | 120 | 1 minute | User + tenant |
| Audit export | 5 | 1 hour | User + tenant |
| Stored denied/failed audit events | 30 | 15 minutes | IP (401) or user (403/refund); excess events are dropped |

A blocked request returns HTTP `429` with an integer `Retry-After` header. If the limiter storage is unavailable, the API fails closed with a generic HTTP `503`. Liveness and readiness probes are exempt. Forwarded IP headers are ignored unless TRUSTED_PROXY_IPS explicitly lists trusted proxy IPs/CIDRs. The application walks the X-Forwarded-For chain from right to left and selects the first untrusted hop. The proxy must overwrite or append the header. Leave the setting empty when no trusted proxy is used; never trust all networks (0.0.0.0/0 or ::/0). Run Uvicorn with --no-proxy-headers so this explicit application allowlist is the only proxy trust policy.

Tune policies using `RATE_LIMIT_<ACTION>_LIMIT` and `RATE_LIMIT_<ACTION>_WINDOW_SECONDS`, where ACTION is `REGISTER`, `LOGIN`, `MEMBER_CREATE`, `PAYMENT_CREATE`, `REFUND`, or `READ`. In production set `APP_ENV=production` and provide a high-entropy `RATE_LIMIT_HASH_SECRET` through the deployment secret manager. Startup fails if the production secret is missing. The development fallback must not be used in production.

Expired bucket cleanup is available as a bounded command: python -m app.maintenance purge-rate-limits --batch-size 1000. Schedule it every 10 minutes. Templates are included at deploy/systemd/ (service and timer) and deploy/windows/cleanup-rate-limits.ps1. On systemd, copy both units to /etc/systemd/system, adjust the user/paths/environment file, then run systemctl daemon-reload and systemctl enable --now payment-rate-limit-cleanup.timer. On Windows, create a Task Scheduler task that runs powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\path\\to\\repo\\deploy\\windows\\cleanup-rate-limits.ps1 every 10 minutes. Ensure the scheduled-task identity has the same DATABASE_URL and RATE_LIMIT_HASH_SECRET environment values as the application. Fixed windows intentionally permit up to approximately twice the configured limit across adjacent windows; a regression test records this boundary behavior. Use a token-bucket/sliding-window limiter at a trusted gateway for strict public-production burst control. Keep host clocks synchronized with NTP. PostgreSQL CI runs a multi-process concurrency test against PostgreSQL 16. Benchmark database contention on the target deployment before increasing limits.

## API endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET | /api/health | Public liveness probe |
| GET | /api/ready | Public database readiness probe |
| POST | /api/auth/register | Publicly create a new tenant and its first owner; IP rate-limited |
| POST | /api/auth/login | Public login; returns a bearer token; IP, network-prefix, and account rate-limited |
| GET | /api/auth/me | Authenticated user and workspace profile |
| POST | /api/auth/logout | Authenticated session revocation |
| POST | /api/tenant/members | Owner-only member creation; user rate-limited |
| GET | /api/dashboard | Authenticated, tenant-scoped dashboard metrics; read rate-limited |
| GET | /api/payments | Authenticated, tenant-scoped payment list; read rate-limited |
| POST | /api/payments | Authenticated, tenant-scoped simulated payment creation; user rate-limited |
| GET | /api/payments/{payment_id} | Authenticated payment detail; cross-tenant records return 404; read rate-limited |
| POST | /api/payments/{payment_id}/refund | Owner-only refund of a successful demo payment; user rate-limited |
| GET | /api/ledger/accounts | Owner-only, tenant-scoped account debit/credit totals and balance (debit minus credit, paise) computed from entries |
| GET | /api/ledger/entries | Owner-only journal entries with their lines; `limit` (1-200), `before_id` cursor, `source_id` filter |
| GET | /api/ledger/reconciliation | Owner-only report comparing recomputed ledger balances with payment state (mismatch list capped at 200); rate-limited (10 per hour) and audited as `ledger.reconcile` |
| POST | /api/provider-payments | Provider path only (404 unless `PAYMENT_PROVIDER` is set): creates a `pending` payment; user rate-limited |
| POST | /api/webhooks/{provider} | Provider path only: no bearer token; authenticated by the signature over the raw body; 400 for any rejected signature, 413 over the body limit, own ingress rate limit; see the Phase 5 record |
| GET | /api/audit-events | Owner-only, tenant-scoped audit events; `limit` (1-200), `before_id` cursor, filters `action`, `target_type`, `target_id`, `outcome`, `since`, `until`; read rate-limited |
| GET | /api/audit-events/export | Owner-only NDJSON (default) or CSV export, same filters, hard cap of 5000 rows (`X-Export-Truncated` header); rate-limited and itself audited |

### Create payment example

    $body = @{
      customer_name = "Alex Morgan"
      customer_email = "alex@example.com"
      amount = "1499.00"
      currency = "INR"
      method = "UPI"
      description = "Order #1001"
    } | ConvertTo-Json

    Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/payments -ContentType "application/json" -Headers @{"Idempotency-Key"="demo-order-1001"} -Body $body

Reusing an idempotency key with the same request returns the original payment. Reusing it with different payment details returns **409 Conflict**. Keys must be between 1 and 100 characters.

### Demo decline scenario

For learning purposes only, amounts ending in .99 are declined. For example, 99.99 produces a declined status. Other valid amounts are simulated as successful. This is not a real issuer or fraud decision.

## Dashboard metric definitions

- **Successful** counts payments currently in the succeeded state.
- **Refunded** counts payments transitioned to refunded.
- **Revenue** sums only payments still in the succeeded state; refunded payments are excluded.
- **Success rate** counts succeeded plus refunded payments as successful payment outcomes, divided by all transactions.

## Recover access to pre-Phase-1 demo payments

Migration `0002_tenants_auth` preserves old demo payments in the `Legacy demo workspace`. It intentionally does not invent an owner identity or password. To access those records, an administrator with trusted local access to the migrated database must run the one-time bootstrap command. This command is not an HTTP endpoint and refuses to run if the legacy workspace already has a user.

PowerShell example (run from the repository root after migration):

    $env:LEGACY_OWNER_NAME = "Legacy Workspace Owner"
    $env:LEGACY_OWNER_EMAIL = "legacy-owner@example.com"
    $env:LEGACY_OWNER_PASSWORD = "use-a-unique-password-of-at-least-12-characters"
    .\.venv\Scripts\python.exe -m app.bootstrap_legacy_owner
    Remove-Item Env:LEGACY_OWNER_NAME, Env:LEGACY_OWNER_EMAIL, Env:LEGACY_OWNER_PASSWORD

Use a unique password, do not commit it, and run this only on a trusted machine against the intended `DATABASE_URL`.

## Production engineering still required

Before any real payment integration or public deployment:

- Complete deployment-specific activation and validation for Phase 2 rate limiting (trusted proxy allowlist, cleanup scheduler, target-database load benchmark, and monitoring). The application implementation and PostgreSQL CI concurrency checks are in PR #5.
- Ship audit events to external write-once storage and restrict the application database role to INSERT/SELECT on `audit_events` (see the Phase 3 document); set a retention policy.
- Implement a balanced double-entry ledger and reconciliation.
- Build a real payment provider adapter (official SDK and sandbox, official signature rules). Phase 5 provides the adapter interface, a mock provider, and verified idempotent webhook processing against that mock only.
- Add PostgreSQL concurrency and failure-injection tests.
- Add monitoring/alerting, backups and restore drills, TLS, secrets management, deployment/rollback controls, and independent security review.
- Never store raw card data or CVV; follow the provider's current compliance requirements.

Do not make the demo publicly accessible until the above controls are implemented and reviewed.

## Project structure

    payment-processing-system/
    ├── alembic/
    │   ├── env.py
    │   ├── script.py.mako
    │   └── versions/
    │       ├── 0001_initial_schema.py
    │       ├── 0002_tenants_auth_and_scoped_idempotency.py
    │       ├── 0003_rate_limit_buckets.py
    │       ├── 0004_audit_events.py
    │       ├── 0005_ledger.py
    │       └── 0006_provider_events.py
    ├── app/
    │   ├── __init__.py
    │   ├── audit.py
    │   ├── config.py
    │   ├── database.py
    │   ├── ledger.py
    │   ├── provider.py
    │   ├── webhooks.py
    │   ├── main.py
    │   ├── proxy.py
    │   ├── rate_limit.py
    │   ├── maintenance.py
    │   ├── bootstrap_legacy_owner.py
    │   ├── models.py
    │   ├── schemas.py
    │   └── services.py
    ├── frontend/
    │   ├── index.html
    │   ├── styles.css
    │   └── app.js
    ├── deploy/
    │   ├── systemd/
    │   │   ├── payment-rate-limit-cleanup.service
    │   │   └── payment-rate-limit-cleanup.timer
    │   └── windows/
    │       └── cleanup-rate-limits.ps1
    ├── scripts/
    │   ├── benchmark_rate_limit.py
    │   └── sign_webhook.py
    ├── supabase/
    │   └── cron/
    │       └── purge_rate_limit_buckets.sql
    ├── docs/
    │   └── deployment/
    │       └── VERCEL_SUPABASE.md
    ├── tests/
    │   ├── conftest.py
    │   ├── concurrency_harness.py
    │   ├── test_auth_tenants.py
    │   ├── test_concurrency.py
    │   ├── test_failure_injection.py
    │   ├── test_migrations.py
    │   ├── test_payments.py
    │   ├── test_provider.py
    │   └── test_rate_limiting.py
    ├── main.py
    ├── vercel.json
    ├── .python-version
    ├── alembic.ini
    ├── .gitignore
    ├── README.md
    └── requirements.txt
