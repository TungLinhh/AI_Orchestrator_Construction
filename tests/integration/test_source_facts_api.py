"""Structured source facts: view, edit, confirm, resume and revision."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import select, text

from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.domain.ids import new_ulid
from ai_orchestrator.domain.output_contract import schema_from_fields
from ai_orchestrator.persistence.models import Agent, Organization, Task, User
from ai_orchestrator.security.auth import issue_access_token
from ai_orchestrator.seed import seed
from tests.integration.test_rfq_source_runtime import WrongFactsRuntime

pytestmark = pytest.mark.integration


async def _seed_agent(tenant) -> Agent:
    org = await tenant.session.get(Organization, tenant.organization_id)
    await seed(tenant.session, into=org)
    await tenant.commit()
    agent = await tenant.session.scalar(
        select(Agent).where(
            Agent.organization_id == tenant.organization_id,
            Agent.name == "Procurement Agent",
        )
    )
    assert agent is not None
    return agent


async def _human_headers(tenant) -> dict[str, str]:
    user_id = "usr_" + new_ulid()
    user = User(
        id=user_id,
        organization_id=tenant.organization_id,
        email="source-facts-review@example.test",
        display_name="Source facts reviewer",
        role="admin",
        is_org_admin=True,
        is_privileged=True,
        token_version=1,
    )
    tenant.session.add(user)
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


async def _create_rfq(client, tenant, headers=None) -> str:
    agent = await _seed_agent(tenant)
    headers = headers or await _human_headers(tenant)
    scenario = by_key("procurement-rfq-draft")
    response = await client.post(
        "/api/v1/tasks",
        json={
            "title": "RFQ source facts",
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
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _key() -> dict[str, str]:
    return {"Idempotency-Key": f"test-{uuid.uuid4()}"}


async def test_view_edit_confirm_resume_and_ignore_caller_hash(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)

    view = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
    assert view.status_code == 200, view.text
    before = view.json()
    assert before["confirmed"] is True
    assert before["revision"] == 1
    assert before["facts"]["item"] == "Ghế Demo-E20"

    stored = await tenant.session.get(Task, task_id)
    stored.status = "waiting_for_input"
    stored.output = {"request_input": {"question": "Cần xác nhận số lượng."}}
    await tenant.commit()

    edited = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {
                "quantity": 37,
                "delivery": {"address": "số 7 đường Mới, Đà Nẵng"},
            },
            "reason": "Khách hàng xác nhận lại số lượng và địa chỉ giao.",
            "confirm": True,
            "expected_sha256": before["sha256"],
            "expected_revision": before["revision"],
        },
        headers={**headers, **_key()},
    )
    assert edited.status_code == 200, edited.text
    result = edited.json()
    assert result["revision"] == 2
    assert result["confirmed"] is True
    assert result["confirmed_by"]
    assert result["sha256"] != before["sha256"]
    assert result["facts"]["quantity"] == 37
    assert result["facts"]["delivery"]["address"] == "số 7 đường Mới, Đà Nẵng"
    assert result["resumed"] is True
    await tenant.commit()
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        refreshed = await session.get(Task, task_id)
    assert refreshed is not None
    assert refreshed.status == "assigned"
    assert refreshed.output == {}

    # A caller cannot smuggle a hash or an actor into the body and have it trusted.
    forged = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {"quantity": 38},
            "reason": "Thử giả mạo trường xác nhận do máy chủ sở hữu.",
            "confirm": True,
            "expected_sha256": result["sha256"],
            "expected_revision": result["revision"],
            "sha256": "0" * 64,
            "confirmed_by": "attacker",
        },
        headers={**headers, **_key()},
    )
    assert forged.status_code == 422


async def test_incomplete_edit_stays_unconfirmed_and_reports_the_missing_field(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    view = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
    assert view.status_code == 200, view.text
    before = view.json()

    response = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {"item": ""},
            "reason": "Tạm xoá tên hàng để kiểm tra luồng thiếu dữ liệu.",
            "confirm": True,
            "expected_sha256": before["sha256"],
            "expected_revision": before["revision"],
        },
        headers={**headers, **_key()},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["confirmed"] is False
    assert result["problem"]
    assert "item" in result["problem"]
    assert result["resumed"] is False

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
    assert stored is not None
    assert stored.input["source_facts"]["confirmed"] is False


async def test_completed_artifact_is_immutable_and_revision_keeps_the_old_hash(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    view = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
    assert view.status_code == 200, view.text
    before = view.json()
    original = await tenant.session.get(Task, task_id)
    original.status = "completed"
    original.output = {"rfq_email": "bản cũ"}
    old_sha = original.input["source_facts"]["sha256"]
    await tenant.commit()

    rejected = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {"quantity": 21},
            "reason": "Sửa nguồn của một artifact đã hoàn tất.",
            "confirm": True,
            "expected_sha256": before["sha256"],
            "expected_revision": before["revision"],
        },
        headers={**headers, **_key()},
    )
    assert rejected.status_code == 409
    assert "revision" in rejected.text

    revision = await client.post(
        f"/api/v1/tasks/{task_id}/source-fact-revisions",
        json={
            "facts": {"quantity": 21},
            "reason": "Số lượng thay đổi; tạo phiên bản mới để giữ artifact cũ.",
            "confirm": True,
            "expected_sha256": before["sha256"],
            "expected_revision": before["revision"],
        },
        headers={**headers, **_key()},
    )
    assert revision.status_code == 201, revision.text
    new_id = revision.json()["id"]
    assert new_id != task_id
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        fresh = await session.get(Task, new_id)
        old = await session.get(Task, task_id)
    assert fresh is not None and old is not None
    assert fresh.input["source_facts"]["revision"] == 2
    assert fresh.input["source_facts"]["facts"]["quantity"] == 21
    assert fresh.input["source_facts"]["previous_sha256"] == old_sha
    assert fresh.input["source_fact_revision"]["previous_task_id"] == task_id
    assert old.input["source_facts"]["sha256"] == old_sha
    assert old.output == {"rfq_email": "bản cũ"}


async def test_source_facts_are_tenant_scoped(client, tenant, other_tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    other = await _human_headers(other_tenant)
    response = await client.get(
        f"/api/v1/tasks/{task_id}/source-facts",
        headers=other,
    )
    assert response.status_code == 404


async def test_confirmed_source_edit_changes_the_whole_document(client, tenant, db):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    view = await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)
    assert view.status_code == 200, view.text
    before = view.json()
    edited = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {"item": "Bàn Demo-X7", "quantity": 7},
            "reason": "Khách hàng đổi mặt hàng và số lượng trước khi chạy.",
            "confirm": True,
            "expected_sha256": before["sha256"],
            "expected_revision": before["revision"],
        },
        headers={**headers, **_key()},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["confirmed"] is True

    async with db.tenant_session(tenant.organization_id) as session:
        outcome = await TaskExecutionService(
            session, tenant.organization_id, runtime=WrongFactsRuntime()
        ).execute_task(task_id)
    assert outcome.status == "completed", outcome

    async with db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
    assert stored is not None
    rendered = json.dumps(stored.output, ensure_ascii=False)
    assert stored.output["quotation_form"]["item"] == "Bàn Demo-X7"
    assert stored.output["quotation_form"]["quantity"] == 7
    assert "Bàn Demo-X7" in stored.output["rfq_email"]
    assert "Ghế Demo-E20" not in rendered


async def test_confirm_unchanged_draft_after_reload_resumes_once(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    stored = await tenant.session.get(Task, task_id)
    stored.status = "waiting_for_input"
    stored.output = {"request_input": {"question": "Cần xác nhận số lượng."}}
    await tenant.commit()
    first = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()

    draft = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {"quantity": 37},
            "reason": "Lưu nháp số lượng khách hàng vừa xác nhận lại.",
            "confirm": False,
            "expected_sha256": first["sha256"],
            "expected_revision": first["revision"],
        },
        headers={**headers, **_key()},
    )
    assert draft.status_code == 200, draft.text
    assert draft.json()["confirmed"] is False
    assert draft.json()["resumed"] is False

    # This is the reload: read the draft again, then confirm without touching a
    # field. The old UI refused this empty patch, so a draft could never be
    # confirmed after a reload.
    reloaded = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()
    assert reloaded["confirmed"] is False
    assert reloaded["facts"]["quantity"] == 37
    assert reloaded["revision"] == draft.json()["revision"]

    confirmed = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {},
            "reason": "Xác nhận nguyên bản nháp vừa tải lại sau khi kiểm tra.",
            "confirm": True,
            "expected_sha256": reloaded["sha256"],
            "expected_revision": reloaded["revision"],
        },
        headers={**headers, **_key()},
    )
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["confirmed"] is True
    assert body["resumed"] is True
    assert body["facts"]["quantity"] == 37
    assert body["revision"] == reloaded["revision"] + 1

    await tenant.commit()
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        fresh = await session.get(Task, task_id)
    assert fresh is not None
    assert fresh.status == "assigned"
    assert fresh.output == {}
    assert fresh.input["source_facts"]["confirmed"] is True


async def test_a_stale_tab_cannot_overwrite_a_newer_source_edit(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    old = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()

    first = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {"quantity": 41},
            "reason": "Tab thứ nhất cập nhật số lượng theo xác nhận mới.",
            "confirm": True,
            "expected_sha256": old["sha256"],
            "expected_revision": old["revision"],
        },
        headers={**headers, **_key()},
    )
    assert first.status_code == 200, first.text
    newer = first.json()

    stale = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={
            "facts": {"quantity": 999},
            "reason": "Tab thứ hai vẫn đang giữ bản nguồn cũ và ghi đè.",
            "confirm": True,
            "expected_sha256": old["sha256"],
            "expected_revision": old["revision"],
        },
        headers={**headers, **_key()},
    )
    assert stale.status_code == 409, stale.text
    assert "reload" in stale.text.lower()

    await tenant.commit()
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
    assert stored is not None
    assert stored.input["source_facts"]["sha256"] == newer["sha256"]
    assert stored.input["source_facts"]["facts"]["quantity"] == 41


async def test_same_idempotency_key_is_replayed_after_a_concurrent_double_click(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    before = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()
    key = _key()["Idempotency-Key"]
    payload = {
        "facts": {"quantity": 44},
        "reason": "Một lần bấm bị lặp do mạng chậm; khóa phải giữ nguyên.",
        "confirm": True,
        "expected_sha256": before["sha256"],
        "expected_revision": before["revision"],
    }

    async def click():
        return await client.put(
            f"/api/v1/tasks/{task_id}/source-facts",
            json=payload,
            headers={**headers, "Idempotency-Key": key},
        )

    first, second = await asyncio.gather(click(), click())
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    bodies = [first.json(), second.json()]
    assert len({b["sha256"] for b in bodies}) == 1
    assert len({b["revision"] for b in bodies}) == 1
    assert sorted(bool(b.get("idempotent_replay")) for b in bodies) == [False, True]

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
    assert stored is not None
    assert stored.input["source_facts"]["facts"]["quantity"] == 44


async def test_same_idempotency_key_with_a_different_body_is_refused(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    before = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()
    key = _key()["Idempotency-Key"]
    common = {
        "reason": "Kiểm tra khóa idempotency không được tái dùng cho payload khác.",
        "confirm": True,
        "expected_sha256": before["sha256"],
        "expected_revision": before["revision"],
    }
    first = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={**common, "facts": {"quantity": 45}},
        headers={**headers, "Idempotency-Key": key},
    )
    assert first.status_code == 200, first.text
    again = await client.put(
        f"/api/v1/tasks/{task_id}/source-facts",
        json={**common, "facts": {"quantity": 46}},
        headers={**headers, "Idempotency-Key": key},
    )
    assert again.status_code == 409, again.text
    assert "different request body" in again.text


async def test_edit_refuses_to_race_a_running_attempt(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    before = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()
    async with tenant.db.tenant_session(tenant.organization_id) as lock_session:
        await lock_session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:org), hashtext(:key))"),
            {"org": tenant.organization_id, "key": "task-attempt:" + task_id},
        )
        response = await client.put(
            f"/api/v1/tasks/{task_id}/source-facts",
            json={
                "facts": {"quantity": 47},
                "reason": "Sửa nguồn trong lúc tác vụ đang chạy là một cuộc đua.",
                "confirm": True,
                "expected_sha256": before["sha256"],
                "expected_revision": before["revision"],
            },
            headers={**headers, **_key()},
        )
    assert response.status_code == 409, response.text
    assert "being executed" in response.text.lower()


async def test_duplicate_revision_race_creates_one_revision(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    before = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()
    original = await tenant.session.get(Task, task_id)
    original.status = "completed"
    original.output = {"rfq_email": "bản gốc"}
    await tenant.commit()

    async def revise():
        return await client.post(
            f"/api/v1/tasks/{task_id}/source-fact-revisions",
            json={
                "facts": {"quantity": 48},
                "reason": "Hai tab cùng tạo một phiên bản từ nguồn đã hoàn tất.",
                "confirm": True,
                "expected_sha256": before["sha256"],
                "expected_revision": before["revision"],
            },
            headers={**headers, **_key()},
        )

    first, second = await asyncio.gather(revise(), revise())
    statuses = sorted([first.status_code, second.status_code])
    assert statuses[0] == 201, (first.text, second.text)
    assert statuses[1] in {409, 422}, (first.text, second.text)
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        rows = (
            await session.execute(
                text(
                    "SELECT count(*) FROM tasks WHERE organization_id = :org"
                    " AND input->'source_fact_revision'->>'previous_task_id' = :original"
                ),
                {"org": tenant.organization_id, "original": task_id},
            )
        ).scalar_one()
    assert rows == 1


async def test_two_tabs_editing_with_different_keys_cannot_both_win(client, tenant):
    headers = await _human_headers(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    before = (await client.get(f"/api/v1/tasks/{task_id}/source-facts", headers=headers)).json()

    async def edit(quantity: int):
        return await client.put(
            f"/api/v1/tasks/{task_id}/source-facts",
            json={
                "facts": {"quantity": quantity},
                "reason": "Hai tab cùng sửa từ một bản nguồn; chỉ một bản được ghi.",
                "confirm": True,
                "expected_sha256": before["sha256"],
                "expected_revision": before["revision"],
            },
            headers={**headers, **_key()},
        )

    first, second = await asyncio.gather(edit(51), edit(52))
    statuses = sorted([first.status_code, second.status_code])
    assert statuses == [200, 409], (first.text, second.text)
    winner = first.json() if first.status_code == 200 else second.json()
    assert winner["facts"]["quantity"] in {51, 52}

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        stored = await session.get(Task, task_id)
    assert stored is not None
    assert stored.input["source_facts"]["sha256"] == winner["sha256"]
    assert stored.input["source_facts"]["facts"]["quantity"] == winner["facts"]["quantity"]
