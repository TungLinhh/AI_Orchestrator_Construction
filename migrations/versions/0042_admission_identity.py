"""Give a reservation content identity and durable task/execution attribution.

Three gaps are closed here, all forward-only and additive:

  * ``request_fingerprint`` -- the submission's meaning (model, payload, declared
    bounds, task/execution scope), not just its id. A reused id with a different
    request is now detectable instead of being charged against the old hold.
  * ``attributed_task_id`` / ``attributed_execution_id`` -- plain, non-FK
    attribution that is always written, even when the task or execution row is
    still uncommitted and the FK columns must stay NULL. Task-filtered summaries
    and reconciliation use ``COALESCE(fk, attributed)`` so a hold cannot vanish
    from the operator's view during the failure window.
  * indexes for the attributed lookups.

Existing rows are backfilled from the FK columns where they exist. No historical
row is rewritten beyond that derived attribution.
"""

import sqlalchemy as sa
from alembic import op

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None

_ID = sa.String(40)


def upgrade() -> None:
    op.add_column("budget_ledger", sa.Column("request_fingerprint", sa.String(64), nullable=True))
    op.add_column("budget_ledger", sa.Column("attributed_task_id", _ID, nullable=True))
    op.add_column("budget_ledger", sa.Column("attributed_execution_id", _ID, nullable=True))

    op.execute(
        "UPDATE budget_ledger SET attributed_task_id = task_id"
        " WHERE attributed_task_id IS NULL AND task_id IS NOT NULL"
    )
    op.execute(
        "UPDATE budget_ledger SET attributed_execution_id = execution_id"
        " WHERE attributed_execution_id IS NULL AND execution_id IS NOT NULL"
    )

    op.create_index(
        "ix_budget_ledger_attributed_task",
        "budget_ledger",
        ["organization_id", "attributed_task_id", "created_at"],
    )
    op.create_index(
        "ix_budget_ledger_attributed_execution",
        "budget_ledger",
        ["organization_id", "attributed_execution_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_budget_ledger_attributed_execution", table_name="budget_ledger")
    op.drop_index("ix_budget_ledger_attributed_task", table_name="budget_ledger")
    op.drop_column("budget_ledger", "attributed_execution_id")
    op.drop_column("budget_ledger", "attributed_task_id")
    op.drop_column("budget_ledger", "request_fingerprint")
