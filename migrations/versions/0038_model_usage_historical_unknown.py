"""Correct the historical accounting backfill: history is not provably verified.

Migration 0037 marked every pre-existing `model_usage` row ``verified`` on the
belief that the old parser only stored self-consistent usage. That belief does
not hold. The old parser:

  * defaulted a *missing* count to ``0`` (`raw_usage.get("completion_tokens") or 0`),
    so a zero in the ledger may mean "the provider omitted it", not "no tokens
    were used";
  * checked only ``reasoning_tokens <= completion_tokens``; it did not check
    ``total_tokens``, ``cached_tokens <= prompt_tokens``, a malformed
    ``*_tokens_details`` or a non-finite cost;
  * recorded no raw object, so there is nothing to re-classify against.

A historical row therefore cannot be *proven* measured. This migration moves
those rows to ``unknown`` -- the honest state -- while leaving their numeric
columns untouched as a record of what was written at the time. Rows the new
recorder has written are identifiable by a non-NULL ``raw_usage`` (a verified or
quarantined provider object); they keep their own verdict, including ``unknown``
for a response that carried no usage at all.
"""

import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Only the rows the blanket backfill in 0037 could have verified *and* that
    # carry no raw provider object to justify it. A new row with no raw object is
    # already `unknown`, so the status predicate keeps this idempotent.
    op.execute(
        sa.text(
            "UPDATE model_usage"
            " SET accounting_status = 'unknown'"
            " WHERE raw_usage IS NULL AND accounting_status = 'verified'"
        )
    )


def downgrade() -> None:
    # The distinction this migration erases cannot be reconstructed: restoring
    # `verified` on every raw-less row would re-assert the very claim that was
    # false. Leave the statuses as they are.
    pass
