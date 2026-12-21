"""Upload/select sources, run bounded document workflows, download accepted artifacts."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text

from ai_orchestrator.api.deps import (
    ApiContext,
    check_idempotency,
    get_context,
    idem_key,
    store_idempotency,
)
from ai_orchestrator.api.tasks import (
    _chief_agent_id,
    _requester_id,
    _task_dict,
    apply_rfq_execution_limits,
)
from ai_orchestrator.application.playbook import by_code as playbook_by_code
from ai_orchestrator.application.source_intake import SourceIntake, digest, file_metadata
from ai_orchestrator.audit.service import AuditService
from ai_orchestrator.domain.enums import DataClassification
from ai_orchestrator.domain.errors import NotFoundError, PreconditionError, ValidationError
from ai_orchestrator.domain.ids import make_id
from ai_orchestrator.domain.rfq_source import (
    SourceFactsError,
    merge_source_facts,
    source_fact_paths,
    source_snapshot,
)
from ai_orchestrator.domain.source_composition import (
    is_rfq_snapshot,
    source_facts_problem,
)
from ai_orchestrator.domain.source_report import (
    SALES_SOP_CODE,
    SalesRequirements,
    report_schema,
)
from ai_orchestrator.domain.state_machines import Transition
from ai_orchestrator.domain.template_source import (
    is_template_schema,
    template_fact_paths,
    template_labels,
    template_merge_facts,
    template_snapshot,
)
from ai_orchestrator.persistence.models import Agent, Execution, Task
from ai_orchestrator.persistence.repositories.task import TaskRepository
from ai_orchestrator.persistence.sources import SourceArtifact, SourceFile, SourceManifest
from ai_orchestrator.persistence.task_archive import ARCHIVE_KEY

router = APIRouter(tags=["sources"])

# A source call reserves the complete UTF-8 payload bound plus its output limit.
# Keep headroom for a bounded repair while retaining an unverified first hold.
# This is a ceiling, not free usage; existing tasks/revisions retain their limit.
DEFAULT_SOURCE_TASK_TOKEN_BUDGET = 64_000


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["sources", "mock"]
    file_ids: list[str] = Field(default_factory=list, max_length=10)


class SalesRubricComponentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    criterion: str = Field(min_length=1, max_length=500)
    max_points: int = Field(gt=0)


class SalesRequirementsInput(BaseModel):
    """Confirmed operator input; the sole authority for a Sales report."""

    model_config = ConfigDict(extra="forbid")
    required_crm_fields: list[str] = Field(min_length=1, max_length=30)
    screening_criteria: list[str] = Field(min_length=1, max_length=30)
    crm_field_scopes: dict[str, Literal["official_sop", "operator_test"]] | None = None
    screening_scopes: dict[str, Literal["official_sop", "operator_test"]] | None = None
    rubric: list[SalesRubricComponentInput] = Field(min_length=1, max_length=30)
    threshold: int | None = Field(default=None, ge=0)
    threshold_scope: Literal["official_sop", "operator_test"]
    official_rules: list[str] = Field(default_factory=list, max_length=30)
    operator_rules: list[str] = Field(default_factory=list, max_length=30)
    confirmed_by: str = Field(min_length=1, max_length=200)


class SourceWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=255)
    goal: str = Field(min_length=1, max_length=20000)
    workflow: Literal["document_review", "quote_comparison"]
    selection: Selection
    owner_agent_id: str | None = None
    # Optional additive layer: when set, the SOP's declared `required` keys become
    # a deliverables/grounding contract on top of the cited report.
    sop_code: str | None = None
    # Sales-only: confirmed operator requirements, rubric, threshold and the
    # official/operator rule split. Rejected for every other SOP.
    sales_requirements: SalesRequirementsInput | None = None


class SourceRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    selection: Selection
    reason: str = Field(min_length=10, max_length=1000)


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(min_length=10, max_length=1000)


def _source_question_token(task: Task, question: dict[str, Any]) -> str:
    # RESUME does not advance attempt_count; each accepted answer advances this
    # append-only history even when a model repeats exactly the same question.
    return digest(
        [task.id, task.attempt_count, len(task.input.get("clarifications", [])), question]
    )


class SourceSupplementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clarification: str = Field(min_length=1, max_length=20_000)
    question_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SourceFactsEditRequest(BaseModel):
    """A nested edit to the confirmed source record.

    ``expected_sha256`` is a precondition, not a replacement for the server's
    hash. The server hashes the merged facts and records the authenticated
    actor; the caller only says which version it read. That is what turns a
    second tab's stale write into a reload request instead of a lost update.
    """

    model_config = ConfigDict(extra="forbid")
    facts: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=10, max_length=1000)
    confirm: bool = False
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_revision: int | None = Field(default=None, ge=1)


async def _lock_source_task(ctx: ApiContext, task_id: str) -> None:
    """Take the same lock a task attempt uses, without waiting for a long run.

    If a run owns the attempt, an edit cannot be allowed to land in the middle
    of it. If an edit wins the race, the attempt's own lock refuses to start
    until the edit commits; no request ever writes a snapshot the executor has
    already read.
    """
    acquired = await ctx.session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtext(:org), hashtext(:key))"),
        {"org": ctx.organization_id, "key": "task-attempt:" + task_id},
    )
    if not acquired:
        raise PreconditionError(
            "The task is being executed right now. Wait for it to stop before "
            "editing or revising its source facts."
        )


def _check_source_precondition(snapshot: dict[str, Any], body: SourceFactsEditRequest) -> None:
    current_sha = str(snapshot.get("sha256") or "")
    current_revision = int(snapshot.get("revision", 1))
    if body.expected_sha256 != current_sha:
        raise PreconditionError(
            "Source facts changed in another tab or window. Reload before saving.",
            details={
                "expected_sha256": body.expected_sha256,
                "current_sha256": current_sha,
                "current_revision": current_revision,
            },
        )
    if body.expected_revision is not None and body.expected_revision != current_revision:
        raise PreconditionError(
            "Source facts changed in another tab or window. Reload before saving.",
            details={
                "expected_revision": body.expected_revision,
                "current_sha256": current_sha,
                "current_revision": current_revision,
            },
        )


async def _source_request_key(ctx: ApiContext, raw_key: str | None, namespace: str) -> str | None:
    if raw_key is None:
        return None
    if len(raw_key) > 128:
        raise ValidationError("Idempotency-Key must be at most 128 characters")
    key = namespace + ":" + digest([ctx.organization_id, raw_key])
    await ctx.session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:org), hashtext(:key))"),
        {"org": ctx.organization_id, "key": key},
    )
    return key


@router.get("/source-files")
async def list_files(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    stmt = select(SourceFile).where(SourceFile.organization_id == ctx.organization_id)
    total = await ctx.session.scalar(select(func.count()).select_from(stmt.subquery()))
    files = (
        await ctx.session.scalars(
            stmt.order_by(SourceFile.created_at.desc(), SourceFile.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return {
        "items": [file_metadata(f) for f in files],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/source-files", status_code=201)
async def upload_file(
    request: Request,
    file: Annotated[UploadFile, File()],
    classification: Annotated[DataClassification, Form()] = DataClassification.INTERNAL,
    org_unit_id: Annotated[str | None, Form()] = None,
    synthetic: Annotated[bool, Form()] = False,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    from ai_orchestrator.ingest.source_files import MAX_BYTES

    ctx.require_human()
    content = await file.read(MAX_BYTES + 1)
    async with request.app.state.source_parser_slots:
        source = await SourceIntake(ctx.session, ctx.organization_id).upload(
            file.filename or "upload",
            content,
            actor=ctx.actor,
            classification=classification,
            unit=org_unit_id,
            synthetic=synthetic,
        )
    return file_metadata(source)


@router.post("/source-files/mock", status_code=201)
async def mock_files(
    request: Request,
    workflow: Literal["document_review", "quote_comparison"] = "document_review",
    seed: int = Query(1, ge=1, le=999999),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    ctx.require_human()
    async with request.app.state.source_parser_slots:
        files = await SourceIntake(ctx.session, ctx.organization_id).mock(workflow, ctx.actor, seed)
    return {"items": [file_metadata(f) for f in files], "synthetic": True}


@router.get("/source-files/{file_id}")
async def get_file(file_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    file = await SourceIntake(ctx.session, ctx.organization_id).file(file_id)
    return {**file_metadata(file), "extraction": file.extraction}


@router.get("/source-files/{file_id}/download")
async def download_file(file_id: str, ctx: ApiContext = Depends(get_context)) -> Response:
    file = await SourceIntake(ctx.session, ctx.organization_id).file(file_id)
    if hashlib.sha256(file.content).hexdigest() != file.sha256:
        raise PreconditionError("Source content integrity mismatch")
    from ai_orchestrator.ingest.source_files import MEDIA

    suffix = Path(file.filename).suffix.lower()
    suffix = suffix if suffix in MEDIA else ""
    return Response(
        file.content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": (f'attachment; filename="source-{file.id}{suffix}"'),
            "X-Content-Type-Options": "nosniff",
            "ETag": '"' + file.sha256 + '"',
        },
    )


@router.post("/source-files/{file_id}/confirm", status_code=201)
async def confirm_file(
    file_id: str, body: ReviewRequest, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    ctx.require_human()
    intake = SourceIntake(ctx.session, ctx.organization_id)
    file = await intake.file(file_id)
    if file.state != "needs_review" or not file.extraction.get("segments"):
        raise PreconditionError("Only a readable extraction awaiting review can be confirmed")
    await intake.admit(file.byte_count)
    extraction = copy.deepcopy(file.extraction)
    extraction.update(
        state="ready", reviewed_from=file.id, reviewed_by=str(ctx.actor.id), review_note=body.note
    )
    reviewed = SourceFile(
        id=make_id("src"),
        organization_id=ctx.organization_id,
        org_unit_id=file.org_unit_id,
        filename=file.filename,
        media_type=file.media_type,
        byte_count=file.byte_count,
        sha256=file.sha256,
        content=file.content,
        classification=file.classification,
        synthetic=file.synthetic,
        origin=file.origin,
        uploaded_by=str(ctx.actor.id),
        state="ready",
        extraction=extraction,
    )
    ctx.session.add(reviewed)
    await ctx.session.flush()
    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action="source.extraction_reviewed",
        resource_type="source",
        resource_id=reviewed.id,
        context={"previous": file.id, "note": body.note},
    )
    return file_metadata(reviewed)


@router.post("/source-workflows", status_code=201)
async def create_workflow(
    body: SourceWorkflowRequest, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    ctx.require_human()
    sop = None
    if body.sop_code is not None:
        sop = playbook_by_code(body.sop_code)
        if sop is None:
            raise ValidationError("Unknown SOP code", details={"sop_code": body.sop_code})
    sales_requirements = None
    sales_requirements_payload: dict[str, Any] | None = None
    if body.sales_requirements is not None:
        if sop is None or sop.code != SALES_SOP_CODE:
            raise ValidationError(
                "sales_requirements is supported only for the Sales opportunity SOP",
                details={"sop_code": body.sop_code},
            )
        sales_requirements_payload = body.sales_requirements.model_dump(
            exclude={
                name
                for name in ("crm_field_scopes", "screening_scopes")
                if getattr(body.sales_requirements, name) is None
            }
        )
        try:
            sales_requirements = SalesRequirements.parse(sales_requirements_payload)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
    payload = body.model_dump()
    if sales_requirements_payload is not None:
        # Keep legacy fingerprints stable: newly added absent scope maps are
        # omitted, while existing nullable fields (notably threshold) remain.
        payload["sales_requirements"] = sales_requirements_payload
    if payload.get("sop_code") is None:
        # Keep the idempotency fingerprint byte-for-byte identical for requests
        # that do not select a SOP; only a real choice changes the payload.
        payload.pop("sop_code", None)
    if payload.get("sales_requirements") is None:
        payload.pop("sales_requirements", None)
    raw_key = idem_key(request)
    key = await _source_request_key(ctx, raw_key, "source-workflow")
    replayed = await check_idempotency(ctx, key=key, operation="source_workflow", payload=payload)
    if replayed is None and raw_key is not None:
        # Existing responses predate tenant namespacing. RLS restricts this
        # lookup to the caller's tenant; preserve their replay contract.
        replayed = await check_idempotency(
            ctx, key=raw_key, operation="source_workflow", payload=payload
        )
    if replayed is not None:
        return {**replayed["response"], "idempotent_replay": True}
    owner_id = body.owner_agent_id or await _chief_agent_id(ctx)
    owner = await ctx.session.scalar(
        select(Agent).where(Agent.organization_id == ctx.organization_id, Agent.id == owner_id)
    )
    if owner is None or owner.lifecycle_status != "active":
        raise ValidationError("Choose an active owner before creating the workflow")
    task_input: dict[str, Any] = {
        "source_workflow": body.workflow,
        "source_selection_mode": body.selection.mode,
    }
    sop_keys = tuple(sop.required) if sop is not None else None
    if sop is not None:
        # The original goal still reaches the model; the SOP adds keys alongside it.
        task_input["sop_code"] = sop.code
        task_input["sop_keys"] = list(sop.required)
        task_input["sop_guidance"] = {"steps": list(sop.steps), "control_point": sop.control_point}
        if sales_requirements_payload is not None:
            task_input["sales_requirements"] = sales_requirements_payload
    task = await TaskRepository(ctx.session, ctx.organization_id).create(
        title=body.title,
        goal=body.goal,
        task_type="analysis",
        owner_agent_id=owner.id,
        org_unit_id=owner.org_unit_id,
        requester_id=await _requester_id(ctx),
        requester_type=ctx.actor.kind.value,
        input=task_input,
        expected_output_schema=report_schema(
            body.workflow == "quote_comparison",
            sop_keys,
            sop.code if sop is not None else None,
            sales_requirements,
        ),
        budget_limit_tokens=DEFAULT_SOURCE_TASK_TOKEN_BUDGET,
        allow_parallel=True,
    )
    if body.selection.file_ids:
        try:
            await SourceIntake(ctx.session, ctx.organization_id).bind(
                task, body.selection.file_ids, body.selection.mode
            )
        except PreconditionError as exc:
            await TaskRepository(ctx.session, ctx.organization_id).transition(
                task.id, Transition.REQUEST_INPUT
            )
            task.last_error = exc.message
    else:
        await TaskRepository(ctx.session, ctx.organization_id).transition(
            task.id, Transition.REQUEST_INPUT
        )
    response = _task_dict(task)
    await store_idempotency(
        ctx,
        key=key,
        operation="source_workflow",
        payload=payload,
        resource_id=task.id,
        response=response,
    )
    return response


@router.post("/tasks/{task_id}/source-revisions", status_code=201)
async def revise_sources(
    task_id: str,
    body: SourceRevisionRequest,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Create unstarted work with new sources, keeping the original as history."""
    ctx.require_human()
    raw_key = idem_key(request)
    if not raw_key:
        raise ValidationError("Source revisions require an Idempotency-Key of 1-128 characters")
    # Serialize before replay checks; each tenant owns its request namespace.
    key = await _source_request_key(ctx, raw_key, "source-revision")
    payload = {"task_id": task_id, **body.model_dump()}
    replayed = await check_idempotency(ctx, key=key, operation="source_revision", payload=payload)
    if replayed is not None:
        return {**replayed["response"], "idempotent_replay": True}
    tasks = TaskRepository(ctx.session, ctx.organization_id)
    original = await tasks.get(task_id)
    if original.input.get("source_workflow") not in {"document_review", "quote_comparison"}:
        raise PreconditionError("Only source workflows support source revisions")
    if original.status not in {"completed", "failed", "canceled", "expired"}:
        raise PreconditionError("Finish or cancel the original task before revising its sources")
    if original.input.get("business_workflow") or original.parent_task_id:
        raise PreconditionError("Revise ordered work through its workflow controller")
    previous = await ctx.session.scalar(
        select(SourceManifest).where(
            SourceManifest.organization_id == ctx.organization_id,
            SourceManifest.task_id == task_id,
        )
    )
    owner = await ctx.session.scalar(
        select(Agent).where(
            Agent.organization_id == ctx.organization_id, Agent.id == original.owner_agent_id
        )
    )
    if owner is None or owner.lifecycle_status != "active":
        raise PreconditionError("The source workflow needs an active owner before revision")
    revision_input: dict[str, Any] = {
        "source_workflow": original.input["source_workflow"],
        "source_selection_mode": body.selection.mode,
        **{
            key: copy.deepcopy(original.input[key])
            for key in ("sop_code", "sop_keys", "sop_guidance", "sales_requirements")
            if key in original.input
        },
        "source_revision": {
            "previous_task_id": original.id,
            "previous_manifest_id": previous.id if previous else None,
            "reason": body.reason,
            "version": int((original.input.get("source_revision") or {}).get("version", 1)) + 1,
        },
    }
    # A revision may change the sources; it may not quietly change the goal, the
    # SOP or its relation to the evidence it revises. Enforce the same domain
    # rule the unit tests exercise, at the API boundary where the task is born —
    # before a row exists that a human could mistake for a legitimate revision.
    from ai_orchestrator.domain.source_report import validate_revision_lineage

    try:
        validate_revision_lineage(
            original_task_id=original.id,
            original_goal=original.goal,
            original_input=original.input,
            revision_goal=original.goal,
            revision_input=revision_input,
        )
    except ValueError as exc:
        raise PreconditionError(str(exc)) from exc
    revision = await tasks.create(
        title=original.title,
        goal=original.goal,
        task_type=original.task_type,
        owner_agent_id=owner.id,
        org_unit_id=owner.org_unit_id,
        requester_id=await _requester_id(ctx),
        requester_type=ctx.actor.kind.value,
        priority=original.priority,
        input=revision_input,
        constraints={
            key: copy.deepcopy(value)
            for key, value in original.constraints.items()
            if key != ARCHIVE_KEY
        },
        expected_output_schema=copy.deepcopy(original.expected_output_schema),
        budget_limit_tokens=original.budget_limit_tokens,
        budget_limit_usd=float(original.budget_limit_usd)
        if original.budget_limit_usd is not None
        else None,
        allow_parallel=True,
    )
    manifest = await SourceIntake(ctx.session, ctx.organization_id).bind(
        revision, body.selection.file_ids, body.selection.mode
    )
    await tasks.add_dependency(task_id=revision.id, depends_on_task_id=original.id)
    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action="source.workflow_revised",
        resource_type="task",
        resource_id=revision.id,
        context={
            "previous_task_id": original.id,
            "previous_manifest_id": previous.id if previous else None,
            "manifest_id": manifest.id,
            "reason": body.reason,
        },
    )
    response = _task_dict(revision)
    await store_idempotency(
        ctx,
        key=key,
        operation="source_revision",
        payload=payload,
        resource_id=revision.id,
        response=response,
    )
    return response


@router.post("/tasks/{task_id}/sources")
async def bind_sources(
    task_id: str, body: Selection, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    ctx.require_human()
    # Match TaskAttemptRunner's admission lock before inspecting task state.
    # A row lock alone cannot exclude the runner's pre-claim read.
    if not await ctx.session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtext(:org), hashtext(:key))"),
        {"org": ctx.organization_id, "key": "task-attempt:" + task_id},
    ):
        raise PreconditionError("Task execution is being admitted; attach sources before running")
    task = await ctx.session.scalar(
        select(Task)
        .where(Task.organization_id == ctx.organization_id, Task.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise NotFoundError("Task not found", resource_type="task", resource_id=task_id)
    source_workflow = task.input.get("source_workflow") in {
        "document_review",
        "quote_comparison",
    }
    template_source = is_template_schema(
        ((task.input or {}).get("source_facts") or {}).get("schema")
    )
    ordinary_analysis = (
        not task.input.get("source_workflow")
        and task.task_type == "analysis"
        and not task.expected_output_schema
        and not task.input.get("business_workflow")
        and not task.parent_task_id
    )
    if not (source_workflow or ordinary_analysis or template_source) or task.status not in {
        "created",
        "assigned",
        "waiting_for_input",
    }:
        raise PreconditionError(
            "Attach sources only to an unexecuted document workflow, a template with "
            "structured source facts, or ordinary analysis without a declared output "
            "schema; ordered work uses its controller"
        )
    if await ctx.session.scalar(
        select(Execution.id)
        .where(Execution.organization_id == ctx.organization_id, Execution.task_id == task_id)
        .limit(1)
    ):
        raise PreconditionError("Create a revision instead of changing an executed task")
    # Binding is an explicit opt-in to the existing cited-report contract.
    # Never silently replace a declared schema or a workflow stage contract.
    manifest = await SourceIntake(ctx.session, ctx.organization_id).bind(
        task, body.file_ids, body.mode
    )
    if ordinary_analysis:
        task.input = {
            **task.input,
            "source_workflow": "document_review",
            "source_selection_mode": body.mode,
        }
        task.expected_output_schema = report_schema(False)
        await AuditService(ctx.session, ctx.organization_id).record(
            actor=ctx.actor,
            action="task.sources_attached",
            resource_type="task",
            resource_id=task.id,
            context={"manifest_id": manifest.id, "contract": "document_review"},
        )
    elif template_source:
        # The attached files are evidence for the template, not a replacement
        # contract. Keeping the catalogue schema here is what lets a person
        # attach a CV, policy or quote PDF without turning the HR artifact into
        # a cited report.
        task.input = {
            **task.input,
            "template_sources": True,
            "source_selection_mode": body.mode,
        }
        await AuditService(ctx.session, ctx.organization_id).record(
            actor=ctx.actor,
            action="task.sources_attached",
            resource_type="task",
            resource_id=task.id,
            context={"manifest_id": manifest.id, "contract": "template_source"},
        )
    if task.status == "waiting_for_input":
        await TaskRepository(ctx.session, ctx.organization_id).transition(
            task.id, Transition.RESUME
        )
    task.last_error = None
    return {"manifest_id": manifest.id, "sha256": manifest.sha256, "task_id": task_id}


@router.post("/tasks/{task_id}/source-inputs")
async def supplement_source_task(
    task_id: str,
    body: SourceSupplementRequest,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Answer the current model question without rebinding immutable sources."""
    ctx.require_human()
    raw_key = idem_key(request)
    if not raw_key:
        raise ValidationError("Idempotency-Key is required")
    key = await _source_request_key(ctx, raw_key, "source-supplement")
    payload = {"task_id": task_id, **body.model_dump()}
    replay = await check_idempotency(ctx, key=key, operation="source_supplement", payload=payload)
    if replay is not None:
        return {**replay["response"], "idempotent_replay": True}
    await ctx.session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:org), hashtext(:task))"),
        {"org": ctx.organization_id, "task": task_id},
    )
    task = await ctx.session.scalar(
        select(Task)
        .where(Task.organization_id == ctx.organization_id, Task.id == task_id)
        .with_for_update()
    )
    if task is None:
        raise NotFoundError("Task not found", resource_type="task", resource_id=task_id)
    if task.input.get("business_workflow") or task.input.get("source_workflow") not in {
        "document_review",
        "quote_comparison",
    }:
        raise PreconditionError("Use this workflow's dedicated input endpoint")
    repo = TaskRepository(ctx.session, ctx.organization_id)
    if task.parent_task_id and await repo.terminal_lineage(task.parent_task_id):
        raise PreconditionError("Cannot resume work under a terminal ancestor")
    if (
        task.status != "waiting_for_input"
        or not isinstance(task.output, dict)
        or set(task.output) != {"request_input"}
    ):
        raise PreconditionError("The source task is not awaiting a model question")
    if _source_question_token(task, task.output["request_input"]) != body.question_sha256:
        raise PreconditionError("The question changed; reload before answering")
    if not body.clarification.strip():
        raise ValidationError("Clarification must not be blank")
    manifest = await ctx.session.scalar(
        select(SourceManifest.id).where(
            SourceManifest.organization_id == ctx.organization_id, SourceManifest.task_id == task_id
        )
    )
    if not manifest:
        raise PreconditionError("Attach sources before answering a source question")
    now = (await ctx.session.execute(select(func.now()))).scalar_one()
    active = await ctx.session.scalar(
        select(Execution.id)
        .where(
            Execution.organization_id == ctx.organization_id,
            Execution.task_id == task_id,
            Execution.status == "running",
        )
        .limit(1)
    )
    if active or (task.lease_expires_at and task.lease_expires_at > now):
        raise PreconditionError("The task still has an active execution or lease")
    history = task.input.get("clarifications", [])
    if not isinstance(history, list) or len(history) >= 50:
        raise PreconditionError("Clarification history has reached its limit")
    task.input = {
        **task.input,
        "clarifications": [
            *history,
            {
                "text": body.clarification,
                "actor_id": str(ctx.actor.id),
                "source": "human_clarification",
                "question": copy.deepcopy(task.output["request_input"]),
                "answered_at": now.isoformat(),
            },
        ],
    }
    task = await repo.transition(task_id, Transition.RESUME)
    task.last_error = None
    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action="source.question_answered",
        resource_type="task",
        resource_id=task_id,
        context={
            "question_sha256": body.question_sha256,
            "answer_sha256": digest(body.clarification),
            "manifest_id": manifest,
        },
    )
    response = _task_dict(task)
    await store_idempotency(
        ctx,
        key=key,
        operation="source_supplement",
        payload=payload,
        resource_id=task_id,
        response=response,
    )
    return response


@router.get("/tasks/{task_id}/sources")
async def task_sources(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    await TaskRepository(ctx.session, ctx.organization_id).get(task_id)
    manifest = await ctx.session.scalar(
        select(SourceManifest).where(
            SourceManifest.organization_id == ctx.organization_id, SourceManifest.task_id == task_id
        )
    )
    task = await TaskRepository(ctx.session, ctx.organization_id).get(task_id)
    question = (
        (task.output or {}).get("request_input") if task.status == "waiting_for_input" else None
    )
    return {
        "requested_input": question,
        "question_sha256": _source_question_token(task, question) if question else None,
        "manifest": {**manifest.snapshot, "id": manifest.id, "sha256": manifest.sha256}
        if manifest
        else None,
    }


def _rfq_form_markdown(output: dict[str, Any]) -> str | None:
    """Present an exact persisted RFQ form; never complete missing supplier fields."""
    labels = {
        "supplier": "Nhà cung cấp",
        "unit_price_vnd_before_vat": "Đơn giá trước VAT (VND)",
        "goods_total_vnd_before_vat": "Thành tiền hàng trước VAT (VND)",
        "goods_vat_rate": "Thuế suất VAT hàng hóa",
        "goods_vat_vnd": "Tiền VAT hàng hóa (VND)",
        "freight_assembly_vnd_before_vat": "Vận chuyển/lắp ráp trước VAT (VND)",
        "freight_assembly_vat_rate": "Thuế suất VAT vận chuyển/lắp ráp",
        "freight_assembly_vat_vnd": "Tiền VAT vận chuyển/lắp ráp (VND)",
        "grand_total_vnd": "Tổng thanh toán (VND)",
        "delivery_date": "Ngày giao hàng",
        "warranty": "Bảo hành",
        "payment_terms": "Điều khoản thanh toán",
        "technical_deviations": "Sai khác kỹ thuật",
        "quotation_expiry_date": "Ngày hết hiệu lực báo giá",
    }
    specifications = {
        "back": "Lưng ghế",
        "armrests": "Tay vịn",
        "minimum_load_kg": "Tải trọng tối thiểu (kg)",
        "minimum_warranty_months": "Bảo hành tối thiểu (tháng)",
        "assembly": "Lắp ráp",
    }
    form = output.get("quotation_form")
    if not isinstance(output.get("rfq_email"), str) or not isinstance(form, dict):
        return None
    if set(form) != {"item", "quantity", "specifications", "response_fields"}:
        return None
    details, responses = form["specifications"], form["response_fields"]
    if (
        not isinstance(form["item"], str)
        or type(form["quantity"]) is not int
        or not isinstance(details, dict)
        or set(details) != set(specifications)
        or not all(
            isinstance(value, (str, int)) and not isinstance(value, bool)
            for value in details.values()
        )
        or not isinstance(responses, dict)
        or set(responses) != set(labels)
        or not all(isinstance(value, str) for value in responses.values())
    ):
        return None

    def cell(value: object) -> str:
        # Keep model HTML and Markdown from becoming executable markup in a table.
        return (
            str(value)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("|", "&#124;")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("`", "&#96;")
            .replace("[", "&#91;")
            .replace("]", "&#93;")
        )

    rows = [
        "## Biểu mẫu nhà cung cấp điền",
        "",
        "Bản nháp. Các ô trả lời trống được giữ nguyên để nhà cung cấp điền.",
        "",
        "| Yêu cầu | Dữ liệu đã lưu |",
        "| --- | --- |",
        f"| Tên hàng | {cell(form['item'])} |",
        f"| Số lượng | {cell(form['quantity'])} |",
    ]
    rows.extend(f"| {label} | {cell(details[key])} |" for key, label in specifications.items())
    rows.extend(["", "| Nội dung báo giá | Nhà cung cấp trả lời |", "| --- | --- |"])
    rows.extend(f"| {label} | {cell(responses[key])} |" for key, label in labels.items())
    return "\n".join(rows)


@router.get("/tasks/{task_id}/answer/download")
async def download_task_answer(task_id: str, ctx: ApiContext = Depends(get_context)) -> Response:
    """Export the persisted completed answer, never a model-supplied filesystem path.

    This is an answer export, not a registered source artifact or proof of human
    approval. All fields are retained without truncation or model interpretation.
    """
    task = await TaskRepository(ctx.session, ctx.organization_id).get(task_id)
    draft = task.status in {"waiting_for_approval", "needs_changes"} and is_template_schema(
        ((task.input or {}).get("source_facts") or {}).get("schema")
    )
    if task.status != "completed" and not (draft and task.output):
        raise PreconditionError("An answer can be downloaded only after task completion")
    output = task.output or {}
    fields = [(key, value) for key, value in output.items() if value is not None and value != ""]
    if not fields:
        raise PreconditionError("This task has no written answer to export")
    # Provenance is server-owned task metadata, not a model-authored claim in
    # output. An omitted/false flag is unknown here, never proof of real data.
    sections = [
        "# Task answer / Kết quả công việc",
        f"Task: {task.id}\n\nState: {task.status}",
    ]
    if draft:
        sections.append("DRAFT / BẢN NHÁP CHƯA ĐƯỢC DUYỆT — không dùng như tài liệu đã phê duyệt.")
    if (task.input or {}).get("synthetic") is True:
        sections.append(
            "SYNTHETIC / DỮ LIỆU GIẢ LẬP — test/demo output, not an official HR or business record."
        )
    sections.append(
        "This export contains the persisted answer. Completion of drafting is not "
        "evidence of human approval or external execution. "
        "Bản xuất không phải bằng chứng đã được người duyệt hoặc đã thực hiện hành động bên ngoài."
    )
    rfq_form = _rfq_form_markdown(output)
    if rfq_form:
        sections.append(rfq_form)
    for key, value in fields:
        rendered = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        )
        sections.append(f"## {key}\n\n{rendered}")
    content = ("\n\n".join(sections) + "\n").encode("utf-8")
    return Response(
        content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="task-answer.md"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "ETag": '"' + hashlib.sha256(content).hexdigest() + '"',
        },
    )


@router.get("/tasks/{task_id}/artifacts")
async def list_artifacts(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    task = await TaskRepository(ctx.session, ctx.organization_id).get(task_id)
    if task.status != "completed":
        return {
            "items": [],
            "reason": "Artifacts become downloadable only after validated completion",
        }
    files = (
        await ctx.session.scalars(
            select(SourceArtifact)
            .where(
                SourceArtifact.organization_id == ctx.organization_id,
                SourceArtifact.task_id == task_id,
            )
            .order_by(SourceArtifact.format)
        )
    ).all()
    return {
        "items": [
            {
                "id": f.id,
                "format": f.format,
                "filename": f.filename,
                "byte_count": len(f.content),
                "sha256": f.sha256,
                "manifest_id": f.manifest_id,
            }
            for f in files
        ]
    }


@router.get("/source-artifacts/{artifact_id}/download")
async def download_artifact(artifact_id: str, ctx: ApiContext = Depends(get_context)) -> Response:
    artifact = await ctx.session.scalar(
        select(SourceArtifact)
        .join(
            Task,
            (Task.id == SourceArtifact.task_id)
            & (Task.organization_id == SourceArtifact.organization_id),
        )
        .where(
            SourceArtifact.organization_id == ctx.organization_id,
            SourceArtifact.id == artifact_id,
            Task.status == "completed",
        )
    )
    if artifact is None:
        raise NotFoundError("Artifact not found", resource_type="artifact", resource_id=artifact_id)
    if hashlib.sha256(artifact.content).hexdigest() != artifact.sha256:
        raise PreconditionError("Artifact integrity mismatch")
    return Response(
        artifact.content,
        media_type=artifact.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{artifact.filename}"',
            "X-Content-Type-Options": "nosniff",
            "ETag": '"' + artifact.sha256 + '"',
        },
    )


# ---------------------------------------------------------------------------
# Structured source facts (RFQ): view, edit, confirm, resume, revise
# ---------------------------------------------------------------------------


def _structured_snapshot(task: Task) -> dict[str, Any] | None:
    """Return any registered structured source, not only an RFQ source.

    The RFQ, interview, onboarding and quote templates share the same confirmed
    snapshot envelope but not the same facts. Keeping one accessor means the
    edit/confirm/revision routes cannot quietly support only the RFQ again.
    """
    snapshot = (task.input or {}).get("source_facts")
    if not isinstance(snapshot, dict):
        return None
    if is_rfq_snapshot(snapshot) or is_template_schema(snapshot.get("schema")):
        return snapshot
    return None


def _source_paths(snapshot: dict[str, Any]) -> list[str]:
    schema = snapshot.get("schema")
    if is_template_schema(schema):
        return template_fact_paths(str(schema))
    return source_fact_paths()


def _source_labels(snapshot: dict[str, Any]) -> dict[str, str]:
    schema = snapshot.get("schema")
    if is_template_schema(schema):
        return template_labels(str(schema))
    return {}


def _merge_snapshot_facts(snapshot: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    schema = snapshot.get("schema")
    if is_template_schema(schema):
        return template_merge_facts(str(schema), snapshot.get("facts") or {}, patch)
    return merge_source_facts(snapshot.get("facts") or {}, patch)


def _snapshot_from(
    snapshot: dict[str, Any],
    facts: dict[str, Any],
    *,
    confirmed: bool,
    confirmed_by: str | None = None,
    confirmed_actor_kind: str | None = None,
    revision: int = 1,
    previous_sha256: str | None = None,
) -> dict[str, Any]:
    schema = snapshot.get("schema")
    if is_template_schema(schema):
        return template_snapshot(
            str(schema),
            facts,
            confirmed=confirmed,
            confirmed_by=confirmed_by,
            confirmed_actor_kind=confirmed_actor_kind,
            revision=revision,
            previous_sha256=previous_sha256,
        )
    return source_snapshot(
        facts,
        confirmed=confirmed,
        confirmed_by=confirmed_by,
        confirmed_actor_kind=confirmed_actor_kind,
        revision=revision,
        previous_sha256=previous_sha256,
    )


def _source_facts_payload(task: Task, snapshot: dict[str, Any]) -> dict[str, Any]:
    problem = source_facts_problem(snapshot)
    editable = task.status in {"created", "queued", "assigned", "waiting_for_input"}
    terminal = task.status in {"completed", "failed", "canceled", "expired"}
    revision = (task.input or {}).get("source_fact_revision")
    previous_task_id = revision.get("previous_task_id") if isinstance(revision, dict) else None
    changes = (task.input or {}).get("changes_requested")
    return {
        "task_id": task.id,
        "task_status": task.status,
        "schema": snapshot.get("schema"),
        "version": snapshot.get("version"),
        "revision": int(snapshot.get("revision", 1)),
        "sha256": snapshot.get("sha256"),
        "previous_sha256": snapshot.get("previous_sha256"),
        "confirmed": snapshot.get("confirmed") is True,
        "confirmed_by": snapshot.get("confirmed_by"),
        "confirmed_actor_kind": snapshot.get("confirmed_actor_kind"),
        "facts": copy.deepcopy(snapshot.get("facts") or {}),
        "paths": _source_paths(snapshot),
        "labels": _source_labels(snapshot),
        "problem": problem,
        "editable": editable,
        "confirmation_required": problem is None and snapshot.get("confirmed") is not True,
        # A reviewer who asked for changes is expected to create the next
        # revision. Completed/cancelled tasks remain revisable for the same
        # reason: the old artifact must not be edited in place.
        "can_revise": terminal or task.status == "needs_changes",
        "immutable": terminal,
        "previous_task_id": previous_task_id,
        "revision_reason": revision.get("reason") if isinstance(revision, dict) else None,
        "review_note": changes.get("note") if isinstance(changes, dict) else None,
    }


@router.get("/tasks/{task_id}/source-facts")
async def get_source_facts(task_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    """Read the server-owned snapshot and its confirmation state."""
    task = await TaskRepository(ctx.session, ctx.organization_id).get(task_id)
    snapshot = _structured_snapshot(task)
    if snapshot is None:
        raise NotFoundError(
            "This task has no structured source facts", resource_type="task", resource_id=task_id
        )
    return _source_facts_payload(task, snapshot)


@router.put("/tasks/{task_id}/source-facts")
async def edit_source_facts(
    task_id: str,
    body: SourceFactsEditRequest,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Apply a human edit, then confirm and resume or keep a visible draft.

    A completed artifact is immutable. Editing its source creates a new revision
    instead, so the old download keeps pointing at the facts that produced it.
    """
    ctx.require_human()
    raw_key = idem_key(request)
    if not raw_key:
        raise ValidationError("Source fact edits require an Idempotency-Key of 1-128 characters")
    key = await _source_request_key(ctx, raw_key, "source-facts-edit")
    payload = {"task_id": task_id, **body.model_dump()}
    replayed = await check_idempotency(ctx, key=key, operation="source_facts_edit", payload=payload)
    if replayed is not None:
        return {**replayed["response"], "idempotent_replay": True}

    await _lock_source_task(ctx, task_id)
    tasks = TaskRepository(ctx.session, ctx.organization_id)
    task = await tasks.get(task_id)
    snapshot = _structured_snapshot(task)
    if snapshot is None:
        raise PreconditionError("Only structured source tasks support source-fact edits")
    _check_source_precondition(snapshot, body)
    if task.status in {"running", "waiting_for_approval"}:
        raise PreconditionError("Stop or finish the run before editing its source facts")
    if task.status in {"completed", "failed", "canceled", "expired"}:
        raise PreconditionError(
            "This artifact is immutable; create a source revision instead of editing it"
        )
    if task.status == "needs_changes":
        raise PreconditionError(
            "This draft was sent back for changes; create a source revision instead of "
            "editing the old task"
        )
    if task.status == "blocked":
        raise PreconditionError("Unblock the task before editing its source facts")

    if not body.facts and not body.confirm:
        raise ValidationError("No source fact changed; choose Confirm to keep this draft.")
    try:
        merged = (
            _merge_snapshot_facts(snapshot, body.facts)
            if body.facts
            else copy.deepcopy(snapshot.get("facts") or {})
        )
    except SourceFactsError as exc:
        raise ValidationError(str(exc)) from exc
    previous_sha = str(snapshot.get("sha256") or "")
    revision = int(snapshot.get("revision", 1)) + 1
    confirmed = bool(body.confirm)
    updated = _snapshot_from(
        snapshot,
        merged,
        confirmed=confirmed,
        confirmed_by=str(ctx.actor.id) if confirmed else None,
        confirmed_actor_kind=ctx.actor.kind.value if confirmed else None,
        revision=revision,
        previous_sha256=previous_sha or None,
    )
    problem = source_facts_problem(updated)
    if confirmed and problem is not None:
        # A request cannot turn an incomplete snapshot into a confirmed one by
        # asserting it. Persist the draft, report the missing answer, and leave
        # the task paused.
        updated = _snapshot_from(
            snapshot,
            merged,
            confirmed=False,
            revision=revision,
            previous_sha256=previous_sha or None,
        )
        confirmed = False

    task.input = {**(task.input or {}), "source_facts": updated}
    lineage = (task.input or {}).get("source_fact_revision")
    if isinstance(lineage, dict):
        # A revision task may be edited once more before it runs. Its lineage
        # record must describe the snapshot this task now holds, not the one it
        # was created with.
        task.input = {
            **task.input,
            "source_fact_revision": {
                **lineage,
                "sha256": updated["sha256"],
                "version": updated["revision"],
            },
        }
    resumed = False
    if confirmed:
        if task.status == "waiting_for_input":
            await tasks.transition(task.id, Transition.RESUME)
            resumed = True
        task.last_error = None
        task.output = {}
        action = "source.facts_confirmed"
    else:
        task.last_error = problem
        task.output = {"request_input": {"question": problem}} if problem else {}
        action = "source.facts_drafted"

    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action=action,
        resource_type="task",
        resource_id=task.id,
        context={
            "reason": body.reason,
            "previous_sha256": previous_sha or None,
            "sha256": updated["sha256"],
            "revision": updated["revision"],
            "confirmed": updated["confirmed"],
            "problem": problem,
        },
    )
    response = {
        **_source_facts_payload(task, updated),
        "resumed": resumed,
        "confirmed": updated["confirmed"],
        "problem": problem,
    }
    await store_idempotency(
        ctx,
        key=key,
        operation="source_facts_edit",
        payload=payload,
        resource_id=task.id,
        response=response,
    )
    return response


@router.post("/tasks/{task_id}/source-fact-revisions", status_code=201)
async def revise_source_facts(
    task_id: str,
    body: SourceFactsEditRequest,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Create unstarted work from revised facts, keeping the old artifact intact."""
    ctx.require_human()
    raw_key = idem_key(request)
    if not raw_key:
        raise ValidationError("Source revisions require an Idempotency-Key of 1-128 characters")
    key = await _source_request_key(ctx, raw_key, "source-facts-revision")
    payload = {"task_id": task_id, **body.model_dump()}
    replayed = await check_idempotency(
        ctx, key=key, operation="source_facts_revision", payload=payload
    )
    if replayed is not None:
        return {**replayed["response"], "idempotent_replay": True}

    await _lock_source_task(ctx, task_id)
    tasks = TaskRepository(ctx.session, ctx.organization_id)
    original = await tasks.get(task_id)
    snapshot = _structured_snapshot(original)
    if snapshot is None:
        raise PreconditionError("Only structured source tasks support source revisions")
    _check_source_precondition(snapshot, body)
    if original.status in {"running", "waiting_for_approval"}:
        raise PreconditionError("Stop or finish the run before revising its source facts")
    if original.status not in {"completed", "failed", "canceled", "expired", "needs_changes"}:
        raise PreconditionError(
            "Finish or pause the original task; edit its facts in place before it runs"
        )
    try:
        merged = _merge_snapshot_facts(snapshot, body.facts)
    except SourceFactsError as exc:
        raise ValidationError(str(exc)) from exc
    updated = _snapshot_from(
        snapshot,
        merged,
        confirmed=True,
        confirmed_by=str(ctx.actor.id),
        confirmed_actor_kind=ctx.actor.kind.value,
        revision=int(snapshot.get("revision", 1)) + 1,
        previous_sha256=str(snapshot.get("sha256") or "") or None,
    )
    problem = source_facts_problem(updated)
    if problem is not None:
        raise ValidationError(problem)
    if updated["sha256"] == snapshot.get("sha256"):
        raise ValidationError("The revision does not change any source fact")

    duplicate_id = await ctx.session.scalar(
        text(
            "SELECT id FROM tasks"
            " WHERE organization_id = :org"
            "   AND input->'source_fact_revision'->>'previous_task_id' = :original"
            "   AND input->'source_fact_revision'->>'sha256' = :sha"
            "   AND status NOT IN ('canceled', 'expired', 'failed')"
            " LIMIT 1"
        ),
        {"org": ctx.organization_id, "original": original.id, "sha": updated["sha256"]},
    )
    if duplicate_id is not None:
        raise PreconditionError(
            "A revision with these source facts already exists; open it instead of "
            "creating a duplicate.",
            details={"revision_task_id": duplicate_id},
        )

    owner = await ctx.session.scalar(
        select(Agent).where(
            Agent.organization_id == ctx.organization_id, Agent.id == original.owner_agent_id
        )
    )
    if owner is None or owner.lifecycle_status != "active":
        raise PreconditionError("The source task needs an active owner before revision")
    revision_input = copy.deepcopy(original.input or {})
    revision_input["source_facts"] = updated
    # The request-changes note belongs to the old draft. The new revision
    # records why it exists in `source_fact_revision.reason`; copying the old
    # note would make the fresh task look as if it had already been rejected.
    revision_input.pop("changes_requested", None)
    # The revision is new work, not a new campaign. The same operator ceiling
    # follows an RFQ revision; a copied or client-supplied campaign cannot mint
    # fresh quota. Template revisions have no RFQ campaign and keep their own
    # ordinary task limits.
    if is_rfq_snapshot(updated):
        apply_rfq_execution_limits(revision_input, inherit_from=original.input or {})
    revision_input["source_fact_revision"] = {
        "previous_task_id": original.id,
        "previous_sha256": snapshot.get("sha256"),
        "sha256": updated["sha256"],
        "version": updated["revision"],
        "reason": body.reason,
    }
    revision = await tasks.create(
        title=original.title,
        goal=original.goal,
        task_type=original.task_type,
        owner_agent_id=original.owner_agent_id,
        org_unit_id=original.org_unit_id,
        requester_id=await _requester_id(ctx),
        requester_type=ctx.actor.kind.value,
        priority=original.priority,
        input=revision_input,
        constraints={
            key: copy.deepcopy(value)
            for key, value in (original.constraints or {}).items()
            if key != ARCHIVE_KEY
        },
        expected_output_schema=copy.deepcopy(original.expected_output_schema),
        budget_limit_tokens=original.budget_limit_tokens,
        budget_limit_usd=float(original.budget_limit_usd)
        if original.budget_limit_usd is not None
        else None,
        allow_parallel=True,
    )
    original_manifest = await ctx.session.scalar(
        select(SourceManifest).where(
            SourceManifest.organization_id == ctx.organization_id,
            SourceManifest.task_id == original.id,
        )
    )
    if original_manifest is not None:
        # A revision is new work, but it inherits the evidence the reviewer was
        # looking at. Copying only the `template_sources` flag would claim the
        # revision has sources while the executor finds no manifest row.
        await SourceIntake(ctx.session, ctx.organization_id).bind(
            revision,
            [entry["id"] for entry in original_manifest.snapshot.get("sources", [])],
            original_manifest.selection,
        )
        revision.input = {
            **(revision.input or {}),
            "source_selection_mode": original_manifest.selection,
            **({"template_sources": True} if is_template_schema(updated.get("schema")) else {}),
        }
        await ctx.session.flush()
    dependency = await tasks.add_dependency(task_id=revision.id, depends_on_task_id=original.id)
    if original.status == "needs_changes":
        # The old task is non-terminal because a reviewer sent the *draft* back,
        # not because work it owns is still running. This revision supersedes
        # that draft, so making the new task wait for the old one would deadlock
        # the only path forward. Lineage is still recorded on the dependency.
        dependency.is_satisfied = True
        await ctx.session.flush()
    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action="source.facts_revised",
        resource_type="task",
        resource_id=revision.id,
        context={
            "previous_task_id": original.id,
            "previous_sha256": snapshot.get("sha256"),
            "sha256": updated["sha256"],
            "revision": updated["revision"],
            "reason": body.reason,
        },
    )
    response = _task_dict(revision)
    await store_idempotency(
        ctx,
        key=key,
        operation="source_facts_revision",
        payload=payload,
        resource_id=revision.id,
        response=response,
    )
    return response
