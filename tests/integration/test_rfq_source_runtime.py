"""Runtime integration for the deterministic RFQ source composer."""

from __future__ import annotations

import copy
import json

import pytest
from sqlalchemy import select

from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.domain.contracts import AgentResult, AgentResultStatus
from ai_orchestrator.domain.output_contract import schema_from_fields
from ai_orchestrator.domain.rfq_source import source_snapshot
from ai_orchestrator.persistence.models import Agent, Organization, Task
from ai_orchestrator.persistence.repositories.task import TaskRepository
from ai_orchestrator.seed import seed
from tests.integration.api_client import auth_headers

pytestmark = pytest.mark.integration


class WrongFactsRuntime:
    """Return the exact drift the live campaign produced."""

    name = "rfq-wrong-facts-fixture"

    def __init__(self):
        self.calls = 0

    async def execute(self, task, context, *, execute_tool, record_usage):
        self.calls += 1
        return AgentResult(
            task_id=task.task_id,
            execution_id=task.execution_id,
            status=AgentResultStatus.COMPLETED,
            summary="Draft returned by the fixture.",
            output={
                "rfq_email": "Bản nháp Gế Demo-E20 tại địa chỉ sai, chưa gửi.",
                "quotation_form": {"item": "Ghazi Demo-E20", "quantity": 21},
                "review_checklist": ["Kiểm tra báo giá"],
                "approval_gates": {"status": "đã duyệt"},
            },
        )


class MustNotRunRuntime:
    name = "rfq-must-not-run-fixture"

    async def execute(self, task, context, *, execute_tool, record_usage):
        raise AssertionError("missing source facts must not spend a model call")


async def _create_task(tenant, *, source_facts):
    org = await tenant.session.get(Organization, tenant.organization_id)
    await seed(tenant.session, into=org)
    agent = await tenant.session.scalar(
        select(Agent).where(
            Agent.organization_id == tenant.organization_id,
            Agent.name == "Procurement Agent",
        )
    )
    scenario = by_key("procurement-rfq-draft")
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="RFQ source composition",
        goal=scenario.goal,
        task_type="analysis",
        owner_agent_id=agent.id,
        input={
            "information_scope": "provided_input_only",
            "synthetic": True,
            "source_facts": source_facts,
        },
        expected_output_schema=schema_from_fields(scenario.expected_output),
    )
    task_id = task.id
    await tenant.commit()
    return task_id


async def test_runtime_composes_exact_facts_and_records_provenance(tenant, db):
    scenario = by_key("procurement-rfq-draft")
    task_id = await _create_task(tenant, source_facts=scenario.source_facts)
    runtime = WrongFactsRuntime()

    async with db.tenant_session(tenant.organization_id) as session:
        service = TaskExecutionService(session, tenant.organization_id, runtime=runtime)
        outcome = await service.execute_task(task_id)

    assert runtime.calls == 1
    assert outcome.status == "completed", outcome
    async with db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
        assert stored is not None
        output = stored.output
        assert output["quotation_form"]["item"] == "Ghế Demo-E20"
        assert output["quotation_form"]["quantity"] == 20
        assert "Gế Demo-E20" not in output["rfq_email"]
        assert "Gế Demo-E20" not in json.dumps(output, ensure_ascii=False)
        assert "Ghazi Demo-E20" not in json.dumps(output, ensure_ascii=False)
        assert output["source_provenance"]["sha256"] == scenario.source_facts["sha256"]
        assert "không phải nguyên văn model" in output["source_provenance"]["note"]
        assert stored.status == "completed"


async def test_incomplete_source_snapshot_pauses_before_any_model_call(tenant, db):
    facts = copy.deepcopy(dict(by_key("procurement-rfq-draft").source_facts))
    del facts["facts"]["item"]
    snapshot = source_snapshot(facts["facts"])
    task_id = await _create_task(tenant, source_facts=snapshot)
    runtime = MustNotRunRuntime()

    async with db.tenant_session(tenant.organization_id) as session:
        service = TaskExecutionService(session, tenant.organization_id, runtime=runtime)
        outcome = await service.execute_task(task_id)

    assert outcome.status == "waiting_for_input", outcome
    async with db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
        assert stored is not None
        assert stored.status == "waiting_for_input"
        assert set(stored.output) == {"request_input"}
        assert "item" in stored.output["request_input"]["question"]
        assert "không tự tạo" in stored.output["request_input"]["question"]


async def test_task_api_uses_server_snapshot_and_rejects_a_silent_brief_edit(client, tenant):
    org = await tenant.session.get(Organization, tenant.organization_id)
    await seed(tenant.session, into=org)
    await tenant.commit()
    agent = await tenant.session.scalar(
        select(Agent).where(
            Agent.organization_id == tenant.organization_id,
            Agent.name == "Procurement Agent",
        )
    )
    scenario = by_key("procurement-rfq-draft")
    body = {
        "title": "RFQ through the API",
        "goal": scenario.goal,
        "task_type": "analysis",
        "owner_agent_id": agent.id,
        "start_workflow": False,
        "input": {
            "scenario_key": scenario.key,
            "owning_department": "Procurement Agent",
            "owning_office": "front-office",
            "synthetic": True,
            "information_scope": "provided_input_only",
        },
        "expected_output_schema": schema_from_fields(scenario.expected_output),
    }
    response = await client.post(
        "/api/v1/tasks", json=body, headers=auth_headers(tenant.organization_id)
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]
    stored = await tenant.session.get(Task, task_id)
    assert stored.input["source_facts"]["sha256"] == scenario.source_facts["sha256"]
    assert stored.input["source_facts"]["facts"] == scenario.source_facts["facts"]
    assert stored.input["source_facts"]["confirmed_by"]
    assert stored.expected_output_schema["required"] == sorted(scenario.expected_output)

    tampered = {**body, "goal": scenario.goal + "\nSửa giá thành 1 VND."}
    rejected = await client.post(
        "/api/v1/tasks", json=tampered, headers=auth_headers(tenant.organization_id)
    )
    assert rejected.status_code == 422
    assert "source revision" in rejected.text


async def test_actual_pydanticai_does_not_validate_source_fields_before_composer(tenant, db):
    """The real runtime must survive a model that copies a source-owned field wrong.

    The reviewed P0 was measured on this path: PydanticAI's output validator
    rejected `Ghazi Demo-E20` before `_finish` could compose the source-owned
    item, retried three times and failed. The model now sees only the checklist
    contract; the source-owned fields are composed after the model returns.
    """
    import httpx

    from ai_orchestrator.agent_runtime.pydanticai_agent import run_with_pydantic_ai
    from ai_orchestrator.models.gateway import ModelCandidate, ModelGateway, ModelProfile
    from ai_orchestrator.models.providers import OpenAICompatibleProvider
    from tests.unit.test_procurement_task_templates import _usable_rfq_artifact

    scenario = by_key("procurement-rfq-draft")
    task_id = await _create_task(tenant, source_facts=scenario.source_facts)
    output = _usable_rfq_artifact()
    output["quotation_form"]["item"] = "Ghazi Demo-E20"
    calls: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "offline-rfq-path",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(output, ensure_ascii=False),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            },
        )

    provider = OpenAICompatibleProvider(
        "unit-fake",
        api_key="not-a-key",
        base_url="https://offline.invalid/v1",
        max_retries=0,
    )
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://offline.invalid/v1"
    )

    class ActualRuntime:
        name = "independent-actual-pydanticai-offline"

        async def execute(self, task, context, *, record_usage, execute_tool):
            gateway = ModelGateway(
                providers={"unit-fake": provider},
                profiles={
                    context.model_profile: ModelProfile(
                        name=context.model_profile,
                        candidates=(
                            ModelCandidate(provider="unit-fake", model="offline-rfq-path"),
                        ),
                    )
                },
            )
            return await run_with_pydantic_ai(
                task,
                context,
                gateway=gateway,
                record_usage=record_usage,
                execute_tool=execute_tool,
            )

    try:
        async with db.tenant_session(tenant.organization_id) as session:
            outcome = await TaskExecutionService(
                session, tenant.organization_id, runtime=ActualRuntime()
            ).execute_task(task_id)
    finally:
        await provider.aclose()

    assert outcome.status == "completed", outcome
    assert len(calls) == 1, "a wrong source-owned field must not trigger output retries"
    async with db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
        assert stored is not None
        assert stored.output["quotation_form"]["item"] == "Ghế Demo-E20"
        assert stored.output["quotation_form"]["quantity"] == 20
        assert "Ghazi Demo-E20" not in json.dumps(stored.output, ensure_ascii=False)
        assert "source_provenance" in stored.output


async def test_a_changed_source_produces_a_changed_document_not_the_catalogue_example(tenant, db):
    scenario = by_key("procurement-rfq-draft")
    facts = copy.deepcopy(scenario.source_facts["facts"])
    facts["item"] = "Bàn Demo-X7"
    facts["quantity"] = 7
    facts["specifications"]["back"] = "lưng gỗ"
    facts["specifications"]["minimum_load_kg"] = 150
    facts["delivery"]["address"] = "số 7 đường Mới, Đà Nẵng"
    facts["delivery"]["deadline"] = "20/12/2026"
    facts["dates"]["planned_send"] = "01/11/2026"
    facts["dates"]["response_deadline"] = "10/11/2026"
    facts["dates"]["validity_minimum"] = "18/11/2026"
    facts["budget"]["amount"] = "75.000.000 VND"
    facts["payment_terms"] = "Thanh toán 45 ngày lịch sau nghiệm thu."
    facts["dates"]["payment_days"] = 45
    snapshot = source_snapshot(facts)
    task_id = await _create_task(tenant, source_facts=snapshot)

    async with db.tenant_session(tenant.organization_id) as session:
        outcome = await TaskExecutionService(
            session, tenant.organization_id, runtime=WrongFactsRuntime()
        ).execute_task(task_id)

    assert outcome.status == "completed", outcome
    async with db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
        assert stored is not None
        output = stored.output
        rendered = json.dumps(output, ensure_ascii=False)
        assert output["quotation_form"]["item"] == "Bàn Demo-X7"
        assert output["quotation_form"]["quantity"] == 7
        assert output["quotation_form"]["specifications"]["minimum_load_kg"] == 150
        assert "số 7 đường Mới, Đà Nẵng" in output["rfq_email"]
        assert "75.000.000 VND" in output["rfq_email"]
        assert "45 ngày" in output["rfq_email"]
        assert "Ghế Demo-E20" not in rendered
        assert "16/11/2026" not in rendered
        assert (
            stored.expected_output_schema["properties"]["quotation_form"]["properties"]["item"][
                "const"
            ]
            == "Bàn Demo-X7"
        )
