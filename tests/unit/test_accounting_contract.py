"""The accounting contract: verified/quarantined/unknown, and grounded reservation.

These are the invariants the platform must keep when a provider's usage is
untrustworthy (`.orchestra/*/architecture-next.json`). They are asserted on the
pure domain functions and on the gateway, with no network.
"""

from __future__ import annotations

import httpx
import pytest

from ai_orchestrator.domain.accounting import (
    AccountingPolicy,
    AccountingStatus,
    UsageAccounting,
    classify_usage,
    reservation_for_request,
)
from ai_orchestrator.domain.budget import BudgetState, ModelPricing, Money, TokenUsage
from ai_orchestrator.domain.errors import ModelUnavailable, ValidationError
from ai_orchestrator.models.gateway import (
    ModelCandidate,
    ModelGateway,
    ModelProfile,
    ModelProvider,
    ModelRequest,
    ModelResponse,
)
from ai_orchestrator.models.providers import OpenAICompatibleProvider


# --------------------------------------------------------------- classify --
def test_consistent_usage_is_verified_and_counts_each_token_once():
    verdict = classify_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 20},
            "prompt_tokens_details": {"cached_tokens": 7},
            "cost": "0.0002",
        }
    )
    assert verdict.status is AccountingStatus.VERIFIED
    assert verdict.verified_usage == TokenUsage(
        input_tokens=100, output_tokens=30, reasoning_tokens=20, cache_read_tokens=7
    )
    assert verdict.reported_cost_usd == Money("0.0002")


def test_reasoning_above_completion_is_quarantined_and_not_clamped():
    raw = {
        "prompt_tokens": 1446,
        "completion_tokens": 949,
        "completion_tokens_details": {"reasoning_tokens": 1006},
    }
    verdict = classify_usage(raw)
    assert verdict.status is AccountingStatus.QUARANTINED
    assert verdict.verified_usage is None
    assert verdict.holds_reservation is True
    assert verdict.raw_usage == raw
    assert verdict.diagnostics


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
    ],
)
def test_absent_usage_is_unknown_never_zero(raw):
    verdict = classify_usage(raw)
    assert verdict.status is AccountingStatus.UNKNOWN
    assert verdict.verified_usage is None
    assert verdict.is_verified is False


def test_present_non_object_usage_is_quarantined_and_preserved():
    """Malformed supplied metadata is kept, not discarded as "no usage"."""
    verdict = classify_usage(["prompt_tokens", 10])
    assert verdict.status is AccountingStatus.QUARANTINED
    assert verdict.verified_usage is None
    assert verdict.raw_usage == ["prompt_tokens", 10]


#: The reproduced holes from `.orchestra/accounting-review-2026-10-19`.
#: Each one previously classified as VERIFIED or crashed.
@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (
            {"prompt_tokens": None, "completion_tokens": None},
            "an explicit null core count is malformed, not a measured zero",
        ),
        (
            {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 999},
            "a contradictory total must be diagnosed",
        ),
        (
            {
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": 100},
            },
            "cached tokens cannot exceed the prompt",
        ),
        (
            {"prompt_tokens": 3, "completion_tokens": 2, "completion_tokens_details": "lots"},
            "a malformed details object is preserved and quarantined",
        ),
    ],
)
def test_malformed_or_contradictory_usage_is_never_verified(raw, reason):
    verdict = classify_usage(raw)
    assert verdict.status is AccountingStatus.QUARANTINED, reason
    assert verdict.verified_usage is None
    assert verdict.holds_reservation is True
    assert verdict.raw_usage == raw
    assert verdict.diagnostics


def test_cost_only_is_unknown_but_keeps_the_reported_cost():
    verdict = classify_usage({"cost": 0})
    assert verdict.status is AccountingStatus.UNKNOWN
    assert verdict.verified_usage is None
    assert verdict.reported_cost_usd == Money("0")
    assert verdict.raw_usage == {"cost": 0}


@pytest.mark.parametrize(
    "raw",
    [
        {"prompt_tokens": 10},
        {"completion_tokens": 5},
    ],
)
def test_a_missing_core_count_is_quarantined_not_a_measured_zero(raw):
    """A partial core report is malformed metadata, not evidence of zero.

    The all-absent / cost-only shape is UNKNOWN; a report that names one core
    count but omits the other has claimed to measure and did not, so it is
    quarantined. Neither may become a verified zero.
    """
    verdict = classify_usage(raw)
    assert verdict.status is AccountingStatus.QUARANTINED
    assert verdict.verified_usage is None
    assert verdict.raw_usage == raw
    assert verdict.diagnostics


def test_non_finite_cost_gets_a_verdict_instead_of_raising():
    verdict = classify_usage({"prompt_tokens": 1, "completion_tokens": 1, "cost": float("nan")})
    assert verdict.status is AccountingStatus.QUARANTINED
    assert verdict.verified_usage is None
    assert verdict.reported_cost_usd is None
    assert "cost" in " ".join(verdict.diagnostics)


def test_a_separate_reasoning_contract_does_not_subtract_it_twice():
    from ai_orchestrator.domain.accounting import UsageContract

    raw = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "completion_tokens_details": {"reasoning_tokens": 3},
    }
    included = classify_usage(raw)
    separate = classify_usage(
        raw, contract=UsageContract("separate", reasoning_included_in_completion=False)
    )
    assert included.verified_usage == TokenUsage(
        input_tokens=10, output_tokens=2, reasoning_tokens=3
    )
    assert separate.verified_usage == TokenUsage(
        input_tokens=10, output_tokens=5, reasoning_tokens=3
    )


def test_present_but_unreadable_counts_are_quarantined():
    verdict = classify_usage({"prompt_tokens": "many", "completion_tokens": 5})
    assert verdict.status is AccountingStatus.QUARANTINED
    assert verdict.verified_usage is None


def test_negative_reported_cost_is_unknown_not_a_credit():
    verdict = classify_usage(
        {"prompt_tokens": 1, "completion_tokens": 1, "completion_tokens_details": {}, "cost": -5}
    )
    assert verdict.status is AccountingStatus.VERIFIED
    assert verdict.reported_cost_usd is None


def test_missing_zero_is_a_real_zero_when_the_provider_says_zero():
    verdict = classify_usage({"prompt_tokens": 0, "completion_tokens": 0, "cost": 0})
    assert verdict.status is AccountingStatus.VERIFIED
    assert verdict.verified_usage == TokenUsage()
    assert verdict.reported_cost_usd == Money("0")


# -------------------------------------------------------------- reservation --
def test_reservation_uses_declared_bound_and_requested_completion():
    candidate = ModelCandidate(
        provider="openrouter",
        model="m",
        max_input_tokens=1_000_000,
        pricing=ModelPricing(input_per_mtok=Money("1"), output_per_mtok=Money("2")),
    )
    request = ModelRequest(profile="p", input_token_upper_bound=1000, max_output_tokens=500)
    reservation = reservation_for_request(request, candidate)
    assert reservation.input_upper_bound == 1000
    assert reservation.output_upper_bound == 500
    assert reservation.tokens == 1500
    assert "caller-declared" in reservation.basis
    # 1000 * $1/Mtok + 500 * $2/Mtok
    assert reservation.cost_usd == Money("0.002000")


def test_reservation_falls_back_to_the_payload_bound_not_the_whole_window_or_len_div_4():
    candidate = ModelCandidate(provider="openrouter", model="m", max_input_tokens=4096)
    request = ModelRequest(profile="p", prompt="x" * 10_000, max_output_tokens=64)
    reservation = reservation_for_request(request, candidate)
    # The real payload exceeds the window, so the window is the true ceiling.
    assert reservation.input_upper_bound == 4096
    assert "payload" in reservation.basis


def test_a_large_window_does_not_reserve_the_whole_window_for_a_small_task():
    """A 512k model serving a 32k task must not block every call at 512k held."""
    candidate = ModelCandidate(provider="openrouter", model="big", max_input_tokens=512_000)
    request = ModelRequest(profile="p", prompt="x" * 1_000, max_output_tokens=256)
    reservation = reservation_for_request(request, candidate)
    assert reservation.input_upper_bound < 5_000
    assert reservation.input_upper_bound >= 1_000
    assert "payload" in reservation.basis


@pytest.mark.parametrize("bad", [True, False, -1, 0, 1.5, "100"])
def test_a_malformed_declared_bound_is_rejected_not_silently_replaced(bad):
    """A bool is an int in Python; none of these is a valid upper bound.

    Falling back to the payload on a bad declared value would let a caller
    under-reserve without ever learning that its contract was wrong.
    """
    candidate = ModelCandidate(
        provider="p",
        model="m",
        max_input_tokens=1_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    request = ModelRequest(profile="p", input_token_upper_bound=bad)
    with pytest.raises(ValidationError):
        reservation_for_request(request, candidate)


@pytest.mark.parametrize("bad", [True, -1, 1.5, "5"])
def test_a_malformed_output_budget_is_rejected(bad):
    """A negative completion budget would otherwise subtract from the hold."""
    candidate = ModelCandidate(
        provider="p",
        model="m",
        max_input_tokens=1_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    request = ModelRequest(profile="p", input_token_upper_bound=10, max_output_tokens=bad)
    with pytest.raises(ValidationError):
        reservation_for_request(request, candidate)


def test_the_completion_budget_is_priced_at_the_dearer_reasoning_rate():
    """Reasoning shares the completion budget but can have its own price.

    Reserving all of it at the output rate would under-hold a call whose
    reasoning is billed at a premium.
    """
    candidate = ModelCandidate(
        provider="p",
        model="m",
        max_input_tokens=10_000,
        pricing=ModelPricing(
            input_per_mtok=Money("1"),
            output_per_mtok=Money("2"),
            reasoning_per_mtok=Money("4"),
        ),
    )
    request = ModelRequest(profile="p", input_token_upper_bound=1000, max_output_tokens=500)
    reservation = reservation_for_request(request, candidate)
    # 1000 * $1/Mtok + 500 * $4/Mtok
    assert reservation.cost_usd == Money("0.003000")
    # The completion budget is counted once, not once per priced bucket.
    assert reservation.tokens == 1500


# --------------------------------------------------------------- policy --
def test_only_verified_settles_automatically_but_never_blocks_the_artifact():
    for status in AccountingStatus:
        policy = AccountingPolicy.for_status(status)
        assert policy.allow_display is True
        assert policy.allow_approval is True
        assert policy.allow_business_stage_completion is True
    assert AccountingPolicy.for_status(AccountingStatus.VERIFIED).settles_automatically is True
    assert AccountingPolicy.for_status(AccountingStatus.QUARANTINED).settles_automatically is False
    assert AccountingPolicy.for_status(AccountingStatus.UNKNOWN).settles_automatically is False


# --------------------------------------------------------------- gateway --
class _ScriptedProvider(ModelProvider):
    """Returns or raises what the test asks, one call per instantiation."""

    name = "scripted"

    def __init__(self, *, usage: dict | None = None, raise_timeout: bool = False) -> None:
        super().__init__(timeout_s=1.0, max_retries=0)
        self._usage = usage
        self._raise_timeout = raise_timeout
        self.calls = 0

    async def complete(self, candidate, request) -> ModelResponse:
        # Model a network adapter: admission happens before the physical
        # submission, so a refused hold means no call was made.
        if request.admit is not None:
            await request.admit(candidate)
        self.calls += 1
        if self._raise_timeout:
            raise TimeoutError("candidate deadline exceeded")
        response = ModelResponse(
            text="answer",
            model_used=candidate.model,
            provider=candidate.provider,
            # A scripted adapter's counts are known by construction.
            usage_is_measured=True,
        )
        if self._usage is None:
            return response
        response.install_accounting(classify_usage(self._usage))
        if response.accounting and response.accounting.reported_cost_usd is None:
            response.cost_usd = candidate.pricing.cost_of(response.usage)
        return response


def _profile(candidate: ModelCandidate) -> ModelProfile:
    return ModelProfile(
        name="p",
        candidates=(candidate,),
        requires_structured_output=False,
        requires_tools=False,
        max_retries=0,
    )


def _gateway(provider: ModelProvider, candidate: ModelCandidate) -> ModelGateway:
    return ModelGateway(providers={provider.name: provider}, profiles={"p": _profile(candidate)})


async def test_verified_usage_settles_its_reservation():
    candidate = ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=10_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    provider = _ScriptedProvider(
        usage={"prompt_tokens": 100, "completion_tokens": 50, "completion_tokens_details": {}}
    )
    gateway = _gateway(provider, candidate)
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("100"))
    try:
        response = await gateway.complete(
            ModelRequest(profile="p", prompt="hi", max_output_tokens=100, budget=budget)
        )
    finally:
        await gateway.aclose()
    assert response.accounting_status is AccountingStatus.VERIFIED
    assert budget.reserved_tokens == 0  # settled
    assert budget.spent_tokens == 150
    assert budget.spent_cost_usd == Money("0")


async def test_quarantined_usage_retains_its_reservation():
    candidate = ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=10_000,
        pricing=ModelPricing(input_per_mtok=Money("1"), output_per_mtok=Money("0")),
    )
    provider = _ScriptedProvider(
        usage={
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 99},
        }
    )
    gateway = _gateway(provider, candidate)
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("100"))
    request = ModelRequest(profile="p", prompt="hi", max_output_tokens=50, budget=budget)
    expected = reservation_for_request(request, candidate)
    try:
        response = await gateway.complete(request)
    finally:
        await gateway.aclose()
    assert response.accounting_status is AccountingStatus.QUARANTINED
    # Not committed to spend, and not released either: the call may have been billed.
    assert budget.spent_tokens == 0
    assert budget.reserved_tokens == expected.tokens
    assert budget.reserved_cost_usd == expected.cost_usd


async def test_legacy_provider_without_a_verdict_still_settles_its_reservation():
    """A provider that emits no verdict is trusted, and its hold is released.

    The scripted runtime predates the accounting contract. Its usage is known by
    construction, so the reservation settles like a verified one rather than
    being retained forever.
    """
    candidate = ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=2_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    provider = _ScriptedProvider()  # no usage -> accounting stays None
    gateway = _gateway(provider, candidate)
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("100"))
    try:
        response = await gateway.complete(
            ModelRequest(profile="p", prompt="hi", max_output_tokens=20, budget=budget)
        )
    finally:
        await gateway.aclose()
    assert response.accounting is None
    assert budget.reserved_tokens == 0
    assert budget.spent_tokens == 0


async def test_a_provider_without_a_verdict_is_not_trusted_by_default():
    """An adapter that emits no accounting is unaccounted, not free."""

    class _UnverifiedProvider(ModelProvider):
        name = "scripted"

        async def complete(self, candidate, request) -> ModelResponse:
            if request.admit is not None:
                await request.admit(candidate)
            return ModelResponse(
                text="answer",
                usage=TokenUsage(input_tokens=9),
                cost_usd=Money("1"),
                model_used=candidate.model,
                provider=candidate.provider,
            )

    candidate = ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=2_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    gateway = _gateway(_UnverifiedProvider(), candidate)
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("100"))
    request = ModelRequest(profile="p", prompt="hi", max_output_tokens=20, budget=budget)
    expected = reservation_for_request(request, candidate)
    try:
        response = await gateway.complete(request)
    finally:
        await gateway.aclose()
    assert response.accounting is None
    assert response.usage_is_measured is False
    assert budget.spent_tokens == 0
    assert budget.reserved_tokens == expected.tokens


async def test_timeout_retains_the_reservation_instead_of_releasing_it():
    candidate = ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=4_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    provider = _ScriptedProvider(raise_timeout=True)
    gateway = _gateway(provider, candidate)
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("100"))
    request = ModelRequest(profile="p", prompt="hi", max_output_tokens=10, budget=budget)
    expected = reservation_for_request(request, candidate)
    try:
        with pytest.raises(ModelUnavailable):
            await gateway.complete(request)
    finally:
        await gateway.aclose()
    assert budget.spent_tokens == 0
    assert budget.reserved_tokens == expected.tokens


async def test_reservation_blocks_a_call_that_cannot_be_afforded():
    candidate = ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=10_000,
        pricing=ModelPricing(input_per_mtok=Money("1000"), output_per_mtok=Money("0")),
    )
    provider = _ScriptedProvider(usage={"prompt_tokens": 1, "completion_tokens": 1})
    gateway = _gateway(provider, candidate)
    # A budget that cannot admit the reservation must refuse before the POST.
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("0.01"))
    try:
        with pytest.raises(ModelUnavailable, match="cost budget exhausted"):
            await gateway.complete(
                ModelRequest(profile="p", prompt="hi", max_output_tokens=1, budget=budget)
            )
    finally:
        await gateway.aclose()
    assert provider.calls == 0


def test_accounting_module_is_domain_pure():
    """`UsageAccounting` is a value object; quirks must not be shared defaults."""
    first = UsageAccounting(status=AccountingStatus.UNKNOWN)
    second = UsageAccounting(status=AccountingStatus.UNKNOWN)
    first.raw_usage["x"] = 1
    assert second.raw_usage == {}


async def test_a_retry_after_503_takes_a_second_hold_and_keeps_the_first():
    """Two physical POSTs are two admissions, not one reservation reused.

    The prior gap: the gateway reserved once outside `provider.complete`, while
    tenacity retried *inside* it. A 503-then-200 therefore produced two POSTs but
    a single hold, so the failed submission's possible charge had no reservation.
    """
    statuses = [503, 200]
    posts: list[httpx.Request] = []
    body = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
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
                requires_structured_output=False,
                requires_tools=False,
                max_retries=1,
            )
        },
    )
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("100"))
    request = ModelRequest(
        profile="p",
        prompt="hi",
        max_output_tokens=5,
        budget=budget,
        input_token_upper_bound=100,
    )
    try:
        response = await gateway.complete(request)
    finally:
        await gateway.aclose()

    assert len(posts) == 2
    assert response.accounting_status is AccountingStatus.VERIFIED
    hold = reservation_for_request(request, candidate)
    # The 503 submission's hold is retained (it may have been billed); the 200
    # submission settled its own hold and committed the verified 5 tokens.
    assert budget.reserved_tokens == hold.tokens
    assert budget.spent_tokens == 5
    assert budget.reserved_cost_usd == hold.cost_usd


async def test_actual_usage_above_the_hold_is_committed_and_reported(caplog):
    """A too-low declared bound must surface, not be absorbed by max(0, ...)."""
    candidate = ModelCandidate(
        provider="scripted",
        model="m",
        max_input_tokens=10_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )
    provider = _ScriptedProvider(
        usage={"prompt_tokens": 1000, "completion_tokens": 5, "completion_tokens_details": {}}
    )
    gateway = _gateway(provider, candidate)
    budget = BudgetState(max_tokens=1_000_000, max_cost_usd=Money("100"))
    request = ModelRequest(
        profile="p",
        prompt="hi",
        max_output_tokens=1,
        budget=budget,
        input_token_upper_bound=1,
    )
    with caplog.at_level("WARNING"):
        try:
            response = await gateway.complete(request)
        finally:
            await gateway.aclose()
    assert response.accounting_status is AccountingStatus.VERIFIED
    # The actual is committed in full; the unused hold is released.
    assert budget.spent_tokens == 1005
    assert budget.reserved_tokens == 0
    assert "reservation overshoot" in caplog.text
