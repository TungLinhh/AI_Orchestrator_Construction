"""Prove the `model_usage` ledger is written, not just readable.

The API serves a cost dashboard from this table and nothing ever inserted a row:
after a live provider call, `SELECT count(*) FROM model_usage` returned 0. This
test drives the exact recorder the bridge calls, against a real session, and
asserts on the row — including the routing decision, which is the whole reason
the per-call ledger is separate from the execution's total.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import func, select

from ai_orchestrator.persistence.models import ModelUsage
from ai_orchestrator.persistence.repositories.organization import (
    AgentDefinitionRepository,
    AgentRepository,
    RoleRepository,
)
from ai_orchestrator.persistence.repositories.task import TaskRepository

pytestmark = pytest.mark.integration


class _FakeResponse:
    """The shape the recorder reads.

    Built here rather than mocked, so a change to `ModelResponse` breaks this
    test instead of silently passing it.
    """

    def __init__(self) -> None:
        from ai_orchestrator.domain.budget import Money, TokenUsage
        from ai_orchestrator.models.gateway import RoutingDecision

        self.usage = TokenUsage(input_tokens=120, output_tokens=30, cache_read_tokens=5)
        self.cost_usd = Money("0.00042")
        self.estimated_cost_usd = Money("0.00042")
        # A real adapter attaches a verdict. Without one this response is
        # unaccounted by contract, which is not what this fixture models.
        from ai_orchestrator.domain.accounting import AccountingStatus, UsageAccounting

        self.accounting = UsageAccounting(
            status=AccountingStatus.VERIFIED,
            raw_usage={
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "cache_read_input_tokens": 5,
                "total_tokens": 150,
            },
            verified_usage=self.usage,
            reported_cost_usd=self.cost_usd,
        )
        self.latency_ms = 1826
        self.provider = "openrouter"
        self.model_used = "openai/gpt-4.1-mini"
        self.decision = RoutingDecision(
            provider="openrouter",
            model="openai/gpt-4.1-mini",
            profile="reasoning_high",
            reason="fallback after 1 failure(s)",
            routing_reason="fallback",
        )


async def _real_ids(tenant) -> tuple[str, str]:
    """A real agent and a real task.

    Every id here is a foreign key, and the schema refuses a fabricated one. That
    is the point: a cost row pointing at an agent that never existed is not
    evidence of anything.
    """
    role = await RoleRepository(tenant.session, tenant.organization_id).create(name="Worker")
    definition = await AgentDefinitionRepository(tenant.session, tenant.organization_id).create(
        name="worker-definition", role_id=role.id, system_instructions="You are a worker."
    )
    agent = await AgentRepository(tenant.session, tenant.organization_id).create(
        name="Worker", role_id=role.id, definition_id=definition.id
    )
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Ledger", goal="record a model call"
    )
    return agent.id, task.id


def _service(tenant) -> object:
    from ai_orchestrator.agent_runtime import ScriptedRuntime
    from ai_orchestrator.application.task_execution import TaskExecutionService

    return TaskExecutionService(tenant.session, tenant.organization_id, runtime=ScriptedRuntime())


async def test_a_model_call_produces_one_ledger_row(tenant) -> None:
    agent_id, task_id = await _real_ids(tenant)

    await _service(tenant)._record_model_call(
        _FakeResponse(), task_id=task_id, execution_id=None, agent_id=agent_id
    )
    await tenant.session.flush()

    rows = (
        (
            await tenant.session.execute(
                select(ModelUsage).where(ModelUsage.organization_id == tenant.organization_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].routing_reason == "fallback"
    assert rows[0].model_profile == "reasoning_high"
    assert rows[0].input_tokens == 120
    # Six decimal places, so a $0.00042 call does not round to $0.00.
    # Six decimal places, so a $0.00042 call does not round to $0.00. Compared
    # as a Decimal, because the column is NUMERIC(18,6) and a float comparison
    # would pass for values that the ledger could never store.
    assert Decimal(rows[0].cost_usd) == Decimal("0.000420")


async def test_a_fallback_is_recorded_as_a_fallback(tenant) -> None:
    """The claim the documentation makes, and the one the table could not keep
    before this recorder existed."""
    agent_id, task_id = await _real_ids(tenant)
    await _service(tenant)._record_model_call(
        _FakeResponse(), task_id=task_id, execution_id=None, agent_id=agent_id
    )
    await tenant.session.flush()

    reason = await tenant.session.scalar(
        select(ModelUsage.routing_reason).where(
            ModelUsage.organization_id == tenant.organization_id
        )
    )
    assert reason != "primary"


async def test_a_refusal_is_not_recorded(tenant) -> None:
    """The gateway declined before reaching a provider, so there is no call.

    A row naming no model would be a lie in the one table whose whole purpose is
    to say what was actually called.
    """
    agent_id, task_id = await _real_ids(tenant)
    response = _FakeResponse()
    response.model_used = ""
    response.decision = None

    await _service(tenant)._record_model_call(
        response, task_id=task_id, execution_id=None, agent_id=agent_id
    )
    await tenant.session.flush()

    count = await tenant.session.scalar(
        select(func.count())
        .select_from(ModelUsage)
        .where(ModelUsage.organization_id == tenant.organization_id)
    )
    assert count == 0


def _accounted_response(raw_usage: dict) -> object:
    """A `ModelResponse` the way a real provider builds one, verdict included."""
    from ai_orchestrator.domain.accounting import classify_usage
    from ai_orchestrator.models.gateway import ModelResponse

    response = ModelResponse(
        text="answer",
        model_used="dots-studio/dots-3-note-preview:free",
        provider="openrouter",
        latency_ms=10,
    )
    response.install_accounting(classify_usage(raw_usage))
    return response


async def test_a_quarantined_call_records_null_usage_not_zero(tenant) -> None:
    """Unknown is not zero: a contradicting usage object stores as NULL.

    The token columns are nullable precisely so the ledger can say "we do not
    know what this call cost" instead of claiming it was free.
    """
    agent_id, task_id = await _real_ids(tenant)
    await _service(tenant)._record_model_call(
        _accounted_response(
            {
                "prompt_tokens": 1446,
                "completion_tokens": 949,
                "completion_tokens_details": {"reasoning_tokens": 1006},
            }
        ),
        task_id=task_id,
        execution_id=None,
        agent_id=agent_id,
    )
    await tenant.session.flush()

    row = (
        await tenant.session.execute(
            select(ModelUsage).where(ModelUsage.organization_id == tenant.organization_id)
        )
    ).scalar_one()
    assert row.accounting_status == "quarantined"
    assert row.input_tokens is None
    assert row.output_tokens is None
    assert row.reasoning_tokens is None
    assert row.cost_usd is None
    # The provider's own object is preserved for the audit trail.
    assert row.raw_usage["completion_tokens_details"]["reasoning_tokens"] == 1006


async def test_a_verified_call_records_its_counts_and_status(tenant) -> None:
    agent_id, task_id = await _real_ids(tenant)
    await _service(tenant)._record_model_call(
        _accounted_response(
            {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "completion_tokens_details": {"reasoning_tokens": 20},
                "cost": "0.0002",
            }
        ),
        task_id=task_id,
        execution_id=None,
        agent_id=agent_id,
    )
    await tenant.session.flush()

    row = (
        await tenant.session.execute(
            select(ModelUsage).where(ModelUsage.organization_id == tenant.organization_id)
        )
    ).scalar_one()
    assert row.accounting_status == "verified"
    assert row.input_tokens == 100
    assert row.output_tokens == 30
    assert row.reasoning_tokens == 20
    assert Decimal(row.cost_usd) == Decimal("0.000200")
    assert row.raw_usage["prompt_tokens"] == 100
