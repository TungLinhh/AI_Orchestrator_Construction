"""OpenRouter completion usage includes reasoning, while our buckets add up.

Under the accounting contract, a provider whose usage contradicts itself no
longer costs us the artifact: the content is kept and the usage is quarantined.
See `domain/accounting.py` and `.orchestra/sales-final-10-2026-10-19/architecture-next.json`.
"""

import pytest

from ai_orchestrator.domain.accounting import AccountingStatus
from ai_orchestrator.domain.budget import ModelPricing, Money
from ai_orchestrator.models.gateway import ModelCandidate
from ai_orchestrator.models.providers import _parse_openai_response


@pytest.mark.parametrize("reasoning", [0, 40, 50])
def test_completion_breakdown_matches_provider_total_and_preserves_cost(reasoning):
    raw_usage = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
        "cost": "0.0002",
    }
    response = _parse_openai_response(
        {"choices": [{"message": {"content": "Fixture"}}], "usage": raw_usage},
        ModelCandidate(provider="openrouter", model="fixture"),
        1,
    )
    assert response.accounting_status is AccountingStatus.VERIFIED
    assert response.verified_usage is not None
    assert response.usage.total == raw_usage["total_tokens"]
    assert response.usage.output_tokens == 50 - reasoning
    assert response.usage.reasoning_tokens == reasoning
    assert response.raw_usage == raw_usage
    assert response.cost_usd == Money("0.0002")


def test_missing_cost_estimates_full_completion_once():
    response = _parse_openai_response(
        {
            "choices": [{"message": {"content": "Fixture"}}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "completion_tokens_details": {"reasoning_tokens": 40},
            },
        },
        ModelCandidate(
            provider="openrouter",
            model="fixture",
            pricing=ModelPricing(input_per_mtok=Money("1"), output_per_mtok=Money("2")),
        ),
        1,
    )
    assert response.accounting_status is AccountingStatus.VERIFIED
    assert response.cost_usd == Money("0.0002")


@pytest.mark.parametrize("reasoning", [-1, 51])
def test_inconsistent_usage_is_quarantined_not_clamped_and_artifact_kept(reasoning):
    """The content is a real answer; the numbers contradict. Keep one, hold the other.

    This is the Option-B contract: no rejection of the artifact, no clamping of
    the count, no `verified_usage`, and the raw object preserved verbatim.
    """
    raw_usage = {
        "completion_tokens": 50,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }
    response = _parse_openai_response(
        {
            "choices": [{"message": {"content": "Fixture"}}],
            "usage": raw_usage,
        },
        ModelCandidate(provider="openrouter", model="fixture"),
        1,
    )
    assert response.text == "Fixture"
    assert response.accounting_status is AccountingStatus.QUARANTINED
    assert response.verified_usage is None
    assert response.accounting is not None
    assert response.accounting.holds_reservation is True
    assert response.raw_usage == raw_usage
    # Unknown is not zero: no cost was invented from a contradicting count.
    assert response.accounting.reported_cost_usd is None


def test_absent_usage_is_unknown_not_zero():
    response = _parse_openai_response(
        {"choices": [{"message": {"content": "Fixture"}}]},
        ModelCandidate(provider="openrouter", model="fixture"),
        1,
    )
    assert response.accounting_status is AccountingStatus.UNKNOWN
    assert response.verified_usage is None
    assert response.raw_usage == {}
