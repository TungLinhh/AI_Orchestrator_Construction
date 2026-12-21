"""Operator workflow controls. The same controller is used by CLI and console."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select, text

from ai_orchestrator.api.deps import ApiContext, get_context
from ai_orchestrator.application.business_workflow import (
    BusinessWorkflowService,
    create_workflow,
    payload_hash,
)
from ai_orchestrator.application.workflow_fixtures import hiring_fixture, procurement_fixture
from ai_orchestrator.audit.service import AuditService
from ai_orchestrator.domain.business_workflow import RUBRIC_SPEC
from ai_orchestrator.domain.errors import PreconditionError, ValidationError
from ai_orchestrator.domain.procurement_intake import ProcurementIntake
from ai_orchestrator.domain.workflow_lifecycle import WorkflowKind
from ai_orchestrator.domain.workflow_revision import HiringBrief, HiringCriterion, HiringRubric
from ai_orchestrator.persistence.models import Task
from ai_orchestrator.persistence.repositories.task import TaskRepository

router = APIRouter(tags=["business-workflows"])


class ExampleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["mep_hiring", "procurement"]


class HiringRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    synthetic: bool = Field(default=False, strict=True)
    position: str = Field(min_length=3, max_length=200)
    boss_brief: str = Field(min_length=20, max_length=10000)
    salary_min: int = Field(gt=0)
    salary_max: int = Field(gt=0)
    start_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    rubric_spec: list[HiringCriterion] | None = None
    rubric_threshold: int = Field(default=70, ge=0, le=100, strict=True)

    @model_validator(mode="after")
    def role_rubric(self) -> HiringRequest:
        if self.rubric_spec is None and "mep" not in self.position.casefold():
            raise ValueError("Provide role-specific rubric criteria for a non-MEP position")
        if self.rubric_spec is not None:
            HiringRubric(rubric_spec=self.rubric_spec, rubric_threshold=self.rubric_threshold)
        return self


@router.post("/workflows/hiring", status_code=201)
async def hiring(body: HiringRequest, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    ctx.require_admin()
    from datetime import date

    try:
        date.fromisoformat(body.start_date)
    except ValueError as exc:
        raise ValidationError("Start date must be a valid calendar date") from exc
    rubric = HiringRubric(
        rubric_spec=body.rubric_spec
        if body.rubric_spec is not None
        else [HiringCriterion(key=key, max_points=weight) for key, weight in RUBRIC_SPEC],
        rubric_threshold=body.rubric_threshold,
    )
    brief = {
        **body.model_dump(),
        "headcount": 1,
        **rubric.model_dump(exclude_none=True),
    }
    root = await create_workflow(ctx.session, ctx.organization_id, "mep_hiring", "live", brief)
    return {"id": root, "mode": "live", "synthetic": body.synthetic, "started": False}


@router.post("/workflows/procurement", status_code=201)
async def procurement(
    body: ProcurementIntake, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    ctx.require_admin()
    brief = body.model_dump(mode="json")
    root = await create_workflow(ctx.session, ctx.organization_id, "procurement", "live", brief)
    return {"id": root, "mode": "live", "synthetic": body.synthetic, "started": False}


class RevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brief: HiringBrief | ProcurementIntake
    expected_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=10, max_length=10000)


@router.post("/workflows/{root_id}/revisions", status_code=201)
async def propose_revision(
    root_id: str, body: RevisionRequest, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    from ai_orchestrator.application.workflow_revisions import WorkflowRevisions

    ctx.require_admin()
    return await WorkflowRevisions(ctx.session, ctx.organization_id).propose(
        root_id, body.brief, body.expected_hash, body.reason, ctx.actor
    )


class EvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage_key: Literal[
        "interview_technical", "interview_hr", "offer_acceptance", "onboarding_evidence", "delivery"
    ]
    evidence: dict[str, Any]


@router.post("/workflows/{root_id}/cvs", status_code=201)
async def upload_cv(
    root_id: str,
    request: Request,
    file: Annotated[UploadFile, File()],
    synthetic: Annotated[bool, Form()],
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    from ai_orchestrator.application.hiring_intake import receive_cv
    from ai_orchestrator.config.settings import get_settings

    ctx.require_human()
    content = await file.read(get_settings().recruitment_mail_max_bytes + 1)
    async with request.app.state.source_parser_slots:
        return await receive_cv(
            ctx.session,
            ctx.organization_id,
            root_id,
            filename=file.filename or "upload",
            content=content,
            synthetic=synthetic,
            actor=ctx.actor,
        )


@router.get("/workflows")
async def listing(
    limit: int = 50, offset: int = 0, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValidationError("Invalid workflow pagination")
    criteria = (
        Task.organization_id == ctx.organization_id,
        Task.parent_task_id.is_(None),
        Task.input.has_key("business_workflow"),
    )
    total = (
        await ctx.session.execute(select(func.count()).select_from(Task).where(*criteria))
    ).scalar_one()
    rows = (
        (
            await ctx.session.execute(
                select(Task)
                .where(*criteria)
                .order_by(Task.created_at.desc(), Task.id)
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": r.id,
                "title": r.title,
                "kind": r.input["business_workflow"],
                "mode": r.input["mode"],
                "status": r.status,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/workflows/examples/intake")
async def example_intake(
    kind: Literal["procurement"], ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Read-only fictional sources for the real intake form, without later evidence."""
    ctx.require_admin()
    brief = procurement_fixture()
    brief.pop("delivery")
    brief["boss_brief"] += (
        " Đợt này dùng model thật với nguồn hư cấu; duyệt chất lượng và DOA "
        "phải được ghi nhận qua giao diện bởi người vận hành thử nghiệm, "
        "không tự duyệt và không coi là quyết định mua hàng thật."
    )
    intake = ProcurementIntake.model_validate(brief)
    return {"kind": kind, "synthetic": True, "intake": intake.model_dump(mode="json")}


@router.post("/workflows/examples", status_code=201)
async def example(body: ExampleRequest, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    ctx.require_admin()
    brief = hiring_fixture() if body.kind == "mep_hiring" else procurement_fixture()
    root = await create_workflow(ctx.session, ctx.organization_id, body.kind, "simulation", brief)
    return {"id": root, "mode": "simulation", "synthetic": True, "started": False}


@router.get("/workflows/{root_id}")
async def detail(
    root_id: str, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    report = await BusinessWorkflowService(request.app.state.db, ctx.organization_id).report(
        root_id
    )
    if report["kind"] == "procurement" and ctx.is_admin:
        root = await TaskRepository(ctx.session, ctx.organization_id).get(root_id)
        # The common report historically exposes only hiring-editable fields.
        # Supply source intake for the revision editor, never delivery/approval evidence.
        report["brief"] = {
            key: value
            for key, value in root.input["brief"].items()
            if key in ProcurementIntake.model_fields
        }
    return report


@router.get("/workflows/{root_id}/artifacts/download")
async def download_workflow_artifacts(
    root_id: str, request: Request, ctx: ApiContext = Depends(get_context)
) -> Response:
    from ai_orchestrator.application.workflow_exports import render_workflow_bundle

    report = await BusinessWorkflowService(request.app.state.db, ctx.organization_id).report(
        root_id
    )
    content = render_workflow_bundle(report).encode("utf-8")
    return Response(
        content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="workflow-artifacts.md"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.post("/workflows/{root_id}/run")
async def run(
    root_id: str, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    ctx.require_admin()
    root = await TaskRepository(ctx.session, ctx.organization_id).get(root_id)
    if root.parent_task_id or not root.input.get("business_workflow"):
        raise ValidationError("Run requires a workflow root")
    if root.status in {"completed", "failed", "canceled", "expired"}:
        raise PreconditionError("This workflow is terminal; create a new run for changed inputs")
    report = await BusinessWorkflowService(request.app.state.db, ctx.organization_id).report(
        root_id
    )
    if report["waiting"]:
        raise PreconditionError(
            "Recruitment needs new source evidence in a reviewed revision",
            details=report["waiting"],
        )
    if report.get("correction"):
        raise PreconditionError(
            "Correct the delivery evidence before resuming; the three-way match has a discrepancy",
            details={"correction": report["correction"]},
        )
    if report.get("requested_input"):
        raise PreconditionError(
            "Answer the outstanding question before resuming",
            details={"requested_input": report["requested_input"]},
        )
    from ai_orchestrator.application.workflow_commands import command_for

    command = await command_for(ctx.session, ctx.organization_id, root_id)
    if command and command.paused:
        raise PreconditionError("Confirm the feedback plan before resuming")
    started = await request.app.state.workflow_drivers.submit(
        ctx.organization_id, root_id, WorkflowKind.BUSINESS, session=ctx.session
    )
    return {"id": root_id, "started": started, "already_running": not started}


@router.post("/workflows/{root_id}/evidence")
async def evidence(
    root_id: str, body: EvidenceRequest, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    ctx.require_human()
    root = await TaskRepository(ctx.session, ctx.organization_id).get(root_id)
    if (
        root.parent_task_id
        or not root.input.get("business_workflow")
        or root.status in {"completed", "failed", "canceled", "expired"}
    ):
        raise PreconditionError("Evidence requires an open workflow")
    key = "onboarding_setup" if body.stage_key == "onboarding_evidence" else body.stage_key
    stage = (
        await ctx.session.execute(
            select(Task).where(
                Task.organization_id == ctx.organization_id,
                Task.parent_task_id == root_id,
                Task.input["stage_key"].astext == key,
            )
        )
    ).scalar_one_or_none()
    if stage is None or stage.status not in {"assigned", "waiting_for_input"}:
        raise PreconditionError("Cannot replace evidence for an executed or in-flight stage")
    if body.stage_key in {"interview_technical", "interview_hr"}:
        from ai_orchestrator.domain.business_workflow import passing_interview_candidates

        intake = await ctx.session.scalar(
            select(Task).where(
                Task.organization_id == ctx.organization_id,
                Task.parent_task_id == root_id,
                Task.input["stage_key"].astext == "cv_intake",
                Task.status == "completed",
            )
        )
        if intake is None:
            raise PreconditionError("Receive and review CV identities before recording interviews")
        try:
            passing_interview_candidates(body.evidence, intake.output.get("cvs", []))
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
    brief = {**root.input["brief"], body.stage_key: body.evidence}
    root.input = {**root.input, "brief": brief}
    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action="workflow.evidence.submitted",
        resource_type="task",
        resource_id=stage.id,
        task_id=stage.id,
        context={"stage": body.stage_key, "evidence_hash": payload_hash(body.evidence)},
    )
    await request.app.state.workflow_drivers.submit(
        ctx.organization_id, root_id, WorkflowKind.BUSINESS, session=ctx.session
    )
    return {
        "id": root_id,
        "stage_key": body.stage_key,
        "recorded": True,
        "continuation_requested": True,
    }


class CorrectionRequest(BaseModel):
    """Corrected delivery evidence for a workflow paused on a mismatch."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    stage_key: Literal["delivery"] = "delivery"
    expected_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence: dict[str, Any]
    reason: str = Field(min_length=5, max_length=10000)


class SupplementRequest(BaseModel):
    """A human answer to a model stage's structured input request."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    stage_key: str = Field(min_length=1, max_length=100)
    expected_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    answer: str = Field(min_length=1, max_length=10000)
    reason: str = Field(default="", max_length=10000)


@router.post("/workflows/{root_id}/corrections")
async def corrections(
    root_id: str, body: CorrectionRequest, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Record corrected evidence and resume the workflow in place.

    The discrepancy is not a dead end: the previous evidence, the operator, the
    time and the reason are kept, and the affected match re-runs with the fix.
    """
    ctx.require_human()
    result = await BusinessWorkflowService(
        request.app.state.db, ctx.organization_id
    ).correct_evidence(
        root_id,
        body.stage_key,
        body.evidence,
        body.reason,
        ctx.actor,
        expected_version=body.expected_version,
    )
    await request.app.state.workflow_drivers.submit(
        ctx.organization_id, root_id, WorkflowKind.BUSINESS, session=ctx.session
    )
    return result


@router.post("/workflows/{root_id}/supplements")
async def supplements(
    root_id: str, body: SupplementRequest, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Answer an outstanding business question and resume the same workflow."""
    ctx.require_human()
    result = await BusinessWorkflowService(request.app.state.db, ctx.organization_id).supply_input(
        root_id,
        body.stage_key,
        body.answer,
        body.reason,
        ctx.actor,
        expected_version=body.expected_version,
    )
    await request.app.state.workflow_drivers.submit(
        ctx.organization_id, root_id, WorkflowKind.BUSINESS, session=ctx.session
    )
    return result


@router.post("/workflows/{root_id}/retry", status_code=201)
async def retry(root_id: str, ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    ctx.require_admin()
    source = await TaskRepository(ctx.session, ctx.organization_id).get(root_id)
    if (
        source.parent_task_id
        or not source.input.get("business_workflow")
        or not (
            source.status == "failed"
            or (
                source.status == "completed"
                and source.input.get("business_workflow") == "procurement"
            )
        )
    ):
        raise PreconditionError("Retry requires a failed workflow or completed procurement review")
    await ctx.session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:org), hashtext(:root))"),
        {"org": ctx.organization_id, "root": "retry:" + root_id},
    )
    active = (
        (
            await ctx.session.execute(
                select(Task).where(
                    Task.organization_id == ctx.organization_id,
                    Task.parent_task_id.is_(None),
                    Task.input["reuse_source"].astext == root_id,
                    Task.status.not_in(("completed", "failed", "canceled", "expired")),
                )
            )
        )
        .scalars()
        .first()
    )
    if active:
        return {
            "id": active.id,
            "mode": active.input["mode"],
            "source_root": root_id,
            "started": False,
            "already_active": True,
        }
    root = await create_workflow(
        ctx.session,
        ctx.organization_id,
        source.input["business_workflow"],
        source.input["mode"],
        source.input["brief"],
        reuse_source=root_id,
    )
    return {"id": root, "mode": source.input["mode"], "source_root": root_id, "started": False}


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=10, max_length=10000)


class FeedbackConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    answers: str = Field(default="", max_length=10000)
    new_revision: bool = False


@router.post("/workflows/{root_id}/feedback", status_code=202)
async def feedback(
    root_id: str, body: FeedbackRequest, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    from ai_orchestrator.application.workflow_feedback import request_feedback

    ctx.require_admin()
    kind = await request_feedback(
        ctx.session, ctx.organization_id, root_id, body.message, ctx.actor
    )
    await ctx.session.commit()
    await request.app.state.workflow_drivers.cancel(ctx.organization_id, root_id)
    request.app.state.workflow_drivers.start(ctx.organization_id, root_id, kind, persist=False)
    return {"id": root_id, "paused": True, "feedback_recorded": True}


@router.post("/workflows/{root_id}/feedback/confirm")
async def confirm_feedback(
    root_id: str,
    body: FeedbackConfirmation,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    from ai_orchestrator.application.workflow_feedback import WorkflowFeedbackService

    ctx.require_admin()
    destination, kind = await WorkflowFeedbackService(
        request.app.state.db, ctx.organization_id
    ).confirm(
        root_id,
        ctx.actor,
        revision=body.revision,
        answers=body.answers,
        new_revision=body.new_revision,
    )
    request.app.state.workflow_drivers.start(ctx.organization_id, destination, kind, persist=False)
    return {
        "id": destination,
        "started": True,
        "revision_of": root_id if destination != root_id else None,
    }


@router.post("/workflows/{root_id}/actions/{action_id}/reconcile")
async def reconcile_action(
    root_id: str, action_id: str, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    from ai_orchestrator.application.connector_actions import ConnectorActions
    from ai_orchestrator.domain.state_machines import Transition
    from ai_orchestrator.integrations.recruitment_mail import RecruitmentMailbox
    from ai_orchestrator.persistence.models import ConnectorAction

    ctx.require_human()
    row = await ctx.session.get(ConnectorAction, action_id)
    if not row or row.root_task_id != root_id:
        raise ValidationError("Connector action does not belong to this workflow")
    root = await TaskRepository(ctx.session, ctx.organization_id).get(root_id)
    if root.status in {"completed", "failed", "canceled", "expired"}:
        raise PreconditionError("Reconciliation requires an open workflow")
    await ctx.session.commit()
    result = await ConnectorActions(request.app.state.db, ctx.organization_id).reconcile(
        action_id, RecruitmentMailbox(ctx.organization_id), ctx.actor
    )
    await request.app.state.db.bind_tenant(ctx.session, ctx.organization_id)
    if result["state"] == "confirmed" or result.get("not_attempted"):
        task = await TaskRepository(ctx.session, ctx.organization_id).get(result["stage_task_id"])
        if task.status == "blocked":
            await TaskRepository(ctx.session, ctx.organization_id).transition(
                task.id, Transition.ASSIGN
            )
            task.constraints = {
                k: v for k, v in task.constraints.items() if k != "controller_interrupted"
            }
    return result


class FeedbackAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    answers: str = Field(min_length=5, max_length=10000)


@router.post("/workflows/{root_id}/feedback/answer", status_code=202)
async def answer_feedback(
    root_id: str, body: FeedbackAnswer, request: Request, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    from ai_orchestrator.application.workflow_feedback import WorkflowFeedbackService

    ctx.require_admin()
    kind = await WorkflowFeedbackService(request.app.state.db, ctx.organization_id).answer(
        root_id, ctx.actor, revision=body.revision, answers=body.answers
    )
    request.app.state.workflow_drivers.start(ctx.organization_id, root_id, kind, persist=False)
    return {"id": root_id, "answers_recorded": True}
