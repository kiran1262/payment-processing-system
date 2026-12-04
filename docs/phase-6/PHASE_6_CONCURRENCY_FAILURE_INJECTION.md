# Phase 6: Concurrency and failure-injection tests

Status: implemented and green on file-backed SQLite (WAL, one connection per worker). The same tests are written for PostgreSQL and gated on `TEST_POSTGRES_URL`; **they have not been executed against PostgreSQL by the author** (no PostgreSQL server was available locally). The existing PostgreSQL CI job runs them; until that run is green, PostgreSQL behaviour below is expected, not verified. Stacked on Phase 5 (migration `0006_provider_events`); merge Phases 3, 4 and 5 first.

## How to run

| Run | Command |
|---|---|
| Quick (default, in the normal suite) | `python -m pytest -m concurrency` (`CONCURRENCY_REPEAT=3`) |
| Full | `CONCURRENCY_REPEAT=25 python -m pytest -m concurrency` |
| Skip | `python -m pytest -m "not concurrency"` |
| Against PostgreSQL | set `TEST_POSTGRES_URL` (a server where the user may `CREATE DATABASE`); each module creates and drops its own database |

CI: the PostgreSQL job already exports `TEST_POSTGRES_URL`, so the normal `pytest -v` runs both dialects; one extra step repeats the marked tests ten times.

A failure message names the scenario, dialect, iteration and seed (`[webhook_storm] dialect=sqlite iteration=1/3 seed='webhook_storm:1'`). The seed fixes the workload (which payload, which payment, which thread does what); thread scheduling is the OS's, so a failure is replayed by re-running the same iteration, not by seed alone.

## Harness (`tests/concurrency_harness.py`)

- **Real races.** Each worker is a thread with its own connection from a pool (24 connections). SQLite is a file in WAL mode with pysqlite's default deferred transactions and a 30 s busy timeout: reads take no lock, the first write queues behind the single writer and then sees the winner's committed rows. That is close to PostgreSQL READ COMMITTED for these paths. The in-memory shared-connection fixture used by the other tests is not used.
- **No sleeps.** `run_parallel` releases all workers through one `threading.Barrier`. `rendezvous(monkeypatch, owner, "name", n)` makes the first `n` callers of a function meet before any proceeds, which forces the overlap (for example all workers have checked "no such idempotency key" before any inserts). If a worker never arrives the barrier times out after 15 s instead of hanging.
- **Invariants after every scenario (`assert_invariants`).** `ledger.reconcile` is clean; per payment exactly one capture entry if succeeded or refunded, exactly one reversal if refunded, none otherwise; no duplicate payment per (tenant, idempotency key); the audit trail explains each payment's state in both directions (a success audit event for every state change, and no state change without one); processed provider events equal their audit events; no audit event targets a payment that does not exist.
- **Fault injection (`fault`, `lose_response_after_commit`).** `fault` raises `OperationalError("database is locked")` or a chosen exception before the Nth statement containing a fragment (`INSERT INTO journal_lines`) or at the COMMIT. `lose_response_after_commit` lets the commit succeed and then raises, so the client sees an error for work that is durable. "Process killed" is a `BaseException` raised mid-processing followed by dropping the session without commit.

## Shared-state write paths and their tests

| # | Path | Invariant | Race / fault | Test |
|---|---|---|---|---|
| 1 | `create_payment` insert (`uq_payments_tenant_idempotency`) | one payment per (tenant, key); replay returns it | N identical creates; unique violation at the first flush | `identical_creates`, `provider_creates` |
| 2 | same, different payload | one winner; other payloads get 409; no 500 | mixed payloads, one key | `same_key_different_payload` |
| 3 | `refund_payment` conditional UPDATE | one state change, one reversal, one audit event; losers return the refunded payment (200) | 8 concurrent refunds | `concurrent_refunds` |
| 4 | `post_entry` unique `(tenant, source, event)` and `reverses_entry_id` | at most one capture and one reversal per payment | all of the above | `assert_invariants` everywhere |
| 5 | `_store` insert (`uq_provider_events_provider_event_id`) | one event row; loser re-reads it | 50 deliveries of one event | `webhook_storm` |
| 6 | `_step` conditional UPDATE, `ConcurrentUpdate` -> 500 | one worker applies an event; the other retries cleanly | two workers inside one event | `two_workers_one_event` |
| 7 | two events, one payment | payment never moves backwards; capture once, reversal once | success vs refund event | `out_of_order_events` |
| 8 | webhook vs service refund | one reversal whichever wins | `process_webhook` vs `refund_payment` | `webhook_vs_service_refund` |
| 9 | reconcile provider comparison | follows processing order, not receipt order | refund event received first, applied last | `processing_order` (deterministic) |
| 10 | `provider_events` terminal-state trigger | processed/ignored rows frozen | a loser trying to overwrite a processed row gets a 500, not an overwrite | exercised indirectly: a loser's attempt to finish an already processed row is rejected and surfaces as a retryable 500; no direct overwrite test |
| 11 | registration (`users.email` unique) | one tenant; losers leave no tenant or ledger accounts | 8 registrations, one email | `registrations` |
| 12 | `consume_rate_limit` atomic upsert | no lost increment; admitted == limit exactly in one window | 12 threads x 3 calls; HTTP burst; login guessing | `rate_limit_atomic`, `http_burst`, `login_burst` |
| 13 | logout revocation | one revocation, one audit event | two concurrent logouts; logout vs requests | `double_logout`, `logout_vs_requests` |
| 14 | audit append and export | export is bounded, ordered, consistent with state while writes continue | 1 exporter, 4 writers | `audit_export` |
| 15 | ledger balance under mixed load | `reconcile` clean; ledger net equals succeeded payments | seeded mix of creates and refunds | `mixed_workload` |
| 16 | migrations 0005/0006 backfill | upgrade -> downgrade -> upgrade repeatable with data | twice, plus a no-op second upgrade | `migrations_round_trip` |
| 17 | every write step of create, refund and webhook | a fault leaves nothing; the retry completes once | `database is locked`, IntegrityError, COMMIT failure at each step | `test_failure_injection.py` |
| 18 | response lost after commit | client retry is a replay / duplicate, not a second effect | create and webhook | `lost_response_*` |
| 19 | process killed between webhook steps | the `received` event is completed exactly once by the retry | simulated kill | `process_killed_between_steps` |
| 20 | limiter storage failure | 503 and no business write | fault on `rate_limit_buckets` | `limiter_storage_failure` |

Not covered: multiple OS processes (the tests use threads in one process; the existing Phase 2 PostgreSQL test covers multi-process limiter contention), clock skew between servers, session expiry exactly at the request boundary (the check is a read-time comparison with no write to race).

## Expected outcomes per dialect

| Scenario | SQLite (tested) | PostgreSQL (expected, not yet run) |
|---|---|---|
| Identical creates | all 201, one `idempotent_replay: false` | same; losers block on the unique key until the winner commits, then replay |
| Concurrent refunds | all 200 | same; losers wait on the row lock, re-evaluate `status = 'succeeded'`, find 0 rows |
| Two workers, one event | one 200, one 500 | same; the loser's UPDATE waits on the payment row, then finds 0 rows |
| Webhook storm | one `processed`; every other answer `duplicate` or a retryable 500 | same |
| Locking errors | a writer waits up to 30 s, then `database is locked` (500) | no whole-database lock; deadlocks are not expected because every path takes locks in the same order (payment row, then journal rows) |
| Ledger balance trigger | enforced by code and `reconcile` only | also enforced by the deferred constraint trigger at COMMIT |

## Defects found and fixed

| # | Defect | Evidence | Root cause | Fix | Test that fails without it |
|---|---|---|---|---|---|
| 1 | Concurrent creates with one key: losers got **500**, not the replay | `identical_creates`: 1 x 201 and 11 x 500 `Payment could not be processed.` | `create_payment` caught the unique-key `IntegrityError` only around `commit()`, but for a succeeded payment the INSERT happens at the first flush inside `post_capture`, outside the `try` | `app/services.py`: the `try` now covers `post_capture` and `record_event` as well as the commit | `identical_creates`, `same_key_different_payload`, `provider_creates` |
| 2 | Two concurrent logouts wrote **two** `auth.logout` audit events for one revocation | `double_logout`: count 2 | read-then-write on `AuthSession.revoked_at`, no guard | `app/main.py`: conditional `UPDATE ... WHERE revoked_at IS NULL`; audit only if a row changed | `double_logout` |
| 3 | Reconciliation raised a false `provider_status_mismatch` after two events for one payment were processed out of receipt order | `out_of_order_events` and `webhook_vs_service_refund`; deterministic form `processing_order` | "latest processed event" was `max(provider_events.id)`, which is receipt order | `app/ledger.py`: a processed refund event outranks the rest, then the highest id | `processing_order` (deterministic), `out_of_order_events` |

## Findings that are documented, not changed (design decisions for the owner)

- **Concurrent refunds return 200, not 409.** Refund is idempotent by design (an existing test asserts a second refund returns 200 `refunded`). The brief's "rest 409" would change that API contract; not guessed.
- **A webhook that loses the in-flight race returns 500** (`ConcurrentUpdate`), relying on the provider to retry. Alternative: retry once inside the request. Left as designed in Phase 5.
- **`failed` provider events are not frozen** by the trigger (only `processed` and `ignored` are), so a redelivered amount-mismatch event is re-evaluated and re-audited each time. Bounded by the webhook rate limit; no state can change. Freezing `failed` is a Phase 5 design choice.
- **Per-account login throttling locks out the real owner** during a guessing burst (test `login_burst` asserts it). Known trade-off of the Phase 2 design.
- **Fixed-window limiter** admits exactly the limit inside one window and up to roughly twice across a window boundary (documented in Phase 2). The tests pin the clock to one window; the boundary behaviour is not retested here.
- **SQLite writer serialisation.** On SQLite a writer can wait the 30 s busy timeout and then fail with `database is locked`; the application's own engine uses SQLite's 5 s default. SQLite is a development database here.

## Mutation evidence

`mutate6.py` (kept in the lane folder next to `mutate5.py`, not in the repo) disables one protection at a time and runs the matching tests: 19 mutations, 17 make a test fail. Two survive and are redundant layers, not gaps: removing only the `post_entry` "already posted" read, or only the `uq_journal_entries_source_event` unique key, changes nothing observable because the other layer (plus the conditional UPDATE guard, which is killed by its own mutation) still stops a double posting. Removing both layers together was not mutated.

## Definition of production-ready: honest checklist

| Item (from the plan) | Verdict | Evidence |
|---|---|---|
| All phases complete | Partially met | Phases 0-6 have code and tests; 3-6 are unmerged and unreviewed by the owner; phase 5 is a mock provider only |
| Migrations repeatable | Met on SQLite, partial on PostgreSQL | upgrade/downgrade/upgrade with data tested (`migrations_round_trip`, Phase 4/5 tests); PostgreSQL run is CI-only and not yet seen green for Phase 6 |
| Security controls reviewed | Partially met | Auth, tenant isolation, rate limits, signed webhooks, audit are implemented and tested; no independent review or penetration test |
| Accounting controls reviewed | Partially met | Double-entry ledger, reconciliation and concurrency invariants tested; simulation-grade, no fees, settlement, partial refunds or accountant review |
| CI passes against the production database engine | Not met (unverified) | The workflow runs PostgreSQL 16, but Phase 3-6 PostgreSQL tests have not been run green by the author |
| Secrets, TLS, monitoring, backup/restore procedures | Not met | Secrets come from the environment only; no secrets manager, no monitoring or alerting, no tested backup/restore |
| Provider sandbox certification path completed | Not met | Mock provider only; no real adapter, no real signature semantics |
| Concurrency and failure-injection tests | Partially met | Implemented and green on SQLite; PostgreSQL run pending; threads, not multiple processes |

Remaining gates: real provider adapter and sandbox certification, a green PostgreSQL CI run of these tests, deployment (TLS, proxy, scheduler), secrets manager and rotation, monitoring and backup/restore drills, load tests on the target database, an independent penetration test and a PCI scope review. This project is **not** production-ready.
