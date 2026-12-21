"""Durable admission on the real tables, with the real row locks and RLS.

These are the properties the in-memory `BudgetState` could not provide:

  * a hold survives a new session (the restart case);
  * two admissions cannot both see the same "available" balance;
  * a duplicate submission is idempotent rather than charged twice;
  * a settle/release names its own submission and cannot move another hold;
  * overshoot is reported while the actual is committed in full;
  * uncommitted holds are listed for an operator, never released automatically;
  * the ledger is tenant-scoped for the least-privilege application role.
"""

from __future__ import annotations

import asyncio
import datetime as dt

import httpx
import pytest
from sqlalchemy import select, text

from ai_orchestrator.api.app import create_app
from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.config.settings import reset_settings_cache
from ai_orchestrator.domain.accounting import reservation_for_request
from ai_orchestrator.domain.admission import (
    ConflictingSettlement,
    SubmissionAlreadyAdmitted,
    SubmissionClosed,
    UnknownReservation,
)
from ai_orchestrator.domain.budget import ModelPricing, Money, TokenUsage
from ai_orchestrator.domain.errors import BudgetExceeded, PreconditionError
from ai_orchestrator.models.gateway import (
    ModelCandidate,
    ModelGateway,
    ModelProfile,
    ModelRequest,
)
from ai_orchestrator.models.providers import OpenAICompatibleProvider
from ai_orchestrator.persistence.models import BudgetLedgerEntry
from ai_orchestrator.persistence.repositories.task import TaskRepository

pytestmark = pytest.mark.integration


def _candidate(pricing: ModelPricing | None = None) -> ModelCandidate:
    return ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=10_000,
        pricing=pricing or ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )


def _request(*, upper: int = 100, output: int = 50) -> ModelRequest:
    return ModelRequest(
        profile="p", prompt="hi", input_token_upper_bound=upper, max_output_tokens=output
    )


async def _task_id(tenant) -> str:
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Admission", goal="hold a model call", allow_parallel=True
    )
    task_id = str(task.id)
    # A durable entrypoint commits the task before the runtime runs; the ledger's
    # foreign keys require the same visibility.
    await tenant.commit()
    return task_id


def _ledger(
    tenant,
    task_id: str,
    execution_id: str | None = None,
    *,
    campaign_id: str | None = None,
    max_campaign_calls: int | None = None,
) -> BudgetAdmissionLedger:
    return BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        execution_id=execution_id,
        campaign_id=campaign_id,
        max_campaign_calls=max_campaign_calls,
    )


async def _ledger_rows(tenant, task_id: str) -> list[BudgetLedgerEntry]:
    rows = (
        await tenant.session.execute(
            select(BudgetLedgerEntry)
            .where(
                BudgetLedgerEntry.organization_id == tenant.organization_id,
                BudgetLedgerEntry.task_id == task_id,
            )
            .order_by(BudgetLedgerEntry.created_at, BudgetLedgerEntry.id)
        )
    ).scalars()
    return list(rows)


async def _admit(tenant, task_id: str, *, submission: str, max_tokens: int = 1_000):
    ledger = _ledger(tenant, task_id)
    await ledger.ensure_budget(max_tokens=max_tokens, max_cost_usd=Money("10"))
    admission = await ledger.admit(
        candidate=_candidate(), request=_request(), submission_id=submission
    )
    await tenant.commit()
    return ledger, admission


# ------------------------------------------------------------- idempotency --
async def test_duplicate_admit_of_an_open_submission_is_not_a_second_post(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger = _ledger(tenant, task_id)
    await ledger.ensure_budget(max_tokens=1_000, max_cost_usd=Money("1"))

    first = await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_same")
    with pytest.raises(SubmissionAlreadyAdmitted):
        await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_same")
    await tenant.commit()

    rows = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "reserve"]
    assert len(rows) == 1
    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == first.reservation.tokens
    assert snapshot.held_count == 1


async def test_reusing_a_submission_id_for_a_different_request_is_a_conflict(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger = _ledger(tenant, task_id)
    await ledger.ensure_budget(max_tokens=1_000, max_cost_usd=Money("1"))
    await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_reused")
    with pytest.raises(PreconditionError) as excinfo:
        await ledger.admit(
            candidate=_candidate(),
            request=_request(upper=200, output=50),
            submission_id="sub_reused",
        )
    await tenant.commit()
    # The original hold is untouched; the changed request never became a second
    # authorisation.
    assert "different request" in excinfo.value.message
    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == 150
    assert snapshot.held_count == 1


async def test_the_loser_of_the_last_hold_is_denied_before_any_post(tenant) -> None:
    task_id = await _task_id(tenant)
    # Exactly one 150-token hold fits.
    ledger, winner = await _admit(tenant, task_id, submission="sub_a", max_tokens=150)
    assert winner.reservation.tokens == 150

    with pytest.raises(BudgetExceeded):
        await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_b")
    await tenant.commit()

    rows = await _ledger_rows(tenant, task_id)
    assert [r.submission_id for r in rows] == ["sub_a"]
    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == 150


# -------------------------------------------------------------- settlement --
async def test_settle_is_idempotent_and_releases_the_hold(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_settle")
    usage = TokenUsage(input_tokens=100, output_tokens=20)

    first = await ledger.settle(
        admission=admission,
        usage=usage,
        cost=Money("0.000100"),
        accounting_status="verified",
    )
    second = await ledger.settle(
        admission=admission,
        usage=usage,
        cost=Money("0.000100"),
        accounting_status="verified",
    )
    await tenant.commit()

    assert first.idempotent is False
    assert second.idempotent is True
    assert second.committed_tokens == first.committed_tokens == 120
    rows = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "commit"]
    assert len(rows) == 1
    assert rows[0].reservation_entry_id is not None
    assert rows[0].accounting_status == "verified"
    snapshot = await ledger.snapshot()
    assert snapshot.spent_tokens == 120
    assert snapshot.reserved_tokens == 0
    assert snapshot.held_count == 0
    assert snapshot.committed_count == 1


async def test_settling_an_unknown_submission_leaves_every_held_balance_alone(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_real")

    stale = type(admission)(submission_id="sub_never_admitted", reservation=admission.reservation)
    with pytest.raises(UnknownReservation):
        await ledger.settle(
            admission=stale,
            usage=TokenUsage(input_tokens=1, output_tokens=1),
            cost=Money("0.1"),
            accounting_status="verified",
        )
    await tenant.commit()

    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == admission.reservation.tokens
    assert snapshot.spent_tokens == 0
    assert [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "commit"] == []


async def test_overshoot_is_reported_and_the_actual_is_committed_in_full(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_over")

    result = await ledger.settle(
        admission=admission,
        usage=TokenUsage(input_tokens=200, output_tokens=50),
        cost=Money("0.000500"),
        accounting_status="verified",
    )
    await tenant.commit()

    assert admission.reservation.tokens == 150
    assert result.overshoot_tokens == 100
    assert result.overshoot_cost_usd == Money("0.000500")
    snapshot = await ledger.snapshot()
    assert snapshot.spent_tokens == 250
    assert snapshot.spent_cost_usd == Money("0.000500")


# -------------------------------------------------------- retain / release --
async def test_retain_and_release_are_idempotent(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_retain")

    await ledger.retain(admission=admission, reason="usage quarantined")
    await ledger.retain(admission=admission, reason="usage quarantined")
    await tenant.commit()
    rows = await _ledger_rows(tenant, task_id)
    retain_rows = [r for r in rows if r.entry_type == "retain"]
    assert len(retain_rows) == 1
    # A retain keeps the hold; it never releases it.
    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == admission.reservation.tokens
    assert snapshot.unknown_count == 1
    # A retained hold is triaged, not resolved: it must stay visible to the
    # operator who alone can decide whether to release it.
    stale = await ledger.reconcile_stale(dt.timedelta(0))
    assert [(item.submission_id, item.retained) for item in stale] == [("sub_retain", True)]

    assert await ledger.release(admission=admission, actor="auditor@example", reason="proved free")
    assert not await ledger.release(
        admission=admission, actor="auditor@example", reason="proved free"
    )
    await tenant.commit()

    rows = await _ledger_rows(tenant, task_id)
    assert len([r for r in rows if r.entry_type == "release"]) == 1
    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == 0
    assert snapshot.released_count == 1


async def test_release_requires_an_actor(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_no_actor")
    with pytest.raises(PreconditionError, match="actor"):
        await ledger.release(admission=admission, actor="  ", reason="no")
    # The hold is untouched by the refused release.
    assert (await ledger.snapshot()).reserved_tokens == admission.reservation.tokens


# ------------------------------------------------ independent probe regressions --
async def test_late_settle_after_release_does_not_consume_another_hold(tenant) -> None:
    """Probe A: releasing A then settling its late actual must not debit B."""
    task_id = await _task_id(tenant)
    ledger = _ledger(tenant, task_id)
    await ledger.ensure_budget(max_tokens=1_000, max_cost_usd=Money("10"))
    a = await ledger.admit(candidate=_candidate(), request=_request(), submission_id="review_a")
    b = await ledger.admit(candidate=_candidate(), request=_request(), submission_id="review_b")
    assert a.reservation.tokens == b.reservation.tokens == 150
    assert await ledger.release(
        admission=a, actor="review_operator", reason="synthetic review release"
    )

    result = await ledger.settle(
        admission=a,
        usage=TokenUsage(input_tokens=50),
        cost=Money("0"),
        accounting_status="verified",
    )
    await tenant.commit()

    assert result.late_after_release is True
    snapshot = await ledger.snapshot()
    # B's hold is intact and A's hold was not subtracted a second time.
    assert snapshot.reserved_tokens == 150
    assert snapshot.held_count == 1
    assert snapshot.late_settlement_count == 1
    # The real cost is not dropped: A's 50 tokens were spent without a hold.
    assert snapshot.spent_tokens == 50
    commits = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "commit"]
    assert len(commits) == 1 and commits[0].submission_id == "review_a"
    assert "late verified settlement after release" in commits[0].note


async def test_quarantined_or_missing_usage_cannot_settle_a_hold(tenant) -> None:
    """Probe B: the ledger, not only the gateway, refuses a zero settlement."""
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="review_quarantine")
    with pytest.raises(PreconditionError, match="verified"):
        await ledger.settle(
            admission=admission,
            usage=None,
            cost=Money("0"),
            accounting_status="quarantined",
        )
    with pytest.raises(PreconditionError, match="verified"):
        await ledger.settle(
            admission=admission,
            usage=TokenUsage(input_tokens=10),
            cost=Money("0"),
            accounting_status="unknown",
        )
    with pytest.raises(PreconditionError, match="measured usage"):
        await ledger.settle(
            admission=admission, usage=None, cost=Money("0"), accounting_status="verified"
        )
    await tenant.commit()

    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == admission.reservation.tokens
    assert snapshot.spent_tokens == 0
    assert [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "commit"] == []


async def test_a_closed_submission_is_not_permission_for_another_post(tenant) -> None:
    """Probe C: release does not turn the old id into a hold-free permit."""
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="review_closed")
    assert await ledger.release(
        admission=admission, actor="review_operator", reason="synthetic review release"
    )
    with pytest.raises(SubmissionClosed):
        await ledger.admit(
            candidate=_candidate(), request=_request(), submission_id="review_closed"
        )
    await tenant.commit()

    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == 0
    assert snapshot.held_count == 0
    reserves = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "reserve"]
    assert len(reserves) == 1


async def test_settle_then_release_never_gives_spent_money_back(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_settle_release")
    await ledger.settle(
        admission=admission,
        usage=TokenUsage(input_tokens=100, output_tokens=20),
        cost=Money("0.000100"),
        accounting_status="verified",
    )
    assert not await ledger.release(admission=admission, actor="review_operator", reason="too late")
    await tenant.commit()
    snapshot = await ledger.snapshot()
    assert snapshot.spent_tokens == 120
    assert snapshot.reserved_tokens == 0
    assert snapshot.released_count == 0


async def test_retain_after_a_terminal_state_is_refused(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, committed = await _admit(tenant, task_id, submission="sub_late_retain_commit")
    await ledger.settle(
        admission=committed,
        usage=TokenUsage(input_tokens=10),
        cost=Money("0"),
        accounting_status="verified",
    )
    with pytest.raises(PreconditionError, match="already committed"):
        await ledger.retain(admission=committed, reason="too late")

    _, released = await _admit(tenant, task_id, submission="sub_late_retain_release")
    await ledger.release(admission=released, actor="review_operator", reason="proved free")
    with pytest.raises(PreconditionError, match="already release"):
        await ledger.retain(admission=released, reason="too late")
    await tenant.commit()


async def test_conflicting_duplicate_settlement_is_refused_without_double_counting(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_conflict")
    first = await ledger.settle(
        admission=admission,
        usage=TokenUsage(input_tokens=100),
        cost=Money("0"),
        accounting_status="verified",
    )
    again = await ledger.settle(
        admission=admission,
        usage=TokenUsage(input_tokens=100),
        cost=Money("0"),
        accounting_status="verified",
    )
    with pytest.raises(ConflictingSettlement):
        await ledger.settle(
            admission=admission,
            usage=TokenUsage(input_tokens=130),
            cost=Money("0"),
            accounting_status="verified",
        )
    await tenant.commit()

    assert first.idempotent is False and again.idempotent is True
    commits = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "commit"]
    assert len(commits) == 1 and commits[0].tokens == 100
    assert (await ledger.snapshot()).spent_tokens == 100


async def test_concurrent_settle_and_release_leave_one_consistent_state(tenant, db) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_race")

    async def settle():
        async with db.tenant_session(tenant.organization_id) as session:
            race = BudgetAdmissionLedger(
                session=session, organization_id=tenant.organization_id, task_id=task_id
            )
            return await race.settle(
                admission=admission,
                usage=TokenUsage(input_tokens=20),
                cost=Money("0"),
                accounting_status="verified",
            )

    async def release():
        async with db.tenant_session(tenant.organization_id) as session:
            race = BudgetAdmissionLedger(
                session=session, organization_id=tenant.organization_id, task_id=task_id
            )
            return await race.release(
                admission=admission, actor="review_operator", reason="racing reconcile"
            )

    results = await asyncio.gather(settle(), release(), return_exceptions=True)
    assert not [r for r in results if isinstance(r, BaseException)], results
    await tenant.commit()
    snapshot = await ledger.snapshot()
    # Whoever won, the hold is gone and the actual is committed exactly once.
    assert snapshot.reserved_tokens == 0
    assert snapshot.spent_tokens == 20
    assert snapshot.held_count == 0
    assert snapshot.counter_mismatch is False
    commits = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "commit"]
    assert len(commits) == 1


async def test_snapshot_reports_a_counter_drift_instead_of_hiding_it(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_drift")
    await tenant.session.execute(
        text(
            "UPDATE budgets SET reserved_tokens = reserved_tokens + 1"
            " WHERE organization_id = :org AND scope_id = :task"
        ),
        {"org": tenant.organization_id, "task": task_id},
    )
    await tenant.commit()
    snapshot = await ledger.snapshot()
    assert snapshot.counter_mismatch is True
    assert snapshot.counters_match_holds is False
    assert any("reserved_tokens" in issue for issue in snapshot.invariant_issues)
    assert snapshot.held_count == 1
    assert snapshot.expected_reserved_tokens == admission.reservation.tokens


async def test_cost_only_overshoot_is_counted(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_cost_over")
    result = await ledger.settle(
        admission=admission,
        usage=TokenUsage(input_tokens=10),
        cost=Money("0.5"),
        accounting_status="verified",
    )
    await tenant.commit()
    assert result.overshoot_tokens == -140
    assert result.overshoot_cost_usd == Money("0.5")
    snapshot = await ledger.snapshot()
    assert snapshot.overshoot_count == 1
    assert snapshot.overshoot_tokens == 0
    assert snapshot.overshoot_cost_usd == Money("0.5")


# ---------------------------------------------------------------- restart --
async def test_a_hold_survives_a_new_session_and_reconciliation_finds_it(tenant, db) -> None:
    task_id = await _task_id(tenant)
    _, admission = await _admit(tenant, task_id, submission="sub_restart")

    async with db.tenant_session(tenant.organization_id) as fresh_session:
        fresh = BudgetAdmissionLedger(
            session=fresh_session, organization_id=tenant.organization_id, task_id=task_id
        )
        snapshot = await fresh.snapshot()
        stale = await fresh.reconcile_stale(dt.timedelta(0))
        # A resume may look the hold up, but the old id is not a new permit to
        # send the payload again: a retry must take its own hold.
        with pytest.raises(SubmissionAlreadyAdmitted):
            await fresh.admit(
                candidate=_candidate(), request=_request(), submission_id="sub_restart"
            )

    assert snapshot.reserved_tokens == admission.reservation.tokens
    assert [item.submission_id for item in stale] == ["sub_restart"]
    assert len(await _ledger_rows(tenant, task_id)) == 1


async def test_concurrent_admits_serialise_on_the_budget_row(tenant, db) -> None:
    task_id = await _task_id(tenant)
    ledger = _ledger(tenant, task_id)
    await ledger.ensure_budget(max_tokens=150, max_cost_usd=Money("1"))
    await tenant.commit()

    async def attempt(submission: str):
        async with db.tenant_session(tenant.organization_id) as session:
            contender = BudgetAdmissionLedger(
                session=session, organization_id=tenant.organization_id, task_id=task_id
            )
            return await contender.admit(
                candidate=_candidate(), request=_request(), submission_id=submission
            )

    results = await asyncio.gather(attempt("sub_c1"), attempt("sub_c2"), return_exceptions=True)
    wins = [r for r in results if not isinstance(r, BaseException)]
    losses = [r for r in results if isinstance(r, BudgetExceeded)]
    assert len(wins) == 1, results
    assert len(losses) == 1, results

    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == 150
    rows = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "reserve"]
    assert len(rows) == 1


# ---------------------------------------------------------------- tenancy --
async def test_another_tenant_cannot_see_or_draw_on_the_budget(tenant, db, admin_db) -> None:
    task_id = await _task_id(tenant)
    ledger, _ = await _admit(tenant, task_id, submission="sub_tenant")

    from ai_orchestrator.domain.ids import OrganizationId

    other_org = str(OrganizationId.create())
    async with admin_db.session() as admin:
        await admin.execute(
            text(
                "INSERT INTO organizations (id, slug, name, status)"
                " VALUES (:id, :slug, :name, 'active')"
            ),
            {"id": other_org, "slug": f"other-{other_org[-8:]}", "name": "Other"},
        )
        await admin.commit()

    async with db.tenant_session(other_org) as other_session:
        other = BudgetAdmissionLedger(
            session=other_session, organization_id=other_org, task_id=task_id
        )
        # No budget is visible before this tenant provisioned one: the first
        # tenant's row is filtered out by RLS.
        with pytest.raises(PreconditionError):
            await other.snapshot()

        # Provisioning is scoped to the caller's tenant and starts from zero;
        # the first tenant's hold is not visible and not inherited.
        other_snapshot = await other.ensure_budget(max_tokens=10_000, max_cost_usd=Money("100"))
        assert other_snapshot.reserved_tokens == 0
        assert other_snapshot.spent_tokens == 0
        other_admission = await other.admit(
            candidate=_candidate(), request=_request(), submission_id="sub_cross"
        )
        assert other_admission.reservation.tokens == 150

    # And the owner's own row is unchanged by the other tenant's activity.
    assert (await ledger.snapshot()).reserved_tokens == 150


async def test_ledger_rows_carry_the_budget_and_submission(tenant) -> None:
    task_id = await _task_id(tenant)
    _, admission = await _admit(tenant, task_id, submission="sub_shape")
    rows = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "reserve"]
    assert len(rows) == 1
    row = rows[0]
    assert row.submission_id == "sub_shape"
    assert row.tokens == admission.reservation.tokens
    assert row.task_id == task_id
    assert row.note


# -------------------------------------------------------- real gateway path --
async def test_503_then_200_through_the_gateway_leaves_two_durable_holds(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger = _ledger(tenant, task_id)
    await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()

    statuses = [503, 200]
    body = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if statuses.pop(0) != 200:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return httpx.Response(200, json=body)

    provider = OpenAICompatibleProvider(
        "openrouter",
        api_key="k",
        base_url="https://example.test/v1",
        timeout_s=5,
        max_retries=1,
    )
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test/v1"
    )
    candidate = ModelCandidate(
        provider="openrouter",
        model="m",
        max_input_tokens=1_000,
        pricing=ModelPricing(input_per_mtok=Money("1"), output_per_mtok=Money("1")),
    )
    gateway = ModelGateway(
        providers={"openrouter": provider},
        profiles={
            "p": ModelProfile(
                name="p",
                candidates=(candidate,),
                requires_tools=False,
                requires_structured_output=False,
                max_retries=1,
            )
        },
    )
    hold = reservation_for_request(_request(upper=100, output=5), candidate)
    try:
        response = await gateway.complete(
            ModelRequest(
                profile="p",
                prompt="hi",
                max_output_tokens=5,
                input_token_upper_bound=100,
                admission_ledger=ledger,
            )
        )
    finally:
        await gateway.aclose()
    await tenant.commit()

    rows = await _ledger_rows(tenant, task_id)
    reserves = [r for r in rows if r.entry_type == "reserve"]
    commits = [r for r in rows if r.entry_type == "commit"]
    assert len(reserves) == 2
    assert len(commits) == 1
    # The successful submission committed its verified 5 tokens; the failed
    # attempt's hold remains held (it may have been billed).
    assert commits[0].submission_id == reserves[-1].submission_id
    assert commits[0].tokens == 5
    assert response.admission is not None
    snapshot = await ledger.snapshot()
    assert snapshot.spent_tokens == 5
    assert snapshot.reserved_tokens == hold.tokens
    assert snapshot.held_count == 1


async def test_schema_has_the_partial_unique_index(admin_db) -> None:
    async with admin_db.session() as admin:
        exists = await admin.scalar(
            text(
                "SELECT 1 FROM pg_indexes"
                " WHERE tablename = 'budget_ledger'"
                "   AND indexname = 'uq_budget_ledger_submission_entry'"
            )
        )
        predicate = await admin.scalar(
            text(
                "SELECT indexdef FROM pg_indexes"
                " WHERE indexname = 'uq_budget_ledger_submission_entry'"
            )
        )
        columns = await admin.scalar(
            text(
                "SELECT count(*) FROM information_schema.columns"
                " WHERE table_name = 'budget_ledger'"
                "   AND column_name IN ('submission_id', 'reservation_entry_id',"
                "                        'accounting_status')"
            )
        )
    assert exists == 1
    assert predicate is not None and "submission_id IS NOT NULL" in predicate
    assert columns == 3


async def test_operator_release_endpoint_uses_the_authenticated_actor(tenant, monkeypatch) -> None:
    """A release is an operator act, not a string the caller can choose.

    The ledger has always required an actor and a reason. This test exercises the
    boundary that makes the actor real: a privileged human, a body that cannot
    smuggle an `actor` field, an audit row, and an idempotent replay that does
    not leave a second audit decision.
    """
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_api_release")
    monkeypatch.setenv("AO_API_AUTH_DISABLED", "true")
    reset_settings_cache()
    app = create_app()
    app.state.db = tenant.db
    headers = {"x-organization-id": tenant.organization_id}
    body = {
        "task_id": task_id,
        "submission_id": admission.submission_id,
        "reason": "provider refused and the operator verified no charge",
        "expected_tokens": admission.reservation.tokens,
        "expected_cost_usd": str(admission.reservation.cost_usd),
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://release.test",
        headers=headers,
    ) as client:
        forged = await client.post(
            "/api/v1/budgets/release-hold",
            json={**body, "actor": "someone-else"},
            headers={"idempotency-key": f"release-forged-{tenant.organization_id}"},
        )
        assert forged.status_code == 422

        released = await client.post(
            "/api/v1/budgets/release-hold",
            json=body,
            headers={"idempotency-key": f"release-{tenant.organization_id}"},
        )
        assert released.status_code == 200, released.text
        first = released.json()
        assert first["released"] is True
        assert first["actor"].startswith("dev:no-auth:")
        assert first["actor"] != "someone-else"

        replay = await client.post(
            "/api/v1/budgets/release-hold",
            json=body,
            headers={"idempotency-key": f"release-{tenant.organization_id}"},
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["idempotent_replay"] is True

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        release = (
            await session.execute(
                text(
                    "SELECT note FROM budget_ledger"
                    " WHERE organization_id = :org AND submission_id = :submission"
                    "   AND entry_type = 'release'"
                ),
                {"org": tenant.organization_id, "submission": admission.submission_id},
            )
        ).one()
        audits = (
            await session.execute(
                text(
                    "SELECT count(*) FROM audit_logs"
                    " WHERE organization_id = :org AND action = 'budget.hold.release'"
                    "   AND resource_id = :submission"
                ),
                {"org": tenant.organization_id, "submission": admission.submission_id},
            )
        ).scalar_one()
    assert first["actor"] in release.note
    assert body["reason"] in release.note
    # The replay did not write a second decision row.
    assert audits == 1
    assert (await ledger.snapshot()).reserved_tokens == 0
    reset_settings_cache()


async def test_a_retained_hold_can_be_resolved_by_a_verified_settlement(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_retain_settle")
    await ledger.retain(admission=admission, reason="usage was quarantined on arrival")
    before = await ledger.snapshot()
    assert before.reserved_tokens == admission.reservation.tokens
    assert before.retained_open_count == 1

    await ledger.settle(
        admission=admission,
        usage=TokenUsage(input_tokens=30),
        cost=Money("0"),
        accounting_status="verified",
    )
    await tenant.commit()
    after = await ledger.snapshot()
    assert after.reserved_tokens == 0
    assert after.spent_tokens == 30
    assert after.retained_open_count == 0
    assert after.retained_resolved_count == 1


async def test_a_retained_hold_can_be_resolved_by_an_audited_release(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger, admission = await _admit(tenant, task_id, submission="sub_retain_release")
    await ledger.retain(admission=admission, reason="usage was quarantined on arrival")
    assert await ledger.release(
        admission=admission, actor="review_operator", reason="provider confirmed no charge"
    )
    await tenant.commit()
    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == 0
    assert snapshot.released_count == 1
    assert snapshot.retained_open_count == 0
    assert snapshot.retained_resolved_count == 1
    assert snapshot.late_settlement_count == 0


# --------------------------------------------------- physical submission cap --
async def test_physical_call_cap_refuses_cap_plus_one_before_the_network(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger = BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        max_physical_calls=2,
    )
    await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_1")
    await tenant.commit()
    await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_2")
    await tenant.commit()

    with pytest.raises(BudgetExceeded) as excinfo:
        await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_3")
    await tenant.commit()

    assert "physical call cap" in excinfo.value.message
    reserves = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "reserve"]
    assert [r.submission_id for r in reserves] == ["sub_1", "sub_2"]


async def test_physical_call_cap_survives_restart_and_counts_retries(tenant) -> None:
    task_id = await _task_id(tenant)
    first = BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        max_physical_calls=1,
    )
    await first.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await first.admit(candidate=_candidate(), request=_request(), submission_id="sub_retry_1")
    await tenant.commit()

    # A new ledger is the restart case: no process memory, the same durable row.
    restarted = BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        max_physical_calls=1,
    )
    with pytest.raises(BudgetExceeded):
        await restarted.admit(
            candidate=_candidate(), request=_request(), submission_id="sub_retry_2"
        )
    await tenant.commit()

    reserves = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "reserve"]
    assert len(reserves) == 1


async def test_physical_call_cap_is_durable_after_a_released_or_cancelled_hold(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger = BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        max_physical_calls=1,
    )
    await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    admission = await ledger.admit(
        candidate=_candidate(), request=_request(), submission_id="sub_cancelled"
    )
    await tenant.commit()
    # A cancelled or timed-out attempt keeps its admission receipt. Releasing
    # the token hold must not hand the task a second network authorisation.
    await ledger.release(admission=admission, actor="test", reason="cancelled before send")
    await tenant.commit()
    with pytest.raises(BudgetExceeded):
        await ledger.admit(
            candidate=_candidate(), request=_request(), submission_id="sub_after_cancel"
        )
    await tenant.commit()


async def test_concurrent_cap_admissions_allow_exactly_one_post(tenant, db) -> None:
    task_id = await _task_id(tenant)
    setup = BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        max_physical_calls=1,
    )
    await setup.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()

    async def attempt(submission: str):
        async with db.tenant_session(tenant.organization_id) as session:
            race = BudgetAdmissionLedger(
                session=session,
                organization_id=tenant.organization_id,
                task_id=task_id,
                max_physical_calls=1,
            )
            try:
                return await race.admit(
                    candidate=_candidate(), request=_request(), submission_id=submission
                )
            except BudgetExceeded as exc:
                return exc

    results = await asyncio.gather(attempt("sub_race_a"), attempt("sub_race_b"))
    assert sum(1 for result in results if isinstance(result, BudgetExceeded)) == 1, results
    reserves = [r for r in await _ledger_rows(tenant, task_id) if r.entry_type == "reserve"]
    assert len(reserves) == 1


# --------------------------------------------------------------- campaign --
async def test_campaign_cap_is_shared_across_tasks_not_replenished_by_a_new_one(tenant, db) -> None:
    campaign = "campaign-test-shared"
    first_task = await _task_id(tenant)
    second_task = await _task_id(tenant)
    third_task = await _task_id(tenant)

    first = _ledger(tenant, first_task, campaign_id=campaign, max_campaign_calls=2)
    second = _ledger(tenant, second_task, campaign_id=campaign, max_campaign_calls=2)
    third = _ledger(tenant, third_task, campaign_id=campaign, max_campaign_calls=2)
    for ledger in (first, second, third):
        await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()

    await first.admit(candidate=_candidate(), request=_request(), submission_id="campaign_a")
    await second.admit(candidate=_candidate(), request=_request(), submission_id="campaign_b")
    with pytest.raises(BudgetExceeded) as excinfo:
        await third.admit(candidate=_candidate(), request=_request(), submission_id="campaign_c")
    assert excinfo.value.details["campaign_id"] == campaign
    assert excinfo.value.details["admitted_calls"] == 2

    async with db.tenant_session(tenant.organization_id) as session:
        rows = (
            await session.execute(
                text(
                    "SELECT task_id, campaign_id FROM budget_ledger"
                    " WHERE organization_id = :org AND entry_type = 'reserve'"
                    " ORDER BY task_id"
                ),
                {"org": tenant.organization_id},
            )
        ).all()
    assert {row.task_id for row in rows} == {first_task, second_task}
    assert {row.campaign_id for row in rows} == {campaign}


async def test_concurrent_campaign_admissions_share_one_ceiling(tenant, db) -> None:
    campaign = "campaign-test-race"
    first_task = await _task_id(tenant)
    second_task = await _task_id(tenant)
    for task_id in (first_task, second_task):
        ledger = _ledger(tenant, task_id)
        await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()

    async def attempt(task_id: str, submission: str):
        async with db.tenant_session(tenant.organization_id) as session:
            contender = BudgetAdmissionLedger(
                session=session,
                organization_id=tenant.organization_id,
                task_id=task_id,
                campaign_id=campaign,
                max_campaign_calls=1,
            )
            return await contender.admit(
                candidate=_candidate(), request=_request(), submission_id=submission
            )

    results = await asyncio.gather(
        attempt(first_task, "campaign_race_a"),
        attempt(second_task, "campaign_race_b"),
        return_exceptions=True,
    )
    wins = [r for r in results if not isinstance(r, BaseException)]
    losses = [r for r in results if isinstance(r, BudgetExceeded)]
    assert len(wins) == 1, results
    assert len(losses) == 1, results

    async with db.tenant_session(tenant.organization_id) as session:
        total = (
            await session.execute(
                text(
                    "SELECT count(*) FROM budget_ledger"
                    " WHERE organization_id = :org AND campaign_id = :campaign"
                    "   AND entry_type = 'reserve'"
                ),
                {"org": tenant.organization_id, "campaign": campaign},
            )
        ).scalar_one()
    assert total == 1


def test_a_campaign_without_a_ceiling_is_refused_at_construction(tenant) -> None:
    with pytest.raises(PreconditionError, match="campaign"):
        BudgetAdmissionLedger(
            session=tenant.session,
            organization_id=tenant.organization_id,
            task_id="tsk_test",
            campaign_id="campaign-no-cap",
            max_campaign_calls=None,
        )


async def test_a_duplicate_submission_is_a_replay_even_when_the_campaign_is_full(tenant) -> None:
    task_id = await _task_id(tenant)
    ledger = _ledger(tenant, task_id, campaign_id="campaign-full", max_campaign_calls=1)
    await ledger.ensure_budget(max_tokens=1_000, max_cost_usd=Money("10"))
    await tenant.commit()
    await ledger.admit(candidate=_candidate(), request=_request(), submission_id="campaign_once")
    with pytest.raises(SubmissionAlreadyAdmitted):
        await ledger.admit(
            candidate=_candidate(), request=_request(), submission_id="campaign_once"
        )


async def _task_with_campaign(tenant, campaign: str, cap: int) -> str:
    input = {
        "physical_call_campaign": campaign,
        "physical_campaign_call_cap": cap,
        "source_facts": {"schema": "rfq-source-v1"},
    }
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title=f"Campaign {campaign} cap {cap}",
        goal="hold a model call under a campaign ceiling",
        input=input,
        allow_parallel=True,
    )
    task_id = str(task.id)
    await tenant.commit()
    return task_id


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


async def test_a_later_task_cannot_raise_the_campaign_ceiling(tenant) -> None:
    campaign = "campaign-durable-ceiling"
    first_task = await _task_with_campaign(tenant, campaign, 3)
    later_task = await _task_with_campaign(tenant, campaign, 9)
    first = _ledger(tenant, first_task, campaign_id=campaign, max_campaign_calls=3)
    later = _ledger(tenant, later_task, campaign_id=campaign, max_campaign_calls=9)
    for ledger in (first, later):
        await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()

    await first.admit(candidate=_candidate(), request=_request(), submission_id="ceiling_a")
    await later.admit(candidate=_candidate(), request=_request(), submission_id="ceiling_b")
    await first.admit(candidate=_candidate(), request=_request(), submission_id="ceiling_c")
    with pytest.raises(BudgetExceeded) as excinfo:
        await later.admit(candidate=_candidate(), request=_request(), submission_id="ceiling_d")

    details = excinfo.value.details
    assert details["campaign_ceiling"] == 3
    assert details["max_campaign_calls"] == 9
    assert details["effective_campaign_calls"] == 3
    assert details["admitted_calls"] == 3
    assert await _ceiling(tenant, campaign) == 3


async def test_the_smallest_declared_cap_establishes_the_row_even_if_the_large_task_runs_first(
    tenant,
) -> None:
    campaign = "campaign-order-independent"
    small_task = await _task_with_campaign(tenant, campaign, 3)
    large_task = await _task_with_campaign(tenant, campaign, 9)
    small = _ledger(tenant, small_task, campaign_id=campaign, max_campaign_calls=3)
    large = _ledger(tenant, large_task, campaign_id=campaign, max_campaign_calls=9)
    for ledger in (small, large):
        await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()

    # The task asking for 9 runs first. It must not establish 9 as the authority.
    await large.admit(candidate=_candidate(), request=_request(), submission_id="order_a")
    assert await _ceiling(tenant, campaign) == 3
    await small.admit(candidate=_candidate(), request=_request(), submission_id="order_b")
    await large.admit(candidate=_candidate(), request=_request(), submission_id="order_c")
    with pytest.raises(BudgetExceeded) as excinfo:
        await large.admit(candidate=_candidate(), request=_request(), submission_id="order_d")
    assert excinfo.value.details["campaign_ceiling"] == 3


async def test_the_campaign_ceiling_survives_a_new_session_and_an_open_reserve(tenant, db) -> None:
    campaign = "campaign-restart"
    first_task = await _task_with_campaign(tenant, campaign, 2)
    second_task = await _task_with_campaign(tenant, campaign, 9)
    first = _ledger(tenant, first_task, campaign_id=campaign, max_campaign_calls=2)
    await first.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()
    await first.admit(candidate=_candidate(), request=_request(), submission_id="restart_a")

    # A new session is the restart case. The old reserve is deliberately left
    # open, like a crash or timeout after admission but before settlement.
    async with db.tenant_session(tenant.organization_id) as session:
        restarted = BudgetAdmissionLedger(
            session=session,
            organization_id=tenant.organization_id,
            task_id=second_task,
            campaign_id=campaign,
            max_campaign_calls=9,
        )
        await restarted.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
        await restarted.admit(candidate=_candidate(), request=_request(), submission_id="restart_b")
        with pytest.raises(BudgetExceeded) as excinfo:
            await restarted.admit(
                candidate=_candidate(), request=_request(), submission_id="restart_c"
            )
    assert excinfo.value.details["campaign_ceiling"] == 2
    assert excinfo.value.details["admitted_calls"] == 2
    assert await _ceiling(tenant, campaign) == 2


async def test_a_concurrent_large_task_cannot_win_the_ceiling_race(tenant, db) -> None:
    campaign = "campaign-concurrent-caps"
    small_task = await _task_with_campaign(tenant, campaign, 3)
    large_task = await _task_with_campaign(tenant, campaign, 9)
    for task_id in (small_task, large_task):
        ledger = _ledger(tenant, task_id)
        await ledger.ensure_budget(max_tokens=10_000, max_cost_usd=Money("10"))
    await tenant.commit()

    async def attempt(task_id: str, cap: int, submission: str):
        async with db.tenant_session(tenant.organization_id) as session:
            contender = BudgetAdmissionLedger(
                session=session,
                organization_id=tenant.organization_id,
                task_id=task_id,
                campaign_id=campaign,
                max_campaign_calls=cap,
            )
            try:
                return await contender.admit(
                    candidate=_candidate(), request=_request(), submission_id=submission
                )
            except BudgetExceeded as exc:
                return exc

    results = await asyncio.gather(
        attempt(small_task, 3, "caps_race_a"),
        attempt(large_task, 9, "caps_race_b"),
        attempt(small_task, 3, "caps_race_c"),
        attempt(large_task, 9, "caps_race_d"),
    )
    wins = [r for r in results if not isinstance(r, BudgetExceeded)]
    losses = [r for r in results if isinstance(r, BudgetExceeded)]
    assert len(wins) == 3, results
    assert len(losses) == 1, results
    assert await _ceiling(tenant, campaign) == 3

    async with db.tenant_session(tenant.organization_id) as session:
        total = await session.scalar(
            text(
                "SELECT count(*) FROM budget_ledger"
                " WHERE organization_id = :org AND campaign_id = :campaign"
                "   AND entry_type = 'reserve'"
            ),
            {"org": tenant.organization_id, "campaign": campaign},
        )
    assert total == 3
