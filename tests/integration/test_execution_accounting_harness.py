"""Accounting through the real `TaskExecutionService`, not just the gateway.

The unit contract proves `ModelRequest.admit` takes a hold before a POST. That is
not the same claim as "the product's execution path takes it": the runtime is
what builds the `ModelRequest`, and a session/runtime that forgets the ledger
would pass every gateway test while spending without a hold. This harness drives
`TaskExecutionService.execute_task` with a runtime that uses the *context's*
`budget_state` / `budget_admission` (the objects the service installed) and a
real `OpenAICompatibleProvider` whose only transport is `httpx.MockTransport`.

It proves, on the real tables:
  * the service provisions and hands over the durable ledger;
  * a 503 then 200 produces two physical POSTs, two reserve rows, one commit;
  * the failed attempt's hold stays held (it may have been billed);
  * the verified call is recorded once, not double-counted.

No real network, no model call.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.domain.budget import ModelPricing, Money, TokenUsage
from ai_orchestrator.domain.contracts import AgentResult, AgentResultStatus
from ai_orchestrator.models.gateway import (
    ModelCandidate,
    ModelGateway,
    ModelProfile,
    ModelRequest,
)
from ai_orchestrator.models.providers import OpenAICompatibleProvider
from ai_orchestrator.persistence.models import BudgetLedgerEntry, ModelUsage
from ai_orchestrator.persistence.repositories.organization import (
    AgentDefinitionRepository,
    AgentRepository,
    RoleRepository,
)
from ai_orchestrator.persistence.repositories.task import TaskRepository

pytestmark = pytest.mark.integration


class _GatewayRuntime:
    """The runtime contract the product calls, backed by a real gateway."""

    name = "gateway-harness"

    def __init__(self, gateway: ModelGateway) -> None:
        self._gateway = gateway
        self.calls = 0

    async def execute(self, task, context, *, record_usage=None, **kwargs):
        self.calls += 1
        # Read the objects the *service* put on the context. If it failed to wire
        # admission, these are None and the gateway runs without a durable hold.
        request = ModelRequest(
            profile="harness",
            prompt=task.goal,
            max_output_tokens=5,
            input_token_upper_bound=100,
            budget=getattr(context, "budget_state", None),
            admission_ledger=getattr(context, "budget_admission", None),
            caller_validates_output=False,
        )
        response = await self._gateway.complete(request)
        if record_usage is not None:
            await record_usage(response)
        return AgentResult(
            task_id=str(task.task_id),
            execution_id=str(task.execution_id),
            status=AgentResultStatus.COMPLETED,
            summary="Harness artifact; no external action performed",
            output={"ok": "synthetic"},
            usage=response.verified_usage or TokenUsage(),
            cost_usd=response.cost_usd,
            model_used=response.model_used,
        )


def _gateway(statuses: list[int], body: dict) -> ModelGateway:
    def handler(request: httpx.Request) -> httpx.Response:
        if statuses.pop(0) != 200:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return httpx.Response(200, json=body)

    provider = OpenAICompatibleProvider(
        "openrouter",
        api_key="k",
        base_url="https://example.test/v1",
        timeout_s=5,
        max_retries=1,
    )
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test/v1"
    )
    candidate = ModelCandidate(
        provider="openrouter",
        model="harness-model",
        max_input_tokens=1_000,
        pricing=ModelPricing(input_per_mtok=Money("1"), output_per_mtok=Money("1")),
    )
    return ModelGateway(
        providers={"openrouter": provider},
        profiles={
            "harness": ModelProfile(
                name="harness",
                candidates=(candidate,),
                requires_tools=False,
                requires_structured_output=False,
                max_retries=1,
            )
        },
    )


async def _agent_and_task(tenant) -> tuple[str, str]:
    role = await RoleRepository(tenant.session, tenant.organization_id).create(name="Harness")
    definition = await AgentDefinitionRepository(tenant.session, tenant.organization_id).create(
        name="harness-definition", role_id=role.id, system_instructions="You are a harness."
    )
    agent = await AgentRepository(tenant.session, tenant.organization_id).create(
        name="Harness Agent", role_id=role.id, definition_id=definition.id
    )
    # A draft agent is refused before the runtime starts; this is a live
    # execution-path harness, so the registry entry has to be active.
    agent.lifecycle_status = "active"
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Accounting harness",
        goal="Answer a synthetic question; perform no external action",
        owner_agent_id=agent.id,
    )
    # Capture before commit: the session expires attributes on commit, and
    # reading them back from the test's non-greenlet context is a lazy load.
    ids = (str(agent.id), str(task.id))
    await tenant.commit()
    return ids


async def test_execute_task_admits_and_settles_on_the_product_path(tenant) -> None:
    agent_id, task_id = await _agent_and_task(tenant)
    body = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    gateway = _gateway([503, 200], body)
    runtime = _GatewayRuntime(gateway)
    service = TaskExecutionService(tenant.session, tenant.organization_id, runtime=runtime)
    try:
        outcome = await service.execute_task(task_id, agent_id=agent_id)
        await tenant.commit()
    finally:
        await gateway.aclose()

    assert outcome.status == "completed", outcome
    assert runtime.calls == 1

    rows = list(
        (
            await tenant.session.scalars(
                select(BudgetLedgerEntry).where(
                    BudgetLedgerEntry.organization_id == tenant.organization_id,
                    BudgetLedgerEntry.submission_id.is_not(None),
                )
            )
        ).all()
    )
    reserves = [r for r in rows if r.entry_type == "reserve"]
    commits = [r for r in rows if r.entry_type == "commit"]
    # Two physical POSTs -> two holds; only the successful one settles.
    assert len(reserves) == 2, reserves
    assert len(commits) == 1, commits
    assert commits[0].tokens == 5
    assert commits[0].accounting_status == "verified"
    assert commits[0].submission_id == reserves[-1].submission_id

    usages = list(
        (
            await tenant.session.scalars(
                select(ModelUsage).where(
                    ModelUsage.organization_id == tenant.organization_id,
                    ModelUsage.task_id == task_id,
                )
            )
        ).all()
    )
    # One response, one usage row: the retry did not double-count the artifact.
    assert len(usages) == 1
    assert usages[0].accounting_status == "verified"
    assert usages[0].input_tokens == 3
    assert usages[0].cost_basis == "estimated"


async def test_execute_task_keeps_a_quarantined_hold_and_does_not_record_zero(tenant) -> None:
    agent_id, task_id = await _agent_and_task(tenant)
    # A report that contradicts itself: completion + reasoning > total. The
    # artifact is still an answer; the numbers may not be trusted.
    body = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 3,
            "completion_tokens": 2,
            "total_tokens": 99,
        },
    }
    gateway = _gateway([200], body)
    runtime = _GatewayRuntime(gateway)
    service = TaskExecutionService(tenant.session, tenant.organization_id, runtime=runtime)
    try:
        outcome = await service.execute_task(task_id, agent_id=agent_id)
        await tenant.commit()
    finally:
        await gateway.aclose()

    assert outcome.status == "completed", outcome
    rows = list(
        (
            await tenant.session.scalars(
                select(BudgetLedgerEntry).where(
                    BudgetLedgerEntry.organization_id == tenant.organization_id,
                    BudgetLedgerEntry.submission_id.is_not(None),
                )
            )
        ).all()
    )
    assert [r.entry_type for r in rows].count("reserve") == 1
    assert [r.entry_type for r in rows].count("commit") == 0
    assert [r.entry_type for r in rows].count("retain") == 1
    retain = next(r for r in rows if r.entry_type == "retain")
    assert "quarantined" in retain.note

    usage = (
        await tenant.session.scalars(
            select(ModelUsage).where(
                ModelUsage.organization_id == tenant.organization_id,
                ModelUsage.task_id == task_id,
            )
        )
    ).one()
    assert usage.accounting_status == "quarantined"
    assert usage.input_tokens is None
    assert usage.cost_usd is None
    assert usage.raw_usage == {
        "prompt_tokens": 3,
        "completion_tokens": 2,
        "total_tokens": 99,
    }
