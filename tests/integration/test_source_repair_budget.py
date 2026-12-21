"""A quarantined bad source artifact keeps its durable hold during repair."""

import json

import httpx
import pytest
from sqlalchemy import select

from ai_orchestrator.agent_runtime.source_document import SourceDocumentRuntime
from ai_orchestrator.api.sources import DEFAULT_SOURCE_TASK_TOKEN_BUDGET
from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.domain.budget import BudgetState, Money
from ai_orchestrator.domain.contracts import Actor, AgentContext, AgentTask, BudgetEnvelope
from ai_orchestrator.domain.enums import ActorType
from ai_orchestrator.domain.ids import ExecutionId
from ai_orchestrator.models.gateway import ModelCandidate, ModelGateway, ModelProfile
from ai_orchestrator.models.providers import OpenAICompatibleProvider
from ai_orchestrator.persistence.models import BudgetLedgerEntry
from ai_orchestrator.persistence.repositories.task import TaskRepository

pytestmark = pytest.mark.integration


async def test_source_repair_retains_quarantined_first_hold(tenant):
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Synthetic source repair",
        goal="Draft a short HR onboarding checklist",
        budget_limit_tokens=DEFAULT_SOURCE_TASK_TOKEN_BUDGET,
    )
    task_id = str(task.id)
    await tenant.commit()
    ledger = BudgetAdmissionLedger(
        session=tenant.session, organization_id=tenant.organization_id, task_id=task_id
    )
    await ledger.ensure_budget(max_tokens=DEFAULT_SOURCE_TASK_TOKEN_BUDGET, max_cost_usd=Money("1"))
    calls = []
    valid = {
        "summary": (
            "Draft checklist: verify the approved role and arrange the induction. "
            "Human approval is required."
        ),
        "findings": [
            {
                "text": "An induction is required.",
                "source_id": "synthetic_hr",
                "locator": "brief#1",
                "quote": "Arrange an induction.",
            }
        ],
        "limitations": ["Synthetic fixture; no actual hiring or onboarding performed."],
    }

    def handler(request):
        calls.append(request)
        output = {"summary": ":", "findings": [], "limitations": []} if len(calls) == 1 else valid
        usage = {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 999 if len(calls) == 1 else 30,
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "submit",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_evidence",
                                        "arguments": json.dumps(output),
                                    },
                                }
                            ]
                        },
                    }
                ],
                "usage": usage,
            },
        )

    provider = OpenAICompatibleProvider(
        "openrouter", api_key="synthetic", base_url="https://fixture.invalid/v1", max_retries=0
    )
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://fixture.invalid/v1"
    )
    gateway = ModelGateway(
        providers={"openrouter": provider},
        profiles={
            "default": ModelProfile(
                name="default",
                candidates=(ModelCandidate(provider="openrouter", model="fixture:free"),),
            )
        },
    )
    agent_task = AgentTask(
        task_id=task_id,
        organization_id=tenant.organization_id,
        execution_id=ExecutionId.create(),
        goal="Draft a short HR onboarding checklist",
    )
    context = AgentContext(
        actor=Actor(id="fixture", kind=ActorType.AGENT),
        task=agent_task,
        organization_id=tenant.organization_id,
        system_instructions="Use only synthetic evidence.",
        budget=BudgetEnvelope(
            max_tokens=DEFAULT_SOURCE_TASK_TOKEN_BUDGET, max_cost_usd=Money("1"), max_runtime_s=60
        ),
        budget_state=BudgetState(
            max_tokens=DEFAULT_SOURCE_TASK_TOKEN_BUDGET, max_cost_usd=Money("1")
        ),
        budget_admission=ledger,
    )
    recorded = []

    async def record(response):
        recorded.append(response)

    result = await SourceDocumentRuntime(
        gateway,
        {
            "sources": [
                {
                    "id": "synthetic_hr",
                    "filename": "brief",
                    "segments": [{"locator": "brief#1", "text": "Arrange an induction."}],
                    "tables": [],
                    "warnings": [],
                }
            ],
            "expected": None,
        },
    ).execute(agent_task, context, record_usage=record)
    assert result.output == valid
    assert len(calls) == 2
    assert recorded[0].accounting_status.value == "quarantined"
    assert recorded[0].validation_error
    rows = list(
        (
            await tenant.session.scalars(
                select(BudgetLedgerEntry).where(BudgetLedgerEntry.task_id == task_id)
            )
        ).all()
    )
    reserves = [row for row in rows if row.entry_type == "reserve"]
    assert len(reserves) == 2
    # This representative source request cannot admit both holds under the old
    # 32k ceiling; the new limit buys repair without releasing unknown usage.
    assert 32_000 < sum(row.tokens for row in reserves) <= DEFAULT_SOURCE_TASK_TOKEN_BUDGET
    assert len([row for row in rows if row.entry_type == "retain"]) == 1
    assert len([row for row in rows if row.entry_type == "commit"]) == 1
    assert not any(row.entry_type == "release" for row in rows)
    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == reserves[0].tokens
