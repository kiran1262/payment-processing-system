"""Add the append-only double-entry ledger and backfill existing payments.

Revision ID: 0005_ledger
Revises: 0004_audit_events

Updates and deletes on all three ledger tables are rejected by triggers (SQLite
and PostgreSQL; TRUNCATE too on PostgreSQL). PostgreSQL also checks each entry's
balance at commit with a deferred constraint trigger; SQLite cannot defer a
check, so there the application code and the reconciliation report enforce it.
Backfill is set-based, flagged origin='backfill', and skips anything already
posted. DROP TABLE (downgrade) is not blocked.
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0005_ledger"
down_revision: Union[str, None] = "0004_audit_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("ledger_accounts", "journal_entries", "journal_lines")
ENTRY_KEY = ("e.tenant_id = p.tenant_id AND e.source_type = 'payment' "
             "AND e.source_id = p.payment_id AND e.event = ")


def upgrade() -> None:
    op.create_table(
        "ledger_accounts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "code", "currency", name="uq_ledger_accounts_tenant_code_currency"),
    )
    op.create_table(
        "journal_entries",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("source_type", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=64), nullable=False),
        sa.Column("event", sa.String(length=32), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("reverses_entry_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["reverses_entry_id"], ["journal_entries.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "source_type", "source_id", "event", name="uq_journal_entries_source_event"),
        sa.UniqueConstraint("reverses_entry_id", name="uq_journal_entries_reverses_entry_id"),
        sa.CheckConstraint("origin IN ('live', 'backfill')", name="ck_journal_entries_origin"),
    )
    op.create_index("ix_journal_entries_tenant_id", "journal_entries", ["tenant_id"])
    op.create_table(
        "journal_lines",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("entry_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("debit_paise", sa.Integer(), nullable=False),
        sa.Column("credit_paise", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["entry_id"], ["journal_entries.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["account_id"], ["ledger_accounts.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("debit_paise >= 0 AND credit_paise >= 0 AND (debit_paise > 0) <> (credit_paise > 0)",
                           name="ck_journal_lines_one_positive_side"),
    )
    op.create_index("ix_journal_lines_entry_id", "journal_lines", ["entry_id"])
    op.create_index("ix_journal_lines_account_id", "journal_lines", ["account_id"])

    _backfill()
    _create_triggers(op.get_bind().dialect.name)


def _backfill() -> None:
    """Derive history from payments only; declined payments moved no money and post nothing."""
    for code in ("gateway_clearing", "customer_payments"):
        op.execute(f"""
            INSERT INTO ledger_accounts (tenant_id, code, currency)
            SELECT t.id, '{code}', 'INR' FROM tenants t
            WHERE NOT EXISTS (SELECT 1 FROM ledger_accounts a
                              WHERE a.tenant_id = t.id AND a.code = '{code}' AND a.currency = 'INR')""")
    op.execute(f"""
        INSERT INTO journal_entries (tenant_id, currency, source_type, source_id, event, origin, reverses_entry_id, created_at)
        SELECT p.tenant_id, p.currency, 'payment', p.payment_id, 'capture', 'backfill', NULL, p.created_at
        FROM payments p
        WHERE p.status IN ('succeeded', 'refunded') AND p.amount_paise > 0
          AND NOT EXISTS (SELECT 1 FROM journal_entries e WHERE {ENTRY_KEY}'capture')""")
    op.execute(f"""
        INSERT INTO journal_entries (tenant_id, currency, source_type, source_id, event, origin, reverses_entry_id, created_at)
        SELECT p.tenant_id, p.currency, 'payment', p.payment_id, 'refund', 'backfill', c.id,
               COALESCE(p.refunded_at, p.created_at)
        FROM payments p JOIN journal_entries c ON {ENTRY_KEY.replace('e.', 'c.')}'capture'
        WHERE p.status = 'refunded'
          AND NOT EXISTS (SELECT 1 FROM journal_entries e WHERE {ENTRY_KEY}'refund')""")
    # (event, debit account, credit account): a refund swaps the capture sides.
    for event, debit, credit in (("capture", "gateway_clearing", "customer_payments"),
                                 ("refund", "customer_payments", "gateway_clearing")):
        for account, columns in ((debit, "p.amount_paise, 0"), (credit, "0, p.amount_paise")):
            op.execute(f"""
                INSERT INTO journal_lines (entry_id, account_id, debit_paise, credit_paise)
                SELECT e.id, a.id, {columns}
                FROM journal_entries e
                JOIN payments p ON {ENTRY_KEY}'{event}'
                JOIN ledger_accounts a ON a.tenant_id = e.tenant_id AND a.currency = e.currency AND a.code = '{account}'
                WHERE e.origin = 'backfill'
                  AND NOT EXISTS (SELECT 1 FROM journal_lines l WHERE l.entry_id = e.id AND l.account_id = a.id)""")


def _create_triggers(dialect: str) -> None:
    if dialect == "postgresql":
        op.execute("""
            CREATE FUNCTION ledger_reject_mutation() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
            END;
            $$ LANGUAGE plpgsql
        """)
        for table in TABLES:
            op.execute(f"""
                CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION ledger_reject_mutation()""")
            op.execute(f"""
                CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table}
                FOR EACH STATEMENT EXECUTE FUNCTION ledger_reject_mutation()""")
        op.execute("""
            CREATE FUNCTION journal_entry_check_balance() RETURNS trigger AS $$
            DECLARE debit bigint; credit bigint; n integer;
            BEGIN
                SELECT COALESCE(SUM(debit_paise), 0), COALESCE(SUM(credit_paise), 0), COUNT(*)
                  INTO debit, credit, n FROM journal_lines WHERE entry_id = NEW.entry_id;
                IF n < 2 OR debit <> credit THEN
                    RAISE EXCEPTION 'journal entry % is not balanced', NEW.entry_id;
                END IF;
                RETURN NULL;
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""
            CREATE CONSTRAINT TRIGGER journal_lines_balanced AFTER INSERT ON journal_lines
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION journal_entry_check_balance()""")
    elif dialect == "sqlite":
        for table in TABLES:
            for operation in ("UPDATE", "DELETE"):
                op.execute(f"""
                    CREATE TRIGGER {table}_no_{operation.lower()} BEFORE {operation} ON {table}
                    BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END""")


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("DROP TRIGGER journal_lines_balanced ON journal_lines")
        op.execute("DROP FUNCTION journal_entry_check_balance()")
        for table in TABLES:
            op.execute(f"DROP TRIGGER {table}_no_truncate ON {table}")
            op.execute(f"DROP TRIGGER {table}_append_only ON {table}")
        op.execute("DROP FUNCTION ledger_reject_mutation()")
    elif dialect == "sqlite":
        for table in TABLES:
            for operation in ("delete", "update"):
                op.execute(f"DROP TRIGGER {table}_no_{operation}")
    op.drop_index("ix_journal_lines_account_id", table_name="journal_lines")
    op.drop_index("ix_journal_lines_entry_id", table_name="journal_lines")
    op.drop_table("journal_lines")
    op.drop_index("ix_journal_entries_tenant_id", table_name="journal_entries")
    op.drop_table("journal_entries")
    op.drop_table("ledger_accounts")
