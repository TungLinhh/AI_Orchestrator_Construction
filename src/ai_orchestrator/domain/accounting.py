"""Usage accounting, kept apart from artifact quality.

A provider's reply carries two independent facts, and conflating them produced
the failure this module exists to prevent (see `.orchestra/*/architecture-next.json`
and `docs/FAILED_APPROACHES.md`):

  1. **What the provider charged us.** Reported in `usage`. Real providers
     contradict themselves: `dots-studio/dots-3-note-preview:free` returned
     `reasoning_tokens > completion_tokens`, and nemotron returned HTTP 200 with
     no `usage` at all. The old parser *rejected the whole response* on the first
     shape, so a valid artifact was thrown away because a number was wrong.
  2. **Whether the artifact is any good.** Schema, citations, SOP rules,
     refusals — a separate judgement owned by the validators, and it does not
     depend on whether the provider's token count adds up.

So this module classifies usage into three honest states and *never* invents a
figure it does not have:

  * ``VERIFIED``   — self-consistent; ``verified_usage`` is present.
  * ``QUARANTINED`` — the provider answered, but its usage contradicts itself
    (or is present-but-unreadable). ``verified_usage`` is **absent**; the raw
    object is preserved so an auditor can see exactly what was claimed.
  * ``UNKNOWN``    — there is no usage object at all.

``0`` is never used to stand in for "we do not know". ``verified_usage is None``
is the one honest way to say it.

Budget reservation is also here, because a reservation is a *pre-call* decision
and must be grounded. `reservation_for_request` reserves the caller's declared
input upper bound, or otherwise the UTF-8 byte length of the serialized
OpenAI-compatible payload (system, history, prompt, tools and response schema
included), capped by the candidate's context window, plus the requested
completion. It deliberately does **not** use `len(text) // 4`, which is an
estimate, not an upper bound, and calling an estimate a bound is how a budget is
silently exceeded.

The byte bound is conservative, not a theorem. A byte-level tokenizer cannot
emit more tokens than bytes for text, but provider additions (routing metadata,
hidden system prompts, multimodal tokenization) are not in our payload and can
raise the true count; verified settlement records any overshoot rather than
hiding it. A declared bound is trusted as the caller's contract; a bool,
non-integer, zero or negative value is rejected instead of silently replaced,
and a caller that under-declares is exposed by the overshoot. The completion
budget covers reasoning, so its cost is reserved at the higher of the output and
reasoning rates.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import InvalidOperation
from enum import StrEnum
from typing import Any

from ai_orchestrator.domain.budget import Money, TokenUsage
from ai_orchestrator.domain.errors import ValidationError

__all__ = [
    "OPENAI_COMPATIBLE",
    "AccountingPolicy",
    "AccountingStatus",
    "Reservation",
    "UsageAccounting",
    "UsageContract",
    "classify_usage",
    "reservation_for_request",
]

#: Keys that carry a token *count*. An object holding none of them is not a
#: usage report, whatever else it holds: a lone ``cost`` states what was charged,
#: not how much was used, so it must not be read as a verified zero-token call.
_COUNT_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "prompt_tokens_details",
    "completion_tokens_details",
)


@dataclass(frozen=True, slots=True)
class UsageContract:
    """How one provider's usage object is to be read.

    The OpenAI-compatible shape (OpenAI, OpenRouter, Nvidia, DOTS) reports
    ``completion_tokens`` *including* ``reasoning_tokens``; our token buckets are
    additive, so the reasoning count is subtracted out once. A native adapter
    that reports reasoning separately sets ``reasoning_included_in_completion``
    to ``False``. Stating the assumption per provider keeps one provider's
    arithmetic off another provider's numbers.

    ``core_count_keys`` are the counts the provider must *measure* for the report
    to be a complete measurement. An absent core count is "not measured", never a
    verified zero; an explicit ``null`` in a core slot is malformed metadata.
    Optional details (cached/reasoning) may be absent and default to zero.
    """

    name: str
    reasoning_included_in_completion: bool = True
    core_count_keys: tuple[str, ...] = ("prompt_tokens", "completion_tokens")


#: The dialect every adapter in this codebase speaks. Named so the assumption is
#: visible at the call site instead of buried in the classifier.
OPENAI_COMPATIBLE = UsageContract(name="openai_compatible")


class AccountingStatus(StrEnum):
    """How much the provider's usage object can be trusted."""

    VERIFIED = "verified"
    QUARANTINED = "quarantined"
    UNKNOWN = "unknown"


def _as_nonneg_int(value: Any) -> int | None:
    """A non-negative integer, or None.

    ``None`` means "present but unreadable"; a value that is absent is handled
    by the caller and becomes 0, because a provider that omits
    ``prompt_tokens`` is not lying, it is just not saying.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer():
        return int(value) if value >= 0 else None
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except TypeError, ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def _as_cost(value: Any) -> Money | None:
    """A non-negative, finite USD amount, or None.

    ``None`` covers every unreadable shape; the caller decides whether
    "unreadable" is a contradiction (a malformed cost field) or merely noise (a
    negative cost, which cannot be a real charge).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        money = Money(str(value))
    except InvalidOperation, ValueError:
        return None
    # A NaN/Infinity must never reach a comparison: `Decimal("NaN") >= 0`
    # raises `InvalidOperation`, which is how a provider's malformed cost
    # crashed the whole classification instead of producing a verdict.
    if not money.is_finite() or money < 0:
        return None
    return money


@dataclass(frozen=True, slots=True)
class UsageAccounting:
    """The verified verdict on one provider reply's usage.

    Immutable, so it can travel with a `ModelResponse` and be persisted without
    anyone downstream "fixing" the numbers. ``raw_usage`` is the provider object
    verbatim; it is never rewritten into a valid-looking shape.
    """

    status: AccountingStatus
    #: The provider object verbatim — a dict when the provider sent one, but
    #: possibly a list/string/scalar when it sent malformed metadata. It is
    #: preserved as-is so an auditor sees exactly what was claimed, never
    #: rewritten into a valid-looking shape.
    raw_usage: Any = field(default_factory=dict)
    verified_usage: TokenUsage | None = None
    #: The provider's own `cost` field, when it supplied a parseable non-negative
    #: one. ``None`` means the cost is unknown — it does **not** mean 0.
    reported_cost_usd: Money | None = None
    diagnostics: tuple[str, ...] = ()

    @property
    def is_verified(self) -> bool:
        return self.status is AccountingStatus.VERIFIED

    @property
    def holds_reservation(self) -> bool:
        """Whether an outstanding reservation must be retained, not auto-released.

        Anything that is not verified keeps its reservation: a quarantined or
        unknown call may have been billed, and releasing the hold would let the
        platform spend money it cannot account for.
        """
        return self.status is not AccountingStatus.VERIFIED

    def billable_usage(self) -> TokenUsage | None:
        """Usage that may be committed to the ledger, or None when not verified."""
        return self.verified_usage if self.is_verified else None


_UNKNOWN = UsageAccounting(
    status=AccountingStatus.UNKNOWN,
    diagnostics=("provider returned no usage object",),
)


def _detail_object(raw_usage: dict[str, Any], key: str, diagnostics: list[str]) -> dict[str, Any]:
    """Read a ``*_tokens_details`` field, quarantining a malformed one.

    Absent and explicit ``null`` both mean "the provider is not saying", which is
    allowed. Any other non-object value is malformed metadata the provider *did*
    send: it is diagnosed rather than silently dropped, so a later change in its
    shape surfaces instead of quietly reading as no details.
    """
    if key not in raw_usage:
        return {}
    value = raw_usage[key]
    if value is None:
        return {}
    if not isinstance(value, dict):
        diagnostics.append(f"{key} is present but not an object: {type(value).__name__}")
        return {}
    return value


def _cost_field(raw_usage: dict[str, Any], diagnostics: list[str]) -> Money | None:
    """The provider's own cost, or None. Malformed costs are diagnosed.

    A negative cost is treated as noise (the token counts are still trusted, per
    the pre-existing contract); an unreadable or non-finite one is a
    contradiction and quarantines.
    """
    if "cost" not in raw_usage:
        return None
    value = raw_usage["cost"]
    parsed = _as_cost(value)
    if (
        parsed is None
        and value is not None
        and not isinstance(value, bool)
        and not _is_negative_number(value)
    ):
        diagnostics.append(f"cost is not a finite non-negative amount: {value!r}")
    return parsed


def _is_negative_number(value: Any) -> bool:
    try:
        number = Money(str(value))
    except InvalidOperation, ValueError:
        return False
    return number.is_finite() and number < 0


def classify_usage(
    raw_usage: Any, *, contract: UsageContract = OPENAI_COMPATIBLE
) -> UsageAccounting:
    """Classify a provider `usage` object into a trustworthy verdict.

    Five shapes are distinguished, because collapsing them is how a missing
    count became a verified zero:

    * **missing** — no usage object (``None``) or an empty one → UNKNOWN.
    * **count-less** — an object with no token-count key at all (e.g. only a
      ``cost``) → UNKNOWN; a cost states what was charged, not how much was used.
    * **malformed** — a non-object, or a count/detail field of the wrong type →
      QUARANTINED, with the raw value preserved verbatim.
    * **contradictory** — counts that disagree (``total != prompt + completion``,
      ``cached > prompt``, ``reasoning > completion``) → QUARANTINED.
    * **verified** — self-consistent; ``verified_usage`` is present.

    The rule is conservative in one direction only: an object that adds up is
    trusted (with the provider's own ``cost`` preferred over our arithmetic), and
    an object that does not is quarantined — never clamped, never repaired into
    something that passes.
    """
    if raw_usage is None:
        return _UNKNOWN
    if not isinstance(raw_usage, dict):
        # Present but unreadable: keep it, do not report "no usage object".
        return UsageAccounting(
            status=AccountingStatus.QUARANTINED,
            raw_usage=raw_usage,
            diagnostics=(f"usage object is not an object but {type(raw_usage).__name__}",),
        )
    if not raw_usage:
        return _UNKNOWN
    if not any(key in raw_usage for key in _COUNT_KEYS):
        return UsageAccounting(
            status=AccountingStatus.UNKNOWN,
            raw_usage=dict(raw_usage),
            reported_cost_usd=_as_cost(raw_usage.get("cost")),
            diagnostics=("usage object carries no token counts",),
        )

    diagnostics: list[str] = []
    # A core count the provider did not send is *not measured*; a core count it
    # sent as null is malformed metadata. Neither may become a verified zero.
    # Optional details are read further down and may be absent.
    incomplete: list[str] = []
    for key in contract.core_count_keys:
        if key not in raw_usage:
            incomplete.append(f"{key} is missing; the usage report is incomplete")
        elif raw_usage[key] is None:
            diagnostics.append(f"{key} is explicitly null")
    if incomplete:
        # At least one core count key was present (the all-absent / cost-only
        # shape returned UNKNOWN above), so the provider *claimed* a report but
        # left a core measurement out. That is an incomplete report, not a
        # measurement of zero: quarantine it and keep the raw object.
        return UsageAccounting(
            status=AccountingStatus.QUARANTINED,
            raw_usage=dict(raw_usage),
            reported_cost_usd=_as_cost(raw_usage.get("cost")),
            diagnostics=tuple(incomplete),
        )

    details = _detail_object(raw_usage, "completion_tokens_details", diagnostics)
    prompt_details = _detail_object(raw_usage, "prompt_tokens_details", diagnostics)

    # Absent is not the same as unreadable: a missing field defaults to 0, a
    # present-but-invalid one quarantines.
    completion_raw = raw_usage.get("completion_tokens")
    reasoning_raw = details.get("reasoning_tokens")
    input_raw = raw_usage.get("prompt_tokens")
    cached_raw = prompt_details.get("cached_tokens")

    completion = _as_nonneg_int(completion_raw) if completion_raw is not None else 0
    reasoning = _as_nonneg_int(reasoning_raw) if reasoning_raw is not None else 0
    input_tokens = _as_nonneg_int(input_raw) if input_raw is not None else 0
    cached = _as_nonneg_int(cached_raw) if cached_raw is not None else 0

    if completion is None:
        diagnostics.append(f"completion_tokens is not a non-negative integer: {completion_raw!r}")
    if reasoning is None:
        diagnostics.append(f"reasoning_tokens is not a non-negative integer: {reasoning_raw!r}")
    if input_tokens is None:
        diagnostics.append(f"prompt_tokens is not a non-negative integer: {input_raw!r}")
    if cached is None:
        diagnostics.append(f"cached_tokens is not a non-negative integer: {cached_raw!r}")

    reported_cost = _cost_field(raw_usage, diagnostics)

    if completion is not None and reasoning is not None and input_tokens is not None:
        total_raw = raw_usage.get("total_tokens")
        if total_raw is not None:
            total = _as_nonneg_int(total_raw)
            if total is None:
                diagnostics.append(f"total_tokens is not a non-negative integer: {total_raw!r}")
            elif total != input_tokens + completion:
                diagnostics.append(
                    f"total_tokens {total} != prompt_tokens + completion_tokens "
                    f"({input_tokens} + {completion})"
                )
        if cached is not None and cached > input_tokens:
            diagnostics.append(f"cached_tokens {cached} exceeds prompt_tokens {input_tokens}")
        if contract.reasoning_included_in_completion and reasoning > completion:
            diagnostics.append(
                "reasoning_tokens exceeds completion_tokens "
                f"({reasoning} > {completion}); the provider's counts contradict"
            )

    if diagnostics:
        return UsageAccounting(
            status=AccountingStatus.QUARANTINED,
            raw_usage=dict(raw_usage),
            reported_cost_usd=reported_cost,
            diagnostics=tuple(diagnostics),
        )

    assert completion is not None and reasoning is not None
    assert input_tokens is not None and cached is not None
    # The OpenAI-compatible completion count includes reasoning; our buckets are
    # additive, so count the non-reasoning remainder once.
    output_tokens = (
        completion - reasoning if contract.reasoning_included_in_completion else completion
    )
    verified = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning,
        cache_read_tokens=cached,
    )
    return UsageAccounting(
        status=AccountingStatus.VERIFIED,
        raw_usage=dict(raw_usage),
        verified_usage=verified,
        reported_cost_usd=reported_cost,
    )


@dataclass(frozen=True, slots=True)
class Reservation:
    """A conservative, pre-call hold. Not a measurement — a ceiling."""

    tokens: int
    cost_usd: Money
    input_upper_bound: int
    output_upper_bound: int
    basis: str


def _payload_token_upper_bound(request: Any, candidate: Any) -> int | None:
    """A true upper bound on the input tokens of the request actually sent.

    The serialized payload is counted in UTF-8 bytes. For text under a
    byte-level tokenizer, no more tokens can be emitted than there are bytes, so
    this covers system messages, conversation history, the prompt, tool schemas
    and the response schema at once. It is deliberately *not* ``len(text) // 4``:
    that is an estimate that can fall below the truth. Images/audio are counted
    by their serialized URL or base64 size, which is not a token bound; a
    provider that bills modality tokens differently can exceed this figure, and
    settlement records that overshoot.
    """
    to_payload = getattr(request, "to_provider_payload", None)
    if not callable(to_payload):
        return None
    try:
        payload = to_payload(candidate)
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    except TypeError, ValueError:
        return None
    return len(serialized.encode("utf-8"))


def reservation_for_request(request: Any, candidate: Any) -> Reservation:
    """The tokens and cost to hold before a physical submission.

    ``request`` and ``candidate`` are duck-typed (a `ModelRequest` and a
    `ModelCandidate`) so this stays a pure domain function with no import cycle.

    Basis, in order of preference:

    1. the caller's declared ``input_token_upper_bound``, when it is a real upper
       bound for the call;
    2. otherwise the byte length of the actual serialized payload, capped by the
       candidate's ``max_input_tokens``.

    It never reserves the model's whole context window for a small task just
    because no bound was declared: a 512k-token model would otherwise block every
    32k task. The window is only the ceiling, not the basis.

    The output side is the request's ``max_output_tokens``, which is what the
    provider was told it may generate.
    """
    declared = getattr(request, "input_token_upper_bound", None)
    if declared is not None:
        # An explicit bound is the caller's contract. A bool is an int in Python
        # and a negative/zero/non-integer bound is not a bound at all; silently
        # falling back would let a malformed caller under-reserve without ever
        # learning it. Reject at this boundary instead.
        if isinstance(declared, bool) or not isinstance(declared, int) or declared <= 0:
            raise ValidationError(
                "input_token_upper_bound must be a positive integer when declared",
                details={"field": "input_token_upper_bound", "value": repr(declared)},
            )
        input_bound = declared
        basis = "caller-declared input token upper bound"
    else:
        window = int(getattr(candidate, "max_input_tokens", 0) or 0)
        payload_bound = _payload_token_upper_bound(request, candidate)
        if payload_bound is not None and payload_bound > 0:
            input_bound = min(payload_bound, window) if window > 0 else payload_bound
            basis = "serialized request payload (byte upper bound), capped by the model window"
        else:
            input_bound = window
            basis = "candidate context window (payload unavailable)"
    output_raw = getattr(request, "max_output_tokens", 0)
    if isinstance(output_raw, bool) or not isinstance(output_raw, int) or output_raw < 0:
        raise ValidationError(
            "max_output_tokens must be a non-negative integer",
            details={"field": "max_output_tokens", "value": repr(output_raw)},
        )
    output_bound = output_raw
    return Reservation(
        tokens=input_bound + output_bound,
        # The completion budget includes reasoning even when the provider reports
        # it in a separate count, so price the whole budget at the dearer of the
        # two rates rather than assuming reasoning is free.
        cost_usd=candidate.pricing.cost_ceiling(
            input_tokens=input_bound, output_tokens=output_bound
        ),
        input_upper_bound=input_bound,
        output_upper_bound=output_bound,
        basis=basis,
    )


@dataclass(frozen=True, slots=True)
class AccountingPolicy:
    """What an accounting state permits, stated explicitly rather than implied.

    Artifact quality and accounting integrity are independent axes. A
    quarantined usage does **not** make a valid artifact invalid; it only means
    the *cost* is not settled. So displaying and approving a valid artifact are
    always allowed, and the hold is visible. What the hold changes is spending:
    a retained reservation reduces what the next automatic call may commit, and
    the budget does not settle itself.
    """

    status: AccountingStatus
    #: The artifact may be shown, with the accounting hold marked.
    allow_display: bool
    #: A human may review/approve the artifact. Accounting never blocks a person.
    allow_approval: bool
    #: The business stage may be marked complete. Accounting never blocks the work.
    allow_business_stage_completion: bool
    #: Whether the reservation releases itself without an audited settlement.
    settles_automatically: bool

    @classmethod
    def for_status(cls, status: AccountingStatus) -> AccountingPolicy:
        return cls(
            status=status,
            allow_display=True,
            allow_approval=True,
            allow_business_stage_completion=True,
            # Only a verified call may settle without a human/audit decision.
            # Everything else keeps its reservation until an explicit settlement.
            settles_automatically=status is AccountingStatus.VERIFIED,
        )
