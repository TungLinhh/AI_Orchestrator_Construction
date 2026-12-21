"""Hash-bound human review before a changed brief becomes a new campaign."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_orchestrator.application.business_workflow import create_workflow, payload_hash
from ai_orchestrator.approvals.service import ApprovalRequest, ApprovalService
from ai_orchestrator.audit.service import AuditService
from ai_orchestrator.domain.business_workflow import WORKFLOWS
from ai_orchestrator.domain.contracts import Actor
from ai_orchestrator.domain.errors import PreconditionError, ValidationError
from ai_orchestrator.domain.procurement_intake import ProcurementIntake
from ai_orchestrator.domain.state_machines import Transition
from ai_orchestrator.domain.workflow_revision import HiringBrief, brief_diff
from ai_orchestrator.persistence.models import Task
from ai_orchestrator.persistence.repositories.task import TaskRepository


class WorkflowRevisions:
    def __init__(self, session: AsyncSession, org: str) -> None:
        self.session, self.org = session, org
        self.tasks = TaskRepository(session, org)

    async def propose(
        self,
        root_id: str,
        brief: HiringBrief | ProcurementIntake,
        expected_hash: str,
        reason: str,
        actor: Actor,
    ) -> dict[str, Any]:
        root = await self.tasks.get(root_id)
        kind = root.input.get("business_workflow")
        if root.parent_task_id or kind not in {"mep_hiring", "procurement"}:
            raise ValidationError("Structured revision requires a hiring or procurement campaign")
        if (kind == "mep_hiring") != isinstance(brief, HiringBrief):
            raise ValidationError("Revision brief must match the source workflow kind")
        if payload_hash(root.input["brief"]) != expected_hash:
            raise PreconditionError("The source brief changed; reload before proposing a revision")
        changes = brief.model_dump(mode="json", exclude_none=True)
        diff = brief_diff(root.input["brief"], changes)
        if not diff:
            raise ValidationError("Change at least one brief field")
        snapshot = {
            "source_root": root_id,
            "workflow_kind": kind,
            "source_hash": expected_hash,
            "mode": root.input["mode"],
            "brief": changes,
            "reason": reason,
            "diff": diff,
            "affected_stages": [
                stage.key
                for stage in WORKFLOWS[kind]
                if not stage.simulation_only or root.input["mode"] == "simulation"
            ],
            "source_policy": (
                "Fresh campaign; new interviews, acceptance and onboarding evidence"
                if kind == "mep_hiring"
                else (
                    "Fresh campaign; all supplier reviews, purchase approvals "
                    "and delivery evidence must be renewed"
                )
            ),
            "permission_policy": "Same mode and human gates; source campaign remains unchanged",
        }
        draft = await self.tasks.create(
            title="Review workflow revision: " + root.title,
            goal=reason,
            task_type="analysis",
            owner_agent_id=root.owner_agent_id,
            input={"workflow_revision_for": root_id},
        )
        draft.output = snapshot
        await self.tasks.transition(draft.id, Transition.BEGIN_WORK)
        await self.tasks.transition(draft.id, Transition.REQUEST_APPROVAL)
        approval = await ApprovalService(self.session, self.org).create(
            ApprovalRequest(
                organization_id=self.org,
                action_type="workflow.revision",
                action_payload={
                    "draft_id": draft.id,
                    "snapshot_hash": payload_hash(snapshot),
                    "revision": snapshot,
                },
                requested_by=str(actor.id),
                requested_by_type=actor.kind,
                task_id=draft.id,
                reason="Review the brief diff and new campaign before applying it",
            )
        )
        await AuditService(self.session, self.org).record(
            actor=actor,
            action="workflow.revision.proposed",
            resource_type="task",
            resource_id=draft.id,
            task_id=draft.id,
            context={"source_root": root_id, "snapshot_hash": payload_hash(snapshot)},
        )
        return {"id": draft.id, "approval_id": approval.id, "snapshot": snapshot}

    async def apply(self, approval_id: str, actor: Actor) -> dict[str, Any]:
        approvals = ApprovalService(self.session, self.org)
        approval = await approvals.get(approval_id)
        if approval.status != "approved":
            raise PreconditionError("A human must approve this revision before applying it")
        draft = await self.session.scalar(
            select(Task)
            .where(Task.organization_id == self.org, Task.id == approval.task_id)
            .with_for_update()
        )
        if (
            not draft
            or not draft.input.get("workflow_revision_for")
            or approval.action_type != "workflow.revision"
        ):
            raise ValidationError("Not a campaign revision review")
        snapshot = copy.deepcopy(draft.output)
        destination = snapshot.pop("destination_root", None)
        await approvals.verify_payload(
            approval_id,
            {"draft_id": draft.id, "snapshot_hash": payload_hash(snapshot), "revision": snapshot},
        )
        if destination:
            return {"id": destination, "revision_of": snapshot["source_root"], "started": False}
        source = await self.tasks.get(snapshot["source_root"])
        if payload_hash(source.input["brief"]) != snapshot["source_hash"]:
            raise PreconditionError("Source evidence changed since revision review")
        kind = snapshot.get("workflow_kind", "mep_hiring")
        if source.input.get("business_workflow") != kind:
            raise PreconditionError("Source workflow kind changed since revision review")
        # Fresh inputs and gates. Interview/acceptance/onboarding evidence is never inherited.
        brief = {
            k: copy.deepcopy(v)
            for k, v in source.input["brief"].items()
            if k
            not in {
                "interview_technical",
                "interview_hr",
                "offer_acceptance",
                "onboarding_evidence",
            }
        }
        if kind == "procurement":
            # A full validated intake replaces the old brief. Never inherit delivery,
            # supplier decisions or approval receipts from the source campaign.
            brief = ProcurementIntake.model_validate(snapshot["brief"]).model_dump(mode="json")
        else:
            brief.update(snapshot["brief"])
        root_id = await create_workflow(self.session, self.org, kind, snapshot["mode"], brief)
        replacement = await self.tasks.get(root_id)
        replacement.input = {
            **replacement.input,
            "revision_of": source.id,
            "revision_approval_id": approval.id,
            "revision_source_hash": snapshot["source_hash"],
            **{
                key: copy.deepcopy(source.input[key])
                for key in (
                    "physical_call_cap",
                    "physical_call_campaign",
                    "physical_campaign_call_cap",
                )
                if key in source.input
            },
        }
        draft.output = {**snapshot, "destination_root": root_id}
        await self.tasks.transition(draft.id, Transition.APPROVAL_GRANTED)
        await self.tasks.transition(draft.id, Transition.COMPLETE)
        await AuditService(self.session, self.org).record(
            actor=actor,
            action="workflow.revision.applied",
            resource_type="task",
            resource_id=root_id,
            task_id=root_id,
            context={"source_root": source.id, "approval_id": approval.id},
        )
        return {"id": root_id, "revision_of": source.id, "started": False}
