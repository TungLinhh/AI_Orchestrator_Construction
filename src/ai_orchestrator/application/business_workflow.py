"""Ordered workflows persisted as tasks, executions, reviews and outbox events."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ai_orchestrator.agent_runtime.workflow_evidence import WorkflowEvidenceRuntime
from ai_orchestrator.application.connector_actions import ConnectorActions, ConnectorUnknown
from ai_orchestrator.application.model_profiles import build_tenant_gateway
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.application.workflow_commands import command_for, command_view
from ai_orchestrator.application.workflow_lifecycle import workflow_run
from ai_orchestrator.application.workflow_schemas import (
    accepted_artifact_schema,
    artifact_schema,
    validate_shape,
)
from ai_orchestrator.approvals.service import ApprovalRequest, ApprovalService
from ai_orchestrator.audit.service import AuditService
from ai_orchestrator.config.settings import DEV_DATA_DIR, get_settings
from ai_orchestrator.domain.business_workflow import (
    HIRING,
    RUBRIC_SPEC,
    WORKFLOWS,
    WorkflowStage,
    compose_cv_assessment_reasons,
    cv_assessment_summaries,
    hiring_blocker,
    match_report,
    passing_interview_candidates,
    score_cv,
)
from ai_orchestrator.domain.contracts import Actor
from ai_orchestrator.domain.enums import ActorType, EventType, RunMode
from ai_orchestrator.domain.errors import PreconditionError, ValidationError
from ai_orchestrator.domain.hiring_process import JD_SECTIONS
from ai_orchestrator.domain.procurement_intake import fixture_references
from ai_orchestrator.domain.procurement_negotiation import negotiation_facts, validate_negotiation
from ai_orchestrator.domain.state_machines import Transition
from ai_orchestrator.domain.workflow_lifecycle import WorkflowKind
from ai_orchestrator.domain.workflow_text import (
    validate_generated_text,
    validate_jd_authority,
    validate_jd_kpis,
)
from ai_orchestrator.integrations.recruitment_mail import RecruitmentMailbox
from ai_orchestrator.persistence.base import utcnow
from ai_orchestrator.persistence.models import (
    Agent,
    Approval,
    AuditLog,
    ConnectorAction,
    Event,
    ModelUsage,
    Task,
)
from ai_orchestrator.persistence.repositories.task import ExecutionRepository, TaskRepository
from ai_orchestrator.persistence.session import Database
from ai_orchestrator.telemetry.logging import get_logger

logger = get_logger(__name__)
_SCORING_SUMMARY_POLICY = "source_composed_reasons_and_notes_v2"
SYSTEM = Actor(id="workflow-controller", kind=ActorType.SYSTEM, display_name="Workflow controller")


def payload_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def validate_artifact(
    key: str, output: dict[str, Any], brief: dict[str, Any], prior: dict[str, Any]
) -> None:
    """Check actual business evidence as well as contract fields."""
    validate_generated_text(
        output,
        {str(cv.get("candidate_name", "")) for cv in prior.get("cv_intake", {}).get("cvs", [])}
        | {str(s.get("supplier_id", "")) for s in brief.get("suppliers", [])}
        | {str(m.get("name", "")) for m in brief.get("boq", [])},
    )
    if key == "jd":
        sections = output["sections"]
        names = set(sections) if isinstance(sections, dict) else {r.get("name") for r in sections}
        if names != set(JD_SECTIONS):
            raise ValueError("JD must contain exactly the six named O-Nexus sections")
        values = (
            list(sections.values())
            if isinstance(sections, dict)
            else [r.get("content") for r in sections]
        )
        if any(not isinstance(v, str) or len(v.strip()) < 20 for v in values):
            raise ValueError("Every JD section needs substantive content")
        authority = (
            sections["Thẩm quyền (DOA)"]
            if isinstance(sections, dict)
            else next(row["content"] for row in sections if row["name"] == "Thẩm quyền (DOA)")
        )
        validate_jd_authority(authority)
        kpi_section = (
            sections["KPI"]
            if isinstance(sections, dict)
            else next(row["content"] for row in sections if row["name"] == "KPI")
        )
        validate_jd_kpis(kpi_section, output["kpis"])
    elif key == "rubric":
        rows = output["criteria"]
        spec = brief.get("rubric_spec") or [{"key": k, "max_points": w} for k, w in RUBRIC_SPEC]
        if len(rows) != len(spec) or {r["key"]: r["max_points"] for r in rows} != {
            r["key"]: r["max_points"] for r in spec
        }:
            raise ValueError("Rubric keys and weights must equal the proposed specification")
        if output["threshold"] != brief.get("rubric_threshold", 70):
            raise ValueError("Rubric threshold must equal the confirmed hiring brief")
    elif key == "scoring":
        cvs = {c["candidate_id"]: c for c in prior["cv_intake"]["cvs"]}
        rows = output["candidates"]
        if len(rows) != len(cvs) or {r["candidate_id"] for r in rows} != set(cvs):
            raise ValueError("Score each received CV exactly once using its SHA-256 candidate_id")
        for row in rows:
            if not all(row.get(k) for k in ("strengths", "gaps", "interview_questions")):
                raise ValueError("Every CV needs strengths, gaps and targeted interview questions")
            try:
                row["score"] = score_cv(
                    row["criteria"],
                    cvs[row["candidate_id"]]["text"],
                    prior["rubric"].get("criteria") or brief.get("rubric_spec"),
                )
            except ValueError as exc:
                raise ValueError("Candidate " + row["candidate_id"][:12] + ": " + str(exc)) from exc
            row["source_sha256"] = row["candidate_id"]
            row["recommendation"] = (
                "interview" if row["score"] >= prior["rubric"]["threshold"] else "not_shortlisted"
            )
    elif key == "selection":
        candidate = output["recommended_candidate_id"]
        scored = {c["candidate_id"]: c for c in prior["scoring"]["candidates"]}
        if candidate not in scored or scored[candidate]["score"] < prior["rubric"]["threshold"]:
            eligible = [
                ident
                for ident, row in scored.items()
                if row["score"] >= prior["rubric"]["threshold"]
            ]
            raise ValueError(
                "Selection candidate_id must equal an eligible reviewed SHA-256 ID above the"
                " threshold. Allowed IDs: " + json.dumps(eligible)
            )
        for interview in ("interview_technical", "interview_hr"):
            if candidate not in passing_interview_candidates(
                prior[interview], prior["cv_intake"]["cvs"]
            ):
                raise ValueError(
                    "Recommended candidate requires passing evidence from both interview rounds"
                )
    elif key == "offer":
        if output["candidate_id"] != prior["selection"]["recommended_candidate_id"]:
            raise ValueError("Offer must reference the reviewed selected candidate")
        if (
            not isinstance(output["salary"], (int, float))
            or isinstance(output["salary"], bool)
            or not brief["salary_min"] <= output["salary"] <= brief["salary_max"]
        ):
            raise ValueError("Salary must remain within the boss-approved range")
        if output["start_date"] != brief["start_date"]:
            raise ValueError("Offer start_date must match the supplied date")
    elif key == "plan":
        rows = output["material_plan"]
        expected = {r["material_id"]: r for r in brief["boq"]}
        if len(rows) != len(expected) or {r["material_id"] for r in rows} != set(expected):
            raise ValueError("Material plan must cover every BOQ material exactly once")
        for row in rows:
            material = expected[row["material_id"]]
            if any(
                row.get(field) != material[field]
                for field in ("quantity", "technical_spec", "long_lead")
            ):
                raise ValueError(
                    "Material plan quantities, specifications and long-lead flags "
                    "must equal the BOQ"
                )
    elif key == "rfq":
        supplier_ids = {s["supplier_id"] for s in brief["suppliers"]}
        if (
            len(output["supplier_ids"]) != len(supplier_ids)
            or set(output["supplier_ids"]) != supplier_ids
        ):
            raise ValueError("RFQ must cover every supplied vendor exactly once")
        quotes = {
            (supplier["supplier_id"], quote["material_id"]): quote
            for supplier in brief["suppliers"]
            for quote in supplier["quotes"]
        }
        register = output["quote_register"]
        if len(register) != len(quotes) or {
            (row["supplier_id"], row["material_id"]) for row in register
        } != set(quotes):
            raise ValueError(
                "RFQ quote register must cover every supplier/material pair exactly once"
            )
        for row in register:
            source = quotes[(row["supplier_id"], row["material_id"])]
            if any(row[field] != source[field] for field in ("quantity", "unit_price")):
                raise ValueError(
                    "RFQ quote register quantities and prices must match supplied quotations"
                )
    elif key == "qualification":
        expected = {s["supplier_id"]: s for s in brief["suppliers"]}
        rows = output["suppliers"]
        if len(rows) != len(expected) or {s["supplier_id"] for s in rows} != set(expected):
            raise ValueError("Qualification must cover every supplier")
        for s in rows:
            if s["classification"] not in {"green", "yellow", "red"} or not s.get("reason"):
                raise ValueError("Supplier classification and reason required")
            if not expected[s["supplier_id"]]["legal_valid"] and s["classification"] != "red":
                raise ValueError("Invalid legal credentials must be classified red")
    elif key == "quality":
        quotes = {
            (s["supplier_id"], q["material_id"]): q for s in brief["suppliers"] for q in s["quotes"]
        }
        rows = output["assessments"]
        if len(rows) != len(quotes) or {(r["supplier_id"], r["material_id"]) for r in rows} != set(
            quotes
        ):
            raise ValueError("Quality review must cover every supplier/material pair")
        for r in rows:
            q = quotes[(r["supplier_id"], r["material_id"])]
            if (
                type(r.get("accepted")) is not bool
                or r.get("certificate_ref") != q["certificate_ref"]
            ):
                raise ValueError(
                    "Quality decision needs exact certificate source and boolean accepted"
                )
            if r["accepted"] and (not q["certificate_ref"] or not q["spec_compliant"]):
                raise ValueError("Uncertified/noncompliant material cannot pass quality")
            if not r.get("reason"):
                raise ValueError("Each quality decision needs a reason")
    elif key == "comparison":
        expected = {m["material_id"]: m for m in brief["boq"]}
        quotes = {
            (s["supplier_id"], q["material_id"]): q for s in brief["suppliers"] for q in s["quotes"]
        }
        qualification = {
            s["supplier_id"]: s["classification"] for s in prior["qualification"]["suppliers"]
        }
        quality = {
            (r["supplier_id"], r["material_id"]): r["accepted"]
            for r in prior["quality"]["assessments"]
        }
        rows = output["comparison"]
        if len(rows) != len(quotes) or {
            (row["supplier_id"], row["material_id"]) for row in rows
        } != set(quotes):
            raise ValueError("Comparison must cover every supplier/material pair exactly once")
        for row in rows:
            pair = (row["supplier_id"], row["material_id"])
            quote = quotes[pair]
            pair_eligible = (
                qualification.get(row["supplier_id"]) in {"green", "yellow"}
                and quality.get(pair) is True
            )
            if (
                row["total_price"] != quote["quantity"] * quote["unit_price"]
                or row["delivery_days"] != quote["delivery_days"]
                or row["warranty_months"] != quote["warranty_months"]
                or row["eligible"] is not pair_eligible
            ):
                raise ValueError(
                    "Comparison price, delivery, warranty and eligibility must "
                    "match reviewed source evidence"
                )
        awards = output["recommended_awards"]
        if len(awards) != len(expected) or {r["material_id"] for r in awards} != set(expected):
            raise ValueError("Award must cover every BOQ material exactly once")
        for r in awards:
            pair = (r["supplier_id"], r["material_id"])
            if (
                pair not in quotes
                or qualification.get(r["supplier_id"]) not in {"green", "yellow"}
                or not quality.get(pair)
            ):
                raise ValueError("Cannot award red suppliers or unapproved material quality")
            if (
                r["quantity"] != expected[r["material_id"]]["quantity"]
                or r["unit_price"] != quotes[pair]["unit_price"]
            ):
                raise ValueError("Award quantities/prices must match actual BOQ and quotes")
        output["total_vnd"] = sum(r["quantity"] * r["unit_price"] for r in awards)

    elif key == "negotiation":
        validate_negotiation(output, brief, prior)


_FUTURE_EVIDENCE_KEYS = frozenset(
    {
        "test_cvs",
        "interview_technical",
        "interview_hr",
        "offer_acceptance",
        "onboarding_evidence",
        "delivery",
    }
)
_HIRING_REVIEW_EVIDENCE_KEYS = frozenset(
    {"interview_technical", "interview_hr", "offer_acceptance", "onboarding_evidence"}
)


def _model_brief(brief: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in brief.items() if key not in _FUTURE_EVIDENCE_KEYS}


async def create_workflow(
    session: AsyncSession,
    org: str,
    kind: str,
    mode: str,
    brief: dict[str, Any],
    reuse_source: str | None = None,
) -> str:
    if reuse_source and kind == "mep_hiring" and mode == "live":
        # Retry is a fresh review campaign. Prior human evidence is bound to the
        # old interviews/offer and must never authorize regenerated artifacts.
        brief = {
            key: copy.deepcopy(value)
            for key, value in brief.items()
            if key not in _HIRING_REVIEW_EVIDENCE_KEYS
        }
    if reuse_source and kind == "procurement" and mode == "live":
        brief = {key: copy.deepcopy(value) for key, value in brief.items() if key != "delivery"}
    if kind not in WORKFLOWS or mode not in {"simulation", "live"}:
        raise ValidationError("Unknown workflow or run mode")
    if mode == "simulation" and brief.get("synthetic") is not True:
        raise ValidationError("Simulation requires explicit synthetic inputs")
    if kind == "mep_hiring":
        if (
            not brief.get("position")
            or brief.get("headcount") != 1
            or not isinstance(brief.get("salary_min"), (int, float))
            or not isinstance(brief.get("salary_max"), (int, float))
            or not 0 < brief["salary_min"] <= brief["salary_max"]
        ):
            raise ValidationError(
                "Hiring requires a position, one headcount and a valid salary range"
            )
        from ai_orchestrator.domain.workflow_revision import HiringRubric

        try:
            HiringRubric(
                rubric_spec=brief.get("rubric_spec")
                or [{"key": k, "max_points": w} for k, w in RUBRIC_SPEC],
                rubric_threshold=brief.get("rubric_threshold", 70),
            )
        except ValueError as exc:
            raise ValidationError("Invalid hiring rubric: " + str(exc)) from exc
        if mode == "simulation" and not brief.get("test_cvs"):
            raise ValidationError("Simulation requires actual CV test attachments to send")
        sop_codes = ["ONX-BO-HR-SOP-004"]
    else:
        if not brief.get("boq") or len(brief.get("suppliers", [])) < 3:
            raise ValidationError(
                "Procurement requires a nonempty BOQ and at least three suppliers"
            )
        sop_codes = ["ONX-MO-PRC-SOP-005", "ONX-MO-PRC-SOP-006"]
    sources = []
    for code in sop_codes:
        row = (
            (
                await session.execute(
                    text(
                        (
                            "SELECT code, name_vi, source FROM sop_definitions WHERE "
                            "organization_id=:org AND code=:code"
                        )
                    ),
                    {"org": org, "code": code},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise PreconditionError(
                "Required O-Nexus SOP is not registered: "
                + code
                + ". Ask an administrator to initialize the procedure catalogue for this company.",
                details={
                    "missing_sop": code,
                    "organization_id": org,
                    "setup_command": "uv run python scripts/seed_process_spine.py --org " + org,
                },
            )
        sources.append(dict(row))
    names = {s.owner for s in WORKFLOWS[kind]}
    agents = {
        a.name: a
        for a in (
            await session.execute(
                select(Agent).where(Agent.organization_id == org, Agent.name.in_(names))
            )
        )
        .scalars()
        .all()
    }
    if set(agents) != names:
        raise PreconditionError("Required workflow owner agents are not registered")
    tasks = TaskRepository(session, org)
    root = await tasks.create(
        title="Tuyển " + brief["position"] + " đến onboarding"
        if kind == "mep_hiring"
        else "Chuẩn bị mua vật tư và chọn NCC",
        goal=brief.get("boss_brief", "Complete the ordered O-Nexus workflow"),
        task_type="coordination",
        owner_agent_id=agents["Executive Agent"].id,
        allow_parallel=True,
        input={
            "business_workflow": kind,
            "workflow_version": 1,
            "mode": mode,
            "brief": brief,
            "sop_sources": sources,
            "reuse_source": reuse_source,
        },
    )
    previous = None
    for stage in WORKFLOWS[kind]:
        if stage.simulation_only and mode != "simulation":
            continue
        owner = agents[stage.owner]
        child = await tasks.create(
            title=stage.title,
            goal=stage.instruction or stage.title,
            task_type="analysis",
            owner_agent_id=owner.id,
            org_unit_id=owner.org_unit_id,
            parent_task_id=root.id,
            input={"business_workflow": kind, "stage_key": stage.key, "mode": mode},
            expected_output_schema=artifact_schema(stage.key),
        )
        if previous:
            await tasks.add_dependency(task_id=child.id, depends_on_task_id=previous)
        previous = child.id
    await AuditService(session, org).record(
        actor=SYSTEM,
        action="workflow.created",
        resource_type="task",
        resource_id=root.id,
        task_id=root.id,
        context={"kind": kind, "mode": mode, "source_codes": sop_codes},
    )
    return str(root.id)


class BusinessWorkflowService:
    def __init__(
        self,
        db: Database,
        organization_id: str,
        *,
        runtime_factory: Callable[..., Any] | None = None,
        mailbox_factory: Callable[..., Any] = RecruitmentMailbox,
    ) -> None:
        self.db = db
        self.org = organization_id
        self.runtime_factory = runtime_factory
        self.mailbox_factory = mailbox_factory

    async def report(self, root_id: str) -> dict[str, Any]:
        async with self.db.tenant_session(self.org) as session:
            root = await TaskRepository(session, self.org).get(root_id)
            if not root.input.get("business_workflow") or root.parent_task_id:
                raise ValidationError("Task is not a business workflow root")
            rows = (
                (
                    await session.execute(
                        select(Task)
                        .where(Task.organization_id == self.org, Task.parent_task_id == root_id)
                        .order_by(Task.created_at, Task.id)
                    )
                )
                .scalars()
                .all()
            )
            # Stage order is a workflow contract, not a creation-clock property.
            # A paused selection must not be reported as a later onboarding stage
            # when timestamps tie or the clock changes during task creation.
            stage_order = {
                stage.key: index
                for index, stage in enumerate(WORKFLOWS[root.input["business_workflow"]])
            }
            rows = sorted(
                rows,
                key=lambda row: (
                    stage_order.get(row.input.get("stage_key", ""), len(stage_order)),
                    row.id,
                ),
            )
            current_stages = {row.input.get("stage_key"): row for row in rows}
            ids = [root_id, *(t.id for t in rows)]
            usage = (
                (
                    await session.execute(
                        select(ModelUsage).where(
                            ModelUsage.organization_id == self.org, ModelUsage.task_id.in_(ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
            events = len(
                (
                    await session.execute(
                        select(Event.id).where(
                            Event.organization_id == self.org, Event.subject.in_(ids)
                        )
                    )
                ).all()
            )
            audits = len(
                (
                    await session.execute(
                        select(AuditLog.id).where(
                            AuditLog.organization_id == self.org, AuditLog.task_id.in_(ids)
                        )
                    )
                ).all()
            )
            fake = sum(
                u.provider in {"fake", "scripted", "deterministic", "unit-fake"} for u in usage
            )
            actions = (
                await session.scalars(
                    select(ConnectorAction)
                    .where(
                        ConnectorAction.organization_id == self.org,
                        ConnectorAction.root_task_id == root_id,
                    )
                    .order_by(ConnectorAction.created_at)
                )
            ).all()
            command = await command_for(session, self.org, root_id)
            active = next((row for row in rows if row.status != "completed"), None)
            prior = {
                row.input["stage_key"]: row.output or {}
                for row in rows
                if row.status == "completed"
            }
            waiting = (
                hiring_blocker(active.input["stage_key"], prior)
                if active
                and root.status not in {"completed", "failed", "canceled", "expired"}
                and root.input["business_workflow"] == "mep_hiring"
                else None
            )
            active_output = (active.output or {}) if active else {}
            open_workflow = root.status not in {"completed", "failed", "canceled", "expired"}
            correction = None
            requested_input = None
            if active and open_workflow and active.status == "waiting_for_input":
                if active_output.get("awaiting_correction"):
                    correction = {
                        "stage_key": "delivery",
                        "match": active_output,
                        "version": payload_hash(
                            {
                                "output": active_output,
                                "history_count": len(
                                    root.constraints.get("evidence_corrections", [])
                                ),
                            }
                        ),
                    }
                request = active_output.get("request_input")
                if isinstance(request, dict):
                    requested_input = {
                        "stage_key": active.input.get("stage_key"),
                        **request,
                        "version": payload_hash(
                            {
                                "output": active_output,
                                "history_count": len(
                                    root.constraints.get("model_supplements", {}).get(
                                        active.input.get("stage_key"), []
                                    )
                                ),
                            }
                        ),
                    }
            return {
                "waiting": waiting,
                "correction": correction,
                "requested_input": requested_input,
                "evidence_corrections": root.constraints.get("evidence_corrections", []),
                "model_supplements": root.constraints.get("model_supplements", {}),
                "connector_actions": [
                    {
                        "id": a.id,
                        "state": a.state,
                        "snapshot": a.snapshot,
                        "receipt": a.receipt,
                        "last_error": a.last_error,
                    }
                    for a in actions
                ],
                "control": command_view(command),
                "revision_of": root.input.get("revision_of"),
                "brief": {
                    key: value
                    for key, value in root.input["brief"].items()
                    if key
                    in {
                        "position",
                        "boss_brief",
                        "salary_min",
                        "salary_max",
                        "start_date",
                        "rubric_spec",
                        "rubric_threshold",
                    }
                },
                "brief_hash": payload_hash(root.input["brief"]),
                "id": root.id,
                "kind": root.input["business_workflow"],
                "mode": root.input["mode"],
                "synthetic": root.input["brief"].get("synthetic", False),
                "title": root.title,
                "status": root.status,
                "error": root.last_error
                or root.constraints.get("workflow_lifecycle", {}).get("reason"),
                "lifecycle": root.constraints.get("workflow_lifecycle", {}),
                "summary": root.output or {},
                "sources": root.input["sop_sources"],
                "mail_intake": {
                    "address": get_settings().recruitment_mail_address
                    if get_settings().recruitment_mail_org == self.org
                    else None,
                    "subject": RecruitmentMailbox.subject(root.id),
                    "manual_count": len(root.constraints.get("manual_cv_intake", [])),
                    "manual_upload_allowed": root.input["mode"] == "live"
                    and any(
                        row.input.get("stage_key") == "rubric_review" and row.status == "completed"
                        for row in current_stages.values()
                    )
                    and any(
                        row.input.get("stage_key") == "cv_intake"
                        and row.status in {"assigned", "waiting_for_input"}
                        for row in current_stages.values()
                    )
                    and root.status not in {"completed", "failed", "canceled", "expired"},
                }
                if root.input["business_workflow"] == "mep_hiring"
                else None,
                "evidence": {
                    "real_model_calls": len(usage) - fake,
                    "fake_model_calls": fake,
                    "models": sorted({u.model_used for u in usage}),
                    "events": events,
                    "audits": audits,
                },
                "completed": sum(t.status == "completed" for t in rows),
                "total": len(rows),
                "stages": [
                    {
                        "id": t.id,
                        "key": t.input["stage_key"],
                        "title": t.title,
                        "owner_agent_id": t.owner_agent_id,
                        "status": t.status,
                        "output": t.output or {},
                        "artifact_hash": payload_hash(t.output) if t.output is not None else None,
                        "error": t.last_error,
                        "reused_from": t.constraints.get("reused_artifact_source"),
                    }
                    for t in rows
                ],
            }

    async def run(self, root_id: str) -> dict[str, Any]:
        try:
            async with workflow_run(self.db, self.org, root_id, WorkflowKind.BUSINESS):
                return await self._run_steps(root_id)
        except Exception:
            report = await self.report(root_id)
            if report["status"] == "failed":
                return report
            raise

    async def _run_steps(self, root_id: str) -> dict[str, Any]:
        report = await self.report(root_id)
        if report["status"] in {"completed", "failed", "canceled", "expired"}:
            return report
        if report["status"] == "blocked" and (
            report["waiting"] or report["correction"] or report["requested_input"]
        ):
            return report
        async with self.db.tenant_session(self.org) as session:
            repo = TaskRepository(session, self.org)
            root = await repo.get(root_id)
            kind = root.input["business_workflow"]
            mode = root.input["mode"]
            brief = copy.deepcopy(root.input["brief"])
            reuse_source = root.input.get("reuse_source")
            if root.status == "blocked":
                await repo.transition(root_id, Transition.UNBLOCK)
            elif root.status == "assigned":
                await repo.transition(root_id, Transition.BEGIN_WORK)
            execution = await ExecutionRepository(session, self.org).start(
                task_id=root_id,
                agent_id=root.owner_agent_id,
                runtime_adapter="business_workflow",
                model_profile="workflow-controller",
                attempt=1
                + len(await ExecutionRepository(session, self.org).list_for_task(root_id)),
            )
            execution_id = str(execution.id)
        prior: dict[str, Any] = {}
        stage_ids = {s["key"]: s["id"] for s in report["stages"]}
        for stage in WORKFLOWS[kind]:
            if stage.key not in stage_ids:
                continue
            logger.info("business_workflow.step", root_id=root_id, stage=stage.key, mode=mode)
            async with self.db.committing_tenant_session(self.org) as session:
                repo = TaskRepository(session, self.org)
                current_root = await repo.get(root_id)
                if current_root.status in {"canceled", "expired", "failed"}:
                    raise ValueError("Workflow stopped before stage " + stage.key)
                task = await repo.get(stage_ids[stage.key])
                if task.status == "completed":
                    prior[stage.key] = copy.deepcopy(task.output or {})
                    continue
                if task.status in {"failed", "canceled", "expired"}:
                    raise ValueError("Predecessor/stage did not complete: " + stage.key)
                for predecessor in prior:
                    if (await repo.get(stage_ids[predecessor])).status != "completed":
                        raise ValueError("A prerequisite is no longer completed")
                blocker = hiring_blocker(stage.key, prior) if kind == "mep_hiring" else None
                if blocker:
                    if task.status == "assigned":
                        await repo.transition(task.id, Transition.REQUEST_INPUT)
                    await AuditService(session, self.org).record(
                        actor=SYSTEM,
                        action="workflow.hiring.awaiting_candidates",
                        resource_type="task",
                        resource_id=task.id,
                        task_id=task.id,
                        context={"root": root_id, **blocker},
                    )
                    await session.commit()
                    await self._pause(root_id, execution_id, blocker["message"])
                    return await self.report(root_id)
                stage_brief = brief
                if stage.kind == "model":
                    stage_brief = _model_brief(brief)
                task.input = {
                    **task.input,
                    "operator_feedback": current_root.input.get("feedback_context", {}),
                    "requested_input_supplement": list(
                        (current_root.constraints or {})
                        .get("model_supplements", {})
                        .get(stage.key, [])
                    ),
                    "brief": stage_brief,
                    "prior": copy.deepcopy(prior),
                }
                if stage.key == "negotiation":
                    task.input = {
                        **task.input,
                        "negotiation_facts": negotiation_facts(brief, prior),
                    }
                evidence_key = (
                    "onboarding_evidence" if stage.key == "onboarding_setup" else stage.key
                )
                needs_input = stage.kind == "input" and stage.key != "brief"
                needs_input = needs_input or (
                    mode == "live"
                    and stage.key == "onboarding_setup"
                    and not brief.get("synthetic")
                )
                if needs_input and not brief.get(evidence_key):
                    if task.status == "assigned":
                        await repo.transition(task.id, Transition.REQUEST_INPUT)
                    await session.commit()
                    await self._pause(root_id, execution_id, "Chờ chứng cứ cho bước " + stage.title)
                    return await self.report(root_id)
                if stage.kind == "gate":
                    output = await self._gate(session, task, root_id, stage, mode, prior)
                    if output is None:
                        await session.commit()
                        await self._pause(
                            root_id, execution_id, "Chờ người duyệt bước " + stage.title
                        )
                        return await self.report(root_id)
                elif stage.kind == "model":
                    if task.status == "waiting_for_input":
                        # A model stage that asked a question is re-run from
                        # `assigned`; `execute_task` then moves it to `running`.
                        await repo.transition(task.id, Transition.RESUME)
                    gateway = None

                    def validator(result: dict[str, Any], current: WorkflowStage = stage) -> None:
                        if any(k not in result or result[k] is None for k in current.fields):
                            raise ValueError(
                                "All declared artifact fields are required: "
                                + ", ".join(current.fields)
                            )
                        validate_shape(result, artifact_schema(current.key))
                        validate_artifact(current.key, result, brief, prior)

                    reused = None
                    if reuse_source:
                        source_root = await repo.get(reuse_source)
                        source_brief = source_root.input.get("brief", {})
                        comparable_source = _model_brief(source_brief)
                        comparable_current = _model_brief(brief)
                        if source_root.input.get("mode") != mode or payload_hash(
                            comparable_source
                        ) != payload_hash(comparable_current):
                            raise ValueError("Artifact reuse requires identical brief and mode")
                        source = (
                            await session.execute(
                                select(Task).where(
                                    Task.organization_id == self.org,
                                    Task.parent_task_id == reuse_source,
                                    Task.input["stage_key"].astext == stage.key,
                                    Task.status == "completed",
                                )
                            )
                        ).scalar_one_or_none()
                        if source and any(
                            k in source.input.get("brief", {})
                            for k in {
                                "test_cvs",
                                "interview_technical",
                                "interview_hr",
                                "offer_acceptance",
                                "onboarding_evidence",
                                "delivery",
                            }
                        ):
                            logger.info(
                                "workflow.artifact_reuse_refused",
                                stage=stage.key,
                                source_task=source.id,
                                reason="Future fixture data was exposed",
                            )
                            source = None
                        if source and payload_hash(source.input.get("brief", {})) != payload_hash(
                            stage_brief
                        ):
                            logger.info(
                                "workflow.artifact_reuse_refused",
                                stage=stage.key,
                                source_task=source.id,
                                reason="Authoritative model brief changed",
                            )
                            source = None
                        gates = {s.key for s in WORKFLOWS[kind] if s.kind == "gate"}
                        if source and payload_hash(
                            {k: v for k, v in prior.items() if k not in gates}
                        ) != payload_hash(
                            {
                                k: v
                                for k, v in source.input.get("prior", {}).items()
                                if k not in gates
                            }
                        ):
                            logger.info(
                                "workflow.artifact_reuse_refused",
                                stage=stage.key,
                                source_task=source.id,
                                reason="Source inputs changed",
                            )
                            source = None
                        if source:
                            reused = copy.deepcopy(source.output or {})
                            if stage.key == "comparison":
                                reused.pop("total_vnd", None)
                            if stage.key == "scoring":
                                for candidate in reused.get("candidates", []):
                                    for field in (
                                        "score",
                                        "source_sha256",
                                        "recommendation",
                                    ):
                                        candidate.pop(field, None)
                                    for criterion in candidate.get("criteria", []):
                                        criterion.pop("points", None)
                            try:
                                validator(reused)
                                if stage.key == "scoring":
                                    # Historical free-form notes are not reusable
                                    # evidence. Refresh them from the revalidated
                                    # assessment and this campaign's exact sources.
                                    cvs = {
                                        row["candidate_id"]: row
                                        for row in prior["cv_intake"]["cvs"]
                                    }
                                    for candidate in reused["candidates"]:
                                        candidate["criteria"] = compose_cv_assessment_reasons(
                                            candidate["criteria"],
                                            cvs[candidate["candidate_id"]]["text"],
                                            prior["rubric"]["criteria"],
                                        )
                                        candidate["strengths"], candidate["gaps"] = (
                                            cv_assessment_summaries(
                                                candidate["criteria"],
                                                cvs[candidate["candidate_id"]]["text"],
                                                prior["rubric"]["criteria"],
                                            )
                                        )
                            except ValueError as exc:
                                logger.info(
                                    "workflow.artifact_reuse_refused",
                                    stage=stage.key,
                                    source_task=source.id,
                                    reason="Revalidation failed: " + str(exc),
                                )
                                reused = None
                            if reused is not None:
                                task.constraints = {
                                    **task.constraints,
                                    "reused_artifact_source": source.id,
                                    **(
                                        {"scoring_summary_policy": _SCORING_SUMMARY_POLICY}
                                        if stage.key == "scoring"
                                        else {}
                                    ),
                                }
                                await repo.transition(task.id, Transition.BEGIN_WORK)
                                await self._complete_mechanical(
                                    session, task, reused, "verified_artifact_reuse"
                                )
                                await AuditService(session, self.org).record(
                                    actor=SYSTEM,
                                    action="workflow.artifact.reused",
                                    resource_type="task",
                                    resource_id=task.id,
                                    task_id=task.id,
                                    context={
                                        "source_task_id": source.id,
                                        "source_root_id": reuse_source,
                                        "artifact_hash": payload_hash(reused),
                                        **(
                                            {
                                                "scoring_summary_policy": task.constraints[
                                                    "scoring_summary_policy"
                                                ]
                                            }
                                            if stage.key == "scoring"
                                            else {}
                                        ),
                                    },
                                )
                                await session.commit()
                                prior[stage.key] = reused
                                continue
                    if self.runtime_factory:
                        runtime = self.runtime_factory(stage, validator)
                    else:
                        if get_settings().model_provider_default in {
                            "fake",
                            "scripted",
                            "deterministic",
                            "none",
                            "null",
                        }:
                            raise ValueError(
                                "Business acceptance requires an explicitly configured real model"
                            )
                        gateway = await build_tenant_gateway(self.org, session=session)

                        validation_prior = copy.deepcopy(prior)

                        def candidate_validator(
                            cv: dict[str, Any],
                            artifact: dict[str, Any],
                            stage_prior: dict[str, Any] = validation_prior,
                        ) -> None:
                            single_prior = {**stage_prior, "cv_intake": {"cvs": [cv]}}
                            validate_shape(artifact, artifact_schema("scoring"))
                            validate_artifact("scoring", artifact, brief, single_prior)

                        runtime = WorkflowEvidenceRuntime(
                            gateway,
                            validator,
                            candidate_validator if stage.key == "scoring" else None,
                        )

                    async def checkpoint_usage(
                        task_id: str = task.id,
                        stage_key: str = stage.key,
                        task_repo: TaskRepository = repo,
                    ) -> None:
                        await task_repo.emit(
                            EventType.TASK_UPDATED,
                            subject=task_id,
                            data={
                                "task_id": task_id,
                                "model_call_recorded": True,
                                "stage_key": stage_key,
                            },
                        )
                        await session.commit()
                        await self.db.bind_tenant(session, self.org)

                    try:
                        outcome = await TaskExecutionService(
                            session,
                            self.org,
                            runtime=runtime,
                            run_mode=RunMode.LIVE,
                            auto_approve=False,
                            model_usage_checkpoint=checkpoint_usage,
                            accepted_output_schema=accepted_artifact_schema(stage.key),
                        ).execute_task(
                            task.id,
                            attempt=1
                            + len(
                                await ExecutionRepository(session, self.org).list_for_task(task.id)
                            ),
                        )
                    finally:
                        if gateway:
                            await gateway.aclose()
                    if outcome.status.value == "waiting_for_input":
                        # The model declared, through the reserved structured
                        # envelope, that a business fact is missing. That is a
                        # question, not a failure: keep every artifact, block the
                        # root and wait for a human answer the next run passes on.
                        await session.commit()
                        await self._pause(
                            root_id,
                            execution_id,
                            outcome.summary or "Cần bổ sung thông tin cho bước " + stage.title,
                        )
                        return await self.report(root_id)
                    if outcome.status.value != "completed":
                        await session.commit()
                        raise ValueError(
                            "Model stage did not complete: "
                            + stage.key
                            + " ("
                            + outcome.status.value
                            + ")"
                        )
                    await session.refresh(task)
                    output = task.output or {}
                else:
                    input_resumed = task.status == "waiting_for_input"
                    if input_resumed:
                        await repo.transition(task.id, Transition.PROVIDE_INPUT)
                    if task.status == "running" and not input_resumed:
                        raise ValueError(
                            ("Interrupted action requires evidence reconciliation before retry: ")
                            + stage.key
                        )
                    if not input_resumed:
                        await repo.transition(task.id, Transition.BEGIN_WORK)
                    await session.commit()
                    await self.db.bind_tenant(session, self.org)
                    try:
                        output = await self._mechanical(root_id, stage, mode, brief, prior)
                    except ConnectorUnknown as exc:
                        await repo.transition(task.id, Transition.BLOCK)
                        task.last_error = str(exc)
                        task.constraints = {**task.constraints, "controller_interrupted": True}
                        await session.commit()
                        await self._pause(root_id, execution_id, str(exc))
                        return await self.report(root_id)
                    except Exception as exc:
                        await repo.transition(
                            task.id,
                            Transition.FAIL,
                            error="Step refused: " + str(exc),
                            failure_category="workflow_evidence",
                        )
                        await session.commit()
                        raise
                if output.get("awaiting_cv"):
                    task.output = output
                    await repo.transition(task.id, Transition.REQUEST_INPUT)
                    poll = await ExecutionRepository(session, self.org).start(
                        task_id=task.id,
                        agent_id=task.owner_agent_id,
                        runtime_adapter="workflow_mail_read",
                        model_profile="no-model-mechanical",
                    )
                    await ExecutionRepository(session, self.org).finish(
                        poll.id,
                        status="blocked",
                        summary="Mailbox checked read-only; waiting for CVs",
                        decision_record={"count": output["count"], "readonly": True},
                    )
                    await AuditService(session, self.org).record(
                        actor=SYSTEM,
                        action="workflow.cv.poll",
                        resource_type="task",
                        resource_id=task.id,
                        task_id=task.id,
                        context={"count": output["count"], "readonly": True},
                    )
                    await session.commit()
                    await self._pause(
                        root_id,
                        execution_id,
                        output.get("reason")
                        or "Chờ CV; hệ thống sẽ kiểm tra lại hộp thư theo mã đợt",
                    )
                    return await self.report(root_id)
                if output.get("awaiting_correction"):
                    # A three-way-match discrepancy pauses; it does not terminate.
                    # The match task waits for corrected evidence and the root
                    # blocks, so `close` is never canceled by a fixable mismatch.
                    task.output = output
                    await repo.transition(task.id, Transition.REQUEST_INPUT)
                    task.last_error = output.get("reason")
                    await session.commit()
                    await self._pause(
                        root_id,
                        execution_id,
                        output.get("reason") or "Cần sửa chứng cứ để đối chiếu ba bên",
                    )
                    return await self.report(root_id)
                if stage.kind != "model":
                    await self._complete_mechanical(session, task, output, stage.kind)
                await session.commit()
                prior[stage.key] = copy.deepcopy(output)
        async with self.db.tenant_session(self.org) as session:
            repo = TaskRepository(session, self.org)
            root = await repo.get(root_id)
            summary = prior["close"]
            root.output = summary
            await repo.transition(root_id, Transition.COMPLETE)
            await ExecutionRepository(session, self.org).finish(
                execution_id,
                status="completed",
                summary=summary["summary"],
                decision_record={"mode": mode, "completed_steps": list(prior)},
            )
            await AuditService(session, self.org).record(
                actor=SYSTEM,
                action="workflow.completed",
                resource_type="task",
                resource_id=root_id,
                task_id=root_id,
                context={
                    "mode": mode,
                    "completed_steps": len(prior),
                    "artifact_hash": payload_hash(summary),
                },
            )
        return await self.report(root_id)

    async def _pause(self, root: str, execution: str, reason: str) -> None:
        async with self.db.tenant_session(self.org) as session:
            task = await TaskRepository(session, self.org).get(root)
            task.output = {"summary": reason, "mode": task.input["mode"]}
            await TaskRepository(session, self.org).transition(root, Transition.BLOCK)
            await ExecutionRepository(session, self.org).finish(
                execution, status="blocked", summary=reason
            )

    async def _lock_root(self, session: AsyncSession, root_id: str) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:org), hashtext(:root))"),
            {"org": self.org, "root": root_id},
        )

    async def _stage_task(self, session: AsyncSession, root_id: str, stage_key: str) -> Task | None:
        return (
            await session.execute(
                select(Task).where(
                    Task.organization_id == self.org,
                    Task.parent_task_id == root_id,
                    Task.input["stage_key"].astext == stage_key,
                )
            )
        ).scalar_one_or_none()

    async def _approved_gate_keys(self, session: AsyncSession, root_id: str, kind: str) -> set[str]:
        key_by_task: dict[str, str] = {}
        for stage in WORKFLOWS[kind]:
            if stage.kind != "gate":
                continue
            task = await self._stage_task(session, root_id, stage.key)
            if task is not None:
                key_by_task[task.id] = stage.key
        if not key_by_task:
            return set()
        rows = (
            (
                await session.execute(
                    select(Approval).where(
                        Approval.organization_id == self.org,
                        Approval.task_id.in_(list(key_by_task)),
                        Approval.status == "approved",
                    )
                )
            )
            .scalars()
            .all()
        )
        return {key_by_task[a.task_id] for a in rows if a.task_id is not None}

    def _guard_downstream_gates(self, kind: str, stage_key: str, approved_keys: set[str]) -> None:
        """Refuse a correction that would change an already-approved artifact.

        An approval is bound to the artifact it reviewed (``verify_payload``). A
        gate that runs *after* the stage being changed would be re-derived from
        different data, silently invalidating a human decision -- so it is refused
        and the operator must open a reviewed revision instead.
        """
        order = {s.key: i for i, s in enumerate(WORKFLOWS[kind])}
        downstream = {
            key for key in approved_keys if order.get(key, -1) > order.get(stage_key, 10**9)
        }
        if downstream:
            raise PreconditionError(
                "Changing "
                + stage_key
                + " would invalidate an approved decision ("
                + ", ".join(sorted(downstream))
                + "); create a reviewed revision instead",
                details={"rule": "APPROVAL_WOULD_BE_INVALIDATED", "stages": sorted(downstream)},
            )

    async def correct_evidence(
        self,
        root_id: str,
        stage_key: str,
        evidence: dict[str, Any],
        reason: str,
        actor: Actor,
        *,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        """Record corrected delivery evidence and prepare an in-place resume.

        The previous version, the actor, the time, the reason and the superseded
        match result are kept in ``root.constraints["evidence_corrections"]``. The
        corrected stage output is recomputed in place so the next run's match sees
        the new evidence; upstream model stages are untouched.
        """
        if stage_key != "delivery":
            raise ValidationError("Only the delivery evidence can be corrected in place")
        async with self.db.committing_tenant_session(self.org) as session:
            await self._lock_root(session, root_id)
            repo = TaskRepository(session, self.org)
            root = await repo.get(root_id)
            if root.parent_task_id or root.input.get("business_workflow") != "procurement":
                raise PreconditionError("Corrections require a procurement workflow root")
            if root.status in {"completed", "failed", "canceled", "expired"}:
                raise PreconditionError(
                    "This workflow is terminal; create a new run for changed inputs"
                )
            match_task = await self._stage_task(session, root_id, "three_way_match")
            if (
                match_task is None
                or match_task.status != "waiting_for_input"
                or not (match_task.output or {}).get("awaiting_correction")
            ):
                raise PreconditionError("No three-way-match discrepancy is waiting for correction")
            current_version = payload_hash(
                {
                    "output": match_task.output or {},
                    "history_count": len(root.constraints.get("evidence_corrections", [])),
                }
            )
            if expected_version is not None and expected_version != current_version:
                raise PreconditionError("The discrepancy changed; reload before correcting")
            delivery = await self._stage_task(session, root_id, stage_key)
            if delivery is None:
                raise PreconditionError("The delivery stage does not exist for this workflow")
            self._guard_downstream_gates(
                "procurement",
                stage_key,
                await self._approved_gate_keys(session, root_id, "procurement"),
            )
            brief = copy.deepcopy(root.input["brief"])
            brief[stage_key] = copy.deepcopy(evidence)
            mode = root.input["mode"]
            order = {s.key: i for i, s in enumerate(WORKFLOWS["procurement"])}
            rows = (
                (
                    await session.execute(
                        select(Task).where(
                            Task.organization_id == self.org,
                            Task.parent_task_id == root_id,
                            Task.status == "completed",
                        )
                    )
                )
                .scalars()
                .all()
            )
            prior = {
                row.input["stage_key"]: copy.deepcopy(row.output or {})
                for row in rows
                if order.get(row.input.get("stage_key", ""), 10**9) < order[stage_key]
            }
            stage = next(s for s in WORKFLOWS["procurement"] if s.key == stage_key)
            new_output = await self._mechanical(root_id, stage, mode, brief, prior)
            previous_output = copy.deepcopy(delivery.output or {})
            delivery.output = new_output
            corrections = list((root.constraints or {}).get("evidence_corrections", []))
            record = {
                "stage_key": stage_key,
                "previous_output": previous_output,
                "previous_hash": payload_hash(previous_output),
                "new_hash": payload_hash(new_output),
                "evidence_hash": payload_hash(evidence),
                "superseded_match_hash": payload_hash(match_task.output or {}),
                "superseded_match": copy.deepcopy(match_task.output or {}),
                "reason": reason,
                "actor": actor.id,
                "actor_kind": str(getattr(actor.kind, "value", actor.kind)),
                "at": utcnow().isoformat(),
            }
            corrections.append(record)
            root.constraints = {**(root.constraints or {}), "evidence_corrections": corrections}
            root.input = {**root.input, "brief": brief}
            await AuditService(session, self.org).record(
                actor=actor,
                action="workflow.evidence.corrected",
                resource_type="task",
                resource_id=delivery.id,
                task_id=delivery.id,
                context={
                    "root": root_id,
                    "stage_key": stage_key,
                    "previous_hash": record["previous_hash"],
                    "new_hash": record["new_hash"],
                    "reason": reason,
                },
            )
            await repo.transition(match_task.id, Transition.RESUME)
            await session.commit()
        return {
            "id": root_id,
            "stage_key": stage_key,
            "recorded": True,
            "correction_index": len(corrections) - 1,
            "previous_hash": record["previous_hash"],
            "new_hash": record["new_hash"],
            "continuation_requested": True,
        }

    async def supply_input(
        self,
        root_id: str,
        stage_key: str,
        answer: str,
        reason: str,
        actor: Actor,
        *,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        """Record a human answer to a model stage's structured input request."""
        async with self.db.committing_tenant_session(self.org) as session:
            await self._lock_root(session, root_id)
            repo = TaskRepository(session, self.org)
            root = await repo.get(root_id)
            if root.parent_task_id or not root.input.get("business_workflow"):
                raise PreconditionError("Supplements require a business workflow root")
            if root.status in {"completed", "failed", "canceled", "expired"}:
                raise PreconditionError(
                    "This workflow is terminal; create a new run for changed inputs"
                )
            kind = root.input["business_workflow"]
            stage_task = await self._stage_task(session, root_id, stage_key)
            if (
                stage_task is None
                or stage_task.status != "waiting_for_input"
                or not isinstance((stage_task.output or {}).get("request_input"), dict)
            ):
                raise PreconditionError("This stage is not waiting for a business answer")
            current_version = payload_hash(
                {
                    "output": stage_task.output or {},
                    "history_count": len(
                        root.constraints.get("model_supplements", {}).get(stage_key, [])
                    ),
                }
            )
            if expected_version is not None and expected_version != current_version:
                raise PreconditionError("The question changed; reload before answering")
            self._guard_downstream_gates(
                kind, stage_key, await self._approved_gate_keys(session, root_id, kind)
            )
            supplements = dict((root.constraints or {}).get("model_supplements", {}))
            entries = list(supplements.get(stage_key, []))
            entries.append(
                {
                    "answer": answer,
                    "reason": reason,
                    "question": (stage_task.output or {}).get("request_input", {}).get("question"),
                    "actor": actor.id,
                    "actor_kind": str(getattr(actor.kind, "value", actor.kind)),
                    "at": utcnow().isoformat(),
                }
            )
            supplements[stage_key] = entries
            root.constraints = {**(root.constraints or {}), "model_supplements": supplements}
            await AuditService(session, self.org).record(
                actor=actor,
                action="workflow.input.supplied",
                resource_type="task",
                resource_id=stage_task.id,
                task_id=stage_task.id,
                context={
                    "root": root_id,
                    "stage_key": stage_key,
                    "answer_hash": payload_hash(answer),
                },
            )
            await repo.transition(stage_task.id, Transition.RESUME)
            await session.commit()
        return {
            "id": root_id,
            "stage_key": stage_key,
            "recorded": True,
            "supplement_index": len(entries) - 1,
            "continuation_requested": True,
        }

    async def _gate(
        self,
        session: AsyncSession,
        task: Task,
        root: str,
        stage: WorkflowStage,
        mode: str,
        prior: dict[str, Any],
    ) -> dict[str, Any] | None:
        repo = TaskRepository(session, self.org)
        reviewed = copy.deepcopy(next(reversed(prior.values())))
        snapshot = {"workflow_root": root, "stage_key": stage.key, "artifact": reviewed}
        if mode == "simulation":
            if task.status != "assigned":
                raise ValueError("Simulated gate must not consume a real pending approval")
            await repo.transition(task.id, Transition.BEGIN_WORK)
            output = {
                "decision": "simulated_approved",
                "label": "Phê duyệt mô phỏng",
                "mode": "simulation",
                "human_decision": False,
                "review_role": stage.owner,
                "artifact_hash": payload_hash(reviewed),
                "recorded_at": utcnow().isoformat(),
                "conditions": (
                    "Chỉ sử dụng cho dữ liệu và môi trường thử; không cho phép hành động pr"
                    "oduction."
                ),
            }
            await AuditService(session, self.org).record(
                actor=SYSTEM,
                action="workflow.review.simulated",
                resource_type="task",
                resource_id=task.id,
                task_id=task.id,
                outcome="simulated",
                context={
                    "root": root,
                    "stage": stage.key,
                    "artifact_hash": output["artifact_hash"],
                    "human_decision": False,
                },
            )
            return dict(output)
        service = ApprovalService(session, self.org)
        approvals = (
            (
                await session.execute(
                    select(Approval)
                    .where(Approval.organization_id == self.org, Approval.task_id == task.id)
                    .order_by(Approval.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        if not approvals:
            await service.create(
                ApprovalRequest(
                    organization_id=self.org,
                    action_type="workflow.review",
                    action_payload=snapshot,
                    requested_by=task.owner_agent_id or "workflow-controller",
                    requested_by_type=ActorType.AGENT,
                    task_id=task.id,
                    reason=stage.title + ": duyệt đúng sản phẩm trước khi tiếp tục",
                    ttl_seconds=7 * 24 * 3600,
                )
            )
            await repo.transition(task.id, Transition.REQUEST_APPROVAL)
            return None
        approval = approvals[0]
        if approval.status == "approved":
            await service.verify_payload(approval.id, snapshot)
            await repo.transition(task.id, Transition.APPROVAL_GRANTED)
            return {
                "decision": "approved",
                "mode": "live",
                "human_decision": True,
                "approval_id": approval.id,
                "decided_by": approval.decided_by,
                "artifact_hash": payload_hash(reviewed),
                "note": approval.decision_note,
            }
        if approval.status in {"rejected", "expired"}:
            await repo.transition(
                task.id, Transition.APPROVAL_REJECTED, error="Human approval refused or expired"
            )
            raise ValueError("Human approval refused or expired")
        return None

    async def _complete_mechanical(
        self, session: AsyncSession, task: Task, output: dict[str, Any], kind: str
    ) -> None:
        task.output = output
        execution = await ExecutionRepository(session, self.org).start(
            task_id=task.id,
            agent_id=task.owner_agent_id,
            runtime_adapter="workflow_" + kind,
            model_profile="no-model-mechanical",
        )
        await ExecutionRepository(session, self.org).finish(
            execution.id,
            status="completed",
            summary=task.title,
            decision_record={
                "kind": kind,
                "mode": task.input["mode"],
                "artifact_hash": payload_hash(output),
            },
        )
        await TaskRepository(session, self.org).transition(task.id, Transition.COMPLETE)
        await AuditService(session, self.org).record(
            actor=SYSTEM,
            action="workflow.step.completed",
            resource_type="task",
            resource_id=task.id,
            task_id=task.id,
            context={
                "kind": kind,
                "mode": task.input["mode"],
                "artifact_hash": payload_hash(output),
            },
        )

    async def _mechanical(
        self,
        root: str,
        stage: WorkflowStage,
        mode: str,
        brief: dict[str, Any],
        prior: dict[str, Any],
    ) -> dict[str, Any]:
        # `synthetic` is the workflow's provenance label, set once at creation.
        # In a live run it decides two things, so an operator cannot silently mix
        # a fictional workflow with real personal data (or the reverse):
        #   * interview/acceptance/onboarding evidence must match this label;
        #   * onboarding runs in the sandbox when the workflow is synthetic.
        synthetic_run = bool(brief.get("synthetic"))
        if stage.key == "brief":
            if brief.get("boq") is not None:
                return {
                    "boss_brief": brief["boss_brief"],
                    "boq_materials": len(brief["boq"]),
                    "supplier_ids": [s["supplier_id"] for s in brief["suppliers"]],
                    "need_date": brief.get("need_date"),
                    "g3_date": brief.get("g3_date"),
                    "mode": mode,
                    "synthetic": brief.get("synthetic", False),
                }
            return {
                "boss_brief": brief["boss_brief"],
                "position": brief.get("position"),
                "headcount": brief.get("headcount"),
                "salary_range": [brief.get("salary_min"), brief.get("salary_max")],
                "mode": mode,
                "synthetic": brief.get("synthetic", False),
            }
        if stage.kind == "mail_send":
            async with self.db.tenant_session(self.org) as action_session:
                stage_task = await action_session.scalar(
                    select(Task.id).where(
                        Task.organization_id == self.org,
                        Task.parent_task_id == root,
                        Task.input["stage_key"].astext == stage.key,
                    )
                )
            assert stage_task is not None
            return await ConnectorActions(self.db, self.org).send_tests(
                root, stage_task, self.mailbox_factory(self.org), brief["test_cvs"]
            )
        if stage.kind == "mail_read":
            async with self.db.tenant_session(self.org) as session:
                request = await TaskRepository(session, self.org).get(root)
                uploaded = copy.deepcopy(request.constraints.get("manual_cv_intake", []))
            if uploaded:
                return {
                    "cvs": uploaded,
                    "count": len(uploaded),
                    "readonly": True,
                    "messages": [],
                    "rejected": [],
                    "protocol": "manual-upload",
                }
            settings = get_settings()
            if self.mailbox_factory is RecruitmentMailbox and (
                settings.recruitment_mail_org != self.org
                or not settings.recruitment_mail_address
                or not settings.recruitment_mail_password.get_secret_value()
            ):
                return {
                    "cvs": [],
                    "count": 0,
                    "readonly": True,
                    "messages": [],
                    "rejected": [],
                    "awaiting_cv": True,
                    "protocol": "manual-upload-or-mailbox",
                    "reason": "Upload CVs here or connect a recruitment mailbox, then resume",
                }
            mailbox = self.mailbox_factory(self.org)
            output = {}
            for attempt in range(6):
                output = await asyncio.to_thread(mailbox.read_cvs, root)
                expected = {r["sha256"] for r in prior.get("test_mail", {}).get("sent", [])}
                got = {cv["sha256"] for cv in output["cvs"]}
                if (
                    got
                    and (mode != "simulation" or got == expected)
                    and len(got) >= brief.get("minimum_cvs", 1)
                ):
                    if mode == "simulation" and any(
                        cv.get("synthetic") is not True for cv in output["cvs"]
                    ):
                        raise ValueError("Simulation cannot consume actual applicant CVs")
                    return dict(output)
                if mode == "live":
                    return {**output, "awaiting_cv": True, "observed_at": utcnow().isoformat()}
                if attempt < 5:
                    await asyncio.sleep(5)
            raise ValueError("No complete CV intake from this run's actual mailbox messages")
        if stage.key in {"interview_technical", "interview_hr", "offer_acceptance"}:
            record = copy.deepcopy(brief.get(stage.key))
            if not record or not record.get("source"):
                raise ValueError("Evidence input is missing: " + stage.key)
            # Provenance is a contract, not a mode: a synthetic workflow must
            # carry synthetic evidence and a real one must carry real evidence,
            # in simulation and live alike.
            if bool(record.get("synthetic")) is not synthetic_run:
                raise ValueError(
                    "Evidence provenance must match the workflow's synthetic/real label"
                )
            if stage.key in {"interview_technical", "interview_hr"}:
                passing_interview_candidates(record, prior["cv_intake"]["cvs"])
            if stage.key == "offer_acceptance":
                if record.get("accepted") is not True:
                    raise ValueError("Offer has not been accepted")
                if mode == "live" and record.get("offer_hash") != payload_hash(prior["offer"]):
                    raise ValueError("Acceptance must identify the exact reviewed offer hash")
                record["offer_hash"] = payload_hash(prior["offer"])
                record["candidate_id"] = prior["selection"]["recommended_candidate_id"]
            return dict(record)
        if stage.kind == "onboard":
            if mode != "simulation" and not synthetic_run:
                record = brief.get("onboarding_evidence")
                if (
                    not record
                    or record.get("synthetic")
                    or not all(
                        record.get(k)
                        for k in (
                            "hr_documents",
                            "safety_induction",
                            "role_briefing",
                            "access_verified",
                            "mentor_handover",
                        )
                    )
                ):
                    raise ValueError("Actual completed onboarding evidence is required")
                return copy.deepcopy(record)
            folder = DEV_DATA_DIR / "recruitment" / self.org / root / "onboarding"
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            candidate = prior["selection"]["recommended_candidate_id"]
            actions = []
            workspace = folder / "workspace"
            workspace.mkdir(mode=0o700, exist_ok=True)
            induction = workspace / "safety-induction.md"
            induction.write_text(
                "Sandbox onboarding for " + brief["position"] + ": review the approved role, "
                "applicable workplace safety and emergency contacts. "
                "Role-specific training follows the approved onboarding plan.\n"
                "Synthetic participant acknowledgement is a test fixture, "
                "not real attendance.",
                encoding="utf-8",
            )
            probe = workspace / "role-access-probe.txt"
            probe.write_text(candidate, encoding="utf-8")
            if probe.read_text() != candidate:
                raise ValueError("Sandbox workspace read/write verification failed")
            records = {
                "hr_documents": prior["offer"],
                "safety_induction": {
                    "material": (
                        "Applicable workplace safety and emergency contacts for "
                        + brief["position"]
                        + "; synthetic sandbox only, not verified real attendance"
                    ),
                    "acknowledgement": "fixture:day-one-safety-ack",
                },
                "role_briefing": prior["jd"],
                "access_verified": {
                    "account": "sandbox-role-" + candidate[:12],
                    "scope": "synthetic training workspace for " + brief["position"],
                    "production_access": False,
                    "workspace_read_write_verified": True,
                    "workspace_id": root + ":" + candidate,
                    "account_provisioned": False,
                },
                "mentor_handover": prior["onboarding_plan"],
            }
            for name, record in records.items():
                file = folder / (name + ".json")
                file.write_text(
                    json.dumps(
                        {"synthetic": True, "candidate_id": candidate, "record": record},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                file.chmod(0o600)
                check = json.loads(file.read_text())
                if check["candidate_id"] != candidate:
                    raise ValueError("Onboarding sandbox readback failed")
                actions.append(
                    {
                        "action": name,
                        "status": "completed_in_sandbox",
                        "synthetic": True,
                        "artifact_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
                        "readback_verified": True,
                    }
                )
            return {
                "candidate_id": candidate,
                "actions": actions,
                "synthetic": True,
                "day_one": "sandbox_complete",
                "future_reviews": {
                    "day_30": "scheduled",
                    "day_60": "scheduled",
                    "day_90": "scheduled",
                },
                "production_access": False,
            }
        if stage.key == "po":
            return {
                "po_id": "DRAFT-" + root,
                "status": "draft_not_issued",
                "lines": copy.deepcopy(prior["comparison"]["recommended_awards"]),
                "quality_review_hash": payload_hash(prior["material_review"]),
                "award_review_hash": payload_hash(prior["award_review"]),
                "synthetic": mode == "simulation" or synthetic_run,
            }
        if stage.key == "delivery":
            source = copy.deepcopy(brief.get("delivery", {}))
            # The console records delivery per awarded PO line as `grn_lines` /
            # `invoice_lines`; older callers sent ready `grn` / `invoice` rows.
            # Accept both so the same form works for real and synthetic runs.
            grn_lines = source.get("grn_lines", source.get("grn"))
            invoice_lines = source.get("invoice_lines", source.get("invoice"))
            if mode == "simulation" or synthetic_run:
                if source.get("synthetic") is not True:
                    raise ValueError("Synthetic warehouse/invoice fixture is required")
                pairs = {(r["supplier_id"], r["material_id"]) for r in prior["po"]["lines"]}
                grn = [
                    r for r in (grn_lines or []) if (r["supplier_id"], r["material_id"]) in pairs
                ]
                invoice = [
                    r
                    for r in (invoice_lines or [])
                    if (r["supplier_id"], r["material_id"]) in pairs
                ]
                if len(grn) != len(pairs) or len(invoice) != len(pairs):
                    raise ValueError("Independent sandbox warehouse/invoice records are missing")
                return {
                    "synthetic": True,
                    "source": source["source"],
                    "grn_id": "TEST-GRN-" + root,
                    "invoice_id": "TEST-INVOICE-" + root,
                    "grn": grn,
                    "invoice": invoice,
                    "external_delivery_claimed": False,
                }
            if source.get("synthetic") or not grn_lines or not invoice_lines:
                raise ValueError("Actual GRN and invoice evidence required")
            if fixture_references(
                {"source": source.get("source"), "grn": grn_lines, "invoice": invoice_lines}
            ):
                raise ValueError("Real delivery evidence cannot carry fixture references")
            return {**source, "grn": grn_lines, "invoice": invoice_lines, "synthetic": False}
        if stage.kind == "match":
            report = match_report(
                prior["po"]["lines"], prior["delivery"]["grn"], prior["delivery"]["invoice"]
            )
            snapshot = {
                "line_count": report["line_count"],
                "po_hash": payload_hash(prior["po"]),
                "grn_hash": payload_hash(prior["delivery"]["grn"]),
                "invoice_hash": payload_hash(prior["delivery"]["invoice"]),
                "payment_executed": False,
                "synthetic": mode == "simulation" or synthetic_run,
            }
            if not report["matched"]:
                # A discrepancy is a reviewable state, not a failure: the invoice
                # can be corrected and the workflow resumed in place. The engine
                # turns `awaiting_correction` into a waiting stage + blocked root.
                return {
                    **snapshot,
                    "matched": False,
                    "awaiting_correction": True,
                    "conclusion": "not_matched",
                    "reason": report["reason"],
                    "discrepancies": report["discrepancies"],
                    "coverage": report["coverage"],
                    "total_vnd": None,
                }
            return {
                **snapshot,
                "matched": True,
                "awaiting_correction": False,
                "conclusion": "matched",
                "total_vnd": report["total_vnd"],
            }
        if stage.kind == "close":
            required = [
                s.key
                for s in (HIRING if "cv_intake" in prior else WORKFLOWS["procurement"])
                if s.key != "close" and (mode == "simulation" or not s.simulation_only)
            ]
            if set(prior) != set(required):
                raise ValueError("Cannot close workflow with missing stages")
            summary = (
                (
                    "Đã hoàn thành toàn bộ workflow trong môi trường thử; mọi cổng người du"
                    "yệt đều là phê duyệt mô phỏng."
                )
                if mode == "simulation"
                else (
                    "Đã hoàn thành WORKFLOW TỔNG HỢP (SYNTHETIC): model thật và cổng phê "
                    "duyệt của người thật, nhưng chứng cứ là hư cấu và không có hành động "
                    "tuyển dụng hay mua sắm thật nào được thực hiện."
                    if synthetic_run
                    else "Đã hoàn thành workflow với chứng cứ và quyết định phê duyệt thật."
                )
            )
            result = {
                "summary": summary,
                "mode": mode,
                "synthetic": mode == "simulation" or synthetic_run,
                "completed_stages": [*required, "close"],
                "stage_evidence_hashes": {key: payload_hash(value) for key, value in prior.items()},
                "simulated_reviews": sum(
                    v.get("decision") == "simulated_approved" for v in prior.values()
                ),
                "human_approvals": sum(v.get("human_decision") is True for v in prior.values()),
            }
            if "scoring" in prior:
                result.update(
                    {
                        "candidates": prior["scoring"]["candidates"],
                        "selection": prior["selection"],
                        "offer": prior["offer"],
                        "onboarding": prior["onboarding_setup"],
                        "onboarding_plan": prior["onboarding_plan"],
                        "future_day_30_60_90_completed": False,
                    }
                )
            else:
                result.update(
                    {
                        "selected_materials_and_suppliers": prior["po"]["lines"],
                        "total_vnd": prior["three_way_match"]["total_vnd"],
                        "three_way_match": prior["three_way_match"],
                        "po_status": "draft_not_issued",
                        "payment_executed": False,
                    }
                )
            return result
        raise ValueError("Unknown mechanical stage: " + stage.key)
