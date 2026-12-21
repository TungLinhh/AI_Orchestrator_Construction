"""Make `budget_ledger` usable for durable, idempotent model-call admission.

Before this migration the table had only the shape of an append-only ledger
(`entry_type`, tokens, cost, a note). It had no identity for one *physical*
submission, so a retry could not be told apart from a duplicate delivery, and no
link from a commit back to the hold it settles. This migration adds exactly that
identity and nothing that changes existing rows:

  * ``submission_id`` -- nullable, because historical rows predate submissions;
  * ``reservation_entry_id`` -- a self-FK to the ``reserve`` row this
    commit/release/retain belongs to;
  * ``accounting_status`` -- the verdict recorded with the settlement;
  * a **partial** unique index on ``(organization_id, submission_id,
    entry_type)`` where ``submission_id IS NOT NULL``. That permits any number
    of historical (NULL) rows while making a second reserve/commit/retain/release
    for one submission impossible at the database level;
  * a partial index over open ``reserve`` rows for reconciliation queries.

Forward-only in practice: the dev and test schemas are migrated, never
downgraded. The downgrade below exists so the revision is reversible in a
scratch database, and it drops only the columns this revision added.
"""

import sqlalchemy as sa
from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None

_ID = sa.String(40)


def upgrade() -> None:
    op.add_column("budget_ledger", sa.Column("submission_id", _ID, nullable=True))
    op.add_column("budget_ledger", sa.Column("reservation_entry_id", _ID, nullable=True))
    op.add_column(
        "budget_ledger",
        sa.Column("accounting_status", sa.String(128), nullable=True),
    )

    # Composite because every tenant-scoped FK in this schema carries the
    # organization alongside the id; a bare id FK would let one tenant point at
    # another tenant's row.
    op.create_foreign_key(
        "fk_budget_ledger_reservation_entry_id_budget_ledger",
        "budget_ledger",
        "budget_ledger",
        ["organization_id", "reservation_entry_id"],
        ["organization_id", "id"],
    )

    # Partial: NULL historical rows are not submissions and must not collide.
    op.create_index(
        "uq_budget_ledger_submission_entry",
        "budget_ledger",
        ["organization_id", "submission_id", "entry_type"],
        unique=True,
        postgresql_where=sa.text("submission_id IS NOT NULL"),
    )
    # Reconciliation scans open holds by age, not the whole ledger.
    op.create_index(
        "ix_budget_ledger_reconciliation",
        "budget_ledger",
        ["organization_id", "entry_type", "created_at"],
        unique=False,
        postgresql_where=sa.text("entry_type = 'reserve'"),
    )


def downgrade() -> None:
    op.drop_index("ix_budget_ledger_reconciliation", table_name="budget_ledger")
    op.drop_index("uq_budget_ledger_submission_entry", table_name="budget_ledger")
    op.drop_constraint(
        "fk_budget_ledger_reservation_entry_id_budget_ledger",
        "budget_ledger",
        type_="foreignkey",
    )
    op.drop_column("budget_ledger", "accounting_status")
    op.drop_column("budget_ledger", "reservation_entry_id")
    op.drop_column("budget_ledger", "submission_id")
