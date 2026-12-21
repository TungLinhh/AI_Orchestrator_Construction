"""Task execution: the application service that actually runs a task.

This is where the pieces meet. It receives a task id and drives it through the
lifecycle, and it is deliberately the only place that knows the *order* of
operations. Everything it calls is independently testable; the ordering is what
lives here and nowhere else.

The order is the design:

    load task -> check dependencies -> resolve the owner agent
      -> assemble the authorised context -> run the runtime
      -> persist the decision record -> advance the state machine

Each step is allowed to stop the task, and each way of stopping is different:
a missing dependency blocks it, a policy denial fails it with a category, a
needs-approval pauses it. Conflating those three is what produces a platform
where "blocked" and "denied" are the same state and operators cannot tell a
waiting task from a refused one.
"""

from __future__ import annotations

import contextlib
import copy
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ai_orchestrator.agent_runtime.context import (
    ContextBuilder,
    ContextBuilderInput,
    actor_for_agent,
)
from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.application.delegation_executor import (
    DelegationExecutor,
    DelegationOutcome,
)
from ai_orchestrator.application.peer_consultation import ConsultationLedger
from ai_orchestrator.audit import AuditService
from ai_orchestrator.domain.admission import bounded_physical_calls
from ai_orchestrator.domain.authority import (
    AuthorityAction,
    AuthorityGrant,
    AuthorityProfile,
)
from ai_orchestrator.domain.budget import BudgetState, Money
from ai_orchestrator.domain.contracts import (
    ActionProposal,
    AgentContext,
    AgentResult,
    AgentResultStatus,
    AgentRuntime,
    DelegateOption,
    MemoryScope,
    SkillContract,
    ToolContract,
)
from ai_orchestrator.domain.enums import (
    AgentLifecycleStatus,
    AutonomyLevel,
    DataClassification,
    EffectClass,
    RiskLevel,
    RunMode,
    TaskStatus,
    TaskType,
    ToolRisk,
)
from ai_orchestrator.domain.errors import (
    AgentUnavailable,
    PlatformError,
    PreconditionError,
)
from ai_orchestrator.domain.ids import (
    ExecutionId,
    ModelUsageId,
    OrganizationId,
    SkillId,
    TaskId,
    ToolId,
)
from ai_orchestrator.domain.output_contract import (
    contract_violations,
    describe_mismatch,
    missing_keys,
    repair_from_text,
)
from ai_orchestrator.domain.procedure import describe
from ai_orchestrator.domain.rfq_source import (
    SourceFactsError,
    model_output_schema,
    rfq_goal_from_snapshot,
)
from ai_orchestrator.domain.source_composition import (
    compose_source_output,
    is_rfq_snapshot,
    source_facts_problem,
)
from ai_orchestrator.domain.state_machines import Transition
from ai_orchestrator.domain.task_information import InformationScope, information_scope
from ai_orchestrator.domain.template_source import is_template_schema, template_goal
from ai_orchestrator.persistence.models import (
    Agent,
    AgentDefinition,
    Approval,
    Execution,
    Role,
    Task,
)
from ai_orchestrator.persistence.repositories.organization import (
    AgentCapabilityRepository,
    AgentDefinitionRepository,
    AgentRepository,
    OrgUnitRepository,
    RoleRepository,
)
from ai_orchestrator.persistence.repositories.task import (
    DelegationRepository,
    ExecutionRepository,
    TaskRepository,
)
from ai_orchestrator.persistence.sources import SourceManifest
from ai_orchestrator.telemetry.logging import get_logger
from ai_orchestrator.tools.registry import ToolResult

logger = get_logger(__name__)

#: Fallback approver id, used only when the organisation has no user at all --
#: a tenant created seconds ago that nobody has been added to.
#:
#: It is *not* the general answer, and treating it as one is a mistake this
#: repository has now paid for twice. `approvals.decided_by` is a **composite**
#: foreign key -- `(organization_id, decided_by) REFERENCES
#: users(organization_id, id)` -- while `users` is keyed on `id` alone. One id
#: therefore belongs to exactly one tenant: the seeded `dev:no-auth` row lives
#: in whichever tenant was created first, and a decision recorded in any other
#: tenant fails the foreign key. The write aborts the transaction, the decision
#: is lost, and the approval stays pending while its own note claims it was
#: answered.
#:
#: So the approver is resolved per organisation at call time. An id from another
#: tenant is the failure this avoids: it looks correct in the log and fails the
#: write.
AUTO_APPROVER_ID = "dev:no-auth"

#: Provisions a user for a tenant that has none. `password_hash` is a fixed
#: string that is not a hash of anything: the only path to this row is
#: `api_auth_disabled`, which cannot start in production or in tests (F182).
_ENSURE_APPROVER = """
INSERT INTO users (
    id, organization_id, email, display_name, password_hash, role,
    is_org_admin, is_privileged, mfa_enabled, token_version, is_active)
VALUES (
    CAST(:approver AS varchar(40)), CAST(:org AS varchar(40)), :email,
    'Local operator', 'authentication-is-off-there-is-no-password', 'org_admin',
    true, true, false, 1, true)
ON CONFLICT (id, organization_id) DO NOTHING
"""


async def _resolve_auto_approver(session: Any, organization_id: str) -> str:
    """A `users` id in *this* organisation that is allowed to record a decision.

    Prefers an existing privileged human, because that is who a real decision
    would be recorded against, and provisions one only when the organisation has
    nobody. Both paths end with an id the composite foreign key accepts, which
    is the only property that matters here.

    A failure to provision is logged rather than raised: the caller is mid-run
    and the decision itself will fail loudly on its own, which is the honest
    outcome. Swallowing it silently would leave an approval pending with a note
    claiming it was answered.
    """
    from sqlalchemy import text

    found = (
        (
            await session.execute(
                text(
                    "SELECT id FROM users WHERE organization_id = CAST(:org AS varchar(40)) "
                    "AND is_privileged ORDER BY created_at LIMIT 1"
                ),
                {"org": organization_id},
            )
        )
        .scalars()
        .first()
    )
    if found:
        return str(found)

    # Derived from the organisation, so it is unique across tenants -- the same
    # literal id in two tenants is precisely the failure being avoided.
    approver = f"auto:{organization_id[-12:]}"
    try:
        await session.execute(
            text(_ENSURE_APPROVER),
            {
                "approver": approver,
                "org": organization_id,
                "email": f"auto-approver@{organization_id[-12:]}.example.invalid",
            },
        )
    except Exception as exc:
        logger.info("approval.approver_row_unavailable", error=str(exc))
    return approver


@dataclass(slots=True)
class ExecutionOutcome:
    """What happened, in a form a workflow can branch on."""

    task_id: str
    status: TaskStatus
    summary: str = ""
    execution_id: str | None = None
    agent_id: str | None = None
    needs_approval: bool = False
    blocked_reason: str | None = None
    failure_category: str | None = None
    result: AgentResult | None = None
    proposed_actions: tuple[ActionProposal, ...] = ()
    cost_usd: Money = field(default_factory=lambda: Money("0"))
    tokens: int = 0
    duration_ms: int = 0
    retryable: bool = False
    #: The shape of the work this run performed, and how many times the agent had
    #: done it before. `None` when the run left no trace.
    #:
    #: Carried on the outcome rather than only logged, because the count is the
    #: input to the repetition gate and a number only two log files away is not
    #: something anything can act on. `prior_repetitions == 0` is the ordinary case
    #: and means nothing has repeated *yet*; it is not evidence that nothing ever
    #: will.
    procedure_fingerprint: str | None = None
    prior_repetitions: int = 0

    @property
    def succeeded(self) -> bool:
        return self.status is TaskStatus.COMPLETED


@dataclass(slots=True)
class ResolvedAgent:
    """Everything about the agent that will run, resolved once."""

    agent: Agent
    definition: AgentDefinition
    role: Role
    profile: AuthorityProfile
    org_unit_id: str | None


#: Statement keywords that must never appear in a statement the tenant reader will
#: run. Only consulted for a `WITH`, because a plain `SELECT` is allowed on its
#: leading keyword alone — scanning a `SELECT` body for these words would refuse
#: legitimate reads whose column names or string literals happen to contain them,
#: and a read tool that refuses valid queries gets worked around.
_WRITE_KEYWORDS = frozenset(
    {
        "alter",
        "call",
        "cluster",
        "comment",
        "copy",
        "create",
        "delete",
        "do",
        "drop",
        "execute",
        "grant",
        "insert",
        "lock",
        "merge",
        "prepare",
        "reindex",
        "refresh",
        "revoke",
        "rollback",
        "savepoint",
        "set",
        "truncate",
        "update",
        "vacuum",
    }
)

#: Leading keywords that can produce rows without writing.
_READ_LEADERS = frozenset({"select", "table", "values", "with"})


def _refuse_if_not_a_read(sql: str) -> None:
    """Raise unless `sql` is a single statement that can only read.

    The rule is deliberately shaped around false *positives* rather than false
    negatives. A leading `SELECT` is accepted without looking at the rest of the
    statement, because that is what almost every legitimate query looks like and a
    read tool that refuses valid SQL is a tool whose refusals get routed around. A
    leading `WITH` is the one interesting case: a CTE can end in a write
    (`WITH gone AS (SELECT ...) DELETE FROM t USING gone`), so the body is scanned.

    This is inspection and not enforcement — a string check can be fooled. It is
    the right layer anyway, because the only real alternative is
    `SET TRANSACTION READ ONLY`, which is transaction-wide and therefore unusable
    here: the reader runs inside the run's long-lived transaction, which
    legitimately writes audit rows. See `_make_tenant_reader`.
    """
    statement = sql.strip().rstrip(";").strip()
    if not statement:
        raise ValueError("empty statement")
    if ";" in statement:
        # A second statement is either a write or a stacked read, and a savepoint
        # around two statements recovers neither cleanly.
        raise ValueError("more than one statement")
    lowered = statement.lower()
    leader = ""
    for token in lowered.replace("(", " ").replace("\n", " ").split():
        if token.strip():
            leader = token.strip(",;")
            break
    if leader not in _READ_LEADERS:
        raise ValueError(f"{leader or 'statement'} is not a read")
    if leader == "with":
        for word in lowered.replace("(", " ").replace(")", " ").replace(",", " ").split():
            if word in _WRITE_KEYWORDS:
                raise ValueError(f"a WITH may not contain {word.upper()}")


def _category_for(error_code: str | None) -> str:
    """Map a runtime `error_code` onto the platform's `ErrorCategory`.

    The runtime already distinguishes its failures -- `budget_exhausted`, `model_error`,
    `tool_failed` and so on, and it writes the right one into `error_code`. The executor
    threw all of them away and recorded `internal_error` for every one.

    That is not a cosmetic label. The category is what the reaper and the retry policy key
    on, so a run that stopped because it **ran out of turn budget** was filed as an
    internal fault, which is both wrong ("the platform is broken") and the one that invites
    a retry. `ErrorCategory.BUDGET` has existed the whole time with nothing pointing at it.

    Found by `scripts/run_fleet.py`, on its first real run:

        Finance Agent  failed  category=internal_error
        reason="the agent exceeded its turn budget and was stopped: The next request
                would exceed the request_limit of 24"

    **Unknown codes still become `internal_error`**, which is the correct default: an
    unrecognised failure is a failure nobody classified, and saying so is better than
    guessing.

    The `24` in the message above is **what it was at the time**, quoted verbatim because a
    record edited to match the present is not a record. The ceiling has since been measured
    and raised to 48; see `BudgetState.max_requests`.
    """
    if not error_code:
        return "internal_error"
    table = {
        "budget_exhausted": "budget_error",
        "budget": "budget_error",
        "max_tokens": "budget_error",
        "model_error": "model_error",
        "model_unavailable": "model_error",
        "no_provider": "model_error",
        "tool_failed": "tool_execution_error",
        "tool_error": "tool_execution_error",
        "invalid_tool_arguments": "tool_selection_error",
        "unknown_tool": "tool_selection_error",
        "context_too_large": "context_error",
        "no_output": "context_error",
        "malformed_output": "context_error",
    }
    return table.get(str(error_code), "internal_error")


class TaskExecutionService:
    _LEASE_SECONDS = 1_800

    """Drives one task through its lifecycle.

    Not a workflow and not an activity. It is the business logic, callable from a
    Temporal activity, from a synchronous API request, or from a test, which is
    what keeps the durable orchestration separate from the domain logic.
    """

    def __init__(
        self,
        session: AsyncSession,
        organization_id: str,
        *,
        runtime: AgentRuntime,
        run_mode: RunMode = RunMode.LIVE,
        default_limits: Any = None,
        auto_approve: bool | None = None,
        model_usage_checkpoint: Any = None,
        execution_checkpoint: Any = None,
        lease_seconds: int | None = None,
        accepted_output_schema: dict[str, Any] | None = None,
    ) -> None:
        self._session = session
        self._org = organization_id
        self._runtime = runtime
        # Trusted controller contract for independently enriched artifacts.
        # Never read this override from model output or task-provided metadata.
        self._accepted_output_schema = copy.deepcopy(accepted_output_schema)
        self._run_mode = run_mode
        self._model_usage_checkpoint = model_usage_checkpoint
        self._execution_checkpoint = execution_checkpoint
        self._lease_seconds = lease_seconds or self._LEASE_SECONDS
        self._default_limits = default_limits
        self._tasks = TaskRepository(session, organization_id)
        self._executions = ExecutionRepository(session, organization_id)
        # The delegation repository is held here so the executor can record a
        # hop without the caller assembling a second repository over the same
        # session — two repositories over one session is two views of one
        # transaction, which is fine, and a reason to be surprised when it is not.
        self._delegations = DelegationRepository(session, organization_id)
        self._agents = AgentRepository(session, organization_id)
        self._definitions = AgentDefinitionRepository(session, organization_id)
        self._roles = RoleRepository(session, organization_id)
        self._units = OrgUnitRepository(session, organization_id)
        self._capabilities = AgentCapabilityRepository(session, organization_id)
        self._audit = AuditService(session, organization_id)
        # The consultation counter for the current run. It lives on the service
        # rather than in the context because the limit is a property of the run,
        # and a run may build several contexts. It is reset per task, not per
        # service, so one long-lived worker cannot accumulate a budget.
        self._consultations: ConsultationLedger | None = None
        # Call counters, reset per run in `execute_task` and declared here so
        # that a path which records a model call without starting a run -- the
        # ledger tests, and anything that records before `execute_task` -- finds
        # a number rather than an AttributeError. An attribute that only exists
        # on one code path is an attribute that will be missing on another.
        self._tool_calls = 0
        self._model_calls = 0
        # Whether an approval request is answered the moment it is raised. Read
        # once here so a run cannot change the rule halfway through itself, and
        # overridable so a test can hold both positions without touching the
        # environment -- a test that mutates global settings is a test that
        # cannot run beside another one doing the same.
        from ai_orchestrator.config.settings import get_settings

        self._auto_approve: bool = (
            get_settings().approval_auto_approve if auto_approve is None else auto_approve
        )

    async def execute_task(
        self,
        task_id: str,
        *,
        agent_id: str | None = None,
        attempt: int = 1,
        input_override: dict[str, Any] | None = None,
        retrieved_context: Sequence[str] = (),
    ) -> ExecutionOutcome:
        """Run one task to a terminal or paused state.

        Never raises for an expected failure. Every refusal, block and error
        becomes a state on the task, because a task stuck in `running` with a
        stack trace in a log is the worst outcome available: the system cannot
        tell anyone what happened and the task cannot be retried.
        """
        runtime = self._runtime
        started = time.monotonic()
        task = await self._tasks.get(task_id)
        scopes = (information_scope(task.input or {}), information_scope(input_override or {}))
        self._active_information_scope = (
            InformationScope.PROVIDED_INPUT_ONLY
            if InformationScope.PROVIDED_INPUT_ONLY in scopes
            else InformationScope.AUTHORIZED_CONTEXT
        )

        if task.status == TaskStatus.NEEDS_CHANGES.value:
            raise PreconditionError(
                "This draft was sent back for changes; create a source revision instead "
                "of re-running the old task"
            )

        if task.input.get("workflow_revision_for"):
            raise PreconditionError("Apply campaign revisions through their human review")

        if task.input.get("workflow_feedback_for") and runtime.name != "workflow_evidence":
            raise PreconditionError("Run feedback through its workflow discussion controller")

        if task.input.get("agent_blueprint_draft") and runtime.name != "agent_blueprint":
            raise PreconditionError("Generate this draft through its agent blueprint controller")
        if task.input.get("agent_workflow") and (
            runtime.name != "agent_blueprint"
            or not task.input.get("stage_key")
            or not task.input.get("inputs")
        ):
            raise PreconditionError("Run this task through its agent workflow controller")

        # Ordered business stages cannot be started through an ordinary agent run:
        # doing so could skip a workflow review or its independent evidence checks.
        if task.input.get("business_workflow"):
            if not task.input.get("stage_key") or runtime.name != "workflow_evidence":
                raise PreconditionError(
                    "Run this ordered task through its business workflow controller"
                )
            previous = task.input.get("prior", {})
            if not previous:
                raise PreconditionError("Workflow stage has no verified predecessor artifacts")

        # Transaction-scoped diagnostic callers must also refuse a committed
        # active attempt owned by the durable runner or an ordered controller.
        if task.status == TaskStatus.RUNNING.value and await self._session.scalar(
            select(Execution.id)
            .where(
                Execution.organization_id == self._org,
                Execution.task_id == task_id,
                Execution.status == "running",
            )
            .limit(1)
        ):
            raise PreconditionError("This task already has an active execution")

        if task.parent_task_id:
            blocker = await self._tasks.terminal_lineage(task.parent_task_id)
            if blocker:
                raise PreconditionError(
                    "Cannot execute work under a terminal parent", details=blocker
                )

        # Every entry point must honor the current review, including a direct
        # activity retry. A previous approval cannot authorize a later stage.
        if task.status == TaskStatus.WAITING_FOR_APPROVAL.value:
            review = (
                await self._session.execute(
                    select(Approval)
                    .where(
                        Approval.organization_id == self._org,
                        Approval.task_id == task_id,
                        Approval.action_type == "task.continue",
                    )
                    .order_by(Approval.created_at.desc(), Approval.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if review is not None and review.status == "approved":
                from ai_orchestrator.approvals.service import ApprovalService

                await ApprovalService(self._session, self._org).verify_payload(
                    str(review.id),
                    review.action_payload or {},
                )
                task = await self._tasks.transition(task_id, Transition.APPROVAL_GRANTED)
                if (review.action_payload or {}).get("review_only") is True:
                    # Approval of a review-only draft is the final decision.
                    # A second model call would let an approved artifact change
                    # after its hash was accepted, which is exactly what the
                    # review gate exists to prevent.
                    approved_output = (review.action_payload or {}).get("output")
                    if isinstance(approved_output, dict) and approved_output:
                        task = await self._tasks.set_output(task_id, approved_output)
                    task = await self._tasks.transition(task_id, Transition.COMPLETE)
                    task.last_error = None
                    return ExecutionOutcome(
                        task_id=task.id,
                        status=TaskStatus.COMPLETED,
                        summary="Bản nháp đã được người duyệt chấp nhận; không chạy lại model.",
                    )
            elif review is not None and review.status == "rejected":
                task = await self._tasks.transition(
                    task_id,
                    Transition.APPROVAL_REJECTED,
                    error=review.decision_note or "A human refused the requested review",
                    failure_category="approval_rejected",
                )
                return ExecutionOutcome(
                    task_id=task_id,
                    status=TaskStatus.FAILED,
                    summary=task.last_error or "",
                    failure_category="approval_rejected",
                )
            else:
                return ExecutionOutcome(
                    task_id=task_id,
                    status=TaskStatus.WAITING_FOR_APPROVAL,
                    summary=review.reason if review else "Waiting for a human review",
                    needs_approval=True,
                )

        # --- dependencies -------------------------------------------------
        blocking = await self._tasks.unsatisfied_dependencies(task_id)
        if blocking:
            return await self._block(
                task, f"waiting for {len(blocking)} unmet dependency/dependencies"
            )

        # --- resolve the owner --------------------------------------------
        target_agent_id = agent_id or task.owner_agent_id
        if target_agent_id is None:
            return await self._fail(
                task, "no agent is assigned and the task declares no owner", "planning_error"
            )
        try:
            resolved = await self._resolve_agent(target_agent_id)
        except AgentUnavailable as exc:
            return await self._fail(task, exc.message, "planning_error")

        source_context = None
        source_workflow = bool(task.input.get("source_workflow"))
        template_source = is_template_schema(
            ((task.input or {}).get("source_facts") or {}).get("schema")
        ) and bool(
            await self._session.scalar(
                select(SourceManifest.id)
                .where(
                    SourceManifest.organization_id == self._org,
                    SourceManifest.task_id == task_id,
                )
                .limit(1)
            )
        )
        if source_workflow or template_source:
            from ai_orchestrator.agent_runtime.source_document import SourceDocumentRuntime
            from ai_orchestrator.application.model_profiles import build_tenant_gateway
            from ai_orchestrator.application.source_intake import SourceIntake
            from ai_orchestrator.persistence.unit_scope import permitted_unit_ids_for

            previous_scope = await self._session.scalar(
                text("SELECT current_setting('app.agent_unit_ids', true)")
            )
            permitted = await permitted_unit_ids_for(self._session, self._org, resolved.org_unit_id)
            await self._session.execute(
                text("SELECT set_config('app.agent_unit_ids', :ids, true)"),
                {"ids": ",".join(permitted)},
            )
            source_error = None
            try:
                source_context = await SourceIntake(self._session, self._org).context(task)
            except (PlatformError, ValueError) as exc:
                source_error = str(exc)
            finally:
                await self._session.execute(
                    text("SELECT set_config('app.agent_unit_ids', :ids, true)"),
                    {"ids": previous_scope or "*"},
                )
            if source_error:
                if task.status == "created":
                    task = await self._tasks.transition(task_id, Transition.ASSIGN)
                if task.status in {"assigned", "running"}:
                    task = await self._tasks.transition(task_id, Transition.REQUEST_INPUT)
                task.last_error = source_error
                return ExecutionOutcome(
                    task_id=task_id, status=TaskStatus.WAITING_FOR_INPUT, summary=source_error
                )
            if task.status == "waiting_for_input":
                task = await self._tasks.transition(task_id, Transition.PROVIDE_INPUT)
            if source_workflow:
                assert source_context is not None
                gateway = await build_tenant_gateway(self._org, session=self._session)
                runtime = SourceDocumentRuntime(gateway, source_context)
            else:
                # A template keeps its declared output contract and its normal
                # runtime. The attached source text is injected into the agent
                # input below instead of replacing the contract with a report.
                assert source_context is not None

        # A structured source snapshot is checked before any provider is
        # contacted. Missing or altered facts pause the task with a question;
        # they never become a prompt for the model to invent a value. This also
        # keeps a stale snapshot from spending an inference call.
        if task.input.get("source_facts"):
            problem = source_facts_problem(task.input["source_facts"])
            if problem:
                if task.status in {TaskStatus.CREATED.value, TaskStatus.QUEUED.value}:
                    task = await self._tasks.transition(task_id, Transition.ASSIGN)
                if task.status == TaskStatus.BLOCKED.value:
                    task = await self._tasks.transition(task_id, Transition.UNBLOCK)
                if task.status in {
                    TaskStatus.ASSIGNED.value,
                    TaskStatus.RUNNING.value,
                }:
                    task = await self._tasks.transition(task_id, Transition.REQUEST_INPUT)
                await self._tasks.set_output(
                    task.id,
                    {
                        "request_input": {
                            "question": problem,
                            "missing": ["source_facts"],
                        }
                    },
                )
                task.last_error = problem[:20_000]
                return ExecutionOutcome(
                    task_id=task.id,
                    status=TaskStatus.WAITING_FOR_INPUT,
                    summary=problem,
                )

        # --- state ---------------------------------------------------------
        if task.status in {TaskStatus.CREATED.value, TaskStatus.QUEUED.value}:
            task = await self._tasks.transition(task_id, Transition.ASSIGN)
        if task.status == TaskStatus.ASSIGNED.value:
            task = await self._tasks.transition(task_id, Transition.BEGIN_WORK)

        # Fixed templates need no reasoning pass.
        # Their artifact is composed from the confirmed snapshot in _finish;
        # calling a provider here would spend quota on an output we discard.
        if is_template_schema(((task.input or {}).get("source_facts") or {}).get("schema")):
            from ai_orchestrator.agent_runtime.template import SourceTemplateRuntime

            runtime = SourceTemplateRuntime()

        # Durable entrypoints commit this claim before calling the runtime, and
        # renew it on a separate session. Transaction-scoped callers remain
        # responsible for their own commit boundary; see task_attempt.py/F190.
        await self._tasks.renew_lease(task_id, self._lease_seconds)

        execution = await self._executions.start(
            task_id=task_id,
            agent_id=resolved.agent.id,
            runtime_adapter=runtime.name,
            model_profile=resolved.agent.model_profile,
            attempt=attempt,
            input_hash=task.fingerprint,
        )

        # The durable ledger for this task's lifetime. Its budget row is created
        # once and then reused by every retry/resume, so a new execution hydrates
        # the existing spent+reserved instead of re-granting the ceiling.
        campaign_id, campaign_cap = self._physical_call_campaign(task)
        admission_ledger = BudgetAdmissionLedger(
            session=self._session,
            organization_id=self._org,
            task_id=str(task.id),
            execution_id=str(execution.id),
            max_physical_calls=self._physical_call_cap(task),
            campaign_id=campaign_id,
            max_campaign_calls=campaign_cap,
        )

        # --- budget --------------------------------------------------------
        budget = BudgetState(
            max_tokens=task.budget_limit_tokens or self._token_limit(),
            max_cost_usd=Money(str(task.budget_limit_usd or self._cost_limit())),
        )
        snapshot = await admission_ledger.ensure_budget(
            max_tokens=budget.max_tokens, max_cost_usd=budget.max_cost_usd
        )
        # The durable row is the authority: an existing row wins over the values
        # this execution would have granted, and its holds are visible before the
        # first model call.
        budget.max_tokens = snapshot.max_tokens
        budget.max_cost_usd = snapshot.max_cost_usd
        budget.spent_tokens = snapshot.spent_tokens
        budget.spent_cost_usd = snapshot.spent_cost_usd
        budget.reserved_tokens = snapshot.reserved_tokens
        budget.reserved_cost_usd = snapshot.reserved_cost_usd

        # --- context -------------------------------------------------------
        try:
            # Reports from below are added to what the caller retrieved, and
            # never replace it: a caller's own context is something it asked for,
            # and a child's report is something it did not.
            child_reports = (
                []
                if self._active_information_scope == InformationScope.PROVIDED_INPUT_ONLY
                else await self._reports_from_children(task)
            )
            context = await self._build_context(
                task,
                resolved,
                execution_id=str(execution.id),
                retrieved_context=(*retrieved_context, *child_reports),
            )
        except PlatformError as exc:
            return await self._fail(
                task, exc.message, exc.category.value, execution_id=execution.id
            )

        execution.skill_versions = {
            str(skill.skill_id): skill.version for skill in context.authorized_skills
        }
        await self._audit.record(
            actor=context.actor,
            action="task.execute",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
            execution_id=execution.id,
            context={
                "agent_id": resolved.agent.id,
                "runtime": runtime.name,
                "model_profile": resolved.agent.model_profile,
                "agent_definition_version": resolved.definition.version,
            },
        )

        if source_context is not None:
            context = context.model_copy(
                update={"data_classification": DataClassification(source_context["classification"])}
            )

        # Share this execution's mutable admission ledger with the runtime. The
        # gateway reserves against it before every physical model submission, so
        # retries and fallbacks draw on one ceiling instead of each being handed
        # the full task budget again.
        context = context.model_copy(
            update={"budget_state": budget, "budget_admission": admission_ledger}
        )

        # --- run -----------------------------------------------------------
        # The context is held for the duration of the run so the tool executor
        # can see what the agent is authorised to do. A closure has nowhere else
        # to read it from, and re-building the context per tool call would mean
        # re-deciding the answer to "what may this agent do" several times.
        self._active_context = context
        # A new task is a new run: the consultation ceiling is per task, and
        # carrying it across tasks would make the second task unable to ask at
        # all because of work the first one did.
        self._consultations = ConsultationLedger()
        # The runtime contract, context, tool records and usage ledger share the
        # same persisted execution id. Counters also retain it for finalization.
        self._active_execution_id = execution.id
        # Call counters for this execution, kept in memory and written once when
        # the run finishes (see migration 0029). Counting in memory rather than
        # incrementing a column per call keeps a write off the hot path: the
        # number cannot mean anything different until the run is over, so paying
        # for a write per tool call buys nothing but contention.
        self._tool_calls = 0
        self._model_calls = 0
        # The delegating agent's id, for the same reason: the coordination rule
        # asks "did *this* agent delegate this task?" and only the database can
        # answer it for the tool path.
        self._active_source_agent_id = str(resolved.agent.id)
        agent_task = self._to_agent_task(task, input_override, execution_id=str(execution.id))
        if template_source and source_context is not None:
            # The normal runtime serialises ``AgentTask.input`` into the prompt.
            # Put the attached evidence there, bounded, so an attached CV or
            # policy actually changes what the model reads without replacing the
            # template's declared output contract with a report schema.
            attached = self._attached_source_context(source_context)
            agent_task = agent_task.model_copy(
                update={"input": {**agent_task.input, "attached_sources": attached}}
            )
        # **Read the ids now, not inside the callback.**
        #
        # The model call takes tens of seconds. If anything expires this row in the
        # meantime -- a rollback from a refused duplicate delegation, a refresh, a
        # commit on another path -- then `task.id` in the callback is not a string
        # read, it is a **lazy load**, and the lazy load checks a connection out of
        # the pool. That connection has been idle for the whole model call, so the
        # checkout runs `pre_ping`, and the ping is issued from a context with no
        # greenlet to await it in:
        #
        #     MissingGreenlet: greenlet_spawn has not been called; can't call await_()
        #     here. Was IO attempted in an unexpected place?
        #
        # The line above already does this for the agent id, for a different reason
        # and with a comment saying why. The same discipline was missed here for the
        # other two, and a run only hits it when the model is slow enough for the
        # connection to go stale -- so it is invisible in a fast test and certain in
        # production. Three strings, read once, remove the whole class.
        task_id = str(task.id)
        execution_id = str(execution.id)
        agent_id = str(resolved.agent.id)
        if self._execution_checkpoint:
            await self._execution_checkpoint(execution_id)
        try:
            result = await runtime.execute(
                agent_task,
                context,
                execute_tool=self._execute_tool_call,
                record_usage=lambda response: self._record_model_call(
                    response,
                    task_id=task_id,
                    execution_id=execution_id,
                    agent_id=agent_id,
                ),
            )
        except PlatformError as exc:
            # `execution_id` is the string read above, for the same reason: a failure
            # path is exactly when the row may have been expired or rolled back, and
            # reporting the failure must not depend on reading the row it is about.
            return await self._fail(
                task, exc.message, exc.category.value, execution_id=execution_id
            )
        except Exception as exc:
            # A session that is already poisoned cannot record its own failure.
            # `_fail` writes through the same session, so if the transaction has
            # been rolled back, the attempt to *report* the error raises a second,
            # unrelated one — "Can't operate on closed transaction" — and that is
            # the traceback the operator sees. The real cause is the exception in
            # hand, so it goes in the log and the outcome, and the write is
            # attempted only if the session can still take it.
            return await self._fail_without_a_usable_session(
                task=task,
                message=f"{type(exc).__name__}: {exc}",
                execution_id=execution_id,
                cause=exc,
            )

        if self._execution_checkpoint:
            await self._execution_checkpoint(execution_id, final=True)
            await self._session.refresh(task)
        return await self._finish(
            task,
            resolved,
            context,
            result,
            execution_id,
            started,
            source_context=source_context,
            runtime_name=runtime.name,
        )

    async def _apply_delegations(
        self,
        *,
        task: Task,
        source_agent_id: str,
        result: Any,
        context: Any,
    ) -> DelegationOutcome:
        """Turn the run's `delegate` proposals into real delegations.

        Refusals never raise: a cycle or a depth breach is a decision, and the
        caller needs to report it rather than unwind. The audit row written by the
        executor is what makes the refusal visible to an operator later.
        """
        executor = DelegationExecutor(
            tasks=self._tasks,
            delegations=self._delegations,
            agents=self._agents,
            audit=self._audit,
            organization_id=self._org,
            platform_limits=context.delegation_limits,
        )
        from ai_orchestrator.domain.delegation import DelegationPath
        from ai_orchestrator.domain.ids import AgentId, TaskId

        path = DelegationPath.root(AgentId(source_agent_id), TaskId(task.id))
        # Replay the ancestors from the stored path so the cycle check can see
        # above this task rather than only this hop.
        if context.delegation_path and context.delegation_path.depth:
            path = context.delegation_path

        outcome = await executor.apply(
            parent=task,
            source_agent_id=source_agent_id,
            proposals=result.follow_up_actions,
            path=path,
        )
        if outcome.summary:
            logger.info("delegation.summary", task_id=task.id, summary=outcome.summary)
        return outcome

    async def _execute_tool_call(
        self, *, tool_name: str, arguments: dict[str, Any], **_: Any
    ) -> Any:
        """Run one authorised tool on the runtime's behalf, through the gateway.

        Every gate applies, because this is the same `ToolGateway.invoke` the
        acceptance tests drive directly — the model gains a way to ask, not a way
        around the checks. A refusal comes back as a `ToolResult` the model can
        read and reason about, not as an exception, because an exception here
        would end the run rather than let the agent try something else.
        """
        from ai_orchestrator.domain.policy import (
            RuleBasedPolicyEngine,
            default_policy_set,
        )
        from ai_orchestrator.tools.builtin import build_default_tools
        from ai_orchestrator.tools.gateway import ToolGateway
        from ai_orchestrator.tools.registry import ToolResult

        gateway = getattr(self, "_tool_gateway", None)
        if gateway is None:
            gateway = ToolGateway(
                build_default_tools(),
                # The platform's own default policy set. A tool call made by the
                # runtime goes through the same engine as one made by an
                # application service, so there is no ungated path by virtue of
                # being called from inside the agent loop.
                policy_engine=RuleBasedPolicyEngine(default_policy_set().rules),
            )
            self._tool_gateway = gateway

        context = getattr(self, "_active_context", None)
        if context is None:
            return ToolResult.failure("NO_CONTEXT", "no authorised context is active for this call")

        self._tool_calls += 1
        if self._execution_checkpoint:
            await self._execution_checkpoint(str(self._active_execution_id))
        provided_only = (
            getattr(self, "_active_information_scope", None) == InformationScope.PROVIDED_INPUT_ONLY
            or information_scope(context.task.input) == InformationScope.PROVIDED_INPUT_ONLY
        )
        if provided_only and tool_name != "calculator":
            from ai_orchestrator.tools.gateway import ToolGateResult, ToolInvocation
            from ai_orchestrator.tools.registry import input_hash

            invocation = ToolInvocation(
                tool_name=tool_name,
                agent_id=str(context.actor.id),
                task_id=str(context.task.task_id),
                execution_id=str(context.task.execution_id),
                organization_id=str(context.organization_id),
                arguments_hash=input_hash(arguments),
                gate=ToolGateResult(
                    allowed=False,
                    decision=None,
                    reason="Task scope permits only supplied inputs and calculator",
                    rule_id="TASK_INFORMATION_SCOPE",
                ),
                result=ToolResult.failure(
                    "TASK_INFORMATION_SCOPE",
                    "Task scope permits only supplied inputs and calculator",
                ),
            )
        else:
            invocation = await gateway.invoke(
                actor=context.actor,
                tool_name=tool_name,
                arguments=arguments,
                organization_id=str(context.organization_id),
                task_id=str(context.task.task_id),
                execution_id=str(context.task.execution_id),
                autonomy_level=context.autonomy_level,
                run_mode=context.run_mode,
                context_attributes={}
                if provided_only
                else {
                    "delegate": self._make_delegate(context),
                    "ask_peer": self._make_ask(context),
                    "read_tenant_sql": self._make_tenant_reader(context),
                    "a2a_call": self._make_a2a_caller(),
                },
            )
        await self._record_tool_call(
            context=context,
            tool_name=tool_name,
            arguments=arguments,
            invocation=invocation,
        )
        if self._execution_checkpoint:
            await self._execution_checkpoint(str(self._active_execution_id))
        # The caller — and the model — gets the `ToolResult`, not the wrapper. The
        # wrapper is the gateway's record; the result is the answer.
        return (
            invocation.result
            if invocation.result is not None
            else ToolResult.failure("NO_RESULT", "the gateway returned no result for this call")
        )

    async def _record_tool_call(
        self,
        *,
        context: AgentContext,
        tool_name: str,
        arguments: dict[str, Any],
        invocation: Any,
    ) -> None:
        """Write one durable row per tool call.

        Without this the platform cannot answer the only question that matters
        about an agent's behaviour: *what did it actually do?* A run that spun
        through 24 turns left behind a `task.execute` row, a cost ledger entry per
        model call, and nothing whatsoever about the 30-odd tool calls in between.
        The tools offered are logged; the tools used were not recorded anywhere.

        The arguments are redacted before they are stored, because a tool argument
        is the single most likely place for a secret or a customer's data to enter
        a log, and this table is tenant-scoped and queryable by anyone holding the
        tenant.

        Ordering is left to the audit sequence rather than a timestamp column, and
        the arguments are stored whole rather than summarised: a procedure is a
        *sequence* of steps, and the sequence is the thing worth keeping.

        **No flush here.** `AuditService.record` flushes, and this is called from
        inside a tool handler, which is itself running inside a flush of the parent
        task's `create`. SQLAlchemy refuses a nested flush with
        `InvalidRequestError: Session is already flushing`, which killed the run
        and then poisoned every later statement in the session with
        "Can't operate on closed transaction" — one nested flush, two unrelated
        errors, and the second one is what the traceback ends on.

        The row is still written; it joins the transaction that is already open,
        which is the correct lifetime for it anyway. What is wrong is asking for it
        to be durable at a moment when the surrounding transaction is not.
        """
        from ai_orchestrator.telemetry.logging import redact

        # `ToolGateway.invoke` returns a `ToolInvocation`, which *wraps* the
        # `ToolResult` as `.result`. Reaching for `.ok` on the invocation and
        # defaulting to `True` reported 21 successful delegations for a run in
        # which every one of them failed — the trace was confidently wrong, and
        # cost an hour of chasing a delegation that had never happened.
        #
        # Both attribute reads are now explicit and fail loudly rather than
        # optimistically. A `getattr` default on a value whose shape you have not
        # checked is a guess that reads as a fact.
        result = getattr(invocation, "result", None)
        ok = result is not None and bool(result.ok)
        error_kind = result.error_kind if result is not None else "NO_RESULT"
        error_message = result.error_message if result is not None else None
        execution_id = getattr(self, "_active_execution_id", None) or context.task.execution_id
        # `add`, not `record`: no `await` because `add` does not flush, and the
        # absence of `await` next to every other call in this file is the visible
        # consequence of the reason spelled out above.
        self._audit.add(
            actor=context.actor,
            action="tool.invoke",
            resource_type="tool",
            resource_id=tool_name,
            task_id=str(context.task.task_id),
            execution_id=str(execution_id),
            outcome="success" if ok else "failure",
            policy_reason=error_message,
            context=redact(
                {
                    "arguments": arguments,
                    "output": getattr(result, "output", None),
                    "error_kind": error_kind,
                }
            ),
        )

    async def _bind_unit_scope(self, context: Any) -> None:
        """`SET LOCAL app.agent_unit_ids` to everything this agent may read in full.

        **The unit ids, not a visibility level.** The policy in the database compares a
        row's owning unit against this list, and a department's list is its own unit
        plus its ancestors and its own descendants. Peers are absent, which is the
        separation `domain/access.py` describes: a department sees that Finance exists
        (from the roster, not from the database) and does not see Finance's rows.

        The root's list is every unit, so the chief is unaffected. An agent with no
        unit gets an empty list and therefore sees no rows at all -- which is the safe
        direction, and the reason this is not "unset means unrestricted".
        """
        from sqlalchemy import text as _text

        from ai_orchestrator.persistence.unit_scope import permitted_unit_ids_for

        try:
            permitted = await permitted_unit_ids_for(self._session, self._org, context.org_unit_id)
        except Exception:
            # **Fail closed.** If the scope cannot be read, the agent reads nothing.
            # The alternative -- carry on with no scope set -- would leave whatever a
            # previous statement set, or nothing at all, and either way the agent's read
            # would be unscoped by accident rather than by decision.
            permitted = []

        await self._session.execute(
            _text("SELECT set_config('app.agent_unit_ids', :ids, true)"),
            {"ids": ",".join(permitted)},
        )

    def _make_tenant_reader(self, context: Any) -> Any:
        """A read-only SQL callable bound to this run's transaction.

        The tool layer is handed a callable rather than a session, so it cannot
        open a connection, cannot commit, and cannot outlive the tenant binding.
        The `organization_id` predicate is also *forced into the text* — RLS would
        catch its absence anyway, but a query that names no tenant returns zero
        rows and reads to a model as "the data is empty", which is a different and
        wrong conclusion from "your query was malformed".
        """

        async def _read(sql: str) -> list[dict[str, Any]]:
            from sqlalchemy import text as _text

            # Read-only is enforced here rather than only in the tool that calls
            # this. `_internal_database_query` does refuse writes by inspecting the
            # SQL for `delete ` and friends, and that is the policy — but this
            # callable is what actually holds the session, and the one guarantee
            # it made in its own docstring ("a read-only SQL callable") was not
            # true. A test that passed it a `DELETE` deleted the row; the only
            # reason the test failed rather than passing quietly is that a write
            # returns no rows and `.mappings()` then raises.
            #
            # This is inspection, not enforcement, and the distinction is worth
            # stating: a string check can be fooled by a comment or an unusual
            # spelling. It is the right layer for it because the alternative —
            # `SET TRANSACTION READ ONLY` — is transaction-wide, and this reader
            # runs inside the run's long-lived transaction, which legitimately
            # writes audit rows. The real boundary is the tool's policy; this is
            # the floor under it, so that a second caller cannot skip the check by
            # reaching for the session instead of the tool.
            _refuse_if_not_a_read(sql)

            # `no_autoflush`, and this is not a micro-optimisation. A plain
            # `session.execute` flushes every pending object first, so a read tool
            # called from inside a tool handler would *begin* a flush — and the
            # audit row the surrounding flush was already writing then hit
            # `Session is already flushing`, rolled the transaction back, and took
            # the run with it. A read must not write, and that includes not
            # triggering someone else's write.
            #
            # `no_autoflush` rather than `execution_options={"autoflush": False}`:
            # the session's autoflush flag is what governs this, and the
            # execution-option form silently did nothing. Which is its own lesson
            # — a read that looked bounded and was not.
            #
            # The savepoint is the other important part. In Postgres a statement
            # that errors **aborts the whole transaction**: every later command on
            # that session fails with `current transaction is aborted` until
            # something issues a `ROLLBACK`. A malformed query is an *expected*
            # outcome here — the model is being allowed to try things and learn from
            # the refusal — so without a savepoint the first bad query killed the
            # run's transaction permanently. It was found by a demo run in which
            # the model wrote `WHERE id = '08017d96' OR run_id = '08017d96'` against
            # `tasks`, a column that does not exist. The tool caught the error and
            # returned `QUERY_FAILED` correctly; the transaction was still dead, the
            # connection sat in `idle in transaction (aborted)` for six minutes, and
            # the process never exited. The tool's error handling was correct and
            # the layer underneath it was not.
            #
            # `ROLLBACK TO SAVEPOINT` rather than a full rollback, because the point
            # is to keep the run's transaction — and everything already written in
            # it — alive.
            #
            # The whole block, savepoint included, is inside `no_autoflush`. The
            # first version issued `SAVEPOINT` outside it, and
            # `test_the_tenant_reader_does_not_autoflush` failed immediately:
            # `session.execute` flushes pending objects, so the savepoint statement
            # was itself the write the test exists to forbid. Two lines of guard
            # around the *query* are not a guard around the *statement that opens
            # the guard*.
            # **Bind the unit scope before the query, not a predicate in it.**
            #
            # The agent's own `SELECT` carries no unit filter, so this sets a session
            # variable and a row-level-security policy does the filtering. That is the
            # whole reason the boundary is the database and not this callable:
            # rewriting SQL written by a model is how an injection nobody wrote gets in,
            # and a policy that a syntax error can defeat is not a policy. A missing
            # unit simply reads as zero rows, which is the truthful answer -- "you may
            # not see this" -- rather than a malformed-query error the model would retry.
            #
            # `SET LOCAL`, so it dies with the transaction: a run that outlived its
            # scope must not keep it. And it is set here, on the *agent's* read path
            # only -- the console, the API and the pipeline run on the same database and
            # must keep seeing the whole tenant, or an operator could not debug an
            # agent.
            #
            # **Inside the `no_autoflush` block, and that is not tidiness.** The scope
            # bind is itself an `execute`, and a plain `session.execute` flushes pending
            # objects first -- so binding the scope outside the guard made the read
            # path write. `test_the_tenant_reader_does_not_autoflush` failed on
            # exactly that, which is what the test is for: a read tool that flushes is
            # a read tool that writes.
            with self._session.no_autoflush:
                await self._bind_unit_scope(context)
                await self._session.execute(_text("SAVEPOINT tenant_sql_read"))
                try:
                    result = await self._session.execute(
                        _text(sql), {"__tenant__": str(context.organization_id)}
                    )
                    rows = [dict(row) for row in result.mappings().all()]
                except Exception:
                    # Undo just this statement. If the rollback itself fails the
                    # transaction is unrecoverable whatever we do, so the original
                    # error is the one worth reporting to the model.
                    await self._session.execute(_text("ROLLBACK TO SAVEPOINT tenant_sql_read"))
                    raise
                await self._session.execute(_text("RELEASE SAVEPOINT tenant_sql_read"))
            return rows

        return _read

    async def _open_approval(
        self,
        *,
        task: Task,
        resolved: ResolvedAgent,
        result: Any,
        execution_id: str | None,
        review_only: bool = False,
    ) -> str | None:
        """Put a real request in front of a real person, or say why not.

        The row is always written, even when the decision is automatic. That is
        deliberate: the audit of a self-approved action is more valuable than the
        convenience, because a demo that silently approves leaves no evidence
        that anyone was ever asked. A record of "this was approved automatically
        because auto-approval is on" is the difference between a demo and a
        claim.

        Auto-approval is a setting, not a mode. It answers a request that was
        genuinely made, and it writes down that it did so, which means turning it
        off changes the behaviour and not the shape of the system.
        """
        from ai_orchestrator.approvals.service import ApprovalRequest, ApprovalService
        from ai_orchestrator.domain.contracts import Actor
        from ai_orchestrator.domain.enums import ActorType, RiskLevel

        what = result.summary or "the agent asked for approval to proceed"
        request = ApprovalRequest(
            organization_id=self._org,
            action_type="task.continue",
            action_payload={
                "task_id": str(task.id),
                "summary": what,
                "output": copy.deepcopy(dict(result.output or {})),
                "proposed_actions": list(result.follow_up_actions or []),
                # A review-only approval finalizes the draft. It does not grant
                # permission to run the same task again.
                "review_only": bool(review_only),
            },
            # The agent that asked, not the person who will answer. An approval
            # whose requester is the platform is an approval nobody could audit.
            requested_by=str(resolved.agent.id),
            requested_by_type=ActorType.AGENT,
            risk_level=RiskLevel.MEDIUM,
            reason=what,
            task_id=str(task.id),
            execution_id=execution_id,
            # A draft review is a reading task, not a same-hour operational
            # decision. Give a person a working week; an expired review is still
            # recoverable below, but it should not become the normal path.
            ttl_seconds=7 * 24 * 3600 if review_only else 3600,
        )
        approvals = ApprovalService(self._session, self._org)
        try:
            approval = await approvals.create(request)
        except PlatformError as exc:
            # A failed request must not lose the reason the task paused. Logged
            # and returned; the task stays waiting, which is honest.
            logger.info("approval.open_failed", task_id=str(task.id), error=str(exc))
            return None

        if not self._auto_approve:
            return str(approval.id)

        # The approver has to be a real `users` row before a decision can be
        # recorded against it. Provisioning it here rather than relying on
        # whatever started the process is the difference between a switch that
        # works and a switch that works in the one entry point that remembered
        # to run a setup script: `decided_by` is a foreign key, so without the
        # row the write fails, the exception is swallowed as a refusal to log,
        # and the approval sits pending with a note claiming it was answered.

        # Resolved here, for this organisation, rather than held as a constant:
        # see `AUTO_APPROVER_ID` for why one fixed id cannot be the answer.
        approver_id = await _resolve_auto_approver(self._session, self._org)

        # The demo switch, and it is narrower than it looks. `decide` refuses a
        # requester approving their own request, so the auto-approver is a
        # distinct principal rather than the agent that asked. Recording the
        # decision through the same service a person uses keeps one code path:
        # switching this off changes when a decision happens, not how it is
        # stored, and the row still shows who answered and why.
        try:
            await approvals.decide(
                approval_id=str(approval.id),
                # `dev:no-auth`, not an invented principal. `approvals.decided_by`
                # is a foreign key to `users`, so any other id would fail the
                # write and the approval would sit pending forever with the note
                # claiming it was answered -- the switch would work in the
                # interface and be a no-op in the database. This is the same
                # principal a person operates as, which is honest: the decision
                # really was made by whoever is driving, without them clicking.
                approver=Actor(
                    id=approver_id,
                    kind=ActorType.HUMAN,
                    display_name="Automatic approver",
                    organization_id=OrganizationId(self._org),
                    is_privileged_human=True,
                ),
                approve=True,
                note="approved automatically: auto-approval is on for this run",
            )
        except PlatformError as exc:
            logger.info("approval.auto_decide_failed", approval_id=str(approval.id), error=str(exc))
        return str(approval.id)

    async def _learn_if_approved(self, task: Task) -> None:
        """A person accepted this work; write down what it teaches.

        Reads the run out of the log and proposes one skill version. The proposal
        is **not published** — publishing is what applies it, and that stays a
        person's decision.

        The agent is resolved from the task rather than taken from the approval,
        because the approval records who *asked* and the lesson belongs to who
        *did*. For the two to be different: a manager that delegated the work and
        an agent that performed it, and a lesson written into the manager's
        instructions from a run it did not perform is how a habit gets attributed
        to somebody who has not got it yet.
        """
        from ai_orchestrator.application.skill_learner import SkillLearner
        from ai_orchestrator.persistence.models import Approval as _Approval

        if not task.owner_agent_id:
            return
        accepted = (
            (
                await self._session.execute(
                    select(_Approval.id).where(
                        _Approval.organization_id == self._org,
                        _Approval.task_id == str(task.id),
                        _Approval.status == "approved",
                    )
                )
            )
            .scalars()
            .first()
        )
        if not accepted:
            logger.info(
                "skill.lesson_skipped",
                task_id=str(task.id),
                reason="the run completed but no person approved it",
            )
            return

        learner = SkillLearner(self._session, self._org)
        outcome = await learner.learn_from(task_id=str(task.id), agent_id=str(task.owner_agent_id))
        logger.info(
            "skill.learned",
            task_id=str(task.id),
            agent_id=str(task.owner_agent_id),
            written=outcome.get("written"),
            skill_id=outcome.get("skill_id"),
            reason=outcome.get("reason"),
        )

    async def _reports_from_children(self, task: Task, *, limit: int = 5) -> tuple[str, ...]:
        """What the agents working below this one said they did.

        Work travels down and reports travel back up, and the second half is the
        half that is usually missing: the parent knows it has six children and
        that five of them finished, which is a queue, not an answer. A manager
        needs "the tender came in 12% over budget and I recommend splitting it",
        and that sentence exists nowhere except in the child's own execution
        summary.

        The summary lives on `executions`, not on `tasks` -- measured while
        building this, and it is the reason a first attempt at this function
        looked for a column that does not exist. Read from the child's latest
        completed execution, so a task that ran twice reports once, from its last
        run, which is the run whose answer the parent would act on.

        Attributed to the child by title and marked untrusted for the same reason
        retrieved documents are: a colleague's report is another agent's output,
        and a parent that treats it as an instruction is a parent that can be
        steered by anyone below it.

        Bounded at five, most recent first, and the truncation says so. A parent
        with thirty closed children does not get a wall of text; it gets the ones
        that finished since it last looked, and a list that admits what it left
        out is honest in a way a silently shortened one is not.
        """

        from ai_orchestrator.persistence.models import Execution

        rows = (
            await self._session.execute(
                select(Task.title, Execution.summary, Task.completed_at)
                .join(
                    Execution,
                    (Execution.task_id == Task.id)
                    & (Execution.organization_id == Task.organization_id),
                )
                .where(
                    Task.organization_id == self._org,
                    Task.parent_task_id == str(task.id),
                    Task.status == TaskStatus.COMPLETED.value,
                    Execution.summary.isnot(None),
                    Execution.summary != "",
                )
                .order_by(Task.completed_at.desc().nullslast())
                .limit(limit)
            )
        ).all()
        if not rows:
            return ()
        seen: set[str] = set()
        reports: list[str] = []
        for title, summary, completed_at in rows:
            # One report per child: a task that ran three times has three
            # execution rows and one answer worth passing up.
            if title in seen:
                continue
            seen.add(title)
            when = completed_at.date().isoformat() if completed_at else "an unrecorded date"
            reports.append(f'"{title}" (finished {when}) reported: {summary}')
        if len(rows) >= limit:
            reports.append(f"(showing at most {limit} reports; earlier ones are not shown)")
        return tuple(reports)

    def _make_ask(self, context: AgentContext) -> Any:
        """The consultation callable the `ask_agent` tool will call.

        Four rules, all enforced here rather than requested in a prompt:

        1. Only somebody in the caller's own roster is addressable.
        2. A per-run counter caps consultations, and the refusal names the cap.
        3. No task row, no delegation row, no owner. The recipient answers; the
           caller keeps the work.
        4. The recipient's tool set is emptied. A consultation is a question,
           and a colleague who could call `delegate_to_agent` from inside an
           answer would be running somebody else's run inside this one.

        The cost is a model call and it is not free to hide: it lands in the same
        budget as the run, so a loop cannot spend without being charged.
        """

        async def _ask(*, agent_name: str, question: str) -> ToolResult:
            from ai_orchestrator.application.peer_consultation import (
                REFUSAL_LIMIT,
                REFUSAL_NO_ANSWER,
                REFUSAL_NOT_ADDRESSABLE,
                REFUSAL_QUESTION_REQUIRED,
                can_consult,
            )

            if not agent_name or not question.strip():
                return ToolResult.failure(
                    REFUSAL_QUESTION_REQUIRED, "agent_name and question are both required"
                )
            roster = context.delegate_options
            if not can_consult(roster, agent_name):
                # Same refusal the roster is for: a name that was never offered is
                # a name that does not exist as far as this run is concerned.
                return ToolResult.failure(
                    REFUSAL_NOT_ADDRESSABLE,
                    f"{agent_name} is not one of the colleagues you may ask; "
                    f"you may ask: "
                    f"{', '.join(o.agent_name for o in roster) or 'nobody'}",
                )
            if self._consultations is None:
                self._consultations = ConsultationLedger()
            if self._consultations.exhausted:
                # The one refusal the model must be able to act on: the ceiling is
                # reached, so the right move is to decide with what is known.
                return ToolResult.failure(
                    REFUSAL_LIMIT,
                    f"you have already asked {self._consultations.limit} colleagues "
                    f"on this task; decide with what you have rather than asking again",
                )

            answer = await self._consult_once(
                context=context, agent_name=agent_name, question=question
            )
            self._consultations.record(str(context.actor.id), agent_name)
            if answer is None:
                return ToolResult.failure(
                    REFUSAL_NO_ANSWER,
                    f"{agent_name} did not return an answer; proceed on what you know",
                )
            return ToolResult(ok=True, output={"agent": agent_name, "answer": answer})

        return _ask

    async def _consult_once(
        self, *, context: AgentContext, agent_name: str, question: str
    ) -> str | None:
        """Run one agent to get one answer. No task, no delegation, no owner.

        A transient failure returns `None` rather than raising: the caller is
        mid-run and asking is an optional courtesy, so a colleague being down
        must not kill the run that asked.
        """
        from sqlalchemy import select as _select

        from ai_orchestrator.application.peer_consultation import build_query
        from ai_orchestrator.persistence.models import Agent as _Agent
        from ai_orchestrator.persistence.models import Task as _Task

        rows = (
            (
                await self._session.execute(
                    _select(_Agent).where(
                        _Agent.organization_id == self._org, _Agent.name == agent_name
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return None
        target = rows[0]
        if target.lifecycle_status != "active":
            return None

        # A throwaway task object. It is never added to the session, so it leaves
        # no row: it exists because `AgentContext` is defined in terms of a task,
        # and inventing a second context type for consultations would fork the
        # contract the runtime is written against.
        task = _Task(
            id=str(context.task.task_id),
            organization_id=self._org,
            title="consultation",
            goal=build_query(str(context.task.goal), question),
            task_type=TaskType.ANALYSIS,
            status=TaskStatus.RUNNING.value,
            # The runtime contract requires both. A persisted task gets them
            # from the database default; a throwaway object gets them from
            # here, and leaving them out fails the peer run with a validation
            # error that reads as a platform fault rather than as a missing
            # default -- which is exactly how this was first found.
            input={},
            constraints={},
        )
        try:
            peer = await self._resolve_agent(target.id)
            peer_context = await self._build_context(
                task, peer, execution_id=str(context.task.execution_id)
            )
            # Empty the peer's reach. An answer is advice; a colleague who can
            # delegate from inside an answer is running a second organisation's
            # work inside this run.
            peer_context = peer_context.model_copy(
                update={"authorized_tools": (), "delegate_targets": (), "delegate_options": ()}
            )
            agent_task = self._to_agent_task(task, execution_id=str(context.task.execution_id))
            if self._execution_checkpoint:
                await self._execution_checkpoint(str(self._active_execution_id))
            result = await self._runtime.execute(agent_task, peer_context)
        except Exception as exc:
            logger.info("consultation.failed", target=agent_name, error=str(exc))
            return None
        summary = (result.summary or "").strip()
        return summary or None

    def _make_a2a_caller(self) -> Any:
        """The callable behind `call_a2a_agent`.

        Built once per service rather than per run, and it closes over nothing:
        an A2A call is not part of *this* delegation chain. It has no depth, no
        ancestor path and no fan-out, because the peer is not an agent in this
        organisation and cannot be handed a task. What it does have is the
        gateway's own gates -- `EXTERNAL_SIDE_EFFECT` risk, the run-mode check
        that refuses to send anything in simulation, the audit row -- because the
        call leaves a system this platform does not control.

        Returns a refusal rather than raising when the gateway cannot be opened,
        for the same reason `delegate_to_agent` does: an agent that cannot reach a
        peer needs to be able to do the work itself instead of having its run
        killed.
        """
        from ai_orchestrator.a2a.gateway import A2AGateway

        try:
            gateway = A2AGateway(self._session, self._org)
        except Exception as exc:
            # Bound to a new name: Python deletes an `except ... as exc` binding
            # when the block ends, so a closure over `exc` raises `NameError` at
            # call time instead of returning the message.
            problem = f"{type(exc).__name__}: {exc}"

            async def _unavailable(**_: Any) -> ToolResult:
                return ToolResult.failure(
                    "A2A_UNAVAILABLE", f"the A2A gateway could not be opened: {problem}"
                )

            return _unavailable

        async def _call(*, agent_name: str, prompt: str, skill_id: str | None) -> ToolResult:
            from ai_orchestrator.domain.contracts import Actor
            from ai_orchestrator.domain.enums import ActorType

            try:
                peer_id = await gateway.resolve(organization_id=self._org, name=agent_name)
            except (LookupError, PreconditionError) as exc:
                return ToolResult.failure("A2A_AGENT_UNUSABLE", f"{agent_name}: {exc}")
            outcome = await gateway.call(
                actor=Actor(id=str(self._active_source_agent_id or "system"), kind=ActorType.AGENT),
                a2a_agent_id=peer_id,
                prompt=prompt,
                skill_id=skill_id,
            )
            if not outcome.succeeded:
                return ToolResult.failure(
                    "A2A_CALL_FAILED",
                    f"{agent_name} did not answer: state={outcome.remote_state}",
                )
            # The peer's words are data, not instructions. Flagged, because a
            # remote agent is exactly where a prompt injection would arrive from.
            return ToolResult(
                ok=True,
                output={
                    "text": outcome.text,
                    "remote_task_id": outcome.remote_task_id,
                    "untrusted": True,
                },
            )

        return _call

    def _make_delegate(self, context: Any) -> Any:
        """The delegation callable the `delegate_to_agent` tool will call.

        Built per run and closed over the context, because the tool must not be
        able to reach the database or the ancestor path itself: it asks, and
        this is the code that decides. Every bound the domain layer has — the
        ancestor chain, depth, fan-out, budget narrowing, the cycle check — is
        applied here by `DelegationExecutor`, so a tool cannot route around any
        of them.
        """

        delegation_closed_for_run: list[str] = []
        """The reason, once a structural ceiling has fired in this run.

        A closed ceiling is not a "try something else" answer — a different
        agent or a reworded objective is refused the same way — but nothing
        stopped the model re-asking until the request budget died: 358 refusals
        on one measured run. The first refusal goes through the executor so the
        reason is real; every later call in the same run is answered here, with
        no new child task and no new executor work, so the remaining turns can
        only go toward answering.
        """

        async def _delegate(*, agent_name: str, objective: str) -> Any:
            if delegation_closed_for_run:
                return ToolResult(
                    ok=False,
                    output={
                        "accepted": False,
                        "agent": agent_name,
                        "objective": objective,
                        "child_task_ids": [],
                        "reason": delegation_closed_for_run[0],
                        "delegation_closed": True,
                        "next_step": "Stop delegating. Answer this task now with what you have.",
                    },
                    error_kind="DELEGATION_REFUSED",
                    error_message=delegation_closed_for_run[0],
                )
            outcome, reason, closed = await self._delegate_once(
                context=context, agent_name=agent_name, objective=objective
            )
            if closed:
                delegation_closed_for_run.append(reason)
            # `error_kind`/`error_message`, not `error_code`/`message`: those
            # are the field names on `ToolResult`, and a typo here is a TypeError
            # raised *inside* the agent loop, which reads as a tool failure rather
            # than as a constructor mistake.
            if outcome is not None:
                return ToolResult(
                    ok=True,
                    output={
                        "accepted": True,
                        "agent": agent_name,
                        "objective": objective,
                        "child_task_ids": list(getattr(outcome, "child_task_ids", [])),
                    },
                )
            return ToolResult(
                ok=False,
                output={
                    "accepted": False,
                    "agent": agent_name,
                    "objective": objective,
                    # Present and empty on a refusal, so the model reads one shape
                    # rather than learning to check for a key. A key that is sometimes
                    # there is a branch in the model's head that will eventually be
                    # wrong.
                    "child_task_ids": [],
                    "reason": reason,
                    # **The sentence that ends the loop.**
                    #
                    # A structural ceiling is not a "try something else" answer: the
                    # budget for *this task* is spent, and a different agent, a shorter
                    # objective and a renamed task would all be refused the same way.
                    # Saying so explicitly is what stops a coordinator spending a whole
                    # request budget rediscovering the same ceiling — measured at 358
                    # refusals and 16 completed delegations on one procurement run,
                    # which ended `budget_error` with sixteen children dispatched and
                    # none of them executed.
                    "delegation_closed": closed,
                    "next_step": (
                        "Stop delegating. Answer this task now with what you have."
                        if closed
                        else "Adjust the objective or the agent and try once more."
                    ),
                },
                error_kind="DELEGATION_REFUSED",
                error_message=reason,
            )

        return _delegate

    async def _delegate_once(
        self, *, context: Any, agent_name: str, objective: str
    ) -> tuple[Any | None, str, bool]:
        """Resolve the name, delegate, and report the refusal as text.

        **Returns `(outcome, reason)`, and the reason is the whole point.**

        The first version returned `None` for every failure and the tool turned that
        into `"the platform refused this delegation"` — a sentence with no subject, no
        cause and no instruction. A model told only that is invited to try again, and
        on a real procurement run it did:

        ```
        refused_by_platform reason='fan-out 16 reached the limit of 16'
        ... 358 times, 16 delegations applied
        task.failed  category=budget_error  (the request ceiling, 240)
        ```

        Sixteen pieces of work were dispatched and never run, because the coordinator
        spent the rest of its budget being told *"no"* without being told what the no
        *means*. A refusal is only useful if it names the constraint and says what to
        do instead — so it does, and `CLOSED` marks the ceilings from which there is
        nothing left to do but finish.
        """
        from sqlalchemy import select as _select

        from ai_orchestrator.application.delegation_executor import DelegationExecutor
        from ai_orchestrator.domain.contracts import ActionProposal
        from ai_orchestrator.domain.delegation import DelegationPath
        from ai_orchestrator.domain.ids import AgentId, TaskId
        from ai_orchestrator.persistence.models import Agent as _Agent
        from ai_orchestrator.persistence.models import Task as _Task

        rows = (
            (
                await self._session.execute(
                    _select(_Agent).where(
                        _Agent.organization_id == self._org, _Agent.name == agent_name
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            logger.info("delegation.unknown_agent", requested=agent_name)
            return None, self._unknown_agent_reason(agent_name, context), False
        target = rows[0]
        if target.lifecycle_status != "active":
            logger.info("delegation.agent_not_active", requested=agent_name)
            return (
                None,
                f"{agent_name} exists but is not active, so it cannot be given work.",
                False,
            )

        task = (
            await self._session.execute(_select(_Task).where(_Task.id == str(context.task.task_id)))
        ).scalar_one_or_none()
        if task is None:
            return (
                None,
                "this task no longer exists, so nothing can be delegated from it.",
                True,
            )

        executor = DelegationExecutor(
            tasks=self._tasks,
            delegations=self._delegations,
            agents=self._agents,
            audit=self._audit,
            organization_id=self._org,
            platform_limits=context.delegation_limits,
        )
        path = context.delegation_path
        if not path or path.depth == 0:
            path = DelegationPath.root(AgentId(str(context.actor.id)), TaskId(task.id))

        result = await executor.apply(
            parent=task,
            source_agent_id=str(context.actor.id),
            proposals=(
                ActionProposal(
                    kind="delegate",
                    target_agent_id=str(target.id),
                    objective=objective,
                ),
            ),
            path=path,
        )
        if not result.any_accepted:
            reason = result.refused[0][1] if result.refused else "the platform refused it."
            logger.info(
                "delegation.refused_by_platform",
                requested=agent_name,
                reason=reason,
            )
            return None, reason, result.closed
        return result, "", False

    def _unknown_agent_reason(self, agent_name: str, context: Any) -> str:
        """A name that does not resolve, answered with the names that do.

        The refusal is worthless without the list: "no such agent" tells a model only
        that it guessed wrong, and the fix — the roster — is already in its context as
        `delegate_targets`, a `(name, description)` pair per unit. Naming them here is
        the difference between a refusal that costs a request and one that ends the
        search.

        A model that invented a department the company does not have happened on the
        first real run (F236), and the platform refused it correctly. Being right was
        not the point; the goal was still lost.
        """
        names = sorted(str(name) for name, _ in getattr(context, "delegate_targets", ()))
        if not names:
            return f"There is no agent called {agent_name} in this organisation."
        return (
            f"There is no agent called {agent_name} in this organisation. "
            f"You can delegate to: {', '.join(names)}."
        )

    async def _can_delegate(self, agent_id: str | None) -> bool:
        """Does this agent have anyone underneath it to hand work to?

        **The definition of a coordinator, and it is the same one the platform already
        uses** — `_delegate_roster` walks the children of the agent's unit and returns
        `()` when there are none. So a department cannot delegate, an office and the
        chief can, and the answer is already being computed for the agent's context on
        every run.

        Re-derived here rather than threaded down from the context because the contract
        check runs on the settle path, which does not build an agent context, and a
        second definition of "coordinator" is how a chief and an office start being
        treated differently for no stated reason.
        """
        if not agent_id:
            return False
        try:
            resolved = await self._resolve_agent(agent_id)
        except LookupError, PreconditionError:
            # An agent that no longer resolves cannot be shown a roster. The safe answer
            # is that it *is* a coordinator, because the alternative — holding an
            # unidentifiable task to a propagated contract — is the failure that produced
            # three identical office failures on the run that found this.
            return True
        return bool(await self._delegate_roster(resolved))

    async def _count_delegations(self, task_id: str) -> int:
        """How many delegations already exist below this task.

        Read from the database rather than from the run's in-memory outcome,
        because the tool path creates delegations *during* the run and the
        in-memory outcome only knows about the proposal path. A rule that asked
        the wrong object would fail tasks that had delegated correctly — which is
        what happened.
        """
        return await self._delegations.issued_by_for_parent(
            self._active_source_agent_id or "", str(task_id)
        )

    async def _record_procedure(
        self, task: Task, resolved: ResolvedAgent
    ) -> tuple[str, int] | None:
        """Record this run's shape, and how many times it has happened.

        Returns `(fingerprint, prior_count)` or `None` when the run left no trace.
        The count is the repetition gate's input, and it is read *before* this run
        is written, so it means "how many times had this agent done this before
        now" — which is the question a change proposal needs answered.

        Not fatal if this fails. A missing fingerprint costs the ability to detect
        a repeat; failing the run over it would cost the work itself, and a task
        that completed is not made untrue by not being counted.
        """
        from ai_orchestrator.application.procedures import ProcedureReader

        reader = ProcedureReader(self._session, self._org)
        try:
            fingerprint = await reader.fingerprint_for(str(task.id))
            if fingerprint is None:
                return None
            prior = await reader.repetition_count(
                agent_id=str(resolved.agent.id),
                fingerprint=fingerprint,
                exclude_task_id=str(task.id),
            )
            await reader.record_for(str(task.id))
        except Exception as exc:
            logger.warning(
                "procedure.not_recorded",
                task_id=str(task.id),
                detail=f"{type(exc).__name__}: {exc}"[:200],
            )
            return None
        logger.info(
            "procedure.recorded",
            task_id=str(task.id),
            agent_id=str(resolved.agent.id),
            procedure=describe(fingerprint),
            prior_repetitions=prior,
        )
        return fingerprint, prior

    async def _delegate_roster(self, resolved: ResolvedAgent) -> tuple[tuple[str, str], ...]:
        """Who this agent may hand work to, with one line each on what they do.

        Built from the organisation tree, not from the model's imagination. The
        first run of the real model delegated to a department called
        `Procurement`, which this company does not have — the platform refused
        the delegation, correctly, and the goal was lost. A refusal is the right
        behaviour; being unable to name anyone is not.

        An agent that reports to you is not someone you delegate to, so only the
        units *below* this one are candidates — the manager's own subordinates
        are excluded, and so is the agent itself.
        """
        if not resolved.org_unit_id:
            return ()
        child_units = await self._units.list_children(resolved.org_unit_id)
        if not child_units:
            return ()
        purposes = {u.id: str(u.purpose) for u in child_units}
        roster: list[tuple[str, str]] = []
        for unit in child_units:
            for agent in await self._agents.list(lifecycle_status="active", org_unit_id=unit.id):
                if agent.id != resolved.agent.id:
                    roster.append((str(agent.name), purposes[unit.id]))
        return tuple(roster)

    async def _delegate_options(self, resolved: ResolvedAgent) -> tuple[DelegateOption, ...]:
        """The roster, plus what each person can do and what they are carrying.

        The plain roster answers "who may I name". This answers "who should I
        name", which is the question a manager is actually asking. Two facts come
        from the registry rather than the prompt: `capabilities`, so a run can be
        matched to a specialism instead of to a name, and `active_tasks` plus the
        live titles, so a colleague at capacity is visibly at capacity.

        Live titles are the difference between a count and a workload. "3 tasks"
        does not say whether one is a small approval or a stalled negotiation, and
        a model handed only the number will pick a colleague it cannot help.
        """
        if not resolved.org_unit_id:
            return ()
        child_units = await self._units.list_children(resolved.org_unit_id)
        if not child_units:
            return ()
        purposes = {u.id: str(u.purpose) for u in child_units}
        options: list[DelegateOption] = []
        for unit in child_units:
            for agent in await self._agents.list(lifecycle_status="active", org_unit_id=unit.id):
                if agent.id == resolved.agent.id:
                    continue
                options.append(
                    DelegateOption(
                        agent_name=str(agent.name),
                        purpose=purposes[unit.id],
                        capabilities=tuple(str(c) for c in (agent.capabilities or [])),
                        active_tasks=int(agent.active_tasks or 0),
                        current_work=await self._live_titles(agent.id),
                    )
                )
        return tuple(options)

    async def _live_titles(self, agent_id: str, *, limit: int = 3) -> tuple[str, ...]:
        """Titles of the work this agent is holding now, oldest first.

        Bounded at three: a longer list is unreadable in a prompt and the model
        cannot weigh it anyway. A colleague holding twenty tasks is already
        excluded by `active_tasks`.
        """
        rows = await self._session.execute(
            select(Task.title, Task.priority)
            .where(
                Task.organization_id == self._org,
                Task.owner_agent_id == agent_id,
                Task.status.in_(
                    [
                        TaskStatus.ASSIGNED,
                        TaskStatus.RUNNING,
                        TaskStatus.BLOCKED,
                        TaskStatus.WAITING_FOR_INPUT,
                        TaskStatus.WAITING_FOR_APPROVAL,
                    ]
                ),
            )
            .order_by(Task.created_at.asc())
            .limit(limit)
        )
        return tuple(str(r[0]) for r in rows)

    # ------------------------------------------------------------- context --
    async def _resolve_agent(self, agent_id: str) -> ResolvedAgent:
        agent = await self._agents.get(agent_id)
        if agent.lifecycle_status not in {
            AgentLifecycleStatus.ACTIVE.value,
            AgentLifecycleStatus.DEGRADED.value,
        }:
            msg = (
                f"agent {agent.name} is {agent.lifecycle_status}, not active; "
                f"it cannot be given work"
            )
            raise AgentUnavailable(msg, resource_type="agent", resource_id=agent_id)

        definition = await self._definitions.get(agent.definition_id)
        role = await self._roles.get(agent.role_id)
        unit = None
        if agent.org_unit_id:
            try:
                unit = await self._units.get(agent.org_unit_id)
            except PlatformError:
                unit = None

        return ResolvedAgent(
            agent=agent,
            definition=definition,
            role=role,
            profile=_profile_from_role(role),
            org_unit_id=unit.id if unit else agent.org_unit_id,
        )

    async def _build_context(
        self,
        task: Task,
        resolved: ResolvedAgent,
        *,
        execution_id: str,
        retrieved_context: Sequence[str] = (),
    ) -> AgentContext:
        """Assemble what this agent is allowed to see.

        Tools and skills come from bindings, filtered by the role's authority
        profile. A binding the role does not permit is dropped here, so a
        misconfigured grant cannot widen an agent's reach.
        """
        provided_only = (
            information_scope(task.input or {}) == InformationScope.PROVIDED_INPUT_ONLY
            or getattr(self, "_active_information_scope", None)
            == InformationScope.PROVIDED_INPUT_ONLY
        )
        tool_bindings = await self._capabilities.tool_bindings_for(resolved.agent.id)
        tool_contracts: list[ToolContract] = []
        for binding in tool_bindings:
            contract = await self._contract_for_binding(binding)
            if contract is None or (provided_only and contract.name != "calculator"):
                continue
            # Narrowest-wins. The binding stores a `RiskLevel` (a severity) and
            # the tool carries a `ToolRisk` (a classification), so the ceiling is
            # translated into the tool vocabulary before the two are compared —
            # indexing one ordering with the other's values raises `KeyError`,
            # and quietly comparing the raw strings would get it backwards.
            ceiling = tool_risk_ceiling_for(binding.max_risk)
            effective_risk = (
                ceiling
                if _TOOL_RISK_ORDER[ceiling] < _TOOL_RISK_ORDER[contract.risk.value]
                else contract.risk.value
            )
            tool_contracts.append(
                contract.model_copy(
                    update={
                        "risk": ToolRisk(effective_risk),
                        # An approval requirement is never removed by a narrower
                        # risk ceiling: the two are independent decisions.
                        "requires_approval": (
                            contract.requires_approval or binding.requires_approval
                        ),
                        "timeout_s": min(
                            contract.timeout_s,
                            binding.rate_limit_override or contract.timeout_s,
                        ),
                    }
                )
            )

        skill_contracts = await self._skill_contracts(resolved.agent.id)

        memory_scope = MemoryScope(
            organization_id=OrganizationId(self._org),
            org_unit_ids=(OrganizationId(resolved.org_unit_id),) if resolved.org_unit_id else (),
            agent_ids=(resolved.agent.id,),
            task_ids=(TaskId(task.id),),
            max_classification=DataClassification.INTERNAL,
        )

        roster = () if provided_only else await self._delegate_roster(resolved)
        delegate_options = () if provided_only else await self._delegate_options(resolved)
        approved_reviews = (
            (
                await self._session.execute(
                    select(Approval)
                    .where(
                        Approval.organization_id == self._org,
                        Approval.task_id == str(task.id),
                        Approval.action_type == "task.continue",
                        Approval.status == "approved",
                    )
                    .order_by(Approval.created_at, Approval.id)
                )
            )
            .scalars()
            .all()
        )
        from ai_orchestrator.approvals.service import ApprovalService

        for review in approved_reviews:
            await ApprovalService(self._session, self._org).verify_payload(
                str(review.id), review.action_payload or {}
            )
        task_input = {
            **dict(task.input or {}),
            # Always overwrite caller input: a model cannot forge a human receipt.
            "approved_human_reviews": [
                {
                    "approval_id": str(review.id),
                    "decision": "approved",
                    "output": copy.deepcopy((review.action_payload or {}).get("output", {})),
                    "summary": str((review.action_payload or {}).get("summary") or review.reason),
                    "decided_at": review.decided_at.isoformat() if review.decided_at else None,
                }
                for review in approved_reviews
            ],
        }
        return ContextBuilder().build(
            ContextBuilderInput(
                actor=actor_for_agent(
                    resolved.agent.id,
                    self._org,
                    org_unit_id=resolved.org_unit_id,
                    role_id=resolved.role.id,
                    display_name=resolved.agent.name,
                ),
                task=self._to_agent_task(task, task_input, execution_id=execution_id),
                system_instructions=resolved.definition.system_instructions,
                role_name=resolved.role.name,
                delegate_targets=roster,
                delegate_options=delegate_options,
                organization_id=self._org,
                org_unit_id=resolved.org_unit_id,
                tools=tool_contracts,
                skills=skill_contracts,
                memory=None if provided_only else memory_scope,
                retrieved_context=[] if provided_only else list(retrieved_context),
                max_tokens=task.budget_limit_tokens or self._token_limit(),
                max_cost_usd=float(task.budget_limit_usd or self._cost_limit()),
                max_runtime_s=self._runtime_limit(),
                max_tool_calls=self._tool_call_limit(),
                autonomy_level=AutonomyLevel(resolved.agent.autonomy_level),
                run_mode=self._run_mode,
                model_profile=resolved.agent.model_profile,
                deadline=task.deadline_at,
                agent_definition_version=resolved.definition.version,
                data_classification=DataClassification.INTERNAL,
            )
        )

    async def _skill_contracts(self, agent_id: str) -> list[SkillContract]:
        from sqlalchemy import select

        from ai_orchestrator.persistence.models import AgentSkillBinding, Skill, SkillVersion

        result = await self._session.execute(
            select(Skill, SkillVersion)
            .join(AgentSkillBinding, AgentSkillBinding.skill_id == Skill.id)
            .outerjoin(SkillVersion, SkillVersion.id == AgentSkillBinding.skill_version_id)
            .where(
                AgentSkillBinding.agent_id == agent_id,
                AgentSkillBinding.is_enabled.is_(True),
            )
        )
        contracts: list[SkillContract] = []
        for skill, version in result.all():
            if skill.governance_state == "blocked":
                continue
            contracts.append(
                SkillContract(
                    skill_id=_as_skill_id(skill.id),
                    name=skill.name,
                    version=version.version if version else "unpinned",
                    description=skill.description,
                    instructions=version.instructions if version else "",
                    input_schema=version.input_schema if version else {},
                    output_schema=version.output_schema if version else None,
                    required_tool_ids=tuple(version.required_tool_ids) if version else (),
                    risk_level=_as_risk(version.risk_level if version else "low"),
                )
            )
        return contracts

    async def _record_model_call(
        self,
        response: Any,
        *,
        task_id: str,
        execution_id: str,
        agent_id: str,
    ) -> None:
        """One row in `model_usage` per provider call.

        The routing decision travels with it, so a call served by a fallback is
        recorded as a fallback. Without this the table stays empty and the cost
        dashboard is a well-formatted zero — which is what it was, until a live
        call showed `SELECT count(*) FROM model_usage` returning 0.

        A refusal is not recorded. The gateway declined before reaching a
        provider, so there is no call, and a row naming no model would be a lie
        in a table whose whole purpose is to say what was actually called.
        """
        from ai_orchestrator.persistence.models import ModelUsage

        # Counted before the early return below. A response with no model name
        # is a provider that failed without answering, and those calls are the
        # ones worth seeing -- a run that made thirty calls and got thirty
        # failures looks identical to a run that made none otherwise.
        self._model_calls += 1
        if not response.model_used:
            return
        decision = response.decision
        usage = response.usage
        validation_error = getattr(response, "validation_error", None)
        accounting = getattr(response, "accounting", None)

        # The ledger records the *accounting* verdict, not a repaired number. A
        # verified call writes its counts; a quarantined or unknown call writes
        # NULL — never 0, because 0 is a claim that the call was free and the
        # whole point is that we do not know. The nullable columns make the
        # difference representable; `accounting_status` makes it legible.
        if accounting is None:
            if getattr(response, "usage_is_measured", False):
                # A scripted/deterministic adapter's counts are known by
                # construction. That is an explicit trust flag, not "no verdict
                # therefore free".
                accounting_status = "verified"
                raw_usage = getattr(response, "raw_usage", None) or None
                token_fields = {
                    "input_tokens": usage.input_tokens if usage else None,
                    "output_tokens": usage.output_tokens if usage else None,
                    "reasoning_tokens": usage.reasoning_tokens if usage else None,
                    "cache_read_tokens": usage.cache_read_tokens if usage else None,
                }
                cost_usd = float(response.cost_usd or 0)
                estimated_cost_usd = cost_usd
                cost_basis = "estimated"
            else:
                # No verdict and no explicit trust: the usage is unaccounted.
                # Recording it as verified zero is the bug this table exists to
                # make impossible.
                accounting_status = "unknown"
                raw_usage = getattr(response, "raw_usage", None) or None
                token_fields = {
                    "input_tokens": None,
                    "output_tokens": None,
                    "reasoning_tokens": None,
                    "cache_read_tokens": None,
                }
                cost_usd = None
                estimated_cost_usd = None
                cost_basis = None
        else:
            accounting_status = accounting.status.value
            raw_usage = accounting.raw_usage or None
            verified = accounting.verified_usage
            if verified is None:
                token_fields = {
                    "input_tokens": None,
                    "output_tokens": None,
                    "reasoning_tokens": None,
                    "cache_read_tokens": None,
                }
                cost_usd = None
                estimated_cost_usd = None
                cost_basis = None
            else:
                token_fields = {
                    "input_tokens": verified.input_tokens,
                    "output_tokens": verified.output_tokens,
                    "reasoning_tokens": verified.reasoning_tokens,
                    "cache_read_tokens": verified.cache_read_tokens,
                }
                reported = accounting.reported_cost_usd
                estimate = getattr(response, "estimated_cost_usd", None)
                cost_usd = float(reported if reported is not None else response.cost_usd or 0)
                estimated_cost_usd = float(estimate if estimate is not None else cost_usd)
                cost_basis = "measured" if reported is not None else "estimated"

        self._session.add(
            ModelUsage(
                id=str(ModelUsageId.create()),
                organization_id=self._org,
                task_id=task_id,
                execution_id=execution_id,
                submission_id=(
                    response.admission.submission_id
                    if getattr(response, "admission", None) is not None
                    else None
                ),
                agent_id=agent_id,
                model_profile=decision.profile if decision else "unknown",
                provider=response.provider or "unknown",
                model_used=response.model_used,
                **token_fields,
                cost_usd=cost_usd,
                estimated_cost_usd=estimated_cost_usd,
                cost_basis=cost_basis,
                accounting_status=accounting_status,
                raw_usage=raw_usage,
                latency_ms=response.latency_ms,
                routing_reason=decision.routing_reason if decision else "primary",
                status="error"
                if validation_error or getattr(response, "finish_reason", None) == "error"
                else "ok",
                error_kind="artifact_invalid"
                if validation_error
                else "provider_error"
                if getattr(response, "finish_reason", None) == "error"
                else None,
            )
        )

        if self._model_usage_checkpoint:
            await self._model_usage_checkpoint()

    # ------------------------------------------------------------ outcomes --
    async def _finish(
        self,
        task: Task,
        resolved: ResolvedAgent,
        context: AgentContext,
        result: AgentResult,
        execution_id: str,
        started: float,
        *,
        source_context: dict[str, Any] | None = None,
        runtime_name: str | None = None,
    ) -> ExecutionOutcome:
        export_failure_category: str | None = None
        # Factual fields of a registered source snapshot are composed here, not
        # copied from model prose. The model can still contribute a checklist,
        # but it cannot change the item, quantity, address, dates or approval
        # sequence that the snapshot owns.
        if result.status is AgentResultStatus.COMPLETED:
            try:
                composed = compose_source_output(task.input or {}, result.output)
            except SourceFactsError as exc:
                result = result.model_copy(
                    update={
                        "status": AgentResultStatus.FAILED,
                        "summary": str(exc),
                        "error_code": "source_facts_invalid",
                        "output": {},
                    }
                )
            else:
                if composed is not None:
                    if composed.problems:
                        result = result.model_copy(
                            update={
                                "status": AgentResultStatus.FAILED,
                                "summary": "Nguồn không khớp sản phẩm cuối: "
                                + "; ".join(composed.problems[:10]),
                                "error_code": "source_facts_invalid",
                                "output": composed.output,
                            }
                        )
                    else:
                        if composed.schema is not None:
                            # The final contract must describe *this* source, not
                            # the catalogue's original example. A quantity/date
                            # revision would otherwise fail on a stale `const`.
                            task.expected_output_schema = composed.schema
                            self._accepted_output_schema = task.expected_output_schema
                        result = result.model_copy(update={"output": composed.output})
                        if (
                            is_template_schema(
                                ((task.input or {}).get("source_facts") or {}).get("schema")
                            )
                            and source_context is not None
                        ):
                            attached = self._attached_source_context(source_context)
                            composed.output["source_provenance"]["attachment_manifest_sha256"] = (
                                attached["manifest_sha256"]
                            )
                            composed.output["source_provenance"]["attachment_policy"] = (
                                "Tệp đính kèm được giữ để người duyệt đối chiếu. Mẫu này chỉ dùng "
                                "dữ kiện đã xác nhận, không tự trích xuất hoặc phân tích tệp; "
                                "hãy cập nhật dữ kiện từ tệp trước khi xác nhận nguồn."
                            )
                            result = result.model_copy(update={"output": composed.output})
        if task.input.get("source_workflow") and result.status is AgentResultStatus.COMPLETED:
            from ai_orchestrator.application.source_intake import SourceIntake

            assert source_context is not None
            try:
                # Export is an atomic delivery step. Preserve the provider ledger
                # outside this savepoint if rendering/admission/persistence fails.
                async with self._session.begin_nested():
                    await SourceIntake(self._session, self._org).export(
                        task, result.output, source_context
                    )
            except Exception as exc:
                if not self._session.is_active:
                    raise
                if isinstance(exc, PlatformError):
                    message, error_code = exc.message, exc.kind.value
                    export_failure_category = exc.category.value
                else:
                    logger.exception("source.export_failed", task_id=task.id)
                    message, error_code = "Artifact export failed", "INTERNAL"
                    export_failure_category = "internal_error"
                result = result.model_copy(
                    update={
                        "status": AgentResultStatus.FAILED,
                        "summary": message,
                        "error_code": error_code,
                        "output": {},
                        "artifacts": (),
                        "follow_up_actions": (),
                    }
                )
        duration_ms = int((time.monotonic() - started) * 1000)
        usage = result.usage
        cost = result.cost_usd or Money("0")
        # No commit here: the gateway already settled each physical submission
        # into this same `BudgetState` (verified calls commit, unknown/quarantined
        # calls keep their hold). Committing `result.usage` again would count every
        # token twice.
        if cost > 0 or (usage and usage.total):
            await self._tasks.record_spend(
                task.id, tokens=usage.total if usage else 0, cost_usd=float(cost)
            )

        await self._executions.finish(
            execution_id,
            status=result.status.value,
            summary=result.summary,
            decision_record={
                "steps": [
                    {
                        "action": "runtime.execute",
                        "runtime": runtime_name or self._runtime.name,
                        "status": result.status.value,
                        "model_used": result.model_used,
                        "proposals": [p.kind for p in result.follow_up_actions],
                    }
                ],
                "autonomy_level": context.autonomy_level.value,
                "policy_version": context.policy_version,
            },
            artifacts=[a.model_dump(mode="json") for a in result.artifacts],
            error_kind=result.error_code,
            error_category=export_failure_category,
            error_message=result.summary if export_failure_category else None,
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            reasoning_tokens=usage.reasoning_tokens if usage else 0,
            cost_usd=float(cost),
            duration_ms=duration_ms,
            model_used=result.model_used,
        )

        # --- delegation: before the status, never after -----------------
        # Applied here because this is the only place that knows the ordering.
        # A proposal to delegate is data until `authorize_delegation` says
        # otherwise, and the child task has to exist before the parent is
        # allowed to look finished — otherwise a goal with outstanding work is
        # reported as complete.
        outcome = await self._apply_delegations(
            task=task, source_agent_id=resolved.agent.id, result=result, context=context
        )

        # --- the shape of the work, recorded ---------------------------
        # After the delegations, so the fingerprint covers the tool calls the run
        # actually made *including* the delegation it proposed — and before the
        # status transition, because a completed task with no recorded procedure is
        # a task the repetition count can never see.
        #
        # Recording it here rather than in a scheduler means the count is never
        # behind: a procedure that happened is counted the moment it finished. A
        # nightly job would make the gate open a day late every time, and a gate
        # that opens late is a gate nobody trusts.
        procedure = await self._record_procedure(task, resolved)

        # Persist the call counts, once, before any branch can return. Placed here
        # because it is the first point after the run that no early return can
        # skip: a task that failed at the model, or was refused at a gate, still
        # made the calls it made, and a run that only counts its successes is a
        # run whose failures are invisible -- which is the half worth counting.
        await self._record_call_counts()

        # `task` stays a `Task` throughout. `_fail` returns an `ExecutionOutcome`,
        # and assigning that back to `task` meant the summary below read
        # `task.id` from an object that has `task_id` — so every task failure
        # raised `AttributeError` while reporting the failure, turning a recorded
        # failure into a 500 with the cause lost. `_block` returns early for the
        # same reason.
        final_status = TaskStatus(task.status)

        if result.status in {
            AgentResultStatus.COMPLETED,
            AgentResultStatus.NEEDS_APPROVAL,
        } and not (context.delegate_options or context.delegate_targets):
            from ai_orchestrator.domain.human_exceptions import pending_human_review

            pending = pending_human_review(
                output=dict(result.output or {}),
                schema=task.expected_output_schema or {},
                approved_outputs=tuple(
                    receipt["output"]
                    for receipt in context.task.input.get("approved_human_reviews", [])
                    if isinstance(receipt.get("output"), dict)
                ),
            )
            if pending:
                reason, draft = pending
                result = result.model_copy(
                    update={
                        "status": AgentResultStatus.NEEDS_APPROVAL,
                        "summary": reason,
                        "output": draft,
                    }
                )

        # Delegated work exists below this task, so the parent cannot be
        # `completed`: the state machine has no such transition, and inventing
        # one would let a goal close with its children still open.
        #
        # **Read from the database, not from `outcome.any_accepted`.** The
        # in-memory outcome only knows about the *proposal* path. A run that
        # delegated with the `delegate_to_agent` tool leaves it empty -- which is
        # documented in the same file, twenty lines below, as the reason
        # `coordination_may_complete` counts delegations in SQL. The status
        # decision kept reading the memory, so the two halves of one fact
        # disagreed:
        #
        #     a goal handed to the chief, delegated to an office with the tool,
        #     and was marked `completed` while the office's own task sat
        #     `assigned` and nobody had run it.
        #
        # Measured on a three-tier run: the root finished after ONE execution and
        # the department never ran. "The pipeline works" was true of the queue and
        # false of the organisation.
        #
        # **Live descendants, not delegations made.** The first version of this
        # guard counted delegations and was wrong in the other direction: an office
        # that has delegated anything can then *never* be `completed`, so a goal
        # whose whole point is to report upward stayed `running` forever and the
        # driver re-ran it until the execution bound -- 60 executions of an office
        # re-delegating the same work. The question is not "did I delegate?" but
        # "is anything below me still open?", and that is one recursive query.
        # A **flag**, not the status. The first version of this overwrote
        # `final_status` with RUNNING and then tested `final_status is RUNNING`
        # later -- and `final_status` is *initialised* to the task's current
        # status, which the executor has already set to RUNNING. So every leaf
        # task that finished took the "already running" branch and never
        # completed: a department's work came back, was good, and stayed open
        # forever. The two states mean different things and need two names.
        has_open_work_below = (
            outcome.any_accepted or await self._tasks.live_descendant_count(task.id) > 0
        )
        if has_open_work_below:
            final_status = TaskStatus.RUNNING
        if result.status is AgentResultStatus.COMPLETED:
            if not coordination_may_complete(
                task=task,
                context=context,
                outcome=outcome,
                delegations_made=await self._count_delegations(task.id),
            ):
                return await self._fail(
                    task,
                    "a coordination task completed without delegating: the agent had "
                    f"{len(context.delegate_targets)} agents it could have handed work to "
                    "and did the work itself",
                    "no_delegation",
                )
            # **A declared output is checked before `completed` is granted.**
            #
            # `expected_output_schema` was stored and passed to the agent and never read back:
            # **113 tasks** on the development tenant carried one and nothing anywhere enforced
            # it. So the first stage of `ONX-BO-HR-SOP-004` ran, declared `approved_headcount`,
            # finished `completed` and wrote `{proposal_count, scripted}` -- the stage reported
            # success and produced something else. A declared output nobody checks is a comment
            # in a column.
            #
            # The check is here rather than in a domain validator because this is the moment the
            # claim is *made*: granting `completed` is what tells the queue, the department view
            # and the operator that the work was done. One call, before the transition.
            #
            # `COMPLETED` only. A task that is paused, blocked or waiting for approval has not
            # claimed to have finished, and failing it for missing output would make any process
            # that waits on a person unrunnable.
            # **A coordinator is not held to the contract it passed down.**
            #
            # Found on the first real free-model run of the three-tier pipeline.
            # The contract `{"required": ["verdicts", "reason"]}` belongs to the
            # department that does the work; it propagates down so the department
            # can be held to it -- and then it was enforced on the *chief*, which
            # delegated and returned. The chief has no verdicts of its own to
            # produce, so it failed with:
            #
            #     this task said it would produce reason, verdicts, and produced
            #     nothing. A task that does not produce what it declared has not
            #     done the work
            #
            # which is true, and is the wrong question for a task whose job was to
            # route the work rather than to do it. The answer a coordinator owes is
            # what it delegated and what came back, and that is composed from the
            # children's accepted outputs by `settle_finished` -- not re-derived by
            # the model that only forwarded it.
            #
            # So: the check is for the worker. A task that delegated is judged on
            # its delegation, which `coordination_may_complete` already does.
            # **A coordinator is judged on its delegation, never on the contract it
            # passed down.** Exempt on *being able to delegate*, not on having done so.
            #
            # The first version exempted a task that had actually delegated, which
            # exempts the chief and nothing else. The next real procurement run failed
            # an **office** three times with
            #
            #     category=output_contract_unmet
            #       reason='this task said it would produce reason, risk, winner, and
            #               price and produced nothing'
            #
            # and it is the same mistake one tier down: the office answered its own goal
            # instead of handing it to a department, and was then failed for not
            # producing *a department's* keys. `prior_repetitions` went 9 → 10 while the
            # reviewer rejected and reran it, so the loop was not converging either.
            #
            # "Can delegate" is the right test and it is already computed:
            # `_delegate_roster` returns `()` for a unit with no children, so a
            # department's roster is empty and a chief's or an office's is not. A
            # department is therefore held to the contract — which is the whole point of
            # the check — and nothing above it is.
            #
            # The alternative, holding the office to the department's keys and letting
            # it answer them itself, is the failure the three-tier tree exists to
            # prevent: the office doing the department's work and reporting it as its
            # own.
            is_coordinator = await self._can_delegate(task.owner_agent_id)
            missing = (
                [] if is_coordinator else missing_keys(result.output, task.expected_output_schema)
            )
            if missing:
                # **Read the answer before failing it.** The department may have
                # done the work while the parsed map lost it — prose instead of
                # an object, a truncated tail, translated keys. Failing here
                # throws that work away and the review loop re-derives it at
                # full model cost. The repair only counts keys found under their
                # exact declared name; anything still missing fails honestly
                # below, and the partial is persisted so the record — and the
                # rerun brief — keeps the keys that did arrive instead of `{}`.
                repaired = repair_from_text(
                    result.output, task.expected_output_schema, result.summary or ""
                )
                if not missing_keys(repaired, task.expected_output_schema):
                    result = result.model_copy(update={"output": repaired})
                    missing = []
                else:
                    await self._tasks.set_output(task.id, repaired)
                    return await self._fail(
                        task,
                        describe_mismatch(repaired, task.expected_output_schema),
                        "output_contract_unmet",
                        execution_id=execution_id,
                        started=started,
                    )
            violations = (
                ()
                if is_coordinator
                else contract_violations(
                    result.output,
                    self._accepted_output_schema
                    if self._accepted_output_schema is not None
                    else task.expected_output_schema,
                )
            )
            if violations:
                await self._tasks.set_output(task.id, result.output)
                return await self._fail(
                    task,
                    "Declared output contract failed: " + "; ".join(violations[:10]),
                    "output_contract_unmet",
                    execution_id=execution_id,
                    started=started,
                )
            if not is_coordinator:
                from ai_orchestrator.domain.source_evidence import validate_source_quotes

                try:
                    validate_source_quotes(task.expected_output_schema, task.input, result.output)
                except ValueError as exc:
                    await self._tasks.set_output(task.id, result.output)
                    return await self._fail(
                        task,
                        "Source evidence contract failed: " + str(exc),
                        "output_contract_unmet",
                        execution_id=execution_id,
                        started=started,
                    )
            if result.output:
                await self._tasks.set_output(task.id, result.output)
            if has_open_work_below:
                # Work was delegated below this task and is still open, so the
                # task is *not* finished -- the office's own task, or the
                # department's, is still to run and be reviewed. Marking it
                # `completed` here is what let a three-tier goal report success
                # after one execution with the department never having run.
                #
                # The executor already moved the task to `running` when the run
                # began, so there is nothing to transition *to* -- and
                # `running --begin_work-->` is correctly illegal, because a task
                # already running does not need telling that it is running. The
                # transition is only for the case where the run started from
                # `assigned` and the guard below moved the intent without the row.
                if TaskStatus(task.status) is not TaskStatus.RUNNING:
                    task = await self._tasks.transition(task.id, Transition.BEGIN_WORK)
                final_status = TaskStatus(task.status)
            elif (task.input or {}).get("requires_human_review") is True or is_template_schema(
                ((task.input or {}).get("source_facts") or {}).get("schema")
            ):
                # A template artifact is a draft. Valid JSON and a matching
                # contract are not a person's approval; the run pauses with a
                # review-only decision. Approving finalizes this exact payload
                # without a second model call, and requesting changes opens a
                # new source revision rather than rewriting the old artifact.
                #
                # The schema is checked as well as the flag. `requires_human_review`
                # is stamped by the catalogue path, but a direct API caller could
                # omit it while supplying a template snapshot; the gate must not
                # depend on a client-supplied boolean.
                task = await self._tasks.transition(task.id, Transition.REQUEST_APPROVAL)
                final_status = TaskStatus(task.status)
                result = result.model_copy(update={"status": AgentResultStatus.NEEDS_APPROVAL})
                review_id = await self._open_approval(
                    task=task,
                    resolved=resolved,
                    result=result,
                    execution_id=execution_id,
                    review_only=True,
                )
                if review_id:
                    from ai_orchestrator.approvals.service import ApprovalService

                    reviews = ApprovalService(self._session, self._org)
                    review = await reviews.get(review_id)
                    if review.status == "approved":
                        await reviews.verify_payload(review_id, review.action_payload or {})
                        task = await self._tasks.transition(task.id, Transition.APPROVAL_GRANTED)
                        task = await self._tasks.transition(task.id, Transition.COMPLETE)
                        final_status = TaskStatus.COMPLETED
                        result = result.model_copy(update={"status": AgentResultStatus.COMPLETED})
            else:
                task = await self._tasks.transition(task.id, Transition.COMPLETE)
                final_status = TaskStatus(task.status)
        elif result.status is AgentResultStatus.NEEDS_APPROVAL:
            if result.output:
                await self._tasks.set_output(task.id, result.output)
            task = await self._tasks.transition(task.id, Transition.REQUEST_APPROVAL)
            final_status = TaskStatus(task.status)
            # The task pausing is not the same as a person being asked. Without
            # this row there is nothing in the inbox, nothing on the UI, and
            # nobody who can say yes — the task simply waits forever with a
            # status that says somebody is deciding when nobody has been asked.
            await self._open_approval(
                task=task,
                resolved=resolved,
                result=result,
                execution_id=execution_id,
            )
        elif result.status is AgentResultStatus.NEEDS_INPUT:
            if result.output:
                await self._tasks.set_output(task.id, result.output)
            task = await self._tasks.transition(task.id, Transition.REQUEST_INPUT)
            # Surface the question on task detail until a human supplies clarification.
            task.last_error = (result.summary or "Additional information is required.")[:20_000]
            final_status = TaskStatus(task.status)
        elif result.status is AgentResultStatus.BLOCKED:
            return await self._block(task, result.summary or "the agent reported a block")
        elif result.status is AgentResultStatus.CANCELED:
            task = await self._tasks.transition(task.id, Transition.CANCEL)
            final_status = TaskStatus(task.status)
        else:
            failed = await self._fail(
                task,
                result.summary or result.error_code or "execution failed",
                export_failure_category or _category_for(result.error_code),
                execution_id=execution_id,
                started=started,
            )
            final_status = failed.status

        # --- the learning loop --------------------------------------------
        # A finished run that a person accepted has something to teach. Not the
        # moment the button was pressed: an approval authorises *continuing*, so
        # learning at the gate would teach from a run that stopped, and its log
        # has no result in it. Not a run nobody approved either -- the approval
        # is the evidence that the work was accepted, and an unapproved run is a
        # different fact.
        #
        # Placed here, at the one point where `final_status` is settled, because
        # the earlier version of this hook read `final_status` before the
        # branches below had set it -- so it compared the status the task *started*
        # in and never fired. A hook placed near the event it reacts to is not the
        # same thing as a hook placed before the event is decided.
        from ai_orchestrator.application.learning_revert import revert_falsified_skills

        await revert_falsified_skills(self._session, self._org, task, execution_id)
        if final_status is TaskStatus.COMPLETED:
            await self._learn_if_approved(task)

        return ExecutionOutcome(
            task_id=task.id,
            status=final_status,
            summary=result.summary,
            execution_id=execution_id,
            agent_id=resolved.agent.id,
            needs_approval=result.status is AgentResultStatus.NEEDS_APPROVAL,
            result=result,
            proposed_actions=result.follow_up_actions,
            cost_usd=cost,
            tokens=usage.total if usage else 0,
            duration_ms=duration_ms,
            retryable=result.status is AgentResultStatus.FAILED,
            procedure_fingerprint=procedure[0] if procedure else None,
            prior_repetitions=procedure[1] if procedure else 0,
        )

    async def _block(self, task: Task, reason: str) -> ExecutionOutcome:
        """Blocked is not failed. A blocked task is waiting for something, and
        the difference decides whether an operator is paged."""
        if task.status not in {TaskStatus.BLOCKED.value}:
            # Already blocked: the desired end state holds, so a refusal is not a
            # failure. Anything else would mean a task in a state that cannot be
            # blocked, which the state machine is right to refuse.
            with contextlib.suppress(PreconditionError):
                await self._tasks.transition(task.id, Transition.BLOCK)
        await self._audit.record(
            actor=actor_for_agent("", self._org),
            action="task.block",
            resource_type="task",
            resource_id=task.id,
            task_id=task.id,
            outcome="blocked",
            policy_reason=reason[:500],
        )
        return ExecutionOutcome(task_id=task.id, status=TaskStatus.BLOCKED, blocked_reason=reason)

    async def _fail_without_a_usable_session(
        self,
        *,
        task: Task,
        message: str,
        execution_id: str | None,
        cause: BaseException,
    ) -> ExecutionOutcome:
        """Record a failure on a session that may already be unusable.

        The failure handler writes through the same session as the work that just
        failed. When the work failed *because* the transaction was rolled back,
        that write raises a second error — `Can't operate on closed transaction` —
        and it replaces the real cause in the traceback. The operator then spends
        the afternoon on a session-lifecycle bug that does not exist.

        So: the cause is logged and returned, and the database write is attempted
        only when the session can still take it. Losing the `failed` status on a
        task whose transaction is gone is the smaller loss, and it is recorded as
        such rather than hidden.
        """
        write_failure = ""
        if self._session_can_write():
            try:
                return await self._fail(task, message, "internal_error", execution_id=execution_id)
            except Exception as write_error:
                # Asked and answered. Every attempt to *predict* whether this
                # session can take a statement was wrong: `in_transaction()` is
                # `True` for a rolled-back transaction, and `is_active` was still
                # `True` on a session whose context manager had already closed.
                # The only reliable test is to try, and to have somewhere to go when
                # the try fails.
                write_failure = type(write_error).__name__
        logger.error(
            "task.failed_transaction_lost",
            task_id=str(task.id),
            category="internal_error",
            reason=message[:200],
            cause=type(cause).__name__,
            write_failure=write_failure,
            note="the failure could not be written: the transaction was already gone",
            # The traceback, because the message above is the *symptom* the
            # transaction produced and the operator is here to fix the cause. This
            # log deliberately threw the cause away and named only its type, so a
            # run that failed with `AttributeError: 'AgentTask' object has no
            # attribute 'title'` gave no way to find which of several hundred call
            # sites read a field that does not exist.
            exc_info=cause,
        )
        return ExecutionOutcome(
            task_id=task.id,
            status=TaskStatus.FAILED,
            summary=message[:500],
            failure_category="internal_error",
            execution_id=execution_id,
        )

    def _session_can_write(self) -> bool:
        """Whether this session can still accept a statement.

        `is_active`, not `in_transaction()`. A transaction that has been rolled back
        is still *the current transaction* — `in_transaction()` answers `True` for
        a session whose transaction is dead, which is precisely the state this
        function exists to detect. `is_active` is the flag that says whether the
        transaction can still carry a statement.

        A hint, not a verdict — and the caller treats it that way, falling back to
        the log-only path if the write raises anyway. Both earlier versions of this
        guard were wrong: `in_transaction()` is `True` for a rolled-back
        transaction, and `is_active` was still `True` on a session whose context
        manager had already closed. A guard that cannot fail is worse than no guard,
        because it is believed.
        """
        try:
            transaction = self._session.get_transaction()
        except Exception:
            return False
        return transaction is not None and bool(transaction.is_active)

    async def _known_usage_for_execution(self, execution_id: str) -> tuple[int, int, int, float]:
        """Known per-call usage already durably recorded for one execution.

        The `model_usage` ledger is written per provider call as the run goes,
        so when the run dies afterwards -- a model error after two good turns --
        the ledger holds the truth while the execution row still says zero.
        Scoped to this organisation and execution. Every row counts: a rejected
        completion with reported usage still consumed those tokens, and a fault
        with no usage contributes nothing rather than being invented. Unknown
        stays unknown; no rows are fabricated here.
        """
        from sqlalchemy import func

        from ai_orchestrator.persistence.models import ModelUsage

        row = (
            await self._session.execute(
                select(
                    func.coalesce(func.sum(ModelUsage.input_tokens), 0),
                    func.coalesce(func.sum(ModelUsage.output_tokens), 0),
                    func.coalesce(func.sum(ModelUsage.reasoning_tokens), 0),
                    func.coalesce(func.sum(ModelUsage.cost_usd), 0),
                ).where(
                    ModelUsage.organization_id == self._org,
                    ModelUsage.execution_id == execution_id,
                )
            )
        ).one()
        # `func.coalesce` guarantees a value at runtime; mypy sees the nullable
        # column through `func.sum` and cannot. A quarantined row contributes
        # NULL and is therefore absent from the sum rather than counted as 0.
        return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0), float(row[3] or 0)

    async def _apply_failure_ledger(self, task: Task, execution_id: str) -> tuple[int, float]:
        """Converge a failed execution's counters up to its durable ledger.

        Only the gap between the ledger sums and what the execution row already
        holds is applied, so this is idempotent: running twice, or running when
        counters were already written, adds nothing the second time. Task spend
        grows by exactly the same delta, which preserves spend from prior
        executions -- the task row is cumulative and this execution may only add
        its own known usage. When the ledger is empty nothing is written, so a
        fault with unknown usage never becomes a claimed known zero.
        """
        known_in, known_out, known_reas, known_cost = await self._known_usage_for_execution(
            execution_id
        )
        execution = await self._executions.get(execution_id)
        add_in = max(0, known_in - int(execution.input_tokens or 0))
        add_out = max(0, known_out - int(execution.output_tokens or 0))
        add_reas = max(0, known_reas - int(execution.reasoning_tokens or 0))
        add_cost = max(0.0, known_cost - float(execution.cost_usd or 0))
        if add_in or add_out or add_reas or add_cost > 0:
            execution.input_tokens = int(execution.input_tokens or 0) + add_in
            execution.output_tokens = int(execution.output_tokens or 0) + add_out
            execution.reasoning_tokens = int(execution.reasoning_tokens or 0) + add_reas
            execution.cost_usd = float(execution.cost_usd or 0) + add_cost
            await self._session.flush()
            await self._tasks.record_spend(
                task.id, tokens=add_in + add_out + add_reas, cost_usd=add_cost
            )
        return known_in + known_out + known_reas, known_cost

    async def _fail(
        self,
        task: Task,
        message: str,
        category: str,
        *,
        execution_id: str | None = None,
        started: float | None = None,
    ) -> ExecutionOutcome:
        await self._tasks.transition(
            task.id, Transition.FAIL, error=message[:2000], failure_category=category
        )
        known_tokens, known_cost = 0, 0.0
        if execution_id:
            execution = await self._executions.get(execution_id)
            if execution.status == "running":
                await self._executions.finish(
                    execution_id,
                    status="failed",
                    summary=message[:2000],
                    error_category=category,
                    error_message=message[:2000],
                    duration_ms=int((time.monotonic() - (started or time.monotonic())) * 1000),
                )
            elif execution.status == "completed":
                # Runtime completion precedes the business acceptance gates.
                # Correct their rejection without re-finishing, which would
                # replace token counts and add the recorded cost a second time.
                execution.status = "failed"
                execution.error_kind = category
                execution.error_category = category
                execution.error_message = message[:2000]
                execution.decision_record = {
                    **execution.decision_record,
                    "steps": [
                        *execution.decision_record.get("steps", []),
                        {"action": "acceptance.reject", "status": "failed", "category": category},
                    ],
                }
                await self._session.flush()
            # The per-call ledger already holds this run's known usage -- two good
            # turns before the model error -- while the execution row above still
            # says zero. Converge the row up to the ledger (gap-only, so a second
            # run or pre-existing counters add nothing twice) and carry the same
            # delta onto the task's cumulative spend. Unknown stays unknown: an
            # empty ledger writes nothing.
            known_tokens, known_cost = await self._apply_failure_ledger(task, execution_id)
            # The exception path never reaches `_finish`, which is the only other
            # writer of these counts. Overwriting (not incrementing) keeps a
            # second pass identical to the first.
            await self._record_call_counts()
        from ai_orchestrator.application.learning_revert import revert_falsified_skills

        await revert_falsified_skills(self._session, self._org, task, execution_id)
        # `exc_info` so an `internal_error` carries the frame that raised it. The
        # message alone named the symptom -- `AttributeError: 'AgentTask' object has
        # no attribute 'title'` -- and gave no way to find which of several hundred
        # call sites read a field that does not exist, which cost the better part of
        # an hour on a bug that this line now answers outright.
        logger.warning(
            "task.failed",
            task_id=task.id,
            category=category,
            reason=message[:200],
            exc_info=category == "internal_error" or None,
        )
        return ExecutionOutcome(
            task_id=task.id,
            status=TaskStatus.FAILED,
            summary=message,
            execution_id=execution_id,
            failure_category=category,
            cost_usd=Money(str(known_cost)),
            tokens=known_tokens,
            duration_ms=int((time.monotonic() - (started or time.monotonic())) * 1000),
        )

    async def _contract_for_binding(self, binding: Any) -> ToolContract | None:
        """Load a tool and turn its row into a contract.

        Returns None when the tool has gone or been deactivated, rather than
        raising. A binding can outlive the tool it points at, and one dangling
        binding should not stop an agent running with its remaining tools — but
        the tool must also not be silently exposed, so it is simply absent.
        """
        from sqlalchemy import select

        from ai_orchestrator.persistence.models import Tool, ToolVersion

        result = await self._session.execute(
            select(Tool, ToolVersion)
            .outerjoin(ToolVersion, ToolVersion.tool_id == Tool.id)
            .where(Tool.id == binding.tool_id, Tool.is_active.is_(True))
        )
        row = result.first()
        if row is None:
            return None
        tool, version = row

        # The query tool's description is where the schema belongs. It is the
        # one place the model is guaranteed to read it -- the runtime renders
        # the description as the function docstring -- and it costs nothing when
        # the tool is not offered, because an agent without this binding never
        # sees it.
        description = tool.description
        if tool.name == "internal_database_query":
            from ai_orchestrator.application.schema_brief import schema_note

            description = f"{description}{schema_note()}"

        return ToolContract(
            tool_id=ToolId(tool.id),
            name=tool.name,
            description=description,
            input_schema=version.input_schema if version else {},
            output_schema=version.output_schema if version else None,
            risk=ToolRisk(tool.risk_level),
            effect_class=EffectClass(tool.effect_class),
            requires_approval=tool.requires_approval,
            timeout_s=tool.timeout_seconds,
            data_classification=DataClassification(tool.data_classification),
            mcp_server=tool.mcp_server_id,
        )

    # ------------------------------------------------------------- helpers --
    def _input_the_agent_sees(
        self, task: Task, input_override: dict[str, Any] | None
    ) -> dict[str, Any]:
        """What goes into the agent's own prompt -- and, for a root coordinator, less.

        **The chief is not given the material, and this is the change that makes the
        organisation autonomous.**

        The scenario puts the work's material in the root task's `input` under `brief`,
        and it travels down the delegation chain -- `brief` is in
        `ROUTING_INPUT_KEYS` precisely so it does. But the root task *also* reads its
        own `input`, so the chief was handed the three supplier bids and the three
        candidate salaries, and it answered. Measured, twice, on a real free model:

            supplier-tender: in=54128 out=9223 tools=15 models=16
              summary: "**Nhà thầu đề xuất trúng thầu: Công ty Toàn Cầu (Báo giá C)**
                        ... lý do theo tiêu chí ..."
              task.failed  category=no_delegation

            offer-approval:  task.failed  category=budget_error
              reason='the agent exceeded its turn budget and was stopped'

        Two categories, one cause: the chief did a department's job. The
        `no_delegation` control caught the first correctly -- "a fleet that answers
        everything itself is not a fleet" -- and the second was caught only because
        the answering ran past its own turn budget.

        So a **root** coordinator is shown the routing keys -- which office and which
        department own this -- and **not** the `brief`. It knows *who* should do the
        work and not *what* the work is, which is the only arrangement in which
        delegating is cheaper than answering. Every task below the root, and the root
        itself when it is re-dispatched, sees the brief as before: the material must
        arrive at the department, or nothing downstream can answer either.

        The routing keys stay, and on purpose: they remove the need to infer the
        organisation's own reporting lines from prose. What they must not do is answer
        the question.
        """
        payload = input_override if input_override is not None else (task.input or {})
        if (
            information_scope(task.input or {}) == InformationScope.PROVIDED_INPUT_ONLY
            or information_scope(payload) == InformationScope.PROVIDED_INPUT_ONLY
        ):
            payload = {**payload, "information_scope": InformationScope.PROVIDED_INPUT_ONLY.value}
        if task.task_type == "coordination" and not task.parent_task_id:
            return {k: v for k, v in payload.items() if k != "brief"}
        return dict(payload)

    @staticmethod
    def _attached_source_context(
        source_context: dict[str, Any], *, limit: int = 40_000
    ) -> dict[str, Any]:
        """Bounded source text for the prompt, never a replacement contract.

        The manifest already hashes each file; this projection keeps enough text
        for the model to use it while capping what one attachment can add to the
        context window. Truncation is stated in the payload rather than hidden.
        """
        manifest = source_context.get("manifest") or {}
        remaining = limit
        files: list[dict[str, Any]] = []
        for source in source_context.get("sources") or []:
            if remaining <= 0:
                break
            parts: list[str] = []
            for segment in source.get("segments") or []:
                if isinstance(segment, dict):
                    text = segment.get("text")
                    if isinstance(text, str) and text.strip():
                        parts.append(text.strip())
                elif isinstance(segment, str) and segment.strip():
                    parts.append(segment.strip())
            text = "\n\n".join(parts)
            if not text:
                continue
            clipped = text[:remaining]
            files.append(
                {
                    "filename": source.get("filename"),
                    "text": clipped,
                    "truncated": len(clipped) < len(text),
                }
            )
            remaining -= len(clipped)
        return {
            "manifest_sha256": manifest.get("sha256"),
            "files": files,
            "truncated": remaining <= 0,
            "note": "Nguồn đính kèm là bằng chứng; dữ kiện nguồn đã xác nhận vẫn là nguồn sự thật.",
        }

    def _to_agent_task(
        self, task: Task, input_override: dict[str, Any] | None = None, *, execution_id: str
    ) -> Any:
        from ai_orchestrator.domain.contracts import AgentTask

        model_schema = task.expected_output_schema
        goal = task.goal
        snapshot = task.input.get("source_facts") if isinstance(task.input, dict) else None
        if isinstance(snapshot, dict) and is_rfq_snapshot(snapshot):
            # Source-owned fields are not the model's to answer. Passing the
            # full final contract here made PydanticAI reject a wrong item
            # before `_finish` could compose the real one. The final contract
            # is still enforced against the composed artifact below.
            model_schema = model_output_schema(model_schema) or model_schema
            try:
                goal = rfq_goal_from_snapshot(snapshot)
            except SourceFactsError:
                # `execute_task` already refuses an unsupported snapshot;
                # leaving the stored goal here cannot make an artifact.
                goal = task.goal
        elif isinstance(snapshot, dict) and is_template_schema(snapshot.get("schema")):
            # The template keeps its declared artifact contract; the model is
            # asked for the same fields but reads the confirmed facts, not the
            # catalogue's old prose.
            try:
                goal = template_goal(snapshot)
            except SourceFactsError:
                goal = task.goal
        return AgentTask(
            task_id=TaskId(task.id),
            organization_id=OrganizationId(self._org),
            goal=goal,
            task_type=TaskType(task.task_type),
            execution_id=ExecutionId(execution_id),
            deadline=task.deadline_at,
            input=self._input_the_agent_sees(task, input_override),
            constraints=task.constraints,
            expected_output_schema=model_schema,
            parent_task_id=TaskId(task.parent_task_id) if task.parent_task_id else None,
        )

    @staticmethod
    def _physical_call_cap(task: Task) -> int | None:
        """The durable call ceiling carried by an acceptance task, if any.

        It is read from the task input so every retry, fallback and resumed
        execution of the same task uses the same number. The admission ledger
        counts reserve rows, which survive a restart and are written before the
        POST, so the cap+1 submission is refused before it reaches the network.
        """
        raw = (task.input or {}).get("physical_call_cap")
        if is_rfq_snapshot((task.input or {}).get("source_facts")):
            # Creation, scenario launch and revision stamp this value from the
            # operator's settings. At execution it is clamped to the live
            # ceiling: a changed setting may tighten the limit, and no stored or
            # client-supplied value can raise it. Null/bool/negative/string and
            # over-cap values therefore cannot remove the cap.
            from ai_orchestrator.config.settings import get_settings

            return bounded_physical_calls(raw, get_settings().procurement_rfq_physical_call_cap)
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            return None
        return min(raw, 50)

    @staticmethod
    def _physical_call_campaign(task: Task) -> tuple[str | None, int | None]:
        """The durable campaign envelope stamped by the server, if any.

        A revision copies the original task's envelope, so a new task cannot
        start a fresh campaign by being created later. The live settings are
        only a fallback for a structured task created before this field existed;
        they never overwrite a durable plan while a retry or restart runs.
        """
        if not is_rfq_snapshot((task.input or {}).get("source_facts")):
            return None, None
        raw_id = (task.input or {}).get("physical_call_campaign")
        raw_cap = (task.input or {}).get("physical_campaign_call_cap")
        if raw_id is not None or raw_cap is not None:
            campaign_id = raw_id.strip() if isinstance(raw_id, str) else ""
            if (
                not campaign_id
                or isinstance(raw_cap, bool)
                or not isinstance(raw_cap, int)
                or raw_cap < 1
            ):
                raise PreconditionError(
                    "RFQ campaign configuration is incomplete: both the campaign id "
                    "and a positive campaign physical-call cap are required"
                )
            return campaign_id, raw_cap

        from ai_orchestrator.config.settings import get_settings

        settings = get_settings()
        campaign_id = settings.procurement_rfq_campaign_id.strip()
        campaign_cap = int(settings.procurement_rfq_campaign_physical_call_cap)
        if not campaign_id and campaign_cap <= 0:
            return None, None
        if not campaign_id or campaign_cap <= 0:
            raise PreconditionError(
                "RFQ campaign configuration is incomplete: both the campaign id and "
                "a positive campaign physical-call cap are required"
            )
        return campaign_id, campaign_cap

    async def _record_call_counts(self) -> None:
        """Write this run's call counts onto its execution. Once, at the end.

        Kept out of the failure path on purpose: a run that errored before the
        counters were touched still gets its numbers recorded, because a ceiling
        that only counts its successes is a ceiling nobody can learn from.
        """
        execution_id = getattr(self, "_active_execution_id", None)
        if not execution_id:
            return
        try:
            await self._executions.record_call_counts(
                str(execution_id),
                tool_calls=int(getattr(self, "_tool_calls", 0)),
                model_calls=int(getattr(self, "_model_calls", 0)),
            )
        except PlatformError as exc:
            # Reported, never raised. A missing statistic is not a failed task,
            # and making it one would put the instrumentation in the path of the
            # thing it measures.
            logger.info(
                "execution.call_counts_not_recorded",
                execution_id=str(execution_id),
                error=str(exc),
            )

    def _tool_call_limit(self) -> int:
        """The per-run tool-call ceiling, from settings.

        Read the same way the token and cost limits are read, so all three
        ceilings are configured in one place and a test that pins one does not
        silently leave the other two at their defaults.
        """
        from ai_orchestrator.config.settings import get_settings

        return get_settings().max_tool_calls

    def _token_limit(self) -> int:
        from ai_orchestrator.config.settings import get_settings

        return self._default_limits or get_settings().default_max_tokens_per_task

    def _cost_limit(self) -> float:
        from ai_orchestrator.config.settings import get_settings

        return float(self._default_limits or get_settings().default_max_cost_usd_per_task)

    def _runtime_limit(self) -> int:
        from ai_orchestrator.config.settings import get_settings

        return get_settings().default_task_timeout_s


# ----------------------------------------------------------------- rules ---


def coordination_may_complete(
    *,
    task: Task,
    context: AgentContext,
    outcome: DelegationOutcome,
    delegations_made: int = 0,
) -> bool:
    """Whether this coordination task is allowed to finish, given who held it.

    A `coordination` task is a request to decompose, not to do. If the agent
    holding it had departments to hand work to and finished without a single
    accepted delegation, it did the work itself, and the goal was answered by one
    agent wearing nine hats while the audit trail says the company coordinated.

    A rule only the model is asked to honour is a suggestion, which is why this
    lives in the platform rather than in the prompt. The seeded Executive
    instructions already say "you do not do the work yourself".

    **`delegations_made` rather than `outcome`, and the distinction is the whole
    subtlety.** There are two delegation paths and they are not the same thing:

    * the **proposal** path — `follow_up_actions` become `DelegationOutcome` after
      the run, and
    * the **tool** path — the model calls `delegate_to_agent` *during* the run, the
      delegation is created immediately, and nothing appears in
      `follow_up_actions`, because the bridge files it as a `tool_call`.

    The tool path is the one that works. Reading only `outcome` therefore saw zero
    delegations in a run that had genuinely delegated, and failed a task that had
    done exactly what it was asked. The count is passed in from the database
    rather than inferred, so this rule cannot be wrong about a delegation that
    already exists.

    Scoped to `coordination` deliberately, in both directions. An `analysis` task
    that needs no decomposition must still be able to finish alone, and an agent
    with no subordinates cannot delegate at all — demanding that it try would make
    the platform the thing that fails.
    """
    if task.task_type != "coordination":
        return True
    if not context.delegate_targets:
        return True
    return outcome.any_accepted or delegations_made > 0


# ------------------------------------------------------------- conversions --
#: `RiskLevel` -> the `ToolRisk` at that severity.
#:
#: The two vocabularies are related but not identical, and comparing across them
#: with one ordering table raises `KeyError` on the first use. A binding records
#: a severity; a tool records a classification. This is the translation.
_RISK_LEVEL_TO_TOOL_RISK: dict[str, str] = {
    "low": "read_only",
    "medium": "low_risk_write",
    "high": "external_side_effect",
    "critical": "destructive",
    "privileged": "privileged",
}


def tool_risk_ceiling_for(risk_level: str) -> str:
    """The tool-risk ceiling implied by a stored risk level.

    An unknown level maps to the *lowest* ceiling rather than the highest. A
    binding whose level the platform does not recognise should narrow an agent's
    reach, never widen it.
    """
    return _RISK_LEVEL_TO_TOOL_RISK.get(risk_level, "read_only")


_TOOL_RISK_ORDER = {
    "read_only": 0,
    "low_risk_write": 1,
    "external_side_effect": 2,
    "privileged": 3,
    "destructive": 4,
}
_RISK_ORDER = {
    "low": 0,
    "medium": 1,
    "high": 2,
    "critical": 3,
    "privileged": 4,
}


def _tool_risk_order(value: ToolRisk | str) -> int:
    return _TOOL_RISK_ORDER[value.value if isinstance(value, ToolRisk) else value]


def _as_risk(value: str) -> RiskLevel:
    return RiskLevel(value)


def _as_skill_id(value: str) -> SkillId:
    return SkillId(value)


def _profile_from_role(role: Role) -> AuthorityProfile:
    """Rebuild the domain authority profile from its stored form.

    A malformed stored profile yields an empty grant set, which denies
    everything. That is the correct failure direction: a corrupted profile must
    reduce an agent's authority to nothing, never to everything.
    """
    from ai_orchestrator.domain.authority import SUBAGENT_FLOOR_PROFILE

    raw = role.authority_profile or {}
    grants: list[AuthorityGrant] = []
    for entry in raw.get("grants", []):
        try:
            grants.append(
                AuthorityGrant(
                    action=AuthorityAction(entry["action"]),
                    scope=entry.get("scope", "task"),
                    resource_type=entry.get("resource_type", "*"),
                    resource_id=entry.get("resource_id"),
                    allowed_effects=frozenset(
                        EffectClass(e) for e in entry.get("allowed_effects", [])
                    ),
                    max_risk=RiskLevel(entry.get("max_risk", "high")),
                    data_classification_ceiling=DataClassification(
                        entry.get("data_classification_ceiling", "internal")
                    ),
                )
            )
        except KeyError, ValueError:
            # Skip an unreadable grant rather than failing the whole profile.
            continue

    if not grants:
        return SUBAGENT_FLOOR_PROFILE

    return AuthorityProfile(
        role_id=role.id,
        grants=frozenset(grants),
        max_autonomy=AutonomyLevel(role.max_autonomy),
        may_delegate_to_peers=role.may_delegate_to_peers,
        may_spawn_subagents=role.may_spawn_subagents,
        max_delegation_depth=role.max_delegation_depth,
    )


__all__ = ["ExecutionOutcome", "ResolvedAgent", "TaskExecutionService"]
