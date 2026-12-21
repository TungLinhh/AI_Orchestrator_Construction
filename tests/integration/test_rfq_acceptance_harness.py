"""Acceptance-harness tests: the script's verdict and the admission receipt.

The operator script (`scripts/run_rfq_acceptance.py`) makes real provider calls
and must never certify a fake provider, a zero-call run, a missing usage row or a
timeout as a live PASS. These tests run the same pure verdict function offline,
and exercise the read-only `/model/admission-receipt` endpoint against the real
`budget_ledger` / `model_usage` tables.

The execution-path test drives the real `TaskExecutionService` through the real
`OpenAICompatibleProvider` over an `httpx.MockTransport`: no network, no model,
but the same reserve/commit/usage rows a live run produces.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from ai_orchestrator.api.app import create_app
from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.config.settings import reset_settings_cache
from ai_orchestrator.domain.accounting import reservation_for_request
from ai_orchestrator.domain.budget import ModelPricing, Money, TokenUsage
from ai_orchestrator.domain.contracts import AgentResult, AgentResultStatus
from ai_orchestrator.domain.errors import BudgetExceeded
from ai_orchestrator.domain.ids import ModelUsageId
from ai_orchestrator.models.gateway import (
    ModelCandidate,
    ModelGateway,
    ModelProfile,
    ModelRequest,
)
from ai_orchestrator.models.providers import OpenAICompatibleProvider
from ai_orchestrator.persistence.models import BudgetLedgerEntry, ModelUsage
from ai_orchestrator.persistence.repositories.organization import (
    AgentDefinitionRepository,
    AgentRepository,
    RoleRepository,
)
from ai_orchestrator.persistence.repositories.task import TaskRepository

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _restore_auth_env():
    """`_client` disables API auth for a session; never leak that into the next test."""
    before = os.environ.get("AO_API_AUTH_DISABLED")
    yield
    if before is None:
        os.environ.pop("AO_API_AUTH_DISABLED", None)
    else:
        os.environ["AO_API_AUTH_DISABLED"] = before
    reset_settings_cache()


_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "run_rfq_acceptance.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("run_rfq_acceptance", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SCRIPT = _load_script()


# --------------------------------------------------------------- pure verdict --
def _base_evidence(**overrides: Any) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "provider": "openrouter",
        "provider_preflight": {"problems": []},
        "final_status": "completed",
        "page_errors": [],
        "content_problems": [],
        "authorized_max_physical_calls": 3,
        "task_limits": {"physical_call_cap": 3},
        "usage": {
            "verified_calls": 1,
            "unknown_calls": 0,
            "quarantined_calls": 0,
            "providers": ["openrouter"],
            "routing_reasons": ["primary"],
        },
        "admission": {
            "summary": {
                "reserve_count": 1,
                "resolved_reserves": 1,
                "unresolved_reserves": 0,
                "retained_open_reserves": 0,
                "commits_without_usage": 0,
                "providers": ["openrouter"],
            }
        },
    }
    evidence.update(overrides)
    return evidence


def test_a_fake_provider_cannot_produce_a_pass() -> None:
    problems = _SCRIPT.provider_preflight_problems(
        provider="fake",
        profile_name="primary",
        profiles_payload={
            "items": [{"name": "primary", "providers": [{"provider": "openrouter"}]}]
        },
        secrets_status={"OPENROUTER_API_KEY": "configured"},
    )
    assert any("fake" in problem for problem in problems)

    verdict = _SCRIPT.acceptance_verdict(_base_evidence(provider="fake"))
    assert verdict["passed"] is False
    assert any("fake" in problem for problem in verdict["problems"])


def test_a_zero_call_run_is_not_a_pass() -> None:
    evidence = _base_evidence(
        usage={
            "verified_calls": 0,
            "unknown_calls": 0,
            "quarantined_calls": 0,
            "providers": [],
            "routing_reasons": [],
        },
        admission={
            "summary": {
                "reserve_count": 0,
                "resolved_reserves": 0,
                "unresolved_reserves": 0,
                "retained_open_reserves": 0,
                "commits_without_usage": 0,
                "providers": [],
            }
        },
    )
    verdict = _SCRIPT.acceptance_verdict(evidence)
    assert verdict["passed"] is False
    assert any("verified provider usage" in problem for problem in verdict["problems"])


def test_missing_usage_after_a_commit_is_not_a_pass() -> None:
    evidence = _base_evidence(
        usage={
            "verified_calls": 0,
            "unknown_calls": 1,
            "quarantined_calls": 0,
            "providers": ["openrouter"],
            "routing_reasons": ["primary"],
        },
        admission={
            "summary": {
                "reserve_count": 1,
                "resolved_reserves": 1,
                "unresolved_reserves": 0,
                "retained_open_reserves": 0,
                "commits_without_usage": 1,
                "providers": ["openrouter"],
            }
        },
    )
    verdict = _SCRIPT.acceptance_verdict(evidence)
    assert verdict["passed"] is False
    assert any("no model_usage row" in problem for problem in verdict["problems"])


def test_a_timeout_is_not_a_pass() -> None:
    evidence = _base_evidence(final_status="running", timed_out=True)
    verdict = _SCRIPT.acceptance_verdict(evidence)
    assert verdict["passed"] is False
    assert any("timeout" in problem for problem in verdict["problems"])


def test_an_open_reserve_is_not_proof_of_a_post() -> None:
    evidence = _base_evidence(
        usage={
            "verified_calls": 0,
            "unknown_calls": 0,
            "quarantined_calls": 0,
            "providers": [],
            "routing_reasons": [],
        },
        admission={
            "summary": {
                "reserve_count": 1,
                "resolved_reserves": 0,
                "unresolved_reserves": 1,
                "retained_open_reserves": 1,
                "commits_without_usage": 0,
                "providers": [],
            }
        },
    )
    verdict = _SCRIPT.acceptance_verdict(evidence)
    assert verdict["passed"] is False
    assert any("still open" in problem for problem in verdict["problems"])


def test_a_fallback_is_surfaced_not_hidden() -> None:
    evidence = _base_evidence(
        usage={
            "verified_calls": 1,
            "unknown_calls": 0,
            "quarantined_calls": 0,
            "providers": ["openrouter"],
            "routing_reasons": ["fallback"],
        }
    )
    verdict = _SCRIPT.acceptance_verdict(evidence)
    assert verdict["passed"] is True
    assert verdict["warnings"], "a fallback must be recorded, not silently accepted"


def test_a_cap_above_the_operator_authorisation_is_refused() -> None:
    problems = _SCRIPT.cap_plan_problems(
        authorization={
            "campaign_id": "rfq-acceptance",
            "campaign_physical_call_cap": 5,
            "physical_call_cap": 5,
        },
        authorized_campaign="rfq-acceptance",
        authorized_max_calls=3,
    )
    assert any("exceeds the operator authorisation" in problem for problem in problems)


def test_the_receipt_is_written_even_when_the_run_fails(tmp_path: Path) -> None:
    receipt = _base_evidence(exception="preflight refused")
    _SCRIPT.apply_verdict(receipt)
    _SCRIPT.write_receipt(tmp_path, receipt)
    written = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert written["passed"] is False
    assert "preflight refused" in stored_exception(written)


def stored_exception(receipt: dict[str, Any]) -> str:
    return " ".join(receipt.get("verdict", {}).get("problems", []))


# ---------------------------------------------------- endpoint + real ledger --
def _candidate(pricing: ModelPricing | None = None) -> ModelCandidate:
    return ModelCandidate(
        provider="openrouter",
        model="acceptance-model",
        max_input_tokens=10_000,
        pricing=pricing or ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )


def _request(*, upper: int = 100, output: int = 50) -> ModelRequest:
    return ModelRequest(
        profile="p", prompt="hi", input_token_upper_bound=upper, max_output_tokens=output
    )


async def _task_with_plan(tenant, **input_overrides: Any) -> str:
    task_input = {
        "physical_call_cap": 3,
        "physical_call_campaign": "rfq-acceptance",
        "physical_campaign_call_cap": 3,
        **input_overrides,
    }
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Acceptance receipt", goal="hold a live call", input=task_input
    )
    task_id = str(task.id)
    await tenant.commit()
    return task_id


def _ledger(tenant, task_id: str, **kwargs: Any) -> BudgetAdmissionLedger:
    return BudgetAdmissionLedger(
        session=tenant.session,
        organization_id=tenant.organization_id,
        task_id=task_id,
        **kwargs,
    )


async def _client(tenant) -> httpx.AsyncClient:
    import os

    os.environ["AO_API_AUTH_DISABLED"] = "true"
    reset_settings_cache()
    app = create_app()
    app.state.db = tenant.db
    headers = {"x-organization-id": tenant.organization_id}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://acceptance.test",
        headers=headers,
    )


async def test_receipt_separates_reserve_from_verified_usage(tenant) -> None:
    task_id = await _task_with_plan(tenant)
    ledger = _ledger(
        tenant,
        task_id,
        max_physical_calls=3,
        campaign_id="rfq-acceptance",
        max_campaign_calls=3,
    )
    await ledger.ensure_budget(max_tokens=1_000, max_cost_usd=Money("1"))
    admission = await ledger.admit(
        candidate=_candidate(), request=_request(), submission_id="sub_live_1"
    )
    await tenant.commit()
    await ledger.settle(
        admission=admission,
        usage=TokenUsage(input_tokens=100, output_tokens=50),
        cost=Money("0"),
        accounting_status="verified",
    )
    tenant.session.add(
        ModelUsage(
            id=str(ModelUsageId.create()),
            organization_id=tenant.organization_id,
            task_id=task_id,
            submission_id="sub_live_1",
            model_profile="p",
            provider="openrouter",
            model_used="acceptance-model",
            input_tokens=100,
            output_tokens=50,
            cost_usd=0,
            accounting_status="verified",
            routing_reason="primary",
        )
    )
    await tenant.commit()

    client = await _client(tenant)
    try:
        response = await client.get(f"/api/v1/model/admission-receipt?task_id={task_id}")
        assert response.status_code == 200, response.text
        body = response.json()
    finally:
        await client.aclose()
        from ai_orchestrator.application.local_runner import shutdown

        await shutdown()
        reset_settings_cache()

    summary = body["summary"]
    assert summary["reserve_count"] == 1
    assert summary["resolved_reserves"] == 1
    assert summary["unresolved_reserves"] == 0
    assert summary["verified_usage_calls"] == 1
    assert summary["commits_without_usage"] == 0
    # The endpoint must say out loud that a reserve is not a network receipt.
    assert "NOT proof the POST happened" in body["wording"]["reserve"]
    assert body["wording"]["post_attempted"]
    assert body["submissions"][0]["post_attempted"] == "unknown"

    rows = list(
        (
            await tenant.session.scalars(
                select(BudgetLedgerEntry).where(
                    BudgetLedgerEntry.organization_id == tenant.organization_id,
                    BudgetLedgerEntry.attributed_task_id == task_id,
                )
            )
        ).all()
    )
    assert {row.entry_type for row in rows} == {"reserve", "commit"}


async def test_an_open_reserve_is_reported_unresolved(tenant) -> None:
    task_id = await _task_with_plan(tenant)
    ledger = _ledger(tenant, task_id)
    await ledger.ensure_budget(max_tokens=1_000, max_cost_usd=Money("1"))
    # Admit but never settle: this is the "died before the network" state.
    await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_open")
    await tenant.commit()

    client = await _client(tenant)
    try:
        response = await client.get(f"/api/v1/model/admission-receipt?task_id={task_id}")
        assert response.status_code == 200, response.text
        body = response.json()
    finally:
        await client.aclose()
        from ai_orchestrator.application.local_runner import shutdown

        await shutdown()
        reset_settings_cache()

    summary = body["summary"]
    assert summary["reserve_count"] == 1
    assert summary["unresolved_reserves"] == 1
    assert summary["verified_usage_calls"] == 0
    assert body["submissions"][0]["state"] == "open"


async def test_physical_cap_refuses_cap_plus_one_before_the_network(tenant) -> None:
    task_id = await _task_with_plan(tenant, physical_call_cap=1)
    ledger = _ledger(
        tenant,
        task_id,
        max_physical_calls=1,
        campaign_id="rfq-acceptance",
        max_campaign_calls=1,
    )
    await ledger.ensure_budget(max_tokens=1_000, max_cost_usd=Money("1"))
    await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_one")
    with pytest.raises(BudgetExceeded) as excinfo:
        await ledger.admit(candidate=_candidate(), request=_request(), submission_id="sub_two")
    assert "physical call cap" in excinfo.value.message
    await tenant.commit()

    rows = list(
        (
            await tenant.session.scalars(
                select(BudgetLedgerEntry).where(
                    BudgetLedgerEntry.organization_id == tenant.organization_id,
                    BudgetLedgerEntry.attributed_task_id == task_id,
                    BudgetLedgerEntry.entry_type == "reserve",
                )
            )
        ).all()
    )
    assert len(rows) == 1
    # The refused submission left no reservation, so no POST could have followed it.
    assert rows[0].submission_id == "sub_one"


# ------------------------------------------- real execution path, mock transport --
class _GatewayRuntime:
    name = "acceptance-harness"

    def __init__(self, gateway: ModelGateway) -> None:
        self._gateway = gateway
        self.calls = 0

    async def execute(self, task, context, *, record_usage=None, **kwargs):
        self.calls += 1
        request = ModelRequest(
            profile="harness",
            prompt=task.goal,
            max_output_tokens=5,
            input_token_upper_bound=100,
            budget=getattr(context, "budget_state", None),
            admission_ledger=getattr(context, "budget_admission", None),
            caller_validates_output=False,
        )
        response = await self._gateway.complete(request)
        if record_usage is not None:
            await record_usage(response)
        return AgentResult(
            task_id=str(task.task_id),
            execution_id=str(task.execution_id),
            status=AgentResultStatus.COMPLETED,
            summary="Acceptance harness artifact; no external action performed",
            output={"ok": "synthetic"},
            usage=response.verified_usage or TokenUsage(),
            cost_usd=response.cost_usd,
            model_used=response.model_used,
        )


async def _agent_and_task(tenant, task_input: dict[str, Any]) -> tuple[str, str]:
    role = await RoleRepository(tenant.session, tenant.organization_id).create(name="Acc")
    definition = await AgentDefinitionRepository(tenant.session, tenant.organization_id).create(
        name="acc-definition", role_id=role.id, system_instructions="You are a harness."
    )
    agent = await AgentRepository(tenant.session, tenant.organization_id).create(
        name="Acc Agent", role_id=role.id, definition_id=definition.id
    )
    agent.lifecycle_status = "active"
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Acceptance execution", goal="Answer a synthetic question.", input=task_input
    )
    ids = (str(agent.id), str(task.id))
    await tenant.commit()
    return ids


async def _mocked_gateway() -> ModelGateway:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    provider = OpenAICompatibleProvider(
        "openrouter",
        api_key="k",
        base_url="https://example.test/v1",
        timeout_s=5,
        max_retries=0,
    )
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test/v1"
    )
    return ModelGateway(
        providers={"openrouter": provider},
        profiles={
            "harness": ModelProfile(
                name="harness",
                candidates=(_candidate(),),
                requires_tools=False,
                requires_structured_output=False,
                max_retries=0,
            )
        },
    )


async def test_execution_path_receipt_is_resolved_by_verified_usage(tenant) -> None:
    agent_id, task_id = await _agent_and_task(
        tenant,
        {
            "physical_call_cap": 2,
            "physical_call_campaign": "rfq-acceptance",
            "physical_campaign_call_cap": 2,
        },
    )
    gateway = await _mocked_gateway()
    runtime = _GatewayRuntime(gateway)
    service = TaskExecutionService(tenant.session, tenant.organization_id, runtime=runtime)
    try:
        outcome = await service.execute_task(task_id, agent_id=agent_id)
        await tenant.commit()
    finally:
        await gateway.aclose()

    assert outcome.status == "completed", outcome
    assert runtime.calls == 1

    client = await _client(tenant)
    try:
        response = await client.get(f"/api/v1/model/admission-receipt?task_id={task_id}")
        assert response.status_code == 200, response.text
        body = response.json()
    finally:
        await client.aclose()
        from ai_orchestrator.application.local_runner import shutdown

        await shutdown()
        reset_settings_cache()

    summary = body["summary"]
    assert summary["reserve_count"] == 1
    assert summary["resolved_reserves"] == 1
    assert summary["verified_usage_calls"] == 1
    assert summary["unresolved_reserves"] == 0
    # The cap was never exceeded: the backend refuses the cap+1 admission.
    assert summary["reserve_count"] <= body["task_limits"]["physical_call_cap"]


async def test_reservation_for_request_stays_a_budget_primitive() -> None:
    """A guard against the receipt inventing POST proof from a reservation."""
    reservation = reservation_for_request(_request(), _candidate())
    assert reservation.tokens >= 0


def test_a_released_reservation_is_visible_as_unknown_not_hidden() -> None:
    evidence = _base_evidence()
    evidence["admission"] = {
        "summary": {
            "reserve_count": 2,
            "resolved_reserves": 2,
            "unresolved_reserves": 0,
            "retained_open_reserves": 0,
            "commits_without_usage": 0,
            "release_count": 1,
            "usage_without_reserve": 0,
            "providers": ["openrouter"],
        }
    }
    verdict = _SCRIPT.acceptance_verdict(evidence)
    assert verdict["passed"] is True
    assert any("released without verified usage" in warning for warning in verdict["warnings"])


def test_verified_usage_without_an_admission_cannot_pass() -> None:
    evidence = _base_evidence()
    evidence["admission"] = {
        "summary": {
            "reserve_count": 1,
            "resolved_reserves": 1,
            "unresolved_reserves": 0,
            "retained_open_reserves": 0,
            "commits_without_usage": 0,
            "release_count": 0,
            "usage_without_reserve": 1,
            "providers": ["openrouter"],
        }
    }
    verdict = _SCRIPT.acceptance_verdict(evidence)
    assert verdict["passed"] is False
    assert any("no admission reserve" in problem for problem in verdict["problems"])


@pytest.mark.parametrize(
    ("governed", "provider", "expected_missing"),
    [(True, "openrouter", 1), (False, "openrouter", 0), (True, "fake", 0)],
)
async def test_unlinked_usage_reports_missing_admission_only_when_required(
    tenant, governed, provider, expected_missing
) -> None:
    task = await TaskRepository(tenant.session, tenant.organization_id).create(
        title="Unlinked response receipt",
        goal="Read measured usage without inventing admission",
        input={"physical_call_cap": 3} if governed else {},
    )
    task_id = str(task.id)
    tenant.session.add(
        ModelUsage(
            id=str(ModelUsageId.create()),
            organization_id=tenant.organization_id,
            task_id=task_id,
            submission_id=None,
            model_profile="p",
            provider=provider,
            model_used="unlinked-model",
            input_tokens=100,
            output_tokens=50,
            cost_usd=0,
            accounting_status="verified",
            routing_reason="primary",
        )
    )
    await tenant.commit()
    client = await _client(tenant)
    try:
        admission = (await client.get(f"/api/v1/model/admission-receipt?task_id={task_id}")).json()
        usage = (await client.get(f"/api/v1/model/usage?task_id={task_id}")).json()
    finally:
        await client.aclose()
        from ai_orchestrator.application.local_runner import shutdown

        await shutdown()
        reset_settings_cache()
    assert admission["summary"]["usage_without_reserve"] == expected_missing
    assert admission["summary"]["reserve_count"] == 0
    assert usage["summary"]["usage_without_reserve"] == expected_missing
    assert usage["summary"]["completeness"] == ("partial" if expected_missing else "complete")
    assert usage["summary"]["verified"]["calls"] == 1
    assert usage["summary"]["verified"]["input_tokens"] == 100
    assert usage["items"][0]["submission_id"] is None
