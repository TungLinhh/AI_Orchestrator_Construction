"""Actual task context, invocation denial and PydanticAI completion from supplied facts."""

import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ai_orchestrator.agent_runtime.pydanticai_agent import run_with_pydantic_ai
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.domain.budget import TokenUsage
from ai_orchestrator.models.gateway import (
    ModelCandidate,
    ModelGateway,
    ModelProfile,
    ModelProvider,
    ModelResponse,
)
from ai_orchestrator.persistence.models import Agent, AuditLog, ModelUsage, Organization
from ai_orchestrator.persistence.repositories.task import TaskRepository
from ai_orchestrator.seed import seed

pytestmark = pytest.mark.integration


class BriefOnlyProvider(ModelProvider):
    name = "unit-fake"

    def __init__(self):
        self.requests = []

    def is_configured(self):
        return True

    async def complete(self, candidate, request):
        self.requests.append(request)
        assert "OUTSIDE_FACT_MUST_NOT_REACH_MODEL" not in str(request)
        if len(self.requests) == 1:
            return ModelResponse(
                provider=self.name,
                model_used="scope-fixture",
                tool_calls=[
                    {
                        "id": "forbidden-db",
                        "type": "function",
                        "function": {
                            "name": "internal_database_query",
                            "arguments": '{"query":"SELECT 1"}',
                        },
                    }
                ],
                finish_reason="tool_calls",
                usage=TokenUsage(input_tokens=20, output_tokens=5),
                usage_is_measured=True,
            )
        assert "office chairs" in str(request)
        return ModelResponse(
            provider=self.name,
            model_used="scope-fixture",
            text=json.dumps(
                {
                    "rfq": (
                        "SYNTHETIC RFQ draft for 20 office chairs. Deadline 2026-11-01. "
                        "No RFQ was sent; only supplied facts used."
                    )
                }
            ),
            usage=TokenUsage(input_tokens=30, output_tokens=10),
            usage_is_measured=True,
        )


class ScopeRuntime:
    name = "scope-test-runtime"

    def __init__(self, *, scoped):
        self.scoped = scoped
        self.provider = BriefOnlyProvider()
        self.context = None

    async def execute(self, task, context, *, execute_tool, record_usage):
        self.context = context
        if not self.scoped:
            from ai_orchestrator.domain.contracts import AgentResult, AgentResultStatus

            return AgentResult(
                task_id=task.task_id,
                execution_id=task.execution_id,
                status=AgentResultStatus.COMPLETED,
                summary="Normal context remains authorized",
                output={"report": "Normal context inspection completed."},
            )
        assert {tool.name for tool in context.authorized_tools} == {"calculator"}
        assert context.retrieved_context == ()
        assert context.memory is None
        assert not context.delegate_options
        # A runtime bypassing the displayed toolset still reaches the invocation boundary.
        denied = await execute_tool(
            tool_name="internal_database_query", arguments={"query": "SELECT 1"}
        )
        assert denied.ok is False and denied.error_kind == "TASK_INFORMATION_SCOPE"
        for name in ("document_reader", "web_search", "delegate_task", "ask_peer"):
            denied = await execute_tool(tool_name=name, arguments={})
            assert denied.ok is False and denied.error_kind == "TASK_INFORMATION_SCOPE"
        calculation = await execute_tool(
            tool_name="calculator", arguments={"expression": "20*150000"}
        )
        assert calculation.ok is True
        candidates = (
            ModelCandidate(provider="unit-fake", model="scope-fixture-blocked"),
            ModelCandidate(provider="unit-fake", model="scope-fixture-answer"),
        )
        gateway = ModelGateway(
            providers={"unit-fake": self.provider},
            profiles={
                context.model_profile: ModelProfile(
                    name=context.model_profile, candidates=candidates
                ),
            },
        )
        return await run_with_pydantic_ai(
            task, context, gateway=gateway, record_usage=record_usage, execute_tool=execute_tool
        )


@pytest.mark.parametrize("scoped", [True, False])
async def test_information_scope_is_enforced_in_context_and_at_invocation(
    tenant, db, monkeypatch, scoped
):
    org = await tenant.session.get(Organization, tenant.organization_id)
    await seed(tenant.session, into=org)
    agent = await tenant.session.scalar(
        select(Agent).where(
            Agent.organization_id == tenant.organization_id, Agent.name == "Procurement Agent"
        )
    )
    payload = {"brief": "SYNTHETIC: RFQ for 20 office chairs. Deadline 2026-11-01. No sending."}
    if scoped:
        payload["information_scope"] = "provided_input_only"
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Synthetic supplied-input RFQ",
        goal="Prepare the RFQ draft from the supplied brief without sending it.",
        task_type="analysis",
        owner_agent_id=agent.id,
        input=payload,
        expected_output_schema={"type": "object", "properties": {"rfq": {"type": "string"}}}
        if scoped
        else None,
    )
    task_id = task.id
    agent_id = agent.id
    await tenant.commit()
    runtime = ScopeRuntime(scoped=scoped)
    async with db.tenant_session(tenant.organization_id) as session:
        service = TaskExecutionService(session, tenant.organization_id, runtime=runtime)
        if scoped:
            child_reports = AsyncMock(side_effect=AssertionError("No child fact retrieval allowed"))
            monkeypatch.setattr(service, "_reports_from_children", child_reports)
            monkeypatch.setattr(
                service,
                "_make_tenant_reader",
                lambda context: (_ for _ in ()).throw(
                    AssertionError("No reader callback should be assembled")
                ),
            )
        outcome = await service.execute_task(
            task_id, retrieved_context=["OUTSIDE_FACT_MUST_NOT_REACH_MODEL"]
        )
        assert outcome.status == "completed", outcome
    if not scoped:
        assert "internal_database_query" in {tool.name for tool in runtime.context.authorized_tools}
        assert "OUTSIDE_FACT_MUST_NOT_REACH_MODEL" in runtime.context.retrieved_context
        return
    assert len(runtime.provider.requests) == 2
    async with db.tenant_session(tenant.organization_id) as session:
        usages = list(
            await session.scalars(select(ModelUsage).where(ModelUsage.task_id == task_id))
        )
        assert len(usages) == 2
        assert all(row.agent_id == agent_id and row.task_id == task_id for row in usages)
        audits = list(
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.task_id == task_id, AuditLog.action == "tool.invoke"
                )
            )
        )
        denied = [
            row for row in audits if row.context.get("error_kind") == "TASK_INFORMATION_SCOPE"
        ]
        assert len(denied) == 5
        assert all(row.outcome == "failure" for row in denied)


@pytest.mark.parametrize("repair", [True, False])
async def test_declared_output_repairs_echo_inside_actual_runtime_with_counted_http_calls(
    tenant, db, monkeypatch, repair
):
    import httpx

    from ai_orchestrator.models.providers import OpenAICompatibleProvider

    org = await tenant.session.get(Organization, tenant.organization_id)
    await seed(tenant.session, into=org)
    agent = await tenant.session.scalar(
        select(Agent).where(
            Agent.organization_id == tenant.organization_id, Agent.name == "Procurement Agent"
        )
    )
    agent_id = agent.id
    from ai_orchestrator.application.scenarios import by_key
    from ai_orchestrator.domain.output_contract import schema_from_fields
    from tests.unit.test_procurement_task_templates import _usable_rfq_artifact

    scenario = by_key("procurement-rfq-draft")
    schema = schema_from_fields(scenario.expected_output)
    valid = _usable_rfq_artifact()
    import copy

    echo = copy.deepcopy(valid)
    echo["quotation_form"]["quantity"] = 21
    echo["quotation_form"]["specifications"]["minimum_warranty_months"] = 12
    del echo["quotation_form"]["response_fields"]["quotation_expiry_date"]
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert "OUTSIDE_FACT_MUST_NOT_REACH_MODEL" not in str(body)
        assert {t["function"]["name"] for t in body.get("tools", [])} <= {"calculator"}
        if len(requests) > 1:
            correction = str(body["messages"][-1])
            assert "quantity" in correction and "20" in correction
            assert "minimum_warranty_months" in correction and "24" in correction
            assert "quotation_expiry_date" in correction
        answer = valid if repair and len(requests) > 1 else echo
        return httpx.Response(
            200,
            json={
                "model": "declared-output-fixture",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": json.dumps(answer)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            },
        )

    provider = OpenAICompatibleProvider(
        "unit-fake", api_key="test-key", base_url="https://scope-fixture.invalid/v1", max_retries=0
    )
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://scope-fixture.invalid/v1"
    )

    class ActualRuntime:
        name = "scoped-declared-output-fixture"

        async def execute(self, task, context, *, record_usage, execute_tool):
            assert {tool.name for tool in context.authorized_tools} == {"calculator"}
            gateway = ModelGateway(
                providers={"unit-fake": provider},
                profiles={
                    context.model_profile: ModelProfile(
                        name=context.model_profile,
                        candidates=(
                            ModelCandidate(provider="unit-fake", model="declared-output-fixture"),
                        ),
                    ),
                },
            )
            return await run_with_pydantic_ai(
                task, context, gateway=gateway, record_usage=record_usage, execute_tool=execute_tool
            )

    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="RFQ declared-output repair",
        goal=scenario.goal,
        task_type="analysis",
        owner_agent_id=agent_id,
        input={
            "information_scope": "provided_input_only",
            "brief": scenario.goal,
        },
        expected_output_schema=schema,
    )
    task_id = task.id
    await tenant.commit()
    try:
        async with db.tenant_session(tenant.organization_id) as session:
            service = TaskExecutionService(session, tenant.organization_id, runtime=ActualRuntime())
            monkeypatch.setattr(
                service,
                "_make_tenant_reader",
                lambda context: (_ for _ in ()).throw(AssertionError("SQL reader forbidden")),
            )
            outcome = await service.execute_task(
                task_id, retrieved_context=["OUTSIDE_FACT_MUST_NOT_REACH_MODEL"]
            )
        assert outcome.status == ("completed" if repair else "failed"), outcome
        assert len(requests) == (2 if repair else 3)
        assert "Declared output contract" in str(requests[1]["messages"])
        async with db.tenant_session(tenant.organization_id) as session:
            from ai_orchestrator.persistence.models import Task

            stored = await session.get(Task, task_id)
            if repair:
                assert stored.output["rfq_email"] == valid["rfq_email"]
                assert stored.output["quotation_form"] == valid["quotation_form"]
            else:
                assert stored.status == "failed"
                assert stored.output != echo
            usages = list(
                await session.scalars(select(ModelUsage).where(ModelUsage.task_id == task_id))
            )
            assert len(usages) == len(requests)
            assert all(row.task_id == task_id and row.agent_id == agent_id for row in usages)
            assert sum(row.input_tokens for row in usages) == 120 * len(requests)
            tool_calls = list(
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.task_id == task_id, AuditLog.action == "tool.invoke"
                    )
                )
            )
            assert tool_calls == []
    finally:
        await provider.aclose()
