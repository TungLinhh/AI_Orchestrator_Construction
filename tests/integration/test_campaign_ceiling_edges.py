"""Campaign-ceiling edge cases: a lower task cap and a canceled task do not free calls."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.domain.budget import Money
from ai_orchestrator.domain.errors import BudgetExceeded
from ai_orchestrator.persistence.models import Task
from ai_orchestrator.persistence.repositories.task import TaskRepository
from tests.integration.test_budget_admission import _candidate, _request

pytestmark = pytest.mark.integration


async def _task_with_campaign(tenant, campaign: str, cap: int) -> str:
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title=f"Campaign edge {campaign} cap {cap}",
        goal="hold a model call under a campaign ceiling",
        input={
            "physical_call_campaign": campaign,
            "physical_campaign_call_cap": cap,
            "source_facts": {"schema": "rfq-source-facts/v1"},
        },
        allow_parallel=True,
    )
    task_id = str(task.id)
    await tenant.commit()
    return task_id


def _ledger(tenant, task_id: str, campaign: str, cap: int) -> BudgetAdmissionLedger:
    return BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        campaign_id=campaign,
        max_campaign_calls=cap,
    )


async def _ceiling(tenant, campaign: str) -> int | None:
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        value = await session.scalar(
            text(
                "SELECT max_physical_calls FROM campaign_ceilings"
                " WHERE organization_id = :org AND campaign_id = :campaign"
            ),
            {"org": tenant.organization_id, "campaign": campaign},
        )
    return int(value) if value is not None else None


async def test_a_later_task_with_a_lower_cap_does_not_rewrite_the_campaign_row(tenant) -> None:
    campaign = "campaign-lower-task-share"
    first_task = await _task_with_campaign(tenant, campaign, 3)
    first = _ledger(tenant, first_task, campaign, 3)
    await first.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()
    await first.admit(candidate=_candidate(), request=_request(), submission_id="lower_a")
    assert await _ceiling(tenant, campaign) == 3

    # A later task asks for a smaller campaign share. It cannot enlarge the row,
    # and with one call already admitted it also cannot admit another call.
    second_task = await _task_with_campaign(tenant, campaign, 1)
    second = _ledger(tenant, second_task, campaign, 1)
    await second.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()
    with pytest.raises(BudgetExceeded) as excinfo:
        await second.admit(candidate=_candidate(), request=_request(), submission_id="lower_b")
    assert excinfo.value.details["campaign_ceiling"] == 3
    assert excinfo.value.details["effective_campaign_calls"] == 1
    assert await _ceiling(tenant, campaign) == 3


async def test_canceling_a_task_does_not_release_its_campaign_reservation(tenant) -> None:
    campaign = "campaign-canceled-task"
    first_task = await _task_with_campaign(tenant, campaign, 1)
    first = _ledger(tenant, first_task, campaign, 1)
    await first.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()
    await first.admit(candidate=_candidate(), request=_request(), submission_id="cancel_a")

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        task = await session.get(Task, first_task)
        assert task is not None
        task.status = "canceled"
        await session.commit()

    # The physical call may already have happened; cancellation must not hand
    # the campaign a fresh slot.
    later_task = await _task_with_campaign(tenant, campaign, 9)
    later = _ledger(tenant, later_task, campaign, 9)
    await later.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()
    with pytest.raises(BudgetExceeded) as excinfo:
        await later.admit(candidate=_candidate(), request=_request(), submission_id="cancel_b")
    assert excinfo.value.details["campaign_ceiling"] == 1
    assert excinfo.value.details["admitted_calls"] == 1
