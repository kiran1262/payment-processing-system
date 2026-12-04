"""Add provider references on payments and the provider_events table.

Revision ID: 0006_provider_events
Revises: 0005_ledger

provider_events rows are never deleted. Their identity columns are immutable, and once a row is
processed or ignored it is frozen (SQLite and PostgreSQL triggers; TRUNCATE too on PostgreSQL).
received and failed rows may still move to a final status when the provider redelivers.
DROP TABLE (downgrade) is not blocked.
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0006_provider_events"
down_revision: Union[str, None] = "0005_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

IMMUTABLE = ("provider", "provider_event_id", "event_type", "payload_sha256", "payment_ref", "amount_paise",
             "currency", "received_at")
FROZEN = "OLD.status IN ('processed', 'ignored')"


def upgrade() -> None:
    op.add_column("payments", sa.Column("provider", sa.String(length=32), nullable=True))
    op.add_column("payments", sa.Column("provider_payment_ref", sa.String(length=64), nullable=True))
    op.create_index("uq_payments_provider_ref", "payments", ["provider", "provider_payment_ref"], unique=True)
    op.create_table(
        "provider_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_event_id", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("payment_ref", sa.String(length=64), nullable=True),
        sa.Column("amount_paise", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=True),
        sa.Column("tenant_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "provider_event_id", name="uq_provider_events_provider_event_id"),
        sa.CheckConstraint("status IN ('received', 'processed', 'ignored', 'failed')", name="ck_provider_events_status"),
    )
    op.create_index("ix_provider_events_tenant_id", "provider_events", ["tenant_id"])
    _create_triggers(op.get_bind().dialect.name)


def _create_triggers(dialect: str) -> None:
    if dialect == "postgresql":
        op.execute("""
            CREATE FUNCTION provider_events_guard() RETURNS trigger AS $$
            BEGIN
                IF TG_OP <> 'UPDATE' THEN
                    RAISE EXCEPTION 'provider_events is append-only';
                END IF;
                IF OLD.status IN ('processed', 'ignored') OR
                   (""" + ", ".join(f"NEW.{c}" for c in IMMUTABLE) + """) IS DISTINCT FROM
                   (""" + ", ".join(f"OLD.{c}" for c in IMMUTABLE) + """) THEN
                    RAISE EXCEPTION 'provider_events row is immutable';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""CREATE TRIGGER provider_events_guard_row BEFORE UPDATE OR DELETE ON provider_events
                      FOR EACH ROW EXECUTE FUNCTION provider_events_guard()""")
        op.execute("""CREATE TRIGGER provider_events_no_truncate BEFORE TRUNCATE ON provider_events
                      FOR EACH STATEMENT EXECUTE FUNCTION provider_events_guard()""")
    elif dialect == "sqlite":
        changed = " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in IMMUTABLE)
        op.execute("""CREATE TRIGGER provider_events_no_delete BEFORE DELETE ON provider_events
                      BEGIN SELECT RAISE(ABORT, 'provider_events is append-only'); END""")
        op.execute(f"""CREATE TRIGGER provider_events_no_rewrite BEFORE UPDATE ON provider_events
                       WHEN {FROZEN} OR {changed}
                       BEGIN SELECT RAISE(ABORT, 'provider_events row is immutable'); END""")


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("DROP TRIGGER provider_events_no_truncate ON provider_events")
        op.execute("DROP TRIGGER provider_events_guard_row ON provider_events")
        op.execute("DROP FUNCTION provider_events_guard()")
    elif dialect == "sqlite":
        op.execute("DROP TRIGGER provider_events_no_rewrite")
        op.execute("DROP TRIGGER provider_events_no_delete")
    op.drop_index("ix_provider_events_tenant_id", table_name="provider_events")
    op.drop_table("provider_events")
    op.drop_index("uq_payments_provider_ref", table_name="payments")
    op.drop_column("payments", "provider_payment_ref")
    op.drop_column("payments", "provider")
