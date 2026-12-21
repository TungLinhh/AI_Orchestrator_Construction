"""Durable admission, as a typed contract between the gateway and a ledger.

The in-memory `BudgetState` answers "may this call proceed right now", which is
enough for one process and one execution. It is not enough across a restart:
the process that took a hold can die before it settles, and the next execution
starts with a fresh envelope and re-grants the whole task budget. The fix is not
a second accounting system; it is to make the *existing* `budgets` and
`budget_ledger` rows the authority and to give the gateway a narrow interface to
them.

The three value objects here are deliberately small:

  * `Admission` names one physical submission and the hold taken for it. A retry
    is a new submission with its own admission; reusing an id is how a duplicate
    delivery is recognised rather than charged twice.
  * `SettlementResult` says what actually happened. `overshoot_*` is the signed
    difference between the committed actual and the hold -- not clamped to zero,
    because a reservation basis that was too low is a fact the caller must log.
  * `BudgetSnapshot` is the durable view the console and the runtime hydrate
    from (max, spent, reserved, plus counts), so a resumed execution honours
    what earlier ones already spent and held.

`AdmissionLedger` is a `Protocol`, not a base class, so the pure domain does not
depend on SQLAlchemy and a test can supply a recording double.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Protocol

from ai_orchestrator.domain.accounting import Reservation
from ai_orchestrator.domain.budget import ZERO, Money, TokenUsage
from ai_orchestrator.domain.errors import PreconditionError

__all__ = [
    "Admission",
    "AdmissionLedger",
    "BudgetSnapshot",
    "ConflictingSettlement",
    "LedgerInvariantError",
    "SettlementResult",
    "StaleReservation",
    "SubmissionAlreadyAdmitted",
    "SubmissionClosed",
    "SubmissionConflict",
    "UnknownReservation",
    "bounded_physical_calls",
    "submission_fingerprint",
]


class UnknownReservation(PreconditionError):
    """A settlement named a submission this ledger has no reserve row for.

    Deliberately terminal for the operation and *side-effect free*: an
    out-of-order or stale settlement must never debit or release another call's
    hold. The gateway logs it and keeps going; reconciliation is a human call.
    """

    default_message = "no reservation exists for this submission"


class SubmissionClosed(PreconditionError):
    """The submission already committed or was released; there is no hold.

    Returning the old admission here would be a network permission with no
    reservation behind it. A retry must be a *new* submission with its own hold.
    """

    default_message = "submission is already closed"


class SubmissionAlreadyAdmitted(PreconditionError):
    """An open hold already exists for this submission id.

    The row is a receipt for reconciliation, not a second authorisation to send
    the payload. A retry needs a fresh id and a fresh hold.
    """

    default_message = "submission was already admitted; use a new submission id"


class SubmissionConflict(PreconditionError):
    """The same submission id was reused for a different request or budget."""

    default_message = "submission id was reused for a different request"


class ConflictingSettlement(PreconditionError):
    """A second settlement disagrees with the one already committed.

    The existing commit is authoritative and is left untouched. Silently adding
    a second cost would double-count it; silently ignoring the disagreement
    would hide a real bill. The conflict is surfaced for an operator.
    """

    default_message = "submission already has a different committed settlement"


class LedgerInvariantError(PreconditionError):
    """The budget counters disagree with the ledger's open holds.

    Refusing is deliberate. ``GREATEST(0, ...)`` would turn a double debit or a
    lost hold into a plausible zero, which is exactly the failure this ledger
    exists to make visible.
    """

    default_message = "budget counters disagree with the ledger's open holds"


def bounded_physical_calls(raw: Any, configured: int) -> int:
    """The only authoritative per-task physical-call ceiling.

    A client may ask for a smaller ceiling, but never for a larger one and never
    for "no cap". Null, booleans, strings, zero and negatives fall back to the
    operator's configured ceiling; a plausible positive integer is clamped to
    it. This is deliberately a domain function so the API, the executor and the
    tests all apply the same rule rather than three slightly different ones.
    """
    ceiling = max(1, int(configured))
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return ceiling
    return min(raw, ceiling)


def submission_fingerprint(
    *,
    candidate: Any,
    request: Any,
    task_id: str,
    execution_id: str | None,
) -> str:
    """A stable hash of the submission's meaning, not just its id.

    The id alone is not evidence that two requests are the same. The fingerprint
    covers the model/provider, the payload the adapter will send, the declared
    reservation bounds and the task/execution scope, so a reused id with a
    changed request is detected instead of being charged against the old hold.
    """
    key = getattr(candidate, "key", None)
    model_key = key() if callable(key) else str(getattr(candidate, "model", candidate))
    to_payload = getattr(request, "to_provider_payload", None)
    try:
        wire_payload = to_payload(candidate) if callable(to_payload) else None
    except TypeError, ValueError:
        wire_payload = None
    # Prefer the exact wire payload: profile-level flags, tool choice, reasoning
    # and schema all change what is sent, and a fingerprint that ignored one of
    # them would call two different submissions "the same".
    payload = {
        "task_id": task_id,
        "execution_id": execution_id,
        "model": model_key,
        "declared_input_upper_bound": getattr(request, "input_token_upper_bound", None),
        "declared_output_budget": getattr(request, "max_output_tokens", None),
        "wire": wire_payload
        if wire_payload is not None
        else {
            "profile": getattr(request, "profile", None),
            "prompt": getattr(request, "prompt", None),
            "system": getattr(request, "system_instructions", None),
            "messages": getattr(request, "messages", None),
            "input_upper_bound": getattr(request, "input_token_upper_bound", None),
            "max_output_tokens": getattr(request, "max_output_tokens", None),
        },
    }
    encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Admission:
    """One physical model submission and the hold taken before its POST."""

    submission_id: str
    reservation: Reservation
    #: Content/scope identity. A duplicate id is only the same submission when
    #: this matches the persisted reserve row.
    fingerprint: str = ""


@dataclass(frozen=True, slots=True)
class SettlementResult:
    """What a settlement committed.

    ``overshoot_tokens``/``overshoot_cost_usd`` are ``actual - reserved`` and
    may be negative when the hold was conservative. That sign is useful: it says
    how much of the hold came back. They are never clamped with ``max(0, ...)``.
    """

    committed_tokens: int
    committed_cost_usd: Money
    overshoot_tokens: int
    overshoot_cost_usd: Money
    idempotent: bool
    #: A verified actual arrived after its hold had already been released. The
    #: cost is committed in full without consuming another submission's hold.
    late_after_release: bool = False


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    """The durable budget row plus the state of its holds.

    Counts are derived per *submission*, not by subtracting event totals. A
    submission can legitimately have both a release and a late commit (a
    correction), and ``reserve - commit - release`` would count that hold twice.
    """

    max_tokens: int
    max_cost_usd: Money
    spent_tokens: int
    spent_cost_usd: Money
    reserved_tokens: int
    reserved_cost_usd: Money
    held_count: int = 0
    committed_count: int = 0
    released_count: int = 0
    unknown_count: int = 0
    overshoot_count: int = 0
    overshoot_tokens: int = 0
    overshoot_cost_usd: Money = ZERO
    #: A retained hold still open vs one whose submission later committed or
    #: was released. Only the first needs an operator's attention now.
    retained_open_count: int = 0
    retained_resolved_count: int = 0
    #: Commits that arrived after a release. Their whole actual had no hold.
    late_settlement_count: int = 0
    #: What the open reserve rows say, for the counter invariant.
    expected_reserved_tokens: int = 0
    expected_reserved_cost_usd: Money = ZERO
    counter_mismatch: bool = False
    invariant_issues: tuple[str, ...] = ()

    @property
    def available_tokens(self) -> int:
        return max(0, self.max_tokens - self.spent_tokens - self.reserved_tokens)

    @property
    def available_cost_usd(self) -> Money:
        return max(Money("0"), self.max_cost_usd - self.spent_cost_usd - self.reserved_cost_usd)

    @property
    def counters_match_holds(self) -> bool:
        return not self.counter_mismatch and self.reserved_tokens >= 0


@dataclass(frozen=True, slots=True)
class StaleReservation:
    """A reserve row with no commit or release, older than a threshold.

    Includes a hold that was explicitly ``retain``ed: "we know this usage is
    unknown, keep the money" is a decision that still needs a later audited
    resolution, so reconciliation must be able to see it. ``retained`` says the
    triage already happened; releasing is still a separate, audited call.
    """

    submission_id: str
    budget_id: str
    task_id: str | None
    execution_id: str | None
    tokens: int
    cost_usd: Money
    model_used: str | None
    created_at: Any
    retained: bool = False


class AdmissionLedger(Protocol):
    """The operations the gateway needs, stated without a storage dependency."""

    async def admit(
        self, *, candidate: Any, request: Any, submission_id: str | None = None
    ) -> Admission:
        """Take a durable hold for one *new* physical submission, before its POST."""
        ...

    async def settle(
        self,
        *,
        admission: Admission,
        usage: TokenUsage | None,
        cost: Money,
        accounting_status: str,
    ) -> SettlementResult:
        """Commit verified actual usage against *this* submission's hold."""
        ...

    async def retain(self, *, admission: Admission, reason: str) -> None:
        """Keep the hold and record why (quarantined/unknown/refused call)."""
        ...

    async def snapshot(self) -> BudgetSnapshot:
        """The durable max/spent/reserved view plus per-submission hold counts."""
        ...
