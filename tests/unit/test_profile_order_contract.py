"""The effective primary order is a structure, not one tenant's literal sequence.

`scripts/verify_page.mjs` reads `/api/v1/model-profiles`, which returns the
*effective* catalogue: `default_profiles()` overlaid by the tenant's persisted
`model_profiles` rows. The builtin campaign order is DOTS -> NVIDIA, but an
explicit tenant row legitimately wins (NVIDIA -> DOTS is pinned as valid in
`test_catalogue_order.py::TestPersistedExplicitOrderWins`). The page gate used to
demand `indexOf(NEMOTRON) === 1` on the effective order, so a tenant that
persisted the other permutation failed a check about a campaign it never ran.

This module pins the two contracts separately:

* `effective_primary_order_problem` mirrors the predicate in `verify_page.mjs`
  and is applied to the *effective* order. Either operator permutation passes:
  both `DOTS -> NVIDIA` and `NVIDIA -> DOTS` keep Nemotron in the top pair.
* `builtin_campaign_order_problem` applies only to `default_profiles()`, where
  the campaign contract actually holds (DOTS first, NVIDIA immediate fallback,
  scripted last). This is the only place where "Nemotron must not be first" is a
  rule, because a builtin profile that led with Nemotron would repeat the bad
  primary that the DOTS-first reorder fixed.

The predicates live here, next to the cases that define them, rather than in
`application/model_profiles.py`: no production code branches on the order, and
the JS verifier must mirror the rule anyway, so an exported Python helper would
be a third copy with no caller. The verifier-side regression test at the bottom
keeps the mirror honest.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_orchestrator.models.profiles import default_profiles

pytestmark = pytest.mark.unit

DOTS = "dots-studio/dots-3-note-preview:free"
NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b:free"
OTHER = "google/gemma-4-31b-it:free"
SCRIPTED = "scripted-1"

VERIFIER = Path(__file__).resolve().parents[2] / "scripts" / "verify_page.mjs"


def effective_primary_order_problem(models: list[str]) -> str | None:
    """Mirror of `effectiveOrderProblem` in `scripts/verify_page.mjs`.

    Contract for the effective (tenant-overlaid) primary profile:

    * at least two distinct candidates -- a duplicate-only or single-model list
      cannot fall back;
    * the first candidate is the operator's choice, never the scripted fake;
    * if Nemotron is configured it is in the top pair, next to a different real
      candidate, and appears exactly once. That rejects a candidate inserted
      ahead of it, Nemotron paired only with the scripted fake, and duplicates,
      while accepting either permutation of the operator pair.
    """
    if len(set(models)) < 2:
        return "needs at least two distinct candidates"
    if not models or models[0] == SCRIPTED:
        return "starts with the scripted fake, not an operator choice"
    if NEMOTRON not in models:
        return None  # A valid operator order that does not use Nemotron.
    if models.count(NEMOTRON) > 1:
        return "Nemotron appears more than once"
    at = models.index(NEMOTRON)
    if at > 1:
        return "Nemotron is buried below other fallbacks"
    partner = models[1] if at == 0 else models[0]
    if not partner or partner in (NEMOTRON, SCRIPTED):
        return "Nemotron is not paired with a different real candidate"
    return None


def builtin_campaign_order_problem(models: list[str]) -> str | None:
    """The builtin campaign contract: DOTS -> NVIDIA -> scripted tail.

    Applies only to `default_profiles()`. A persisted tenant row may reverse the
    pair; that is an explicit operator choice and is not this contract.
    """
    if len(models) < 2:
        return "campaign profile needs a primary and a fallback"
    if models[0] == NEMOTRON:
        return "Nemotron must not lead the builtin campaign profile"
    if models[0] != DOTS:
        return f"campaign profile must lead with DOTS, not {models[0]}"
    if models[1] != NEMOTRON:
        return f"campaign profile must fall back to Nemotron, not {models[1]}"
    return None


class TestEffectiveOperatorOrder:
    """`/api/v1/model-profiles` returns the effective order, so both win."""

    def test_dots_then_nemotron_is_valid(self) -> None:
        assert effective_primary_order_problem([DOTS, NEMOTRON, SCRIPTED]) is None

    def test_nemotron_then_dots_is_also_valid(self) -> None:
        """A tenant may persist this order (pinned as valid in
        `test_catalogue_order.py::TestPersistedExplicitOrderWins`); it is an
        operator choice, not a page defect. The old
        `indexOf(NEMOTRON) === 1` assertion failed it."""
        assert effective_primary_order_problem([NEMOTRON, DOTS, SCRIPTED]) is None

    def test_a_profile_without_nemotron_is_valid_when_the_order_is_real(self) -> None:
        assert effective_primary_order_problem([DOTS, OTHER]) is None

    @pytest.mark.parametrize(
        ("models", "reason"),
        [
            pytest.param(
                [NEMOTRON, SCRIPTED],
                "not paired with a different real candidate",
                id="nemotron-first-only-scripted-partner",
            ),
            pytest.param(
                [NEMOTRON],
                "distinct candidates",
                id="nemotron-alone",
            ),
            pytest.param(
                [DOTS, OTHER, NEMOTRON],
                "buried",
                id="nemotron-below-another-fallback",
            ),
            pytest.param(
                [DOTS, DOTS],
                "distinct candidates",
                id="duplicate-only",
            ),
            pytest.param(
                [DOTS, NEMOTRON, NEMOTRON],
                "more than once",
                id="duplicate-nemotron",
            ),
            pytest.param(
                [SCRIPTED, DOTS],
                "scripted fake",
                id="scripted-primary",
            ),
            pytest.param(
                [SCRIPTED, NEMOTRON],
                "scripted fake",
                id="scripted-primary-with-nemotron-fallback",
            ),
        ],
    )
    def test_invalid_effective_orders_are_rejected(self, models: list[str], reason: str) -> None:
        problem = effective_primary_order_problem(models)
        assert problem is not None, f"{models} should be rejected"
        assert reason in problem


class TestBuiltinCampaignOrder:
    """Where the campaign contract applies, DOTS -> NVIDIA is still exact."""

    def test_builtin_primary_is_dots_then_nemotron(self) -> None:
        models = [c.model for c in default_profiles()["primary"].candidates]
        assert builtin_campaign_order_problem(models) is None, models
        assert models[0] == DOTS
        assert models[1] == NEMOTRON

    @pytest.mark.parametrize("profile", ["primary", "reasoning"])
    def test_campaign_profiles_keep_dots_first(self, profile: str) -> None:
        models = [c.model for c in default_profiles()[profile].candidates]
        assert models[:2] == [DOTS, NEMOTRON], f"{profile}: {models}"

    def test_the_builtin_contract_rejects_nemotron_first(self) -> None:
        """Nemotron leading the *builtin* profile is the defect the reorder fixed.
        This is scope-distinct from the effective order, where a tenant may
        legitimately choose it first."""
        assert builtin_campaign_order_problem([NEMOTRON, DOTS]) is not None
        assert builtin_campaign_order_problem([DOTS, OTHER]) is not None


class TestVerifierMirrorsTheStructuralContract:
    def test_the_page_gate_no_longer_pins_one_effective_sequence(self) -> None:
        source = VERIFIER.read_text(encoding="utf-8")
        assert "indexOf(NEMOTRON) === 1" not in source, (
            "the page verifier must not demand DOTS -> NVIDIA from the effective "
            "tenant profile; a tenant may persist NVIDIA -> DOTS"
        )
        assert "effectiveOrderProblem" in source
