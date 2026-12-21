"""The three public templates pause for review, then finalize the same draft.

A template is not finished because the model returned JSON. These tests drive the
real task executor, the real approval endpoint and the real revision endpoint:

* execute -> ``waiting_for_approval`` with a deterministic, source-composed draft
* approve -> ``completed`` without a second model call, same output and download
* request changes -> ``needs_changes``, old draft unchanged, new source revision
"""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from ai_orchestrator.agent_runtime import ScriptedRuntime
from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.approvals.service import ApprovalRequest, ApprovalService
from ai_orchestrator.domain.demo_identity import DEMO_IDENTITY_FIELD, demo_identity_matches
from ai_orchestrator.domain.enums import ActorType, RiskLevel
from ai_orchestrator.domain.errors import PreconditionError
from ai_orchestrator.domain.ids import new_ulid
from ai_orchestrator.domain.output_contract import schema_from_fields
from ai_orchestrator.domain.state_machines import Transition
from ai_orchestrator.persistence.base import utcnow
from ai_orchestrator.persistence.models import Agent, Approval, Execution, Organization, Task
from ai_orchestrator.persistence.repositories.task import TaskRepository
from ai_orchestrator.seed import seed
from tests.integration.test_source_facts_api import _human_headers

pytestmark = pytest.mark.integration

AGENTS = {
    "hr-interview-invitation": "HR Agent",
    "hr-onboarding-checklist": "HR Agent",
    "procurement-quote-comparison": "Procurement Agent",
}


async def _owner(tenant, name: str) -> Agent:
    org = await tenant.session.get(Organization, tenant.organization_id)
    await seed(tenant.session, into=org)
    await tenant.commit()
    agent = await tenant.session.scalar(
        select(Agent).where(
            Agent.organization_id == tenant.organization_id,
            Agent.name == name,
        )
    )
    assert agent is not None
    return agent


async def _create_template(client, tenant, key: str) -> tuple[str, dict[str, str], dict]:
    headers = await _human_headers(tenant)
    agent = await _owner(tenant, AGENTS[key])
    scenario = by_key(key)
    assert scenario is not None
    schema = schema_from_fields(scenario.expected_output)
    response = await client.post(
        "/api/v1/tasks",
        json={
            "title": scenario.title,
            "goal": scenario.goal,
            "task_type": scenario.task_type,
            "owner_agent_id": agent.id,
            "start_workflow": False,
            "input": {
                "owning_department": agent.name,
                "owning_office": scenario.office,
                "synthetic": True,
                "scenario_key": key,
            },
            "expected_output_schema": schema,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    created = response.json()
    identity = created["input"][DEMO_IDENTITY_FIELD]
    assert demo_identity_matches(identity, key=key, goal=scenario.goal, schema=schema)
    assert created["input"]["source_facts"]["schema"] == scenario.source_facts["schema"]
    assert created["input"]["requires_human_review"] is True
    return created["id"], headers, schema


async def _execute(tenant, task_id: str, runtime=None):
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        return await TaskExecutionService(
            session, tenant.organization_id, runtime=runtime or ScriptedRuntime()
        ).execute_task(task_id)


async def _task(tenant, task_id: str) -> Task:
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        task = await session.get(Task, task_id)
        assert task is not None
        return task


async def _wait_for_status(tenant, task_id: str, expected: str, *, seconds: float = 10.0) -> Task:
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        task = await _task(tenant, task_id)
        if task.status == expected:
            return task
        await asyncio.sleep(0.05)
    task = await _task(tenant, task_id)
    raise AssertionError(f"task {task_id} stayed {task.status}, expected {expected}")


async def test_direct_template_snapshot_without_the_flag_still_requires_review(
    client, tenant
) -> None:
    headers = await _human_headers(tenant)
    agent = await _owner(tenant, "HR Agent")
    scenario = by_key("hr-interview-invitation")
    assert scenario is not None
    schema = schema_from_fields(scenario.expected_output)
    response = await client.post(
        "/api/v1/tasks",
        json={
            "title": scenario.title,
            "goal": scenario.goal,
            "task_type": scenario.task_type,
            "owner_agent_id": agent.id,
            "start_workflow": False,
            "input": {
                "owning_department": agent.name,
                "owning_office": scenario.office,
                "synthetic": True,
                "source_facts": scenario.source_facts,
            },
            "expected_output_schema": schema,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["input"].get("requires_human_review") is not True

    outcome = await _execute(tenant, created["id"])
    assert outcome.status == "waiting_for_approval", outcome
    pending = await client.get(f"/api/v1/tasks/{created['id']}/approvals", headers=headers)
    assert pending.status_code == 200, pending.text
    assert pending.json()["items"][0]["action_payload"]["review_only"] is True


async def test_asking_a_local_approval_question_moves_the_task_to_clarification(
    client, tenant
) -> None:
    headers = await _human_headers(tenant)
    agent = await _owner(tenant, "HR Agent")
    response = await client.post(
        "/api/v1/tasks",
        json={
            "title": "Synthetic local approval question",
            "goal": f"Synthetic local approval question {new_ulid()}",
            "task_type": "execution",
            "owner_agent_id": agent.id,
            "start_workflow": False,
            "input": {"synthetic": True},
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        repo = TaskRepository(session, tenant.organization_id)
        await repo.transition(task_id, Transition.REQUEST_APPROVAL)
        approval = await ApprovalService(session, tenant.organization_id).create(
            ApprovalRequest(
                organization_id=tenant.organization_id,
                action_type="task.continue",
                action_payload={"task_id": task_id, "summary": "needs a person"},
                requested_by=agent.id,
                requested_by_type=ActorType.AGENT,
                risk_level=RiskLevel.MEDIUM,
                reason="needs a person",
                task_id=task_id,
            )
        )
        await session.commit()
        approval_id = str(approval.id)

    asked = await client.post(
        f"/api/v1/approvals/{approval_id}/request-information",
        json={"note": "Cần bổ sung phạm vi trước khi tiếp tục."},
        headers=headers,
    )
    assert asked.status_code == 200, asked.text
    task = await _task(tenant, task_id)
    assert task.status == "waiting_for_input"
    assert task.output["request_input"]["question"] == "Cần bổ sung phạm vi trước khi tiếp tục."
    assert task.last_error == "Cần bổ sung phạm vi trước khi tiếp tục."


@pytest.mark.parametrize("key", sorted(AGENTS))
async def test_public_template_pauses_then_approval_finalizes_the_same_draft(
    client, tenant, key
) -> None:
    task_id, headers, schema = await _create_template(client, tenant, key)

    outcome = await _execute(tenant, task_id)
    assert outcome.status == "waiting_for_approval", outcome
    draft = await _task(tenant, task_id)
    assert draft.status == "waiting_for_approval"
    assert set(schema["required"]) <= set(draft.output)
    assert draft.output != {"scripted": True, "proposal_count": 0}
    report = await client.get(f"/api/v1/tasks/{task_id}/report", headers=headers)
    assert report.status_code == 200, report.text
    assert report.json()["task"]["source_facts_schema"] == draft.input["source_facts"]["schema"]

    draft_download = await client.get(f"/api/v1/tasks/{task_id}/answer/download", headers=headers)
    assert draft_download.status_code == 200, draft_download.text
    assert "DRAFT / BẢN NHÁP CHƯA ĐƯỢC DUYỆT" in draft_download.text

    pending = await client.get(f"/api/v1/tasks/{task_id}/approvals", headers=headers)
    assert pending.status_code == 200, pending.text
    items = pending.json()["items"]
    assert len(items) == 1
    approval = items[0]
    assert approval["action_payload"]["review_only"] is True
    assert approval["action_payload"]["output"] == draft.output

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        executions_before = await session.scalar(
            select(func.count()).select_from(Execution).where(Execution.task_id == task_id)
        )

    # Approving is a decision about this exact payload, not permission to run
    # the task again. Any second model call could change the approved artifact.
    approved = await client.post(
        f"/api/v1/approvals/{approval['id']}/approve",
        json={"note": "Đã đọc bản nháp và đồng ý chốt đúng nội dung này."},
        headers=headers,
    )
    assert approved.status_code == 200, approved.text

    final = await _wait_for_status(tenant, task_id, "completed")
    assert final.output == draft.output
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        assert (
            await session.scalar(
                select(Approval.id).where(
                    Approval.organization_id == tenant.organization_id,
                    Approval.task_id == task_id,
                    Approval.status == "approved",
                )
            )
            is not None
        )
        executions_after = await session.scalar(
            select(func.count()).select_from(Execution).where(Execution.task_id == task_id)
        )
    assert executions_after == executions_before

    download = await client.get(f"/api/v1/tasks/{task_id}/answer/download", headers=headers)
    assert download.status_code == 200, download.text
    text = download.text
    assert "not evidence of human approval or external execution" in text
    for field in schema["required"]:
        assert str(final.output[field]).splitlines()[0][:80] in text


async def test_reject_requests_changes_and_a_fact_revision_keeps_the_old_draft(
    client, tenant
) -> None:
    key = "hr-interview-invitation"
    task_id, headers, _ = await _create_template(client, tenant, key)
    outcome = await _execute(tenant, task_id)
    assert outcome.status == "waiting_for_approval", outcome
    old = await _task(tenant, task_id)
    old_output = copy.deepcopy(old.output)
    old_sha = old.input["source_facts"]["sha256"]

    pending = await client.get(f"/api/v1/tasks/{task_id}/approvals", headers=headers)
    approval = pending.json()["items"][0]

    # A review-only request has no agent turn behind it, so "ask the agent"
    # must not be accepted: it would leave the task waiting forever.
    asked = await client.post(
        f"/api/v1/approvals/{approval['id']}/request-information",
        json={"note": "Hỏi lại ứng viên?"},
        headers=headers,
    )
    assert asked.status_code == 422, asked.text
    still_pending = await client.get(f"/api/v1/tasks/{task_id}/approvals", headers=headers)
    assert still_pending.json()["items"][0]["status"] == "pending"

    note = "Đổi tên ứng viên và nêu rõ người xác nhận trước khi dùng."
    rejected = await client.post(
        f"/api/v1/approvals/{approval['id']}/reject",
        json={"note": note},
        headers=headers,
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json().get("changes_requested") is True

    sent_back = await _task(tenant, task_id)
    assert sent_back.status == "needs_changes"
    assert sent_back.output == old_output
    assert sent_back.input["source_facts"]["sha256"] == old_sha
    assert sent_back.input["changes_requested"]["note"] == note
    with pytest.raises(PreconditionError, match="source revision"):
        await _execute(tenant, task_id)

    facts = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
    assert facts.status_code == 200, facts.text
    before = facts.json()
    assert before["task_status"] == "needs_changes"
    assert before["editable"] is False
    assert before["can_revise"] is True
    assert before["review_note"] == note
    assert before["labels"]["candidate"]

    revision = await client.post(
        f"/api/v1/tasks/{task_id}/source-fact-revisions",
        json={
            "facts": {"candidate": "Trần Minh Anh"},
            "reason": "Người duyệt yêu cầu đổi tên ứng viên và giữ bản nháp cũ.",
            "confirm": True,
            "expected_sha256": before["sha256"],
            "expected_revision": before["revision"],
        },
        headers={**headers, "Idempotency-Key": f"template-revision-{task_id}"},
    )
    assert revision.status_code == 201, revision.text
    new_id = revision.json()["id"]
    assert new_id != task_id

    fresh = await _task(tenant, new_id)
    unchanged = await _task(tenant, task_id)
    assert fresh.input["source_facts"]["revision"] == 2
    assert fresh.input["source_facts"]["facts"]["candidate"] == "Trần Minh Anh"
    assert fresh.input["source_facts"]["previous_sha256"] == old_sha
    assert fresh.input["source_fact_revision"]["previous_task_id"] == task_id
    assert fresh.input["requires_human_review"] is True
    assert unchanged.status == "needs_changes"
    assert unchanged.output == old_output
    assert unchanged.input["source_facts"]["sha256"] == old_sha

    # The new revision is real work: its prompt and its composed artifact carry
    # the edited fact. The old task above still carries the old draft.
    revised_outcome = await _execute(tenant, new_id)
    assert revised_outcome.status == "waiting_for_approval", revised_outcome
    revised_draft = await _task(tenant, new_id)
    assert "Trần Minh Anh" in str(revised_draft.output)
    assert "Trần Minh Anh" not in str(old_output)


async def test_an_expired_draft_review_becomes_needs_changes(client, tenant) -> None:
    task_id, headers, _ = await _create_template(client, tenant, "hr-onboarding-checklist")
    outcome = await _execute(tenant, task_id)
    assert outcome.status == "waiting_for_approval", outcome
    pending = await client.get(f"/api/v1/tasks/{task_id}/approvals", headers=headers)
    approval_id = pending.json()["items"][0]["id"]

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        await session.execute(
            update(Approval)
            .where(Approval.id == approval_id)
            .values(expires_at=utcnow() - timedelta(hours=1))
        )
        expired = await ApprovalService(session, tenant.organization_id).expire_stale()
        await session.commit()
    assert approval_id in expired

    sent_back = await _task(tenant, task_id)
    assert sent_back.status == "needs_changes"
    assert "expired" in sent_back.input["changes_requested"]["note"]
    assert sent_back.output
    with pytest.raises(PreconditionError, match="source revision"):
        await _execute(tenant, task_id)


async def test_fixed_template_retains_attachments_without_discarding_a_model_call(
    client, tenant
) -> None:
    task_id, headers, schema = await _create_template(client, tenant, "hr-interview-invitation")
    mocked = await client.post(
        "/api/v1/source-files/mock?workflow=document_review", headers=headers
    )
    assert mocked.status_code == 201, mocked.text
    files = mocked.json()["items"]
    attached = await client.post(
        f"/api/v1/tasks/{task_id}/sources",
        json={"mode": "mock", "file_ids": [item["id"] for item in files]},
        headers=headers,
    )
    assert attached.status_code == 200, attached.text

    before = await _task(tenant, task_id)
    assert before.input["template_sources"] is True
    assert "source_workflow" not in before.input
    assert before.expected_output_schema == schema

    class CapturingRuntime(ScriptedRuntime):
        def __init__(self):
            super().__init__()
            self.tasks = []

        async def execute(self, task, context, **kwargs):
            self.tasks.append(task)
            return await super().execute(task, context, **kwargs)

    runtime = CapturingRuntime()
    outcome = await _execute(tenant, task_id, runtime)
    assert outcome.status == "waiting_for_approval", outcome
    assert runtime.tasks == []
    draft = await _task(tenant, task_id)
    assert "hr_checklist" in draft.output
    assert "Nguyễn An" in str(draft.output)
    assert draft.expected_output_schema == schema
    provenance = draft.output["source_provenance"]
    assert provenance["model_contribution"] == []
    assert provenance["attachment_manifest_sha256"]
    assert "không tự trích xuất hoặc phân tích tệp" in provenance["attachment_policy"]

    pending = await client.get(f"/api/v1/tasks/{task_id}/approvals", headers=headers)
    approval_id = pending.json()["items"][0]["id"]
    rejected = await client.post(
        f"/api/v1/approvals/{approval_id}/reject",
        json={"note": "Giữ file đính kèm và đổi tên ứng viên."},
        headers=headers,
    )
    assert rejected.status_code == 200, rejected.text
    facts = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
    before_revision = facts.json()
    revision = await client.post(
        f"/api/v1/tasks/{task_id}/source-fact-revisions",
        json={
            "facts": {"candidate": "Trần Minh Anh"},
            "reason": "Giữ file đính kèm và đổi tên ứng viên.",
            "confirm": True,
            "expected_sha256": before_revision["sha256"],
            "expected_revision": before_revision["revision"],
        },
        headers={**headers, "Idempotency-Key": f"attached-revision-{task_id}"},
    )
    assert revision.status_code == 201, revision.text
    revised_id = revision.json()["id"]
    copied = await client.get(f"/api/v1/tasks/{revised_id}/sources", headers=headers)
    assert copied.status_code == 200, copied.text
    assert copied.json()["manifest"]["sources"][0]["id"] in {item["id"] for item in files}

    revised_runtime = CapturingRuntime()
    revised_outcome = await _execute(tenant, revised_id, revised_runtime)
    assert revised_outcome.status == "waiting_for_approval", revised_outcome
    assert revised_runtime.tasks == []
    revised_task = await _task(tenant, revised_id)
    assert "Trần Minh Anh" in str(revised_task.output)
    assert revised_task.output["source_provenance"]["attachment_manifest_sha256"]


async def test_fixed_template_does_not_call_the_supplied_model_runtime(client, tenant):
    from ai_orchestrator.persistence.models import ModelUsage

    class NeverCallRuntime:
        name = "pydantic_ai"

        async def execute(self, *args, **kwargs):
            raise AssertionError("Fixed source rendering must not call a model")

    task_id, _, _ = await _create_template(client, tenant, "hr-interview-invitation")
    outcome = await _execute(tenant, task_id, NeverCallRuntime())
    assert outcome.status == "waiting_for_approval"
    draft = await _task(tenant, task_id)
    assert draft.output["source_provenance"]["model_contribution"] == []
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        execution = await session.scalar(select(Execution).where(Execution.task_id == task_id))
        assert execution.runtime_adapter == "source_template"
        assert execution.model_used is None
        assert (
            await session.scalar(
                select(func.count()).select_from(ModelUsage).where(ModelUsage.task_id == task_id)
            )
            == 0
        )


async def test_automatic_draft_review_finishes_without_a_second_execution(client, tenant):
    task_id, _, _ = await _create_template(client, tenant, "hr-onboarding-checklist")
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        outcome = await TaskExecutionService(
            session, tenant.organization_id, runtime=ScriptedRuntime(), auto_approve=True
        ).execute_task(task_id)
    assert outcome.status == "completed"
    assert not outcome.needs_approval
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Execution).where(Execution.task_id == task_id)
            )
            == 1
        )
        approval = await session.scalar(select(Approval).where(Approval.task_id == task_id))
        assert approval.status == "approved"
