"""Give each RFQ physical submission a durable campaign identity.

The per-task cap stops one task from overspending its own allowance, but a
revision or a second task could start again with a fresh per-task cap. A
campaign cap has to count reserve rows across tasks. This column is the durable
join key for that count; it is nullable because non-campaign work and historical
rows have no campaign.

Forward-only and additive.
"""

import sqlalchemy as sa
from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budget_ledger", sa.Column("campaign_id", sa.String(120), nullable=True))
    op.create_index(
        "ix_budget_ledger_campaign",
        "budget_ledger",
        ["organization_id", "campaign_id", "entry_type", "created_at"],
        unique=False,
        postgresql_where=sa.text("campaign_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_budget_ledger_campaign", table_name="budget_ledger")
    op.drop_column("budget_ledger", "campaign_id")
