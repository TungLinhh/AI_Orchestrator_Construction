"""Persist a settlement's overshoot on the commit row.

A reserve is a conservative upper bound; the provider's actual can exceed it.
Committing the actual and only logging the difference leaves the operator with a
warning in a log file and no state to reconcile. These columns make the overshoot
a first-class, queryable fact of the commit row:

  * ``overshoot_tokens`` -- ``max(0, actual_tokens - reserved_tokens)``;
  * ``overshoot_cost_usd`` -- ``max(0, actual_cost - reserved_cost)``.

Both are nullable because historical and non-commit rows have no overshoot. No
existing row is rewritten. Forward-only in practice; the downgrade exists for a
scratch database.
"""

import sqlalchemy as sa
from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budget_ledger", sa.Column("overshoot_tokens", sa.Integer(), nullable=True))
    op.add_column(
        "budget_ledger",
        sa.Column("overshoot_cost_usd", sa.Numeric(18, 6), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("budget_ledger", "overshoot_cost_usd")
    op.drop_column("budget_ledger", "overshoot_tokens")
