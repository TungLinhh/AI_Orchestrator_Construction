"""Task endpoints.

Task creation is the platform's main entry point, so it carries the two
properties that matter: it is idempotent on a client-supplied key, and it
returns immediately. The work is not done here — a workflow does that — because
an HTTP request must not be held open for work that can take minutes and wait on
a human.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ai_orchestrator.api.deps import (
    ApiContext,
    check_idempotency,
    get_context,
    idem_key,
    page_params,
    paginate,
    require_body_tenant,
    store_idempotency,
)
from ai_orchestrator.api.health import bump
from ai_orchestrator.domain.admission import bounded_physical_calls
from ai_orchestrator.domain.demo_identity import DEMO_IDENTITY_FIELD, demo_identity
from ai_orchestrator.domain.enums import ActorType
from ai_orchestrator.domain.errors import ValidationError
from ai_orchestrator.domain.ids import AgentId, TaskId
from ai_orchestrator.domain.output_contract import schema_from_fields
from ai_orchestrator.domain.rfq_source import RFQ_SOURCE_SCHEMA, source_snapshot
from ai_orchestrator.domain.task_information import information_scope
from ai_orchestrator.domain.template_source import is_template_schema, template_snapshot
from ai_orchestrator.persistence.repositories.task import (
    DelegationRepository,
    ExecutionRepository,
    TaskRepository,
)


def apply_rfq_execution_limits(
    task_input: dict[str, Any], *, inherit_from: Mapping[str, Any] | None = None
) -> None:
    """Stamp the server-owned RFQ ceilings onto a task.

    The browser may send a cap, a campaign id or a campaign ceiling. None of
    them are authoritative. A new task gets the live operator values; a source
    revision passes the original input as ``inherit_from`` so it keeps the same
    durable campaign and per-task cap instead of minting a fresh quota. Doing
    this in one helper means creation, scenario launch and revision apply the
    same rule rather than three near-copies.
    """
    from ai_orchestrator.config.settings import get_settings

    settings = get_settings()
    inherited_cap = (inherit_from or {}).get("physical_call_cap")
    if (
        inherited_cap is not None
        and not isinstance(inherited_cap, bool)
        and isinstance(inherited_cap, int)
        and inherited_cap >= 1
    ):
        task_input["physical_call_cap"] = min(inherited_cap, 50)
    else:
        task_input["physical_call_cap"] = bounded_physical_calls(
            None, settings.procurement_rfq_physical_call_cap
        )

    inherited_campaign = (inherit_from or {}).get("physical_call_campaign")
    inherited_campaign_cap = (inherit_from or {}).get("physical_campaign_call_cap")
    if inherited_campaign is not None or inherited_campaign_cap is not None:
        if (
            isinstance(inherited_campaign, str)
            and inherited_campaign.strip()
            and isinstance(inherited_campaign_cap, int)
            and not isinstance(inherited_campaign_cap, bool)
            and inherited_campaign_cap >= 1
        ):
            task_input["physical_call_campaign"] = inherited_campaign.strip()
            task_input["physical_campaign_call_cap"] = inherited_campaign_cap
            return
        # A revision must not repair a broken original plan by reading the
        # current settings: that would mint a new campaign for old work.
        raise ValidationError(
            "The original task's RFQ campaign plan is incomplete; refusing to "
            "create a revision under a different campaign"
        )

    campaign_id = settings.procurement_rfq_campaign_id.strip()
    campaign_cap = int(settings.procurement_rfq_campaign_physical_call_cap)
    if not campaign_id and campaign_cap <= 0:
        task_input.pop("physical_call_campaign", None)
        task_input.pop("physical_campaign_call_cap", None)
        return
    if not campaign_id or campaign_cap <= 0:
        raise ValidationError(
            "RFQ campaign configuration is incomplete: set both a campaign id and a "
            "positive campaign physical-call cap, or neither"
        )
    task_input["physical_call_campaign"] = campaign_id
    task_input["physical_campaign_call_cap"] = campaign_cap


router = APIRouter(tags=["tasks"])


class TaskInformationRequest(BaseModel):
    @field_validator("input", check_fields=False)
    @classmethod
    def validate_information_scope(cls, value: dict[str, Any]) -> dict[str, Any]:
        information_scope(value)
        return value


class CreateTaskRequest(TaskInformationRequest):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=255)
    goal: str = Field(min_length=1, max_length=20_000)
    task_type: str = "execution"
    owner_agent_id: str | None = None
    org_unit_id: str | None = None
    parent_task_id: str | None = None
    priority: str = "normal"
    input: dict[str, Any] = Field(default_factory=dict)
    constraints: dict[str, Any] = Field(default_factory=dict)
    expected_output_schema: dict[str, Any] | None = None
    budget_limit_usd: float | None = Field(default=None, ge=0)
    budget_limit_tokens: int | None = Field(default=None, ge=0)
    deadline_at: str | None = None
    # Two agents asking for the same work is refused unless it is explicit.
    allow_parallel: bool = False
    # Start a durable workflow. Off for a dry run or a test.
    start_workflow: bool = True
    organization_id: str | None = None


class TaskInputRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    clarification: str = Field(min_length=1, max_length=20_000)


class CreateDelegationRequest(TaskInformationRequest):
    model_config = ConfigDict(extra="forbid")

    target_agent_id: str
    objective: str = Field(min_length=1, max_length=20_000)
    input: dict[str, Any] = Field(default_factory=dict)
    constraints: dict[str, Any] = Field(default_factory=dict)
    budget_limit_usd: float | None = Field(default=None, ge=0)
    budget_limit_tokens: int | None = Field(default=None, ge=0)
    organization_id: str | None = None


class AddDependencyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    depends_on_task_id: str
    dependency_type: str = "finish_to_start"


def _task_dict(task: Any) -> dict[str, Any]:
    return {
        "id": task.id,
        "title": task.title,
        "goal": task.goal,
        "task_type": task.task_type,
        "status": task.status,
        "priority": task.priority,
        "requester_id": task.requester_id,
        "requester_type": task.requester_type,
        "owner_agent_id": task.owner_agent_id,
        "org_unit_id": task.org_unit_id,
        "parent_task_id": task.parent_task_id,
        "fingerprint": task.fingerprint,
        "input": task.input,
        "output": task.output,
        "constraints": task.constraints,
        "budget_limit_usd": (
            float(task.budget_limit_usd) if task.budget_limit_usd is not None else None
        ),
        "spent_usd": float(task.spent_usd),
        "spent_tokens": task.spent_tokens,
        "attempt_count": task.attempt_count,
        "deadline_at": task.deadline_at.isoformat() if task.deadline_at else None,
        "workflow_id": task.workflow_id,
        "workflow_run_id": task.workflow_run_id,
        "last_error": task.last_error,
        "failure_category": task.failure_category,
        "created_at": task.created_at.isoformat(),
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
    }


async def _requester_id(ctx: ApiContext) -> str | None:
    """The `users.id` this request should be attributed to, or `None`.

    `tasks.requester_id` is a foreign key to `users.id`, so it can only ever hold a
    real user. The control plane authenticates with a *service* principal
    (`svc:control-plane`) and agents have rows in `agents`, not `users` — so writing
    the actor's id into this column produced a foreign-key violation, which the
    repository then reported as a deduplication conflict. Every task created over
    HTTP came back as `409 an equivalent task was created concurrently`, which sends
    the caller to look for a duplicate they never made.

    `None` is the right answer, not a placeholder: the column is nullable precisely
    because work can be requested by something that is not a person. The actor is
    still recorded — in `requester_type`, and in every event this create emits — so
    nothing about who asked is lost.

    **And `ActorType.HUMAN` is not sufficient either**, which is the second half of
    the same lesson. With authentication off the principal is a human *stand-in*:
    `no_auth_principal` builds `ActorType.HUMAN` deliberately, because the Approve
    button has to work for a person at a browser. Its id is `dev:no-auth`, and a
    `users` row for it is provisioned by `scripts/seed_local_operator.py` into
    **one** organisation — the one holding the dossier catalogue. So in every other
    tenant the id is a human id with no `users` row, and the insert failed
    `fk_tasks_requester_id_users`.

    Measured as: every task created from the page in a tenant other than the
    provisioned one came back `VALIDATION ... a database integrity rule was
    violated`, with a hint about a column the reader never touched. The foreign key
    is the authority on who exists, so it is what is asked. One `SELECT` on the
    create path, and the page works in any organisation rather than one.
    """
    if ctx.actor.kind is not ActorType.HUMAN:
        return None

    from sqlalchemy import select

    from ai_orchestrator.persistence.models import User

    actor_id = str(ctx.actor.id)
    exists = await ctx.session.execute(
        select(User.id).where(
            User.organization_id == ctx.organization_id,
            User.id == actor_id,
        )
    )
    return actor_id if exists.scalar_one_or_none() is not None else None


@router.post("/tasks", status_code=status.HTTP_201_CREATED)
async def create_task(
    body: CreateTaskRequest, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Create a task and return immediately.

    The event is written in the same transaction as the task, so a committed task
    is always announced. The workflow is started after the commit: starting it
    inside the transaction would let a workflow observe a task that then rolls
    back.
    """
    require_body_tenant(body.model_dump(), ctx)
    payload = body.model_dump(exclude={"start_workflow", "organization_id"})
    key = idem_key(request)

    replayed = await check_idempotency(ctx, key=key, operation="create_task", payload=payload)
    if replayed is not None:
        return {**replayed["response"], "idempotent_replay": True}

    repo = TaskRepository(ctx.session, ctx.organization_id)
    # The catalogue is the authority for a task that names a scenario. The
    # browser sends only the key; it cannot substitute a brief, weaken the
    # contract, or claim an offline fixture identity. A changed brief is a new
    # source revision, not a silent edit of the confirmed snapshot.
    task_input = dict(body.input)
    expected_output_schema = body.expected_output_schema
    # A client-supplied identity is never trusted, even for a task that names no
    # scenario. Remove it first and only the server may write it back.
    task_input.pop(DEMO_IDENTITY_FIELD, None)
    scenario_key_provided = "scenario_key" in task_input
    scenario_key = task_input.get("scenario_key")
    if scenario_key_provided:
        from ai_orchestrator.application.scenarios import by_key

        if not isinstance(scenario_key, str) or not scenario_key.strip():
            raise ValidationError("scenario_key must name a catalogue scenario")
        scenario = by_key(scenario_key)
        if scenario is None:
            raise ValidationError("scenario_key does not name a catalogue scenario")
        if body.goal != scenario.goal:
            if scenario.source_facts:
                raise ValidationError(
                    "The brief differs from the confirmed source snapshot; create a new "
                    "source revision instead of editing the facts silently"
                )
            raise ValidationError(
                "The brief differs from the catalogue scenario; submit the catalogue "
                "brief or create an ordinary task from free text"
            )
        canonical_schema = schema_from_fields(scenario.expected_output)
        if (
            body.expected_output_schema is not None
            and body.expected_output_schema != canonical_schema
        ):
            raise ValidationError("The declared output contract does not match the scenario")
        expected_output_schema = canonical_schema
        # The identity is derived from the canonical entry after the checks
        # above, so a forged value cannot survive and an accepted task always
        # carries the exact identity the runtime re-verifies.
        task_input[DEMO_IDENTITY_FIELD] = demo_identity(
            scenario.key, scenario.goal, canonical_schema
        )
        if scenario.source_facts:
            facts = scenario.source_facts.get("facts")
            schema = scenario.source_facts.get("schema")
            if not isinstance(facts, dict):
                raise ValidationError("The scenario source snapshot is incomplete")
            if schema == RFQ_SOURCE_SCHEMA:
                snapshot = source_snapshot(facts)
                # The RFQ campaign ceiling is an RFQ acceptance control. A HR
                # or quote template has no campaign and must not inherit it;
                # doing so would either mint a hidden RFQ campaign or refuse a
                # perfectly ordinary template task.
                apply_rfq_execution_limits(task_input)
            elif is_template_schema(schema):
                snapshot = template_snapshot(schema, facts)
                # Public template artifacts are drafts for a person to read.
                # Valid JSON is not approval: the run stops for review and a
                # request for changes creates a new source revision.
                task_input["requires_human_review"] = True
            else:
                raise ValidationError("The scenario source snapshot has an unknown schema")
            # Who triggered this run is part of the provenance, not a claim about
            # which factual values they edited. The facts themselves remain the
            # catalogue snapshot and are checked by hash.
            snapshot["confirmed_by"] = str(ctx.actor.id)
            snapshot["confirmed_actor_kind"] = ctx.actor.kind.value
            task_input["source_facts"] = snapshot
    deadline = None
    if body.deadline_at:
        from datetime import datetime

        try:
            deadline = datetime.fromisoformat(body.deadline_at)
        except ValueError as exc:
            msg = f"deadline_at is not an ISO 8601 timestamp: {body.deadline_at}"
            raise ValidationError(msg, details={"field": "deadline_at"}) from exc

    # **No owner means the chief.** A task with nobody to do it is a row the queue
    # will never drain: `POST /tasks/{id}/run` refuses it with "assign one first", and on
    # the page that refusal arrived as "The task exists but nothing is running it" right
    # after the person pressed Run with a roster that had failed to load. Measured, not
    # hypothetical — the picker shipped as "loading agents…" with nothing behind it (F266),
    # and every such press made an orphan.
    #
    # The chief is the root unit's head, not a name: a name is a second definition of who
    # is on top, and two definitions of that is how the page and the platform disagree.
    owner_agent_id = body.owner_agent_id or await _chief_agent_id(ctx)
    task = await repo.create(
        title=body.title,
        goal=body.goal,
        task_type=body.task_type,
        requester_id=await _requester_id(ctx),
        requester_type=ctx.actor.kind.value,
        owner_agent_id=owner_agent_id,
        org_unit_id=body.org_unit_id,
        parent_task_id=body.parent_task_id,
        priority=body.priority,
        input=task_input,
        constraints=body.constraints,
        expected_output_schema=expected_output_schema,
        budget_limit_usd=body.budget_limit_usd,
        budget_limit_tokens=body.budget_limit_tokens,
        deadline_at=deadline,
        allow_parallel=body.allow_parallel,
    )
    bump("tasks_created_total")

    response = _task_dict(task)
    if not body.owner_agent_id:
        response["owner_defaulted_to_chief"] = True
    await store_idempotency(
        ctx,
        key=key,
        operation="create_task",
        payload=payload,
        resource_id=task.id,
        response=response,
    )

    if body.start_workflow:
        # Started *after* the transaction commits, and this handler's session is
        # still open — so a workflow that observes the task must not be able to
        # observe a task that then rolls back. Temporal is the durable queue; the
        # commit is what makes the row real.
        #
        # `start_workflow` was a declared field that nothing read. Every task created
        # over HTTP sat in `created` forever, and the caller got a `201` — a
        # successful-looking response to a request that quietly did nothing. That is
        # worse than refusing the request, because the caller has no way to tell.
        started = await _start_workflow_for(ctx, task)
        response["workflow"] = started

    return response


async def _chief_agent_id(ctx: ApiContext) -> str | None:
    """The root unit's head agent, or `None` when the tree has no head.

    `None` is a real answer, not a failure: a tenant mid-seed has units without heads,
    and the task is then created ownerless exactly as before. The refusal at run time
    ("assign one first") is what protects that case, and it still does.
    """
    from sqlalchemy import select as _select

    from ai_orchestrator.persistence.models import Agent as _Agent
    from ai_orchestrator.persistence.models import OrgUnit as _OrgUnit

    root = (
        (
            await ctx.session.execute(
                _select(_OrgUnit).where(
                    _OrgUnit.organization_id == ctx.organization_id,
                    _OrgUnit.parent_id.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    if root is None or not root.head_agent_id:
        return None
    agent = (
        (
            await ctx.session.execute(
                _select(_Agent).where(
                    _Agent.organization_id == ctx.organization_id,
                    _Agent.id == root.head_agent_id,
                    _Agent.lifecycle_status == "active",
                )
            )
        )
        .scalars()
        .first()
    )
    return str(agent.id) if agent is not None else None


async def _start_workflow_for(ctx: ApiContext, task: Any) -> dict[str, Any]:
    """Start the task's workflow, and report honestly if it did not start.

    The result is returned *in the response* rather than logged and forgotten. A
    caller that asked for work to begin and got a refusal needs to know which it was,
    and a boolean in a log line six frames deep is not something a browser tab can
    act on.
    """
    from ai_orchestrator.workflows.client import start_task_workflow

    result = await start_task_workflow(
        {"task_id": str(task.id), "organization_id": ctx.organization_id}
    )
    if result.started:
        return {
            "started": True,
            "workflow_id": result.workflow_id,
            "note": result.reason or "",
        }
    # Not an exception. The task exists and is committed; what failed is the
    # dispatch. Raising here would roll the task back and lose work the caller
    # legitimately asked for, so the row stays and the reason travels with it.
    return {
        "started": False,
        "reason": result.reason or "the workflow engine did not accept the task",
        "note": "the task exists but nothing is running it; start it from the task",
    }


@router.get("/tasks")
async def list_tasks(
    include_archived: bool = False,
    status_filter: str | None = None,
    owner_agent_id: str | None = None,
    parent_task_id: str | None = None,
    page: tuple[int, int] = Depends(page_params),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    repo = TaskRepository(ctx.session, ctx.organization_id)
    tasks = await repo.all(
        include_archived=include_archived,
        status=status_filter,
        owner_agent_id=owner_agent_id,
        parent_task_id=parent_task_id,
        limit=500,
    )
    limit, offset = page
    body = paginate([_task_dict(t) for t in tasks], limit, offset)
    body["counts_by_status"] = await repo.count_by_status(include_archived=include_archived)
    return body


@router.get("/tasks/{task_id}")
async def get_task(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    repo = TaskRepository(ctx.session, ctx.organization_id)
    task = await repo.get(task_id)
    return _task_dict(task)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(
    task_id: str, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Cancel a task.

    A cancel also signals the running workflow, so the work actually stops rather
    than finishing in the background and reporting success for a task nobody
    wants any more.
    """
    from ai_orchestrator.domain.state_machines import Transition

    repo = TaskRepository(ctx.session, ctx.organization_id)
    task = await repo.get(task_id)
    if task.input.get("business_workflow") or task.input.get("agent_workflow"):
        ctx.require_admin()
        if task.parent_task_id:
            from ai_orchestrator.domain.errors import PreconditionError

            raise PreconditionError("Cancel the workflow root to stop all its ordered stages")
        task = await repo.transition(task_id, Transition.CANCEL)
        result = _task_dict(task)
        # Publish the root stop before interrupting the driver. Child rows may be
        # locked by an in-flight model call; waiting on them first deadlocks stop.
        await ctx.session.commit()
        await request.app.state.workflow_drivers.cancel(ctx.organization_id, task_id)
        async with request.app.state.db.tenant_session(ctx.organization_id) as cleanup_session:
            cleanup = TaskRepository(cleanup_session, ctx.organization_id)
            for stage_id, stage_status in (await cleanup.subtree_statuses(task_id)).items():
                if stage_status not in {"completed", "failed", "canceled", "expired"}:
                    await cleanup.transition(stage_id, Transition.CANCEL)
            if task.input.get("agent_workflow"):
                from sqlalchemy import select

                from ai_orchestrator.approvals.service import ApprovalService
                from ai_orchestrator.domain.enums import EventType
                from ai_orchestrator.persistence.base import utcnow
                from ai_orchestrator.persistence.models import Approval

                approvals = ApprovalService(cleanup_session, ctx.organization_id)
                child_ids = list((await cleanup.subtree_statuses(task_id)).keys())
                pending = (
                    (
                        await cleanup_session.execute(
                            select(Approval).where(
                                Approval.organization_id == ctx.organization_id,
                                Approval.task_id.in_(child_ids),
                                Approval.status == "pending",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for approval in pending:
                    approval.status = "expired"
                    approval.expires_at = utcnow()
                    await approvals._announce(approval, EventType.APPROVAL_EXPIRED)
        bump("tasks_canceled_total")
        return result
    task = await repo.transition(task_id, Transition.CANCEL)
    bump("tasks_canceled_total")

    if task.workflow_id:
        from ai_orchestrator.workflows.client import cancel_workflow

        await cancel_workflow(task.workflow_id, reason="canceled by a human")
    return _task_dict(task)


@router.post("/tasks/{task_id}/dependencies", status_code=status.HTTP_201_CREATED)
async def add_dependency(
    task_id: str, body: AddDependencyRequest, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    repo = TaskRepository(ctx.session, ctx.organization_id)
    dep = await repo.add_dependency(
        task_id=task_id,
        depends_on_task_id=body.depends_on_task_id,
        dependency_type=body.dependency_type,
    )
    return {"task_id": dep.task_id, "depends_on_task_id": dep.depends_on_task_id}


@router.post("/tasks/{task_id}/delegate", status_code=status.HTTP_201_CREATED)
async def delegate_task(
    task_id: str,
    body: CreateDelegationRequest,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Delegate to another agent.

    Default-deny: with no `owner_agent_id` on the task there is no source agent, so
    the delegation is refused rather than attributed to whoever happened to call
    the API. A delegation with no source is unattributable work.
    """
    from ai_orchestrator.domain.delegation import DelegationLimits, DelegationPath
    from ai_orchestrator.domain.errors import PreconditionError

    require_body_tenant(body.model_dump(), ctx)
    tasks = TaskRepository(ctx.session, ctx.organization_id)
    task = await tasks.get(task_id)

    if not task.owner_agent_id:
        msg = (
            f"task {task_id} has no owner agent, so the delegation has no source; "
            f"assign an agent before delegating"
        )
        raise PreconditionError(msg, details={"task_id": task_id})

    platform = DelegationLimits.platform_default()
    delegations = DelegationRepository(ctx.session, ctx.organization_id)
    delegation = await delegations.record(
        parent_task_id=task_id,
        source_agent_id=task.owner_agent_id,
        target_agent_id=body.target_agent_id,
        objective=body.objective,
        # Branded, not `str`: the path is what the cycle check walks, and
        # `AgentId`/`TaskId` exist so an agent id cannot be passed where a task
        # id belongs. Plain strings here defeat the whole mechanism.
        path=DelegationPath.root(AgentId(task.owner_agent_id), TaskId(task_id)),
        platform_limits=platform,
        parent_limits=platform,
        input=body.input,
        constraints=body.constraints,
        budget_limit_usd=body.budget_limit_usd,
        budget_limit_tokens=body.budget_limit_tokens,
    )
    bump("delegations_created_total")

    return {
        "id": delegation.id,
        "parent_task_id": delegation.parent_task_id,
        "source_agent_id": delegation.source_agent_id,
        "target_agent_id": delegation.target_agent_id,
        "status": delegation.status,
        "depth": delegation.depth,
        "delegation_path": delegation.delegation_path,
    }


@router.get("/tasks/{task_id}/delegations")
async def list_delegations(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    repo = DelegationRepository(ctx.session, ctx.organization_id)
    items = await repo.list_for_task(task_id)
    return {
        "items": [
            {
                "id": d.id,
                "source_agent_id": d.source_agent_id,
                "target_agent_id": d.target_agent_id,
                "status": d.status,
                "depth": d.depth,
                "objective": d.objective,
                "delegation_path": d.delegation_path,
                "denial_reason": d.denial_reason,
                "created_at": d.created_at.isoformat(),
            }
            for d in items
        ],
        "count": len(items),
    }


@router.get("/executions/{execution_id}")
async def get_execution(
    execution_id: str, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """The record of one attempt: what ran, on what, at what cost, and why.

    This is the artifact that answers "why did this run behave this way",
    deliberately without the model's private reasoning.
    """
    repo = ExecutionRepository(ctx.session, ctx.organization_id)
    execution = await repo.get(execution_id)
    return {
        "id": execution.id,
        "task_id": execution.task_id,
        "agent_id": execution.agent_id,
        "delegation_id": execution.delegation_id,
        "attempt": execution.attempt,
        "status": execution.status,
        "runtime_adapter": execution.runtime_adapter,
        "model_profile": execution.model_profile,
        "model_used": execution.model_used,
        "agent_definition_version": execution.agent_definition_version,
        "policy_version": execution.policy_version,
        "workflow_id": execution.workflow_id,
        "trace_id": execution.trace_id,
        "summary": execution.summary,
        "decision_record": execution.decision_record,
        "artifacts": execution.artifacts,
        "error_kind": execution.error_kind,
        "error_category": execution.error_category,
        "error_message": execution.error_message,
        "input_tokens": execution.input_tokens,
        "output_tokens": execution.output_tokens,
        "reasoning_tokens": execution.reasoning_tokens,
        "cost_usd": float(execution.cost_usd),
        "duration_ms": execution.duration_ms,
        "retry_count": execution.retry_count,
        "started_at": execution.started_at.isoformat(),
        "finished_at": execution.finished_at.isoformat() if execution.finished_at else None,
    }


@router.get("/tasks/{task_id}/executions")
async def list_executions(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    repo = ExecutionRepository(ctx.session, ctx.organization_id)
    items = await repo.list_for_task(task_id)
    return {
        "items": [
            {
                "id": e.id,
                "attempt": e.attempt,
                "status": e.status,
                "agent_id": e.agent_id,
                "model_used": e.model_used,
                "cost_usd": float(e.cost_usd),
                "duration_ms": e.duration_ms,
                "error_category": e.error_category,
                "started_at": e.started_at.isoformat(),
            }
            for e in items
        ],
        "count": len(items),
    }


@router.post("/tasks/{task_id}/inputs")
async def provide_task_inputs(
    task_id: str,
    body: TaskInputRequest,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Append human clarification and queue ordinary work; execution stays explicit."""
    import hashlib

    from sqlalchemy import func, select, text

    from ai_orchestrator.audit import AuditService
    from ai_orchestrator.domain.errors import NotFoundError, PreconditionError
    from ai_orchestrator.domain.state_machines import Transition
    from ai_orchestrator.persistence.models import Execution, Task

    ctx.require_human()
    key = idem_key(request)
    if not key or len(key) > 200:
        raise ValidationError("A nonempty Idempotency-Key of at most 200 characters is required")
    key = "task-inputs:" + hashlib.sha256(f"{ctx.organization_id}:{key}".encode()).hexdigest()
    payload = {"task_id": task_id, **body.model_dump()}
    # Serialize this key before looking up its receipt, including across tasks.
    await ctx.session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"{ctx.organization_id}:task_inputs:{key}"},
    )
    replay = await check_idempotency(ctx, key=key, operation="task_inputs", payload=payload)
    if replay is not None:
        return {**replay["response"], "idempotent_replay": True}
    task = await ctx.session.scalar(
        select(Task)
        .where(Task.organization_id == ctx.organization_id, Task.id == task_id)
        .with_for_update()
    )
    if task is None:
        raise NotFoundError("Task not found", resource_type="task", resource_id=task_id)
    if any(
        task.input.get(name)
        for name in (
            "business_workflow",
            "agent_workflow",
            "source_workflow",
            "workflow_revision_for",
            "workflow_feedback_for",
            "agent_blueprint_draft",
        )
    ):
        raise PreconditionError("Use this workflow's dedicated input or source endpoint")
    if task.status != "waiting_for_input":
        raise PreconditionError("Clarification requires a task waiting for input")
    repo = TaskRepository(ctx.session, ctx.organization_id)
    if task.parent_task_id and await repo.terminal_lineage(task.parent_task_id):
        raise PreconditionError("Cannot resume work under a terminal ancestor")
    active = await ctx.session.scalar(
        select(Execution.id)
        .where(
            Execution.organization_id == ctx.organization_id,
            Execution.task_id == task_id,
            Execution.status == "running",
        )
        .limit(1)
    )
    now = (await ctx.session.execute(select(func.now()))).scalar_one()
    if active or (task.lease_expires_at and task.lease_expires_at > now):
        raise PreconditionError("The task still has an active execution or lease")
    clarifications = task.input.get("clarifications", [])
    if not isinstance(clarifications, list) or len(clarifications) >= 50:
        raise PreconditionError("Clarification history is invalid or has reached its limit")
    task.input = {
        **task.input,
        "clarifications": [
            *clarifications,
            {
                "text": body.clarification,
                "actor_id": str(ctx.actor.id),
                "source": "human_clarification",
            },
        ],
    }
    task = await repo.transition(task_id, Transition.RESUME)
    task.last_error = None
    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action="task.input_provided",
        resource_type="task",
        resource_id=task_id,
        context={
            "clarification_sha256": hashlib.sha256(body.clarification.encode()).hexdigest(),
            "clarification_length": len(body.clarification),
            "status": task.status,
        },
    )
    response = _task_dict(task)
    await store_idempotency(
        ctx,
        key=key,
        operation="task_inputs",
        payload=payload,
        resource_id=task_id,
        response=response,
    )
    return response


@router.post("/tasks/{task_id}/run")
async def run_task_now(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    """Run this task **here**, now, and return at once.

    The workflow engine is the right path and it is not running, so `POST /tasks` commits
    the task and `_start_workflow_for` reports `started: false` with the reason. That is
    honest and it is also a dead end when nothing else will pick the row up -- which is
    what a page with a Run button and no worker looks like.

    So this drives `TaskExecutionService.execute_task`, the same call the Temporal activity
    makes, on a background task. The request returns immediately with a handle.

    **The run is long.** Measured on the free model for a three-way coordination
    delegation: **644 seconds and 67,136 tokens**. Both numbers are in the response, and
    the page states them on the button -- a person who presses Run deserves to know the
    cost before, not after. A synchronous run would time out in every reverse proxy worth
    the name.

    Refuses a second run of a task already in flight. That refusal is the cheapest thing
    here: 67,000 tokens is a real bill and a duplicate is a real one.
    """
    from ai_orchestrator.application.local_runner import start

    task = await TaskRepository(ctx.session, ctx.organization_id).get(task_id)
    if task.input.get("business_workflow"):
        from ai_orchestrator.domain.errors import PreconditionError

        raise PreconditionError(
            "Run this task from Processes → Workflows to preserve its ordered review gates",
            details={"workflow_id": task.parent_task_id or task.id},
        )

    return (
        await start(
            ctx.session,
            organization_id=ctx.organization_id,
            task_id=task_id,
        )
    ).as_dict()


@router.post("/tasks/{task_id}/retry")
async def retry_task(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    """Run this work again, as a **new** task that remembers the first attempt.

    ## Why this is not a reset

    A `failed` task is terminal and the state machine says so on purpose: nothing leaves it,
    because reusing the row would make the audit trail lie about what was attempted. That
    reasoning is right and it is also where the platform stopped: the design said a retry is
    a *new* task linked by `task_dependencies`, and **nobody built it**. Measured: 58 failed
    tasks in the development tenant, every one of which the platform could explain and none
    of which it would let anybody do anything about. A work queue you can only read is not a
    work queue.

    So this creates the new task rather than reopening the old one, and the failed row keeps
    its failure and its `last_error` — those are facts about an attempt that happened.

    ## What it refuses, and why that is not pedantry

    * A task that has **not** failed gets a 409. A `created` task needs running, a
      `completed` one needs nothing, and a `running` one is already working. Copying any of
      them would manufacture work.
    * A retry whose work is **already active** is refused by the same duplicate check every
      other task insert goes through, so pressing this twice cannot buy two runs. The refusal
      names the task that is already on it.

    Returns the new task. The caller starts it -- retrying and running are separate decisions,
    and a person who creates a retry by accident should not immediately spend 67,000 tokens
    on it.
    """
    import datetime as dt

    from ai_orchestrator.application.task_retry import retry_failed

    task = await TaskRepository(ctx.session, ctx.organization_id).get(task_id)
    if task.input.get("business_workflow"):
        from ai_orchestrator.api.business_workflows import retry

        result = await retry(task_id, ctx)
        return {
            **result,
            "task_id": result["id"],
            "retried_from": task.id,
            "title": task.title,
            "business_workflow": True,
        }

    return await retry_failed(
        ctx.session,
        organization_id=ctx.organization_id,
        task_id=task_id,
        now=dt.datetime.now(tz=dt.UTC),
    )


@router.get("/tasks/{task_id}/report")
async def get_task_report(
    task_id: str,
    event_limit: int = Query(200, ge=1, le=1000),
    event_offset: int = Query(0, ge=0),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """The account of a task: what was asked, and everything that happened to it.

    Separate from `GET /tasks/{task_id}` on purpose. That one returns the row; this
    returns the **account** -- the delegation tree, every execution, every approval and its
    decision, and the ordered record. An audit asks those together, and assembling them
    from five calls is how an auditor ends up describing a system that has already moved on.

    It is a read. Nothing here decides, and it does not say the work was good: quality is
    the approval's subject, and a report that implied a verdict would be doing an
    approval's job with a `SELECT`.
    """
    from ai_orchestrator.application.coordination import task_report

    return await task_report(
        ctx.session,
        organization_id=ctx.organization_id,
        task_id=task_id,
        event_limit=event_limit,
        event_offset=event_offset,
    )


@router.get("/tasks/{task_id}/timeline")
async def get_task_timeline(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    """The task's story, from the audit log.

    Ordered by a monotonic sequence rather than by wall clock, and structured
    rather than a chat transcript. This is what an operator reads to understand a
    task; a conversation would be a lossy, unsortable rendering of the same facts.
    """
    from ai_orchestrator.audit import AuditService

    audit = AuditService(ctx.session, ctx.organization_id)
    events = [
        {
            "sequence": r.sequence,
            "at": r.created_at.isoformat(),
            "actor_type": r.actor_type,
            "actor_id": r.actor_id,
            "action": r.action,
            "resource": f"{r.resource_type}:{r.resource_id or '-'}",
            "outcome": r.outcome,
            "policy_rule_id": r.policy_rule_id,
            "approval_id": r.approval_id,
        }
        for r in sorted(await audit.query(task_id=task_id, limit=1000), key=lambda r: r.sequence)
    ]
    return {"task_id": task_id, "timeline": events, "count": len(events)}


__all__ = ["router"]
