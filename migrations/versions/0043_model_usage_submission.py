"""Link each model-usage row to the physical submission it settles.

Without this column the ledger can hold a committed settlement while the
business transaction that would have written `model_usage` rolled back, and no
summary can tell that the cost has no usage row. The column is nullable because
usage rows written before admission existed have no submission identity; a
non-null value lets the API detect an orphan commit by joining on
``(organization_id, submission_id)``.

Forward-only and additive. The index supports the orphan query and per-attempt
audit lookups.
"""

import sqlalchemy as sa
from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_usage", sa.Column("submission_id", sa.String(40), nullable=True))
    op.create_index(
        "ix_model_usage_submission",
        "model_usage",
        ["organization_id", "submission_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_model_usage_submission", table_name="model_usage")
    op.drop_column("model_usage", "submission_id")
