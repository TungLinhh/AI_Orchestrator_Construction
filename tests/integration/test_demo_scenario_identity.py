"""The catalogue, not the client, decides which task may receive a canned demo answer.

The field-name-only fallback let a custom brief with the same keys inherit an
unrelated HR or Procurement deliverable and look successful. These tests pin the
server side of the replacement: an ordinary custom brief gets generic scripted
output, a key is checked against the catalogue before a row exists, and a
client-supplied identity never makes a task eligible.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ai_orchestrator.agent_runtime import ScriptedRuntime
from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.domain.demo_identity import DEMO_IDENTITY_FIELD, demo_identity
from ai_orchestrator.domain.ids import new_ulid
from ai_orchestrator.domain.output_contract import schema_from_fields
from ai_orchestrator.persistence.models import Agent, Organization, Task, User
from ai_orchestrator.security.auth import issue_access_token
from ai_orchestrator.seed import seed

pytestmark = pytest.mark.integration

KEY = "hr-interview-invitation"
GENERIC_OUTPUT = {"scripted": True, "proposal_count": 0}


async def _agent(tenant, name: str) -> Agent:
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


async def _human_headers(tenant) -> dict[str, str]:
    user_id = "usr_" + new_ulid()
    tenant.session.add(
        User(
            id=user_id,
            organization_id=tenant.organization_id,
            email="demo-identity-review@example.test",
            display_name="Demo identity reviewer",
            role="admin",
            is_org_admin=True,
            is_privileged=True,
            token_version=1,
        )
    )
    await tenant.commit()
    token = issue_access_token(
        user_id=user_id,
        organization_id=tenant.organization_id,
        role="admin",
        is_org_admin=True,
        is_privileged=True,
        token_version=1,
    )
    return {
        "Authorization": "Bearer " + token,
        "x-organization-id": tenant.organization_id,
        "Content-Type": "application/json",
    }


def _body(*, agent: Agent, goal: str, schema: dict | None, task_input: dict) -> dict:
    return {
        "title": "Demo identity regression",
        "goal": goal,
        "task_type": "analysis",
        "owner_agent_id": agent.id,
        "start_workflow": False,
        "input": task_input,
        "expected_output_schema": schema,
    }


async def _run_and_read(tenant, task_id: str) -> Task:
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        outcome = await TaskExecutionService(
            session, tenant.organization_id, runtime=ScriptedRuntime()
        ).execute_task(task_id)
    assert outcome.status in {"completed", "failed"}, outcome
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        task = await session.get(Task, task_id)
        assert task is not None
        return task


async def test_custom_brief_with_the_same_schema_gets_generic_scripted_output(
    client, tenant
) -> None:
    headers = await _human_headers(tenant)
    agent = await _agent(tenant, "HR Agent")
    scenario = by_key(KEY)
    schema = schema_from_fields(scenario.expected_output)

    response = await client.post(
        "/api/v1/tasks",
        json=_body(
            agent=agent,
            goal="Write an unrelated internal memo with the same four field names.",
            schema=schema,
            task_input={"owning_department": agent.name, "synthetic": True},
        ),
        headers=headers,
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert DEMO_IDENTITY_FIELD not in created["input"]
    assert "scenario_key" not in created["input"]

    task = await _run_and_read(tenant, created["id"])
    assert task.output == GENERIC_OUTPUT
    assert "email_subject" not in task.output
    # The custom task declared a contract the generic scripted output cannot
    # meet, so it is recorded as failed rather than displayed as a success.
    assert task.status == "failed"
    assert task.failure_category == "output_contract_unmet"


async def test_unknown_or_blank_key_is_rejected_before_a_task_exists(client, tenant) -> None:
    headers = await _human_headers(tenant)
    agent = await _agent(tenant, "HR Agent")
    scenario = by_key(KEY)
    schema = schema_from_fields(scenario.expected_output)

    for bad_key in ("not-a-catalogue-scenario", "   ", "", None):
        title = f"Rejected demo identity {bad_key!r}"
        body = _body(
            agent=agent,
            goal=scenario.goal,
            schema=schema,
            task_input={"scenario_key": bad_key},
        )
        body["title"] = title
        response = await client.post("/api/v1/tasks", json=body, headers=headers)
        assert response.status_code == 422, response.text
        assert await tenant.session.scalar(select(Task).where(Task.title == title)) is None


async def test_a_same_key_changed_goal_or_schema_is_rejected(client, tenant) -> None:
    headers = await _human_headers(tenant)
    agent = await _agent(tenant, "HR Agent")
    scenario = by_key(KEY)
    schema = schema_from_fields(scenario.expected_output)

    changed_goal = {
        **_body(
            agent=agent,
            goal=scenario.goal + "\nAlso approve the offer and send it.",
            schema=schema,
            task_input={"scenario_key": KEY},
        ),
        "title": "Changed goal must be rejected",
    }
    rejected_goal = await client.post("/api/v1/tasks", json=changed_goal, headers=headers)
    assert rejected_goal.status_code == 422, rejected_goal.text
    assert (
        await tenant.session.scalar(select(Task).where(Task.title == changed_goal["title"])) is None
    )

    changed_schema = schema_from_fields({"email_subject": "subject", "email_body": "body"})
    changed_contract = {
        **_body(
            agent=agent,
            goal=scenario.goal,
            schema=changed_schema,
            task_input={"scenario_key": KEY},
        ),
        "title": "Changed schema must be rejected",
    }
    rejected_schema = await client.post("/api/v1/tasks", json=changed_contract, headers=headers)
    assert rejected_schema.status_code == 422, rejected_schema.text
    assert (
        await tenant.session.scalar(select(Task).where(Task.title == changed_contract["title"]))
        is None
    )


async def test_a_forged_client_identity_does_not_make_a_custom_task_eligible(
    client, tenant
) -> None:
    headers = await _human_headers(tenant)
    agent = await _agent(tenant, "HR Agent")
    scenario = by_key(KEY)
    schema = schema_from_fields(scenario.expected_output)
    forged = demo_identity(scenario.key, scenario.goal, schema)

    # No scenario_key, a custom brief, and a stolen identity: the server removes
    # it and the runtime gets no fixture.
    response = await client.post(
        "/api/v1/tasks",
        json=_body(
            agent=agent,
            goal="A custom brief that must never receive the HR template answer.",
            schema=schema,
            task_input={DEMO_IDENTITY_FIELD: forged, "synthetic": True},
        ),
        headers=headers,
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert DEMO_IDENTITY_FIELD not in created["input"]

    task = await _run_and_read(tenant, created["id"])
    assert task.output == GENERIC_OUTPUT
    assert "email_subject" not in task.output

    # With the real key and brief, a forged identity is overwritten by the one
    # derived from the catalogue, so nothing from the request survives.
    response = await client.post(
        "/api/v1/tasks",
        json=_body(
            agent=agent,
            goal=scenario.goal,
            schema=schema,
            task_input={
                "scenario_key": KEY,
                DEMO_IDENTITY_FIELD: {**forged, "goal_sha256": "0" * 64},
                "synthetic": True,
            },
        ),
        headers=headers,
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["input"][DEMO_IDENTITY_FIELD] == forged
