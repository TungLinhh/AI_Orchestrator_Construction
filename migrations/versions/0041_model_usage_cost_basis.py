"""Record whether a call's cost was measured by the provider or estimated by us.

`model_usage.cost_usd` already stores a verified call's cost, but it did not say
whether that number was the provider's bill or our arithmetic from its published
price list. The two are not the same claim. ``cost_basis`` names the source
(``measured`` | ``estimated``) and ``estimated_cost_usd`` keeps the arithmetic
figure even when a measured bill is present, so the difference is inspectable.
Reserved cost stays on ``budget_ledger`` where the hold lives.

Nullable; historical rows are not rewritten. Forward-only in practice.
"""

import sqlalchemy as sa
from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "model_usage",
        sa.Column("estimated_cost_usd", sa.Numeric(18, 6), nullable=True),
    )
    op.add_column("model_usage", sa.Column("cost_basis", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("model_usage", "cost_basis")
    op.drop_column("model_usage", "estimated_cost_usd")
