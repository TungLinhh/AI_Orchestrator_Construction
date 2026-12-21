"""The gateway's durable-settlement branch, against a recording ledger.

The database semantics live in `tests/integration/test_budget_admission.py`.
These tests pin the *gateway* contract: one settlement per successful physical
submission, `retain` for anything not verified, and a stale settlement that does
not disturb another call's hold.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import pytest

from ai_orchestrator.domain.accounting import classify_usage, reservation_for_request
from ai_orchestrator.domain.admission import (
    Admission,
    BudgetSnapshot,
    SettlementResult,
    UnknownReservation,
)
from ai_orchestrator.domain.budget import ModelPricing, Money
from ai_orchestrator.domain.errors import BudgetExceeded
from ai_orchestrator.models.gateway import (
    GatewayUnavailable,
    ModelCandidate,
    ModelGateway,
    ModelProfile,
    ModelProvider,
    ModelRequest,
    ModelResponse,
)
from ai_orchestrator.models.providers import OpenAICompatibleProvider


@dataclass
class RecordingLedger:
    """An `AdmissionLedger` stand-in that only records what it was asked to do."""

    admissions: list[Admission] = field(default_factory=list)
    settled: list[tuple[str, str, int, Money]] = field(default_factory=list)
    retained: list[tuple[str, str]] = field(default_factory=list)
    settle_raises_unknown: bool = False

    async def admit(self, *, candidate: Any, request: Any) -> Admission:
        admission = Admission(
            submission_id=f"sub_{len(self.admissions) + 1}",
            reservation=reservation_for_request(request, candidate),
        )
        self.admissions.append(admission)
        return admission

    async def settle(
        self,
        *,
        admission: Admission,
        usage: Any,
        cost: Money,
        accounting_status: str,
    ) -> SettlementResult:
        if self.settle_raises_unknown:
            raise UnknownReservation(details={"submission_id": admission.submission_id})
        tokens = usage.total if usage is not None else 0
        self.settled.append((admission.submission_id, accounting_status, tokens, cost))
        return SettlementResult(
            committed_tokens=tokens,
            committed_cost_usd=cost,
            overshoot_tokens=tokens - admission.reservation.tokens,
            overshoot_cost_usd=cost - admission.reservation.cost_usd,
            idempotent=False,
        )

    async def retain(self, *, admission: Admission, reason: str) -> None:
        self.retained.append((admission.submission_id, reason))

    async def snapshot(self) -> BudgetSnapshot:
        return BudgetSnapshot(
            max_tokens=0,
            max_cost_usd=Decimal("0"),
            spent_tokens=0,
            spent_cost_usd=Decimal("0"),
            reserved_tokens=0,
            reserved_cost_usd=Decimal("0"),
        )


class _Provider(ModelProvider):
    name = "scripted"

    def __init__(self, *, usage: dict[str, Any] | None, measured: bool = True) -> None:
        super().__init__(timeout_s=1.0, max_retries=0)
        self._usage = usage
        self._measured = measured
        self.calls = 0

    async def complete(self, candidate: ModelCandidate, request: ModelRequest) -> ModelResponse:
        admission = None
        if request.admit is not None:
            admission = await request.admit(candidate)
        self.calls += 1
        response = ModelResponse(
            text="answer",
            model_used=candidate.model,
            provider=candidate.provider,
            usage_is_measured=self._measured,
            admission=admission,
        )
        if self._usage is not None:
            response.install_accounting(classify_usage(self._usage))
        return response


def _candidate() -> ModelCandidate:
    return ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=10_000,
        pricing=ModelPricing(input_per_mtok=Money("1"), output_per_mtok=Money("1")),
    )


def _gateway(provider: ModelProvider, candidate: ModelCandidate) -> ModelGateway:
    return ModelGateway(
        providers={provider.name: provider},
        profiles={
            "p": ModelProfile(
                name="p",
                candidates=(candidate,),
                requires_tools=False,
                requires_structured_output=False,
                max_retries=0,
            )
        },
    )


async def test_verified_usage_settles_exactly_its_own_admission():
    candidate = _candidate()
    provider = _Provider(
        usage={"prompt_tokens": 100, "completion_tokens": 50, "completion_tokens_details": {}}
    )
    ledger = RecordingLedger()
    gateway = _gateway(provider, candidate)
    try:
        response = await gateway.complete(
            ModelRequest(
                profile="p",
                prompt="hi",
                max_output_tokens=50,
                admission_ledger=ledger,
            )
        )
    finally:
        await gateway.aclose()
    assert len(ledger.admissions) == 1
    assert len(ledger.settled) == 1
    assert ledger.settled[0][0] == ledger.admissions[0].submission_id
    assert ledger.settled[0][1] == "verified"
    assert ledger.settled[0][2] == 150
    assert response.admission is ledger.admissions[0]
    assert ledger.retained == []


@pytest.mark.parametrize(
    "usage",
    [
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 99},
        },
        {"prompt_tokens": 100},
    ],
)
async def test_untrusted_usage_retains_and_never_settles(usage):
    candidate = _candidate()
    ledger = RecordingLedger()
    gateway = _gateway(_Provider(usage=usage), candidate)
    try:
        response = await gateway.complete(
            ModelRequest(profile="p", prompt="hi", max_output_tokens=50, admission_ledger=ledger)
        )
    finally:
        await gateway.aclose()
    assert response.accounting_status != "verified"
    assert ledger.settled == []
    assert len(ledger.retained) == 1
    assert ledger.retained[0][0] == ledger.admissions[0].submission_id


async def test_no_verdict_and_no_trust_retains_the_hold():
    candidate = _candidate()
    ledger = RecordingLedger()
    gateway = _gateway(_Provider(usage=None, measured=False), candidate)  # no accounting, no trust
    try:
        await gateway.complete(
            ModelRequest(profile="p", prompt="hi", max_output_tokens=50, admission_ledger=ledger)
        )
    finally:
        await gateway.aclose()
    assert ledger.settled == []
    assert len(ledger.retained) == 1


async def test_a_measured_legacy_provider_still_settles():
    candidate = _candidate()
    ledger = RecordingLedger()
    gateway = _gateway(_Provider(usage=None), candidate)
    try:
        await gateway.complete(
            ModelRequest(profile="p", prompt="hi", max_output_tokens=50, admission_ledger=ledger)
        )
    finally:
        await gateway.aclose()
    # `usage_is_measured=True` on the scripted adapter is the trusted legacy path.
    assert len(ledger.settled) == 1
    assert ledger.settled[0][1] == "verified"


async def test_an_unknown_reservation_is_reported_and_never_debits():
    candidate = _candidate()
    ledger = RecordingLedger(settle_raises_unknown=True)
    gateway = _gateway(
        _Provider(
            usage={"prompt_tokens": 10, "completion_tokens": 5, "completion_tokens_details": {}}
        ),
        candidate,
    )
    try:
        response = await gateway.complete(
            ModelRequest(profile="p", prompt="hi", max_output_tokens=50, admission_ledger=ledger)
        )
    finally:
        await gateway.aclose()
    assert response.text == "answer"
    assert ledger.settled == []


async def test_a_denied_admission_never_reaches_the_provider():
    """The POST must not leave the process when the durable hold is refused."""

    class _RejectingLedger(RecordingLedger):
        async def admit(self, *, candidate: Any, request: Any) -> Admission:
            raise BudgetExceeded("cost budget exhausted")

    candidate = _candidate()
    provider = _Provider(
        usage={"prompt_tokens": 1, "completion_tokens": 1, "completion_tokens_details": {}}
    )
    gateway = _gateway(provider, candidate)
    try:
        with pytest.raises(GatewayUnavailable, match="no usable model"):
            await gateway.complete(
                ModelRequest(
                    profile="p",
                    prompt="hi",
                    max_output_tokens=50,
                    admission_ledger=_RejectingLedger(),
                )
            )
    finally:
        await gateway.aclose()
    assert provider.calls == 0


async def test_a_503_then_200_takes_two_holds_and_settles_only_the_second():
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
    ledger = RecordingLedger()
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

    assert len(ledger.admissions) == 2
    assert len(ledger.settled) == 1
    # The 200's admission is the one settled; the 503's hold is retained by
    # omission (no commit, no release) and reconciliation can find it.
    assert ledger.settled[0][0] == ledger.admissions[-1].submission_id
    assert response.admission is ledger.admissions[-1]
