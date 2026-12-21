"""Separate usage accounting from artifact quality on the model_usage ledger.

A provider can answer with a valid artifact and a self-contradictory `usage`
object (real example: `reasoning_tokens > completion_tokens`). The old parser
rejected the whole response, which threw the artifact away over a bookkeeping
error. From here the ledger records the *accounting verdict* instead:

  * ``accounting_status`` is one of ``verified`` / ``quarantined`` / ``unknown``;
  * the token columns and ``cost_usd`` are nullable, and ``NULL`` means "unknown"
    -- deliberately not ``0``, which would read as "this call was free";
  * ``raw_usage`` keeps the provider's object verbatim for the audit trail.

Every pre-existing row was written by the older parser, which defaulted a
*missing* count to ``0`` and checked only ``reasoning_tokens <=
completion_tokens``. Such a row cannot be proven measured, so the blanket
backfill below is corrected by migration ``0038``, which moves raw-less
historical rows to ``unknown``. New rows carry their own verdict from the
recorder.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None

_TOKEN_COLUMNS = ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens")


def upgrade() -> None:
    op.add_column(
        "model_usage",
        sa.Column(
            "accounting_status",
            sa.String(128),
            nullable=False,
            server_default="unknown",
        ),
    )
    op.add_column("model_usage", sa.Column("raw_usage", pg.JSONB(), nullable=True))
    for column in _TOKEN_COLUMNS:
        # Dropping the server default is the point: with `DEFAULT 0` in place, a
        # recorded `NULL` (unknown) would be replaced by `0` (free). The column
        # must be able to hold the absence of an answer.
        op.alter_column(
            "model_usage",
            column,
            existing_type=sa.Integer(),
            nullable=True,
            server_default=None,
        )
    op.alter_column(
        "model_usage",
        "cost_usd",
        existing_type=sa.Numeric(18, 6),
        nullable=True,
        server_default=None,
    )
    # Historical rows cannot be proven measured (see the module docstring and
    # migration 0038, which corrects this blanket claim to `unknown`).
    op.execute("UPDATE model_usage SET accounting_status = 'verified'")
    op.create_check_constraint(
        "accounting_status_known",
        "model_usage",
        "accounting_status IN ('verified', 'quarantined', 'unknown')",
    )


def downgrade() -> None:
    op.drop_constraint("accounting_status_known", "model_usage", type_="check")
    # A row written under the new contract may hold NULL where the old NOT NULL
    # columns demand a number. Collapse unknown to 0 on the way down; the
    # distinction cannot survive a schema that has nowhere to put it.
    op.execute(
        "UPDATE model_usage SET"
        " input_tokens = COALESCE(input_tokens, 0),"
        " output_tokens = COALESCE(output_tokens, 0),"
        " reasoning_tokens = COALESCE(reasoning_tokens, 0),"
        " cache_read_tokens = COALESCE(cache_read_tokens, 0),"
        " cost_usd = COALESCE(cost_usd, 0)"
    )
    for column in _TOKEN_COLUMNS:
        op.alter_column(
            "model_usage",
            column,
            existing_type=sa.Integer(),
            nullable=False,
            server_default="0",
        )
    op.alter_column(
        "model_usage",
        "cost_usd",
        existing_type=sa.Numeric(18, 6),
        nullable=False,
        server_default="0",
    )
    op.drop_column("model_usage", "raw_usage")
    op.drop_column("model_usage", "accounting_status")
