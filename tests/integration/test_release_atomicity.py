"""Operator release, audit and replay receipt are one atomic transaction."""

import asyncio

import httpx
import pytest
from sqlalchemy import text

from ai_orchestrator.api import runtime
from ai_orchestrator.api.app import create_app
from ai_orchestrator.config.settings import reset_settings_cache
from tests.integration.test_budget_admission import _admit, _task_id

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("key", [None, " ", "x" * 129])
async def test_release_requires_a_bounded_replay_key_before_mutation(tenant, monkeypatch, key):
    task = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task, submission="release_missing_key")
    monkeypatch.setenv("AO_API_AUTH_DISABLED", "true")
    reset_settings_cache()
    app = create_app()
    app.state.db = tenant.db
    headers = {"x-organization-id": tenant.organization_id}
    if key is not None:
        headers["idempotency-key"] = key
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://release-key", headers=headers
        ) as client:
            response = await client.post(
                "/api/v1/budgets/release-hold",
                json={
                    "task_id": task,
                    "submission_id": admission.submission_id,
                    "reason": "must not mutate without a replay key",
                },
            )
        assert response.status_code == 422, response.text
        assert (await ledger.snapshot()).reserved_tokens == 150
        async with tenant.db.tenant_session(tenant.organization_id) as session:
            audits = await session.scalar(
                text(
                    "SELECT count(*) FROM audit_logs WHERE organization_id=:org "
                    "AND action='budget.hold.release' AND resource_id=:sub"
                ),
                {"org": tenant.organization_id, "sub": admission.submission_id},
            )
        assert audits == 0
    finally:
        reset_settings_cache()


@pytest.mark.parametrize("failure_boundary", ["audit", "receipt"])
async def test_release_failure_rolls_back_and_retry_is_replayable(
    tenant, monkeypatch, failure_boundary
):
    task = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task, submission="private_release_audit")
    monkeypatch.setenv("AO_API_AUTH_DISABLED", "true")
    reset_settings_cache()
    app = create_app()
    app.state.db = tenant.db
    owner = runtime.AuditService if failure_boundary == "audit" else runtime
    attribute = "record" if failure_boundary == "audit" else "store_idempotency"
    original = getattr(owner, attribute)

    async def fail(*args, **kwargs):
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr(owner, attribute, fail)
    body = {
        "task_id": task,
        "submission_id": admission.submission_id,
        "reason": "independent failure injection",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://probe",
        headers={"x-organization-id": tenant.organization_id, "idempotency-key": "private_release"},
    ) as client:
        first = await client.post("/api/v1/budgets/release-hold", json=body)
        assert first.status_code == 500
        assert (await ledger.snapshot()).reserved_tokens == 150
        monkeypatch.setattr(owner, attribute, original)
        responses = await asyncio.gather(
            client.post("/api/v1/budgets/release-hold", json=body),
            client.post("/api/v1/budgets/release-hold", json=body),
        )
        assert [response.status_code for response in responses] == [200, 200]
        assert sum(bool(response.json().get("idempotent_replay")) for response in responses) == 1
        second = responses[0]
        replay = await client.post("/api/v1/budgets/release-hold", json=body)
        assert replay.status_code == 200
        assert replay.json()["idempotent_replay"] is True
        conflict = await client.post(
            "/api/v1/budgets/release-hold",
            json={**body, "reason": "different release justification"},
        )
        assert conflict.status_code == 409
        snap = await ledger.snapshot()
        async with tenant.db.tenant_session(tenant.organization_id) as session:
            audits = await session.scalar(
                text(
                    "SELECT count(*) FROM audit_logs WHERE organization_id=:org "
                    "AND action='budget.hold.release' AND resource_id=:sub"
                ),
                {"org": tenant.organization_id, "sub": admission.submission_id},
            )
        assert snap.reserved_tokens == 0
        assert audits == 1
        assert second.status_code == 200
    reset_settings_cache()


@pytest.mark.parametrize("kind", ["human", "service"])
async def test_release_rejects_non_admin_principals(tenant, kind):
    from ai_orchestrator.api.deps import ApiContext, get_context
    from ai_orchestrator.domain.contracts import Actor
    from ai_orchestrator.domain.enums import ActorType
    from ai_orchestrator.domain.ids import OrganizationId
    from ai_orchestrator.security.auth import Principal

    task = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task, submission="release_denied")
    actor = Actor(
        id="unprivileged-operator",
        kind=ActorType(kind),
        organization_id=OrganizationId(tenant.organization_id),
        is_privileged_human=False,
    )

    async def denied_context():
        yield ApiContext(
            principal=Principal(actor=actor, is_service=kind == "service"),
            session=tenant.session,
            organization_id=tenant.organization_id,
            actor=actor,
        )

    app = create_app()
    app.state.db = tenant.db
    app.dependency_overrides[get_context] = denied_context
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://denied"
    ) as client:
        response = await client.post(
            "/api/v1/budgets/release-hold",
            json={
                "task_id": task,
                "submission_id": admission.submission_id,
                "reason": "attempt by unprivileged caller",
            },
        )
    assert response.status_code == 403
    assert (await ledger.snapshot()).reserved_tokens == 150
