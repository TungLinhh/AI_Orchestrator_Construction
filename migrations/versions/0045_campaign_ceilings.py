"""Make the campaign's physical-call ceiling durable and authoritative.

`0044` gave every reserve row a campaign id, which lets admission count calls
across tasks. It did not give the campaign a ceiling of its own: each task
carried its own copy of `physical_campaign_call_cap`, so a task created after a
settings change could silently enlarge the envelope for every other task in the
campaign.

This table is that ceiling. It is created from the smallest declared cap among
the campaign's existing tasks (or from the first caller when there are none),
and it is never raised by a task, revision, or settings change. Admission reads
the row after taking the campaign advisory lock; a task's own cap can only make
its share smaller.

Forward-only and additive.
"""

import sqlalchemy as sa
from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "campaign_ceilings",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organization_id", sa.String(40), nullable=False),
        sa.Column("campaign_id", sa.String(120), nullable=False),
        sa.Column("max_physical_calls", sa.Integer(), nullable=False),
        sa.Column("established_task_id", sa.String(40)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("organization_id", "id", name="uq_campaign_ceilings_org_id"),
        sa.UniqueConstraint(
            "organization_id", "campaign_id", name="uq_campaign_ceilings_org_campaign"
        ),
        sa.CheckConstraint("max_physical_calls >= 1", name="calls_positive"),
    )
    op.execute("ALTER TABLE campaign_ceilings ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE campaign_ceilings FORCE ROW LEVEL SECURITY")
    predicate = "organization_id = current_setting('app.current_tenant', true)"
    op.execute(
        "CREATE POLICY tenant_isolation ON campaign_ceilings"
        f" USING ({predicate}) WITH CHECK ({predicate})"
    )
    # The ceiling is append-only to the application role. There is deliberately
    # no UPDATE/DELETE grant: a new task or setting may tighten its own work but
    # cannot rewrite the campaign's authority.
    op.execute("GRANT SELECT, INSERT ON campaign_ceilings TO ao_app")

    # Backfill campaigns that already have tasks. The smallest cap any task
    # declared is the envelope; a larger later task cannot replace it. Campaigns
    # that exist only in the ledger have no declared cap to backfill from and
    # are established lazily by the first admission.
    op.execute(
        """
        INSERT INTO campaign_ceilings
            (id, organization_id, campaign_id, max_physical_calls, established_task_id)
        SELECT
            'cmp_' || md5(t.organization_id || ':' || (t.input->>'physical_call_campaign')),
            t.organization_id,
            t.input->>'physical_call_campaign',
            min((t.input->>'physical_campaign_call_cap')::int),
            min(t.id)
        FROM tasks t
        WHERE t.input->>'physical_call_campaign' IS NOT NULL
          AND t.input->>'physical_call_campaign' <> ''
          AND jsonb_typeof(t.input->'physical_campaign_call_cap') = 'number'
          AND (t.input->>'physical_campaign_call_cap') ~ '^[0-9]+$'
          AND (t.input->>'physical_campaign_call_cap')::int >= 1
        GROUP BY t.organization_id, t.input->>'physical_call_campaign'
        ON CONFLICT ON CONSTRAINT uq_campaign_ceilings_org_campaign DO NOTHING
        """
    )


def downgrade() -> None:
    op.drop_table("campaign_ceilings")
