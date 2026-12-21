"""A real PydanticAI turn must retain durable admission through translation."""

from __future__ import annotations

import httpx
import pytest
from pydantic_ai import Agent
from sqlalchemy import select

from ai_orchestrator.agent_runtime.pydanticai_agent import _build_gateway_model
from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.domain.budget import ModelPricing, Money
from ai_orchestrator.models.gateway import (
    GatewayUnavailable,
    ModelCandidate,
    ModelGateway,
    ModelProfile,
    ModelRequest,
)
from ai_orchestrator.models.providers import OpenAICompatibleProvider
from ai_orchestrator.persistence.models import BudgetLedgerEntry
from ai_orchestrator.persistence.repositories.task import TaskRepository

pytestmark = pytest.mark.integration


async def test_pydanticai_retry_reserves_durably_and_cap_blocks_next_network_post(tenant) -> None:
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Bridge admission", goal="Synthetic accounting transport test"
    )
    task_id = str(task.id)
    await tenant.commit()
    ledger = BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        max_physical_calls=2,
    )
    await ledger.ensure_budget(max_tokens=10000, max_cost_usd=Money("1"))
    posts = []

    async def handler(request):
        # This independent DB read occurs inside the actual transport callback:
        # the hold must already be committed before the physical POST.
        snapshot = await ledger.snapshot()
        posts.append(snapshot.held_count)
        if len(posts) == 1:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Synthetic result"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    provider = OpenAICompatibleProvider(
        "openrouter", api_key="test", base_url="https://example.test/v1", max_retries=1
    )
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test/v1"
    )
    candidate = ModelCandidate(
        provider="openrouter",
        model="synthetic",
        max_input_tokens=1000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    gateway = ModelGateway(
        providers={"openrouter": provider},
        profiles={
            "bridge": ModelProfile(
                name="bridge",
                candidates=(candidate,),
                requires_tools=False,
                requires_structured_output=False,
            )
        },
    )
    template = ModelRequest(
        profile="bridge",
        admission_ledger=ledger,
        max_output_tokens=50,
        input_token_upper_bound=500,
    )
    agent = Agent(model=_build_gateway_model(gateway)(gateway, template))
    try:
        result = await agent.run("Return the synthetic result")
        assert result.output == "Synthetic result"
        assert posts == [1, 2]
        with pytest.raises(GatewayUnavailable, match="physical"):
            await agent.run("A second result must not spend beyond the physical cap")
        assert posts == [1, 2], "cap+1 must be rejected before transport"
    finally:
        await gateway.aclose()
    rows = list(
        await tenant.session.scalars(
            select(BudgetLedgerEntry).where(
                BudgetLedgerEntry.task_id == task_id,
                BudgetLedgerEntry.organization_id == tenant.organization_id,
            )
        )
    )
    reserves = [row for row in rows if row.entry_type == "reserve"]
    commits = [row for row in rows if row.entry_type == "commit"]
    assert len(reserves) == 2
    assert len({row.submission_id for row in reserves}) == 2
    assert len(commits) == 1
    assert commits[0].submission_id == reserves[-1].submission_id
