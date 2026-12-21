"""The durable `AdmissionLedger` over the existing budget tables.

`budgets` holds one ceiling per task lifetime (``scope_type='task'``,
``scope_id=<task_id>``, ``period='lifetime'``). `budget_ledger` holds the
append-only story of that ceiling: a ``reserve`` row before every physical model
submission, a ``commit`` row when its usage is verified, a ``retain`` row when
the provider's usage cannot be trusted, and -- only with an actor -- a
``release`` row for an audited reconciliation. Nothing here is a second
accounting system: these are the tables the schema already had, and this module
is the writer they were missing.

**Why a dedicated session per operation.** The task's main session is not
committed mid-run, by design: a crash must roll the task's work back rather than
publish half of it. A hold, though, must survive exactly that crash. So every
mutation here opens a short session from the live session's engine (same pool,
same transaction settings), binds the tenant through the normal `_set_tenant`
path inside `session.begin()`, commits, and returns. The commit happens *before*
`admit` returns, which is what makes it durable before the network POST.

**Atomicity.** `admit` takes ``SELECT ... FOR UPDATE`` on the budget row, so two
concurrent submissions cannot both read the same "available" figure. The
partial unique index on ``(organization_id, submission_id, entry_type)`` is the
backstop: the same physical submission can never be reserved twice, even if a
caller retries after losing the response.

**Unknown reservations.** `settle` looks for the reserve row belonging to the
*submission it was told about*. If it is absent, it raises `UnknownReservation`
without touching the budget -- a stale or out-of-order settlement cannot eat
another call's hold. `retain` likewise requires the hold. Release is explicit,
audited, and idempotent.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ai_orchestrator.domain.accounting import reservation_for_request
from ai_orchestrator.domain.admission import (
    Admission,
    BudgetSnapshot,
    ConflictingSettlement,
    LedgerInvariantError,
    SettlementResult,
    StaleReservation,
    SubmissionAlreadyAdmitted,
    SubmissionClosed,
    SubmissionConflict,
    UnknownReservation,
    submission_fingerprint,
)
from ai_orchestrator.domain.budget import ZERO, Money, TokenUsage
from ai_orchestrator.domain.errors import BudgetExceeded, PreconditionError
from ai_orchestrator.domain.ids import new_ulid
from ai_orchestrator.persistence.session import _set_tenant

__all__ = ["BudgetAdmissionLedger"]

#: The budgets row a task's whole life draws on. A retry or a resume must find
#: this same row; inserting a new one would silently re-grant the ceiling.
SCOPE_TYPE = "task"
PERIOD = "lifetime"


def _id(prefix: str) -> str:
    return f"{prefix}_{new_ulid()}"


def _money(value: Any) -> Money:
    return Money(str(value))


class BudgetAdmissionLedger:
    """`AdmissionLedger` backed by `budgets` / `budget_ledger`."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        organization_id: str,
        task_id: str,
        execution_id: str | None = None,
        actor_id: str | None = None,
        max_physical_calls: int | None = None,
        campaign_id: str | None = None,
        max_campaign_calls: int | None = None,
    ) -> None:
        self._bind: Any = session.bind if session.bind is not None else session.get_bind()
        self._session_factory = async_sessionmaker(cast(Any, self._bind), expire_on_commit=False)
        self._organization_id = organization_id
        self._task_id = task_id
        self._execution_id = execution_id
        self._actor_id = actor_id
        self._budget_id: str | None = None
        self._max_physical_calls = (
            max(0, int(max_physical_calls)) if max_physical_calls is not None else None
        )
        campaign = (campaign_id or "").strip() or None
        if campaign is None:
            self._campaign_id = None
            self._max_campaign_calls = None
        else:
            if max_campaign_calls is None or int(max_campaign_calls) < 1:
                raise PreconditionError(
                    "a campaign needs a positive physical-call ceiling; refusing "
                    "to admit into a campaign with no bound"
                )
            self._campaign_id = campaign
            self._max_campaign_calls = int(max_campaign_calls)

    # ------------------------------------------------------------ sessions --
    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        """A short tenant-bound transaction that is committed on exit."""
        async with self._session_factory() as session, session.begin():
            await _set_tenant(session, self._organization_id, self._actor_id)
            yield session

    @asynccontextmanager
    async def _release_transaction(
        self, transaction_session: AsyncSession | None
    ) -> AsyncIterator[AsyncSession]:
        """Join an operator transaction so release, audit and receipt commit together.

        Admission and settlement still use independently durable transactions.
        The supplied session is an internal, tenant-bound caller transaction;
        its owner must commit or roll it back together with the operator audit.
        """
        if transaction_session is not None:
            yield transaction_session
        else:
            async with self._transaction() as session:
                yield session

    # ------------------------------------------------------------- budgets --
    async def ensure_budget(self, *, max_tokens: int, max_cost_usd: Money) -> BudgetSnapshot:
        """Create the task's lifetime budget if absent; never re-grant it.

        The insert is an idempotent upsert on the schema's
        ``uq_budgets_scope_period`` constraint. On a retry or a resume the
        existing row wins and the new limits are ignored -- a task's ceiling is
        the one it was first provisioned with, not whatever the caller happens
        to pass now.
        """
        async with self._transaction() as session:
            await session.execute(
                text(
                    "INSERT INTO budgets"
                    " (id, organization_id, scope_type, scope_id, period, max_tokens,"
                    "  max_cost_usd)"
                    " VALUES (:id, :org, :scope_type, :scope_id, :period, :max_tokens,"
                    "  :max_cost_usd)"
                    " ON CONFLICT ON CONSTRAINT uq_budgets_scope_period DO NOTHING"
                ),
                {
                    "id": _id("bgt"),
                    "org": self._organization_id,
                    "scope_type": SCOPE_TYPE,
                    "scope_id": self._task_id,
                    "period": PERIOD,
                    "max_tokens": max(0, int(max_tokens)),
                    "max_cost_usd": _money(max_cost_usd),
                },
            )
            row = await self._lock_budget(session)
            snapshot = await self._snapshot(session, row)
        self._budget_id = str(row["id"])
        return snapshot

    async def _lock_budget(self, session: AsyncSession) -> Any:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT id, max_tokens, max_cost_usd, spent_tokens, spent_cost_usd,"
                        " reserved_tokens, reserved_cost_usd"
                        " FROM budgets"
                        " WHERE organization_id = :org AND scope_type = :scope_type"
                        "   AND scope_id = :scope_id AND period = :period"
                        " FOR UPDATE"
                    ),
                    {
                        "org": self._organization_id,
                        "scope_type": SCOPE_TYPE,
                        "scope_id": self._task_id,
                        "period": PERIOD,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            msg = f"task budget has not been provisioned for task {self._task_id}"
            raise PreconditionError(msg, resource_type="budget", resource_id=self._task_id)
        self._budget_id = str(row["id"])
        return row

    async def _snapshot(self, session: AsyncSession, budget: Any) -> BudgetSnapshot:
        # One row per submission, because a submission's state is what matters.
        # Counting events and subtracting (`reserve - commit - release`) loses a
        # different call's hold when one submission has both a release and a late
        # commit. The lateral join answers "does this submission have a terminal
        # row?" once, and the aggregates are over that per-submission view.
        state = (
            (
                await session.execute(
                    text(
                        "WITH states AS ("
                        "  SELECT l.id, l.tokens, l.cost_usd,"
                        "         COALESCE(bool_or(o.entry_type = 'commit'), false) AS committed,"
                        "         COALESCE(bool_or(o.entry_type = 'release'), false) AS released,"
                        "         COALESCE(bool_or(o.entry_type = 'retain'), false) AS retained"
                        "  FROM budget_ledger l"
                        "  LEFT JOIN budget_ledger o"
                        "    ON o.organization_id = l.organization_id"
                        "   AND o.submission_id = l.submission_id"
                        "   AND o.entry_type IN ('commit', 'release', 'retain')"
                        "  WHERE l.organization_id = :org AND l.budget_id = :budget_id"
                        "    AND l.entry_type = 'reserve' AND l.submission_id IS NOT NULL"
                        "  GROUP BY l.id, l.tokens, l.cost_usd"
                        ")"
                        " SELECT"
                        "  count(*) FILTER (WHERE NOT committed AND NOT released) AS held,"
                        "  count(*) FILTER (WHERE committed) AS committed,"
                        "  count(*) FILTER (WHERE released AND NOT committed) AS released,"
                        "  count(*) FILTER ("
                        "    WHERE retained AND NOT committed AND NOT released"
                        "  ) AS retained_open,"
                        "  count(*) FILTER ("
                        "    WHERE retained AND (committed OR released)"
                        "  ) AS retained_resolved,"
                        "  count(*) FILTER (WHERE committed AND released) AS late,"
                        "  COALESCE(sum(tokens) FILTER ("
                        "    WHERE NOT committed AND NOT released), 0) AS expected_tokens,"
                        "  COALESCE(sum(cost_usd) FILTER ("
                        "    WHERE NOT committed AND NOT released), 0) AS expected_cost"
                        " FROM states"
                    ),
                    {"org": self._organization_id, "budget_id": budget["id"]},
                )
            )
            .mappings()
            .one()
        )
        overshoot = (
            (
                await session.execute(
                    text(
                        "SELECT"
                        " count(*) FILTER (WHERE COALESCE(overshoot_tokens, 0) > 0"
                        "   OR COALESCE(overshoot_cost_usd, 0) > 0) AS calls,"
                        " COALESCE(sum(overshoot_tokens), 0) AS tokens,"
                        " COALESCE(sum(overshoot_cost_usd), 0) AS cost_usd"
                        " FROM budget_ledger"
                        " WHERE organization_id = :org AND budget_id = :budget_id"
                        "   AND entry_type = 'commit'"
                    ),
                    {"org": self._organization_id, "budget_id": budget["id"]},
                )
            )
            .mappings()
            .one()
        )
        expected_tokens = int(state["expected_tokens"])
        expected_cost = _money(state["expected_cost"])
        actual_reserved_tokens = int(budget["reserved_tokens"])
        actual_reserved_cost = _money(budget["reserved_cost_usd"])
        issues: list[str] = []
        if actual_reserved_tokens != expected_tokens:
            issues.append(
                f"reserved_tokens={actual_reserved_tokens} but open holds={expected_tokens}"
            )
        if actual_reserved_cost != expected_cost:
            issues.append(
                f"reserved_cost_usd={actual_reserved_cost} but open holds={expected_cost}"
            )
        if actual_reserved_tokens < 0 or actual_reserved_cost < ZERO:
            issues.append("reserved counter is negative")
        return BudgetSnapshot(
            max_tokens=int(budget["max_tokens"]),
            max_cost_usd=_money(budget["max_cost_usd"]),
            spent_tokens=int(budget["spent_tokens"]),
            spent_cost_usd=_money(budget["spent_cost_usd"]),
            reserved_tokens=actual_reserved_tokens,
            reserved_cost_usd=actual_reserved_cost,
            held_count=int(state["held"]),
            committed_count=int(state["committed"]),
            released_count=int(state["released"]),
            unknown_count=int(state["retained_open"]),
            overshoot_count=int(overshoot["calls"]),
            overshoot_tokens=int(overshoot["tokens"]),
            overshoot_cost_usd=_money(overshoot["cost_usd"]),
            retained_open_count=int(state["retained_open"]),
            retained_resolved_count=int(state["retained_resolved"]),
            late_settlement_count=int(state["late"]),
            expected_reserved_tokens=expected_tokens,
            expected_reserved_cost_usd=expected_cost,
            counter_mismatch=bool(issues),
            invariant_issues=tuple(issues),
        )

    async def snapshot(self) -> BudgetSnapshot:
        async with self._transaction() as session:
            row = await self._lock_budget(session)
            return await self._snapshot(session, row)

    async def lookup_hold(self, submission_id: str) -> StaleReservation | None:
        """Read one submission's hold without changing it.

        This is the receipt half of admission: an operator (or a resumed
        executor) can see exactly what is held, whether it was retained, and
        whether it is still open. It is deliberately separate from `admit`,
        which is the only method that grants permission for a POST.
        """
        async with self._transaction() as session:
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT l.submission_id, l.budget_id,"
                            "       COALESCE(l.task_id, l.attributed_task_id) AS task_id,"
                            "       COALESCE(l.execution_id, l.attributed_execution_id)"
                            "         AS execution_id,"
                            "       l.tokens, l.cost_usd, l.model_used, l.created_at,"
                            "       EXISTS ("
                            "         SELECT 1 FROM budget_ledger r"
                            "         WHERE r.organization_id = l.organization_id"
                            "           AND r.submission_id = l.submission_id"
                            "           AND r.entry_type = 'retain'"
                            "       ) AS retained,"
                            "       EXISTS ("
                            "         SELECT 1 FROM budget_ledger o"
                            "         WHERE o.organization_id = l.organization_id"
                            "           AND o.submission_id = l.submission_id"
                            "           AND o.entry_type IN ('commit', 'release')"
                            "       ) AS terminal"
                            " FROM budget_ledger l"
                            " WHERE l.organization_id = :org AND l.entry_type = 'reserve'"
                            "   AND l.submission_id = :submission"
                        ),
                        {"org": self._organization_id, "submission": submission_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None or bool(row["terminal"]):
            return None
        return StaleReservation(
            submission_id=str(row["submission_id"]),
            budget_id=str(row["budget_id"]),
            task_id=row["task_id"],
            execution_id=row["execution_id"],
            tokens=int(row["tokens"]),
            cost_usd=_money(row["cost_usd"]),
            model_used=row["model_used"],
            created_at=row["created_at"],
            retained=bool(row["retained"]),
        )

    async def _campaign_ceiling(self, session: AsyncSession) -> int:
        """Read, or establish once, the campaign's authoritative ceiling.

        The caller already holds the campaign advisory lock. We initialize from
        the *smallest* declared cap among tasks that already belong to the
        campaign, not from this caller's cap. That makes the result independent
        of which task happens to run first: if task A declared 3 and task B
        declared 9, a race cannot make 9 the authority. When no task carries a
        cap, the first caller establishes the row.

        There is deliberately no update path here. Lowering a campaign's
        ceiling is a separate, explicit operator decision; a task, input or
        settings change must not rewrite it.
        """
        if self._campaign_id is None or self._max_campaign_calls is None:
            raise PreconditionError("campaign ceiling requested without a campaign")

        params = {"org": self._organization_id, "campaign": self._campaign_id}
        ceiling = await session.scalar(
            text(
                "SELECT max_physical_calls FROM campaign_ceilings"
                " WHERE organization_id = :org AND campaign_id = :campaign"
            ),
            params,
        )
        if ceiling is not None:
            return int(ceiling)

        declared = await session.scalar(
            text(
                "SELECT min((input->>'physical_campaign_call_cap')::int) FROM tasks"
                " WHERE organization_id = :org"
                "   AND input->>'physical_call_campaign' = :campaign"
                "   AND jsonb_typeof(input->'physical_campaign_call_cap') = 'number'"
                "   AND (input->>'physical_campaign_call_cap') ~ '^[0-9]+$'"
                "   AND (input->>'physical_campaign_call_cap')::int >= 1"
            ),
            params,
        )
        established = min(
            int(declared) if declared is not None else self._max_campaign_calls,
            self._max_campaign_calls,
        )
        await session.execute(
            text(
                "INSERT INTO campaign_ceilings"
                " (id, organization_id, campaign_id, max_physical_calls,"
                "  established_task_id)"
                " VALUES (:id, :org, :campaign, :cap, :task)"
                " ON CONFLICT ON CONSTRAINT uq_campaign_ceilings_org_campaign"
                " DO NOTHING"
            ),
            {**params, "id": _id("cmp"), "cap": established, "task": self._task_id},
        )
        ceiling = await session.scalar(
            text(
                "SELECT max_physical_calls FROM campaign_ceilings"
                " WHERE organization_id = :org AND campaign_id = :campaign"
            ),
            params,
        )
        if ceiling is None:  # pragma: no cover - insert/read are one transaction
            raise PreconditionError("campaign ceiling could not be established")
        return int(ceiling)

    # ---------------------------------------------------------------- admit --
    async def admit(
        self,
        *,
        candidate: Any,
        request: Any,
        submission_id: str | None = None,
    ) -> Admission:
        """Hold a conservative reservation for one *new* physical submission.

        Commits before returning, so a crash between this call and the POST
        still leaves a visible hold.

        A repeated submission id is **not** another network authorisation. An
        open duplicate raises `SubmissionAlreadyAdmitted` (the row is a receipt
        for reconciliation); a committed/released duplicate raises
        `SubmissionClosed`; a different request under the same id raises
        `SubmissionConflict`. A retry must use a new id and take its own hold.
        """
        reservation = reservation_for_request(request, candidate)
        submission = submission_id or _id("sub")
        fingerprint = submission_fingerprint(
            candidate=candidate,
            request=request,
            task_id=self._task_id,
            execution_id=self._execution_id,
        )
        async with self._transaction() as session:
            budget = await self._lock_budget(session)
            budget_id = str(budget["id"])
            existing = (
                (
                    await session.execute(
                        text(
                            "SELECT id, budget_id, tokens, cost_usd, note, request_fingerprint"
                            " FROM budget_ledger"
                            " WHERE organization_id = :org AND submission_id = :submission"
                            "   AND entry_type = 'reserve'"
                        ),
                        {"org": self._organization_id, "submission": submission},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if str(existing["budget_id"]) != budget_id:
                    raise SubmissionConflict(
                        "submission is already reserved against a different budget",
                        resource_type="budget",
                        resource_id=budget_id,
                        details={"submission_id": submission},
                    )
                terminal = await session.scalar(
                    text(
                        "SELECT entry_type FROM budget_ledger"
                        " WHERE organization_id = :org AND submission_id = :submission"
                        "   AND entry_type IN ('commit', 'release')"
                        " LIMIT 1"
                    ),
                    {"org": self._organization_id, "submission": submission},
                )
                if terminal is not None:
                    raise SubmissionClosed(
                        f"submission {submission} is already {terminal}",
                        resource_type="budget",
                        resource_id=submission,
                        details={"submission_id": submission, "terminal_entry": terminal},
                    )
                stored = existing["request_fingerprint"]
                if stored and str(stored) != fingerprint:
                    raise SubmissionConflict(
                        f"submission {submission} was admitted for a different request",
                        resource_type="budget",
                        resource_id=submission,
                        details={
                            "submission_id": submission,
                            "stored_fingerprint": str(stored),
                            "request_fingerprint": fingerprint,
                        },
                    )
                raise SubmissionAlreadyAdmitted(
                    f"submission {submission} already has an open hold",
                    resource_type="budget",
                    resource_id=submission,
                    details={
                        "submission_id": submission,
                        "reserved_tokens": int(existing["tokens"]),
                        "reserved_cost_usd": str(existing["cost_usd"]),
                    },
                )

            if self._campaign_id is not None and self._max_campaign_calls is not None:
                # Serialize across every task in the campaign. The task budget
                # lock alone cannot do this: revisions are different tasks with
                # different budget rows. The advisory lock also serializes the
                # first-time creation of the campaign's durable ceiling.
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:org), hashtext(:campaign))"),
                    {"org": self._organization_id, "campaign": self._campaign_id},
                )
                campaign_ceiling = await self._campaign_ceiling(session)
                # The campaign row is the authority. A task may ask for a
                # smaller share, but a later task, revision, or settings change
                # can never enlarge the shared envelope.
                effective_campaign_cap = min(campaign_ceiling, self._max_campaign_calls)
                campaign_calls = int(
                    await session.scalar(
                        text(
                            "SELECT count(*) FROM budget_ledger"
                            " WHERE organization_id = :org AND campaign_id = :campaign"
                            "   AND entry_type = 'reserve' AND submission_id IS NOT NULL"
                        ),
                        {"org": self._organization_id, "campaign": self._campaign_id},
                    )
                    or 0
                )
                if campaign_calls >= effective_campaign_cap:
                    raise BudgetExceeded(
                        "campaign physical call cap reached; the next submission was "
                        "refused before it reached the network",
                        details={
                            "campaign_id": self._campaign_id,
                            "campaign_ceiling": campaign_ceiling,
                            "max_campaign_calls": self._max_campaign_calls,
                            "effective_campaign_calls": effective_campaign_cap,
                            "admitted_calls": campaign_calls,
                            "task_id": self._task_id,
                        },
                    )

            if self._max_physical_calls is not None:
                admitted = int(
                    await session.scalar(
                        text(
                            "SELECT count(*) FROM budget_ledger"
                            " WHERE organization_id = :org AND budget_id = :budget_id"
                            "   AND entry_type = 'reserve' AND submission_id IS NOT NULL"
                        ),
                        {"org": self._organization_id, "budget_id": budget_id},
                    )
                    or 0
                )
                if admitted >= self._max_physical_calls:
                    raise BudgetExceeded(
                        "physical call cap reached; the next submission was refused before "
                        "it reached the network",
                        details={
                            "max_physical_calls": self._max_physical_calls,
                            "admitted_calls": admitted,
                            "task_id": self._task_id,
                        },
                    )

            available_tokens = (
                int(budget["max_tokens"])
                - int(budget["spent_tokens"])
                - int(budget["reserved_tokens"])
            )
            available_cost = (
                _money(budget["max_cost_usd"])
                - _money(budget["spent_cost_usd"])
                - _money(budget["reserved_cost_usd"])
            )
            if reservation.tokens > available_tokens:
                raise BudgetExceeded(
                    "token budget exhausted",
                    details={
                        "limit_tokens": int(budget["max_tokens"]),
                        "spent_tokens": int(budget["spent_tokens"]),
                        "reserved_tokens": int(budget["reserved_tokens"]),
                        "requested_tokens": reservation.tokens,
                        "basis": reservation.basis,
                    },
                )
            if reservation.cost_usd > available_cost:
                raise BudgetExceeded(
                    "cost budget exhausted",
                    details={
                        "limit_usd": str(budget["max_cost_usd"]),
                        "spent_usd": str(budget["spent_cost_usd"]),
                        "reserved_usd": str(budget["reserved_cost_usd"]),
                        "requested_usd": str(reservation.cost_usd),
                        "basis": reservation.basis,
                    },
                )

            task_id, execution_id = await self._visible_foreign_keys(session)
            # The FK columns can only name rows this short, committed session can
            # see. The task/execution ids are always recorded in the attributed
            # columns, which have no FK, so a task-filtered summary can find the
            # hold even before the execution row is committed.
            attribution = f"task={self._task_id}"
            if self._execution_id:
                attribution += f" execution={self._execution_id}"
            entry_id = _id("bgl")
            await session.execute(
                text(
                    "INSERT INTO budget_ledger"
                    " (id, organization_id, budget_id, task_id, execution_id, entry_type,"
                    "  tokens, cost_usd, model_used, submission_id, note,"
                    "  request_fingerprint, attributed_task_id, attributed_execution_id,"
                    "  campaign_id)"
                    " VALUES (:id, :org, :budget_id, :task_id, :execution_id, 'reserve',"
                    "  :tokens, :cost, :model, :submission, :note,"
                    "  :fingerprint, :attributed_task, :attributed_execution, :campaign)"
                ),
                {
                    "id": entry_id,
                    "org": self._organization_id,
                    "budget_id": budget_id,
                    "task_id": task_id,
                    "execution_id": execution_id,
                    "tokens": reservation.tokens,
                    "cost": reservation.cost_usd,
                    "model": candidate.key(),
                    "submission": submission,
                    "note": f"{reservation.basis}; {attribution}",
                    "fingerprint": fingerprint,
                    "attributed_task": self._task_id,
                    "attributed_execution": self._execution_id,
                    "campaign": self._campaign_id,
                },
            )
            await session.execute(
                text(
                    "UPDATE budgets SET"
                    " reserved_tokens = reserved_tokens + :tokens,"
                    " reserved_cost_usd = reserved_cost_usd + :cost,"
                    " updated_at = now()"
                    " WHERE id = :budget_id"
                ),
                {
                    "tokens": reservation.tokens,
                    "cost": reservation.cost_usd,
                    "budget_id": budget_id,
                },
            )
        return Admission(submission_id=submission, reservation=reservation, fingerprint=fingerprint)

    async def _visible_foreign_keys(self, session: AsyncSession) -> tuple[str | None, str | None]:
        """The task/execution ids, or None when this short session cannot see them.

        A durable entrypoint commits the task and execution before the runtime
        starts, so production always stores both. Some in-process callers hold
        them in an uncommitted transaction; the ledger's own foreign keys would
        then refuse the row and take the whole hold down with them. Attribution
        is useful, but it must not be able to block admission, so the id is
        stored only when it is visible.
        """
        task_visible = await session.scalar(
            text("SELECT 1 FROM tasks WHERE organization_id = :org AND id = :id"),
            {"org": self._organization_id, "id": self._task_id},
        )
        execution_id = self._execution_id
        if execution_id is not None:
            visible = await session.scalar(
                text("SELECT 1 FROM executions WHERE organization_id = :org AND id = :id"),
                {"org": self._organization_id, "id": execution_id},
            )
            if not visible:
                execution_id = None
        return (self._task_id if task_visible else None), execution_id

    # --------------------------------------------------------------- settle --
    async def settle(
        self,
        *,
        admission: Admission,
        usage: TokenUsage | None,
        cost: Money,
        accounting_status: str,
    ) -> SettlementResult:
        """Commit verified actual usage against exactly this submission's hold.

        Only a verified, measured usage object may settle. A caller that passes
        an unknown/quarantined verdict or no usage is refused rather than
        allowed to record a zero and release the hold; those states must use
        `retain`. The ledger enforces this itself, not only the gateway.

        A duplicate settlement with the same numbers is idempotent. A duplicate
        with different numbers is a conflict: the committed row is authoritative
        and is left alone, and the caller is told rather than being allowed to
        double-count the call.

        A verified actual that arrives *after* the hold was released is a
        correction, not a normal settlement. It is committed to spend in full,
        without debiting another submission's hold; the whole actual is reported
        as an unheld late amount so reconciliation can see it.
        """
        if accounting_status != "verified":
            raise PreconditionError(
                "settle requires accounting_status 'verified'; use retain()",
                resource_type="budget",
                details={"accounting_status": accounting_status},
            )
        if usage is None:
            raise PreconditionError(
                "a verified settlement requires measured usage; use retain()",
                resource_type="budget",
            )
        actual_tokens = usage.total
        actual_cost = _money(cost)
        if actual_tokens < 0 or actual_cost < ZERO:
            raise PreconditionError(
                "settlement tokens and cost must be non-negative",
                resource_type="budget",
                details={"tokens": actual_tokens, "cost_usd": str(actual_cost)},
            )
        async with self._transaction() as session:
            budget = await self._lock_budget(session)
            budget_id = str(budget["id"])
            reserve = await self._reserve_row(session, admission.submission_id)
            if reserve is None or str(reserve["budget_id"]) != budget_id:
                raise UnknownReservation(
                    details={
                        "submission_id": admission.submission_id,
                        "budget_id": budget_id,
                    }
                )

            existing = (
                (
                    await session.execute(
                        text(
                            "SELECT tokens, cost_usd, accounting_status,"
                            "       overshoot_tokens, overshoot_cost_usd"
                            " FROM budget_ledger"
                            " WHERE organization_id = :org AND submission_id = :submission"
                            "   AND entry_type = 'commit'"
                        ),
                        {"org": self._organization_id, "submission": admission.submission_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                same = (
                    int(existing["tokens"]) == actual_tokens
                    and _money(existing["cost_usd"]) == actual_cost
                    and existing["accounting_status"] == accounting_status
                )
                if not same:
                    raise ConflictingSettlement(
                        "submission already has a different committed settlement",
                        resource_type="budget",
                        resource_id=admission.submission_id,
                        details={
                            "submission_id": admission.submission_id,
                            "committed_tokens": int(existing["tokens"]),
                            "committed_cost_usd": str(existing["cost_usd"]),
                            "reported_tokens": actual_tokens,
                            "reported_cost_usd": str(actual_cost),
                        },
                    )
                return SettlementResult(
                    committed_tokens=int(existing["tokens"]),
                    committed_cost_usd=_money(existing["cost_usd"]),
                    overshoot_tokens=int(existing["overshoot_tokens"] or 0),
                    overshoot_cost_usd=_money(existing["overshoot_cost_usd"] or 0),
                    idempotent=True,
                )

            reserve_tokens = int(reserve["tokens"])
            reserve_cost = _money(reserve["cost_usd"])
            release = (
                await session.execute(
                    text(
                        "SELECT id FROM budget_ledger"
                        " WHERE organization_id = :org AND submission_id = :submission"
                        "   AND entry_type = 'release'"
                    ),
                    {"org": self._organization_id, "submission": admission.submission_id},
                )
            ).first()

            if release is not None:
                # The hold was already returned. Commit the real cost without
                # touching the reserved counter: taking the hold down again is
                # exactly the bug that used to erase a different call's hold.
                await session.execute(
                    text(
                        "INSERT INTO budget_ledger"
                        " (id, organization_id, budget_id, task_id, execution_id, entry_type,"
                        "  tokens, cost_usd, model_used, submission_id, reservation_entry_id,"
                        "  accounting_status, overshoot_tokens, overshoot_cost_usd, note,"
                        "  attributed_task_id, attributed_execution_id)"
                        " VALUES (:id, :org, :budget_id, :task_id, :execution_id, 'commit',"
                        "  :tokens, :cost, :model, :submission, :reserve_id, :status,"
                        "  :overshoot_tokens, :overshoot_cost, :note,"
                        "  :attributed_task, :attributed_execution)"
                    ),
                    {
                        "id": _id("bgl"),
                        "org": self._organization_id,
                        "budget_id": budget_id,
                        "task_id": reserve["task_id"],
                        "execution_id": reserve["execution_id"],
                        "tokens": actual_tokens,
                        "cost": actual_cost,
                        "model": reserve["model_used"],
                        "submission": admission.submission_id,
                        "reserve_id": reserve["id"],
                        "status": accounting_status,
                        # A late actual is reported under `late_settlements`,
                        # not as an overshoot: no hold existed to exceed.
                        "overshoot_tokens": 0,
                        "overshoot_cost": ZERO,
                        "note": (
                            f"late verified settlement after release {release.id}; no hold consumed"
                        ),
                        "attributed_task": reserve["attributed_task_id"] or self._task_id,
                        "attributed_execution": (
                            reserve["attributed_execution_id"] or self._execution_id
                        ),
                    },
                )
                await session.execute(
                    text(
                        "UPDATE budgets SET"
                        " spent_tokens = spent_tokens + :actual_tokens,"
                        " spent_cost_usd = spent_cost_usd + :actual_cost,"
                        " updated_at = now()"
                        " WHERE id = :budget_id"
                    ),
                    {
                        "actual_tokens": actual_tokens,
                        "actual_cost": actual_cost,
                        "budget_id": budget_id,
                    },
                )
                return SettlementResult(
                    committed_tokens=actual_tokens,
                    committed_cost_usd=actual_cost,
                    overshoot_tokens=0,
                    overshoot_cost_usd=ZERO,
                    idempotent=False,
                    late_after_release=True,
                )

            # A normal settlement releases exactly this submission's hold. If
            # the counters cannot cover it, the ledger is inconsistent; refuse
            # instead of clamping the subtraction to zero.
            reserved_tokens = int(budget["reserved_tokens"])
            reserved_cost = _money(budget["reserved_cost_usd"])
            if reserved_tokens < reserve_tokens or reserved_cost < reserve_cost:
                raise LedgerInvariantError(
                    "reserved counter is smaller than the hold being settled",
                    resource_type="budget",
                    resource_id=budget_id,
                    details={
                        "submission_id": admission.submission_id,
                        "reserved_tokens": reserved_tokens,
                        "hold_tokens": reserve_tokens,
                        "reserved_cost_usd": str(reserved_cost),
                        "hold_cost_usd": str(reserve_cost),
                    },
                )
            overshoot_tokens = max(0, actual_tokens - reserve_tokens)
            overshoot_cost = max(ZERO, actual_cost - reserve_cost)
            await session.execute(
                text(
                    "INSERT INTO budget_ledger"
                    " (id, organization_id, budget_id, task_id, execution_id, entry_type,"
                    "  tokens, cost_usd, model_used, submission_id, reservation_entry_id,"
                    "  accounting_status, overshoot_tokens, overshoot_cost_usd, note,"
                    "  attributed_task_id, attributed_execution_id)"
                    " VALUES (:id, :org, :budget_id, :task_id, :execution_id, 'commit',"
                    "  :tokens, :cost, :model, :submission, :reserve_id, :status,"
                    "  :overshoot_tokens, :overshoot_cost, :note,"
                    "  :attributed_task, :attributed_execution)"
                ),
                {
                    "id": _id("bgl"),
                    "org": self._organization_id,
                    "budget_id": budget_id,
                    "task_id": reserve["task_id"],
                    "execution_id": reserve["execution_id"],
                    "tokens": actual_tokens,
                    "cost": actual_cost,
                    "model": reserve["model_used"],
                    "submission": admission.submission_id,
                    "reserve_id": reserve["id"],
                    "status": accounting_status,
                    "overshoot_tokens": overshoot_tokens,
                    "overshoot_cost": overshoot_cost,
                    "note": f"settled from reservation {reserve['id']}",
                    "attributed_task": reserve["attributed_task_id"] or self._task_id,
                    "attributed_execution": (
                        reserve["attributed_execution_id"] or self._execution_id
                    ),
                },
            )
            await session.execute(
                text(
                    "UPDATE budgets SET"
                    " reserved_tokens = reserved_tokens - :reserved_tokens,"
                    " reserved_cost_usd = reserved_cost_usd - :reserved_cost,"
                    " spent_tokens = spent_tokens + :actual_tokens,"
                    " spent_cost_usd = spent_cost_usd + :actual_cost,"
                    " updated_at = now()"
                    " WHERE id = :budget_id"
                ),
                {
                    "reserved_tokens": reserve_tokens,
                    "reserved_cost": reserve_cost,
                    "actual_tokens": actual_tokens,
                    "actual_cost": actual_cost,
                    "budget_id": budget_id,
                },
            )
        return SettlementResult(
            committed_tokens=actual_tokens,
            committed_cost_usd=actual_cost,
            # Signed on purpose: a negative value means the hold was larger
            # than the actual and that much returned to the envelope.
            overshoot_tokens=actual_tokens - reserve_tokens,
            overshoot_cost_usd=actual_cost - reserve_cost,
            idempotent=False,
        )

    async def _reserve_row(self, session: AsyncSession, submission_id: str) -> Any:
        return (
            (
                await session.execute(
                    text(
                        "SELECT id, budget_id, task_id, execution_id, tokens, cost_usd,"
                        " model_used, note, request_fingerprint,"
                        " attributed_task_id, attributed_execution_id"
                        " FROM budget_ledger"
                        " WHERE organization_id = :org AND submission_id = :submission"
                        "   AND entry_type = 'reserve'"
                        " FOR UPDATE"
                    ),
                    {"org": self._organization_id, "submission": submission_id},
                )
            )
            .mappings()
            .one_or_none()
        )

    # --------------------------------------------------------------- retain --
    async def retain(self, *, admission: Admission, reason: str) -> None:
        """Record that the hold stays held, and why. Idempotent per submission.

        A terminal submission cannot be retained: a commit already owns the
        actual, and a released hold no longer exists. Retaining either would
        invent a third state the counters cannot represent.
        """
        if not reason.strip():
            raise PreconditionError("retaining a reservation requires a reason")
        async with self._transaction() as session:
            budget = await self._lock_budget(session)
            budget_id = str(budget["id"])
            reserve = await self._reserve_row(session, admission.submission_id)
            if reserve is None or str(reserve["budget_id"]) != budget_id:
                raise UnknownReservation(
                    details={
                        "submission_id": admission.submission_id,
                        "budget_id": budget_id,
                    }
                )
            terminal = (
                await session.execute(
                    text(
                        "SELECT entry_type FROM budget_ledger"
                        " WHERE organization_id = :org AND submission_id = :submission"
                        "   AND entry_type IN ('commit', 'release')"
                        " LIMIT 1"
                    ),
                    {"org": self._organization_id, "submission": admission.submission_id},
                )
            ).first()
            if terminal is not None:
                state = "committed" if terminal.entry_type == "commit" else "released"
                raise PreconditionError(
                    f"submission is already {state}; it cannot be retained",
                    resource_type="budget",
                    resource_id=admission.submission_id,
                    details={"submission_id": admission.submission_id},
                )
            existing = (
                await session.execute(
                    text(
                        "SELECT id FROM budget_ledger"
                        " WHERE organization_id = :org AND submission_id = :submission"
                        "   AND entry_type = 'retain'"
                    ),
                    {"org": self._organization_id, "submission": admission.submission_id},
                )
            ).first()
            if existing is not None:
                return
            await session.execute(
                text(
                    "INSERT INTO budget_ledger"
                    " (id, organization_id, budget_id, task_id, execution_id, entry_type,"
                    "  tokens, cost_usd, model_used, submission_id, reservation_entry_id,"
                    "  accounting_status, note, attributed_task_id, attributed_execution_id)"
                    " VALUES (:id, :org, :budget_id, :task_id, :execution_id, 'retain',"
                    "  0, 0, :model, :submission, :reserve_id, 'retained', :reason,"
                    "  :attributed_task, :attributed_execution)"
                ),
                {
                    "id": _id("bgl"),
                    "org": self._organization_id,
                    "budget_id": budget_id,
                    "task_id": reserve["task_id"],
                    "execution_id": reserve["execution_id"],
                    "model": reserve["model_used"],
                    "submission": admission.submission_id,
                    "reserve_id": reserve["id"],
                    "reason": reason[:2000],
                    "attributed_task": reserve["attributed_task_id"] or self._task_id,
                    "attributed_execution": (
                        reserve["attributed_execution_id"] or self._execution_id
                    ),
                },
            )

    # ----------------------------------------------------------------- ops --
    async def release(
        self,
        *,
        admission: Admission,
        actor: str,
        reason: str,
        transaction_session: AsyncSession | None = None,
    ) -> bool:
        """Give a hold back. Audited, explicit, idempotent. Not automatic.

        Returns True when this call released the hold and False when it had
        already been released or committed. A committed hold is never released:
        that would return money the ledger has already spent.
        """
        if not actor.strip():
            msg = "releasing a reservation requires an actor"
            raise PreconditionError(msg, resource_type="budget")
        if not reason.strip():
            msg = "releasing a reservation requires a reason"
            raise PreconditionError(msg, resource_type="budget")
        async with self._release_transaction(transaction_session) as session:
            budget = await self._lock_budget(session)
            budget_id = str(budget["id"])
            reserve = await self._reserve_row(session, admission.submission_id)
            if reserve is None or str(reserve["budget_id"]) != budget_id:
                raise UnknownReservation(
                    details={
                        "submission_id": admission.submission_id,
                        "budget_id": budget_id,
                    }
                )
            commit = (
                await session.execute(
                    text(
                        "SELECT entry_type FROM budget_ledger"
                        " WHERE organization_id = :org AND submission_id = :submission"
                        "   AND entry_type IN ('commit', 'release')"
                        " LIMIT 1"
                    ),
                    {"org": self._organization_id, "submission": admission.submission_id},
                )
            ).first()
            if commit is not None:
                return False
            reserved_tokens = int(budget["reserved_tokens"])
            reserved_cost = _money(budget["reserved_cost_usd"])
            hold_tokens = int(reserve["tokens"])
            hold_cost = _money(reserve["cost_usd"])
            if reserved_tokens < hold_tokens or reserved_cost < hold_cost:
                raise LedgerInvariantError(
                    "reserved counter is smaller than the hold being released",
                    resource_type="budget",
                    resource_id=budget_id,
                    details={
                        "submission_id": admission.submission_id,
                        "reserved_tokens": reserved_tokens,
                        "hold_tokens": hold_tokens,
                        "reserved_cost_usd": str(reserved_cost),
                        "hold_cost_usd": str(hold_cost),
                    },
                )
            await session.execute(
                text(
                    "INSERT INTO budget_ledger"
                    " (id, organization_id, budget_id, task_id, execution_id, entry_type,"
                    "  tokens, cost_usd, model_used, submission_id, reservation_entry_id,"
                    "  accounting_status, note, attributed_task_id, attributed_execution_id)"
                    " VALUES (:id, :org, :budget_id, :task_id, :execution_id, 'release',"
                    "  :tokens, :cost, :model, :submission, :reserve_id, 'released', :note,"
                    "  :attributed_task, :attributed_execution)"
                ),
                {
                    "id": _id("bgl"),
                    "org": self._organization_id,
                    "budget_id": budget_id,
                    "task_id": reserve["task_id"],
                    "execution_id": reserve["execution_id"],
                    "tokens": hold_tokens,
                    "cost": hold_cost,
                    "model": reserve["model_used"],
                    "submission": admission.submission_id,
                    "reserve_id": reserve["id"],
                    "note": f"{actor}: {reason}"[:2000],
                    "attributed_task": reserve["attributed_task_id"] or self._task_id,
                    "attributed_execution": (
                        reserve["attributed_execution_id"] or self._execution_id
                    ),
                },
            )
            await session.execute(
                text(
                    "UPDATE budgets SET"
                    " reserved_tokens = reserved_tokens - :tokens,"
                    " reserved_cost_usd = reserved_cost_usd - :cost,"
                    " updated_at = now()"
                    " WHERE id = :budget_id"
                ),
                {
                    "tokens": hold_tokens,
                    "cost": hold_cost,
                    "budget_id": budget_id,
                },
            )
        return True

    async def reconcile_stale(self, older_than: dt.timedelta) -> list[StaleReservation]:
        """Reserve rows with no commit or release, older than the threshold.

        Read-only. A retained hold is included and flagged: "we know the usage
        is unknown" is a triage state, not a resolution, so it must remain
        visible to reconciliation. Releasing one is a separate, audited call.
        """
        seconds = max(0.0, older_than.total_seconds())
        async with self._transaction() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT l.submission_id, l.budget_id,"
                            "       COALESCE(l.task_id, l.attributed_task_id) AS task_id,"
                            "       COALESCE(l.execution_id, l.attributed_execution_id)"
                            "         AS execution_id,"
                            "       l.tokens, l.cost_usd, l.model_used, l.created_at,"
                            "       EXISTS ("
                            "         SELECT 1 FROM budget_ledger r"
                            "         WHERE r.organization_id = l.organization_id"
                            "           AND r.submission_id = l.submission_id"
                            "           AND r.entry_type = 'retain'"
                            "       ) AS retained"
                            " FROM budget_ledger l"
                            " WHERE l.organization_id = :org AND l.entry_type = 'reserve'"
                            "   AND l.submission_id IS NOT NULL"
                            "   AND l.created_at < now() - make_interval(secs => :seconds)"
                            "   AND NOT EXISTS ("
                            "     SELECT 1 FROM budget_ledger o"
                            "     WHERE o.organization_id = l.organization_id"
                            "       AND o.submission_id = l.submission_id"
                            "       AND o.entry_type IN ('commit', 'release')"
                            "   )"
                            " ORDER BY l.created_at"
                        ),
                        {"org": self._organization_id, "seconds": seconds},
                    )
                )
                .mappings()
                .all()
            )
        return [
            StaleReservation(
                submission_id=str(row["submission_id"]),
                budget_id=str(row["budget_id"]),
                task_id=row["task_id"],
                execution_id=row["execution_id"],
                tokens=int(row["tokens"]),
                cost_usd=_money(row["cost_usd"]),
                model_used=row["model_used"],
                created_at=row["created_at"],
                retained=bool(row["retained"]),
            )
            for row in rows
        ]

    def describe(self) -> dict[str, Any]:
        """A small, serialisable description for logs and the console."""
        return {
            "organization_id": self._organization_id,
            "task_id": self._task_id,
            "execution_id": self._execution_id,
            "budget_id": self._budget_id,
        }
