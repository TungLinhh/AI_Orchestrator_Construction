"""The server, not the browser, owns every RFQ call ceiling."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.config.settings import reset_settings_cache
from ai_orchestrator.domain.budget import Money
from ai_orchestrator.domain.errors import BudgetExceeded
from ai_orchestrator.domain.output_contract import schema_from_fields
from ai_orchestrator.persistence.models import Agent, Task
from tests.integration.test_budget_admission import _candidate, _request
from tests.integration.test_source_facts_api import (
    _human_headers,
    _key,
    _seed_agent,
)

pytestmark = pytest.mark.integration


def _rfq_body(agent, scenario, cap):
    return {
        "title": f"RFQ cap ownership {cap!r}",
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
            "physical_call_cap": cap,
            "physical_call_campaign": "client-invented-campaign",
            "physical_campaign_call_cap": 999,
        },
        "expected_output_schema": schema_from_fields(scenario.expected_output),
    }


async def test_client_values_cannot_disable_or_raise_the_rfq_caps(client, tenant, monkeypatch):
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "2")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "operator-campaign-2026")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "3")
    reset_settings_cache()
    try:
        headers = await _human_headers(tenant)
        agent = await _seed_agent(tenant)
        scenario = by_key("procurement-rfq-draft")
        created: list[str] = []
        for raw in (None, True, False, -5, 0, "9", 3.5, 999):
            response = await client.post(
                "/api/v1/tasks",
                json={**_rfq_body(agent, scenario, raw), "allow_parallel": True},
                headers=headers,
            )
            assert response.status_code == 201, (raw, response.text)
            created.append(response.json()["id"])

        await tenant.commit()
        async with tenant.db.tenant_session(tenant.organization_id) as session:
            for task_id in created:
                task = await session.get(Task, task_id)
                assert task is not None
                assert task.input["physical_call_cap"] == 2
                assert task.input["physical_call_campaign"] == "operator-campaign-2026"
                assert task.input["physical_campaign_call_cap"] == 3
    finally:
        reset_settings_cache()


async def test_source_revision_inherits_the_same_campaign_and_cap(client, tenant, monkeypatch):
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "2")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "operator-campaign-revision")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "5")
    reset_settings_cache()
    try:
        headers = await _human_headers(tenant)
        agent = await _seed_agent(tenant)
        scenario = by_key("procurement-rfq-draft")
        created = await client.post(
            "/api/v1/tasks",
            json=_rfq_body(agent, scenario, 999),
            headers=headers,
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]

        original = await tenant.session.get(Task, task_id)
        original.status = "completed"
        original.output = {"rfq_email": "bản gốc"}
        await tenant.commit()
        view = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
        assert view.status_code == 200, view.text
        before = view.json()

        revision = await client.post(
            f"/api/v1/tasks/{task_id}/source-fact-revisions",
            json={
                "facts": {"quantity": 21},
                "reason": "Số lượng mới; phiên bản phải dùng chung hạn mức campaign.",
                "confirm": True,
                "expected_sha256": before["sha256"],
                "expected_revision": before["revision"],
            },
            headers={**headers, **_key()},
        )
        assert revision.status_code == 201, revision.text
        revision_id = revision.json()["id"]

        async with tenant.db.tenant_session(tenant.organization_id) as session:
            fresh = await session.get(Task, revision_id)
            assert fresh is not None
            assert fresh.input["physical_call_cap"] == 2
            assert fresh.input["physical_call_campaign"] == "operator-campaign-revision"
            assert fresh.input["physical_campaign_call_cap"] == 5
            assert fresh.input["source_fact_revision"]["previous_task_id"] == task_id
    finally:
        reset_settings_cache()


async def test_incomplete_campaign_configuration_fails_before_a_task_is_created(
    client, tenant, monkeypatch
):
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "2")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "campaign-without-cap")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "0")
    reset_settings_cache()
    try:
        headers = await _human_headers(tenant)
        agent = await _seed_agent(tenant)
        scenario = by_key("procurement-rfq-draft")
        response = await client.post(
            "/api/v1/tasks",
            json=_rfq_body(agent, scenario, 1),
            headers=headers,
        )
        assert response.status_code == 422, response.text
        assert "campaign" in response.text.lower()
    finally:
        reset_settings_cache()


async def test_revision_keeps_the_original_campaign_when_settings_change(
    client, tenant, monkeypatch
):
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "2")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "campaign-original")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "5")
    reset_settings_cache()
    try:
        headers = await _human_headers(tenant)
        agent = await _seed_agent(tenant)
        scenario = by_key("procurement-rfq-draft")
        created = await client.post(
            "/api/v1/tasks",
            json=_rfq_body(agent, scenario, 1),
            headers=headers,
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]
        original = await tenant.session.get(Task, task_id)
        original.status = "completed"
        original.output = {"rfq_email": "bản gốc"}
        await tenant.commit()
        view = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
        before = view.json()

        # A new operator setting must not turn a revision into a fresh campaign.
        monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "1")
        monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "campaign-new")
        monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "9")
        reset_settings_cache()

        revision = await client.post(
            f"/api/v1/tasks/{task_id}/source-fact-revisions",
            json={
                "facts": {"quantity": 22},
                "reason": "Sửa số lượng sau khi cấu hình campaign đã thay đổi.",
                "confirm": True,
                "expected_sha256": before["sha256"],
                "expected_revision": before["revision"],
            },
            headers={**headers, **_key()},
        )
        assert revision.status_code == 201, revision.text
        async with tenant.db.tenant_session(tenant.organization_id) as session:
            fresh = await session.get(Task, revision.json()["id"])
            assert fresh is not None
            assert fresh.input["physical_call_campaign"] == "campaign-original"
            assert fresh.input["physical_campaign_call_cap"] == 5
            assert fresh.input["physical_call_cap"] == 2
    finally:
        reset_settings_cache()


async def test_a_settings_change_cannot_raise_an_existing_campaign_ceiling(
    client, tenant, monkeypatch
):
    """The task input can say 9 after a settings change; the campaign row still says 3."""
    campaign = "settings-change-durable-campaign"
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "3")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", campaign)
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "3")
    reset_settings_cache()
    try:
        headers = await _human_headers(tenant)
        agent = await _seed_agent(tenant)
        agent_id = agent.id
        scenario = by_key("procurement-rfq-draft")
        first_response = await client.post(
            "/api/v1/tasks",
            json=_rfq_body(agent, scenario, 3),
            headers=headers,
        )
        assert first_response.status_code == 201, first_response.text
        first_id = first_response.json()["id"]
        # A completed task is the normal state before a later task in the same
        # campaign is created. Keeping it active would be refused as duplicate
        # work before the campaign logic is reached.
        first_task = await tenant.session.get(Task, first_id)
        assert first_task is not None
        first_task.status = "completed"
        first_task.output = {"rfq_email": "bản gốc"}
        await tenant.commit()
        agent = await tenant.session.get(Agent, agent_id)
        assert agent is not None

        # This is the regression: the operator raises the setting after the
        # campaign has a task. The new task carries 9, but the campaign must not.
        monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "9")
        monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "9")
        reset_settings_cache()
        second_response = await client.post(
            "/api/v1/tasks",
            json=_rfq_body(agent, scenario, 9),
            headers=headers,
        )
        assert second_response.status_code == 201, second_response.text
        second_id = second_response.json()["id"]
        await tenant.commit()

        async with tenant.db.tenant_session(tenant.organization_id) as session:
            first_task = await session.get(Task, first_id)
            second_task = await session.get(Task, second_id)
        assert first_task is not None and second_task is not None
        assert first_task.input["physical_call_campaign"] == campaign
        assert first_task.input["physical_campaign_call_cap"] == 3
        assert second_task.input["physical_call_campaign"] == campaign
        assert second_task.input["physical_campaign_call_cap"] == 9

        first = BudgetAdmissionLedger(
            session=tenant.session,
            organization_id=tenant.organization_id,
            task_id=first_id,
            campaign_id=campaign,
            max_campaign_calls=3,
        )
        second = BudgetAdmissionLedger(
            session=tenant.session,
            organization_id=tenant.organization_id,
            task_id=second_id,
            campaign_id=campaign,
            max_campaign_calls=9,
        )
        for ledger in (first, second):
            await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
        await tenant.commit()

        await first.admit(candidate=_candidate(), request=_request(), submission_id="settings_a")
        await second.admit(candidate=_candidate(), request=_request(), submission_id="settings_b")
        await first.admit(candidate=_candidate(), request=_request(), submission_id="settings_c")
        with pytest.raises(BudgetExceeded) as excinfo:
            await second.admit(
                candidate=_candidate(), request=_request(), submission_id="settings_d"
            )
        details = excinfo.value.details
        assert details["campaign_ceiling"] == 3
        assert details["max_campaign_calls"] == 9
        assert details["effective_campaign_calls"] == 3
        assert details["admitted_calls"] == 3

        async with tenant.db.tenant_session(tenant.organization_id) as session:
            ceiling = await session.scalar(
                text(
                    "SELECT max_physical_calls FROM campaign_ceilings"
                    " WHERE organization_id = :org AND campaign_id = :campaign"
                ),
                {"org": tenant.organization_id, "campaign": campaign},
            )
        assert ceiling == 3
        receipt = await client.get(
            f"/api/v1/model/admission-receipt?task_id={second_id}", headers=headers
        )
        assert receipt.status_code == 200, receipt.text
        assert receipt.json()["task_limits"]["campaign_ceiling"] == 3
    finally:
        reset_settings_cache()


async def test_a_revision_refuses_to_repair_an_incomplete_campaign_by_minting_one(
    client, tenant, monkeypatch
):
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "2")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "campaign-original")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "5")
    reset_settings_cache()
    try:
        headers = await _human_headers(tenant)
        agent = await _seed_agent(tenant)
        scenario = by_key("procurement-rfq-draft")
        created = await client.post(
            "/api/v1/tasks",
            json=_rfq_body(agent, scenario, 1),
            headers=headers,
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]
        original = await tenant.session.get(Task, task_id)
        original.status = "completed"
        original.output = {"rfq_email": "bản gốc"}
        broken = dict(original.input)
        broken.pop("physical_campaign_call_cap", None)
        original.input = broken
        await tenant.commit()
        view = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
        before = view.json()

        revision = await client.post(
            f"/api/v1/tasks/{task_id}/source-fact-revisions",
            json={
                "facts": {"quantity": 23},
                "reason": "Không được tự cấp campaign mới cho bản sửa.",
                "confirm": True,
                "expected_sha256": before["sha256"],
                "expected_revision": before["revision"],
            },
            headers={**headers, **_key()},
        )
        assert revision.status_code == 422, revision.text
        assert "incomplete" in revision.text
    finally:
        reset_settings_cache()
