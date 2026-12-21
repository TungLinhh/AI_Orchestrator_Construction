"""The controller persists every step, stops at real gates and never hides failures."""

from __future__ import annotations

import asyncio
import copy

import pytest
import pytest_asyncio
from sqlalchemy import select

from ai_orchestrator.application.business_workflow import BusinessWorkflowService, create_workflow
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.application.workflow_fixtures import hiring_fixture, procurement_fixture
from ai_orchestrator.application.workflow_schemas import artifact_schema
from ai_orchestrator.approvals.service import ApprovalService
from ai_orchestrator.domain.contracts import Actor, AgentResult, AgentResultStatus
from ai_orchestrator.domain.enums import ActorType
from ai_orchestrator.domain.errors import NotFoundError, PreconditionError
from ai_orchestrator.models.gateway import ModelResponse
from ai_orchestrator.persistence.models import Approval, AuditLog, Organization, Task, User
from ai_orchestrator.persistence.process import SopDefinition
from ai_orchestrator.persistence.repositories.task import ExecutionRepository
from ai_orchestrator.seed import seed

pytestmark = pytest.mark.integration


class HiringFixtureRuntime:
    """Explicit fake content for exercising every native hiring stage offline."""

    name = "workflow_evidence"

    def __init__(self, stage, validator):
        self.stage = stage
        self.validator = validator

    async def execute(self, task, context, *, record_usage=None, **kwargs):
        from ai_orchestrator.domain.hiring_process import JD_SECTIONS

        prior = task.input["prior"]
        key = self.stage.key
        spec = [(row["key"], row["max_points"]) for row in task.input["brief"]["rubric_spec"]]
        if key == "jd":
            output = {
                "sections": {
                    name: artifact_schema("jd")["properties"]["sections"]["properties"][name].get(
                        "const", "Synthetic MEP engineering duties and reviewed evidence."
                    )
                    for name in JD_SECTIONS
                },
                "requirements": ["Verified MEP engineering experience"],
                "kpis": [artifact_schema("jd")["properties"]["kpis"]["items"]["const"]],
            }
        elif key == "rubric":
            output = {
                "criteria": [
                    {
                        "key": k,
                        "max_points": w,
                        "description": "MEP criterion",
                        "good": "Independent verified experience",
                        "average": "Supervised",
                        "poor": "Limited experience",
                        "evidence_required": "Exact CV quote",
                    }
                    for k, w in spec
                ],
                "threshold": task.input["brief"].get("rubric_threshold", 70),
                "missing_evidence_rule": "Unverified evidence scores zero",
            }
        elif key == "scoring":
            output = {
                "candidates": [
                    {
                        "candidate_id": cv["candidate_id"],
                        "criteria": [
                            {
                                "key": k,
                                "level": "good"
                                if cv["filename"] == "mep-test-a.txt"
                                else "missing",
                                "evidence_quote": cv["text"]
                                if cv["filename"] == "mep-test-a.txt"
                                else "",
                                "reason": "Synthetic reference; model quality unmeasured",
                            }
                            for k, _ in spec
                        ],
                        "strengths": ["Evidence checked"],
                        "gaps": ["Verify during interview"],
                        "interview_questions": ["Demonstrate a commissioning calculation"],
                    }
                    for cv in prior["cv_intake"]["cvs"]
                ]
            }
        elif key == "selection":
            candidate = next(
                cv for cv in prior["cv_intake"]["cvs"] if cv["filename"] == "mep-test-a.txt"
            )
            output = {
                "recommended_candidate_id": candidate["candidate_id"],
                "rationale": "Verified two synthetic interviews and rubric",
                "conditions": ["Boss must review"],
                "alternatives": [],
            }
        elif key == "offer":
            output = {
                "candidate_id": prior["selection"]["recommended_candidate_id"],
                "offer_draft": "SYNTHETIC offer draft; not sent",
                "contract_draft": "SYNTHETIC contract draft; not signed",
                "salary": 28000000,
                "start_date": task.input["brief"]["start_date"],
                "conditions": [],
            }
        else:
            assert key == "onboarding_plan"
            output = {
                day: [
                    {
                        "owner": "HR Agent",
                        "deliverable": "Mentor review",
                        "acceptance": "Actual evidence at the due date",
                    }
                ]
                for day in ("day_one", "day_30", "day_60", "day_90")
            }
            output.update(
                {
                    "mentor": "Synthetic mentor",
                    "training": ["Sandbox HSE induction"],
                    "access_request": {
                        "workspace": "staging-mep",
                        "permissions": ["read"],
                        "production_access": False,
                    },
                }
            )
        self.validator(output)
        if record_usage:
            await record_usage(ModelResponse(provider="unit-fake", model_used="hiring-reference"))
        return AgentResult(
            status=AgentResultStatus.COMPLETED,
            task_id=task.task_id,
            execution_id=task.execution_id,
            summary="Synthetic stage exercised",
            output=output,
        )


async def test_all_hiring_stages_run_offline_with_actual_sandbox_files(
    prepared, db, tmp_path, monkeypatch
):
    from ai_orchestrator.application import business_workflow
    from ai_orchestrator.integrations import recruitment_mail

    monkeypatch.setattr(business_workflow, "DEV_DATA_DIR", tmp_path)
    monkeypatch.setattr(recruitment_mail, "DEV_DATA_DIR", tmp_path)
    records = {}

    class FileDropMailbox:
        def __init__(self, org):
            self.org = org

        def send_tests(self, root, cvs):
            records[root] = [
                {
                    **recruitment_mail.store_cv(
                        cv["text"].encode(), cv["filename"], self.org, root
                    ),
                    "synthetic": True,
                }
                for cv in cvs
            ]
            return {
                "sent": [{"sha256": cv["sha256"]} for cv in records[root]],
                "transport": "mock-file-drop",
                "synthetic": True,
            }

        def read_cvs(self, root):
            return {
                "cvs": records[root],
                "count": len(records[root]),
                "readonly": True,
                "messages": [],
                "rejected": [],
                "protocol": "mock-file-drop",
            }

    root = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "simulation", hiring_fixture()
    )
    await prepared.commit()
    service = BusinessWorkflowService(
        db,
        prepared.organization_id,
        runtime_factory=HiringFixtureRuntime,
        mailbox_factory=FileDropMailbox,
    )
    report = await service.run(root)
    assert report["status"] == "completed", report
    assert report["completed"] == report["total"] == 21
    assert report["summary"]["simulated_reviews"] == 7
    assert report["summary"]["human_approvals"] == 0
    assert report["evidence"]["real_model_calls"] == 0
    assert report["evidence"]["fake_model_calls"] == 6
    assert [c["score"] for c in report["summary"]["candidates"]] == [100, 0, 0]
    assert report["summary"]["future_day_30_60_90_completed"] is False
    assert report["summary"]["onboarding"]["production_access"] is False
    folder = tmp_path / "recruitment" / prepared.organization_id / root / "onboarding"
    assert len(list(folder.glob("*.json"))) == 5
    assert all(a["readback_verified"] for a in report["summary"]["onboarding"]["actions"])
    assert (await service.run(root))["completed"] == 21
    async with db.tenant_session(prepared.organization_id) as session:
        assert (
            not (
                await session.execute(
                    select(Approval).where(Approval.organization_id == prepared.organization_id)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.parametrize("role", ["MEP", "HR specialist"])
async def test_live_synthetic_hiring_completes_with_real_gates_and_sandbox_onboarding(
    prepared, db, tmp_path, monkeypatch, role
):
    """A fictional live run keeps real human gates and synthetic provenance to the end.

    This is the state-model contract the console offers as "Fictional acceptance
    inputs - real review gates": model stages run for real (a fake runtime here),
    every gate is a real Approval a person must decide, yet interview/acceptance
    evidence and onboarding stay explicitly synthetic and sandboxed. Before the
    provenance fix, a synthetic workflow could not supply synthetic interview
    evidence in a live run at all.
    """
    from ai_orchestrator.application import business_workflow, hiring_intake
    from ai_orchestrator.application.hiring_intake import receive_cv
    from ai_orchestrator.integrations import recruitment_mail

    monkeypatch.setattr(business_workflow, "DEV_DATA_DIR", tmp_path)
    monkeypatch.setattr(recruitment_mail, "DEV_DATA_DIR", tmp_path)
    monkeypatch.setattr(hiring_intake, "DEV_DATA_DIR", tmp_path)

    brief = hiring_fixture()
    if role != "MEP":
        brief.update(
            position=role,
            rubric_threshold=80,
            rubric_spec=[
                {"key": "recruitment", "max_points": 60},
                {"key": "employee_relations", "max_points": 40},
            ],
        )
    root = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", brief
    )
    await prepared.commit()
    service = BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=HiringFixtureRuntime
    )

    async def privileged_human(session):
        human = (
            (
                await session.execute(
                    select(User).where(
                        User.organization_id == prepared.organization_id,
                        User.is_privileged.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )
        assert human is not None
        return Actor(id=human.id, kind=ActorType.HUMAN, is_privileged_human=True)

    report = await service.run(root)
    for _ in range(40):
        if report["status"] in {"completed", "failed", "canceled", "expired"}:
            break
        blocked = next(stage for stage in report["stages"] if stage["status"] != "completed")
        if blocked["status"] == "waiting_for_approval":
            async with db.tenant_session(prepared.organization_id) as session:
                approval = (
                    await session.execute(
                        select(Approval).where(
                            Approval.organization_id == prepared.organization_id,
                            Approval.task_id == blocked["id"],
                            Approval.status == "pending",
                        )
                    )
                ).scalar_one()
                await ApprovalService(session, prepared.organization_id).decide(
                    approval.id,
                    approver=await privileged_human(session),
                    approve=True,
                    note="Synthetic acceptance review of the exact reviewed artifact",
                )
                await session.commit()
        elif blocked["key"] == "cv_intake":
            async with db.tenant_session(prepared.organization_id) as session:
                actor = await privileged_human(session)
                for cv in hiring_fixture()["test_cvs"]:
                    await receive_cv(
                        session,
                        prepared.organization_id,
                        root,
                        filename=cv["filename"],
                        content=cv["text"].encode("utf-8"),
                        synthetic=True,
                        actor=actor,
                    )
                await session.commit()
        else:
            raise AssertionError("Unexpected block at " + blocked["key"])
        async with db.tenant_session(prepared.organization_id) as session:
            # The console prefills the reviewed offer hash; mirror that here so a
            # synthetic acceptance can only confirm the exact artifact a person approved.
            offer = next((s for s in report["stages"] if s["key"] == "offer"), None)
            if offer and offer["status"] == "completed":
                root_task = await session.get(Task, root)
                acceptance = dict(root_task.input["brief"].get("offer_acceptance") or {})
                if acceptance.get("offer_hash") != offer["artifact_hash"]:
                    acceptance["offer_hash"] = offer["artifact_hash"]
                    root_task.input = {
                        **root_task.input,
                        "brief": {**root_task.input["brief"], "offer_acceptance": acceptance},
                    }
                    await session.commit()
        report = await service.run(root)

    assert report["status"] == "completed", report
    assert report["mode"] == "live"
    assert report["synthetic"] is True
    assert report["completed"] == report["total"] == 20
    assert report["summary"]["synthetic"] is True
    assert report["summary"]["human_approvals"] == 7
    assert report["summary"]["simulated_reviews"] == 0
    assert "SYNTHETIC" in report["summary"]["summary"]
    assert report["summary"]["onboarding"]["production_access"] is False
    assert report["summary"]["future_day_30_60_90_completed"] is False
    if role != "MEP":
        rubric = next(stage["output"] for stage in report["stages"] if stage["key"] == "rubric")
        assert rubric["threshold"] == 80
        assert {row["key"] for row in rubric["criteria"]} == {"recruitment", "employee_relations"}
    assert report["evidence"]["real_model_calls"] == 0
    assert report["evidence"]["fake_model_calls"] == 6
    folder = tmp_path / "recruitment" / prepared.organization_id / root / "onboarding"
    assert len(list(folder.glob("*.json"))) == 5
    async with db.tenant_session(prepared.organization_id) as session:
        approvals = (
            await session.scalars(
                select(Approval).where(Approval.organization_id == prepared.organization_id)
            )
        ).all()
        assert len(approvals) == 7
        assert {a.status for a in approvals} == {"approved"}


async def test_live_evidence_provenance_must_match_workflow_label(prepared, db):
    """A real workflow rejects synthetic evidence and a synthetic one rejects real evidence."""
    from ai_orchestrator.domain.business_workflow import HIRING

    service = BusinessWorkflowService(db, prepared.organization_id)
    stage = next(s for s in HIRING if s.key == "interview_technical")
    prior = {
        "cv_intake": {
            "cvs": [{"candidate_id": "a" * 64, "text": "synthetic text", "filename": "a.txt"}]
        }
    }
    real_brief = {**hiring_fixture(), "synthetic": False}
    with pytest.raises(ValueError, match="provenance"):
        await service._mechanical("root", stage, "live", real_brief, prior)
    forced_real_evidence = {
        **hiring_fixture(),
        "synthetic": True,
        "interview_technical": {
            **hiring_fixture()["interview_technical"],
            "synthetic": False,
        },
    }
    with pytest.raises(ValueError, match="provenance"):
        await service._mechanical("root", stage, "live", forced_real_evidence, prior)


async def test_operator_creates_live_hiring_without_synthetic_evidence(client, prepared, db):
    from tests.integration.api_client import auth_headers
    from tests.integration.test_console_management import _human_headers

    brief = {
        "position": "Kỹ sư MEP",
        "boss_brief": (
            "HVAC engineering and BIM coordination, source evidence and human review required."
        ),
        "salary_min": 20000000,
        "salary_max": 30000000,
        "start_date": "2026-11-01",
    }
    denied = await client.post(
        "/api/v1/workflows/hiring", json=brief, headers=auth_headers(prepared.organization_id)
    )
    assert denied.status_code == 403
    headers = await _human_headers(prepared)
    for invalid in ({"start_date": "2026-02-30"}, {"salary_max": 1}):
        response = await client.post(
            "/api/v1/workflows/hiring", json={**brief, **invalid}, headers=headers
        )
        assert response.status_code in {400, 422}, response.text
    response = await client.post("/api/v1/workflows/hiring", json=brief, headers=headers)
    assert response.status_code == 201, response.text
    async with db.tenant_session(prepared.organization_id) as session:
        root = await session.get(Task, response.json()["id"])
        assert root.input["mode"] == "live"
        assert root.input["brief"]["synthetic"] is False
        assert "test_cvs" not in root.input["brief"]
    report = await client.get("/api/v1/workflows/" + root.id, headers=headers)
    assert report.status_code == 200
    assert "test_mail" not in {s["key"] for s in report.json()["stages"]}
    assert report.json()["completed"] == 0


@pytest_asyncio.fixture
async def prepared(tenant):
    org = (
        await tenant.session.execute(
            select(Organization).where(Organization.id == tenant.organization_id)
        )
    ).scalar_one()
    await seed(tenant.session, into=org)
    for code in ("ONX-MO-PRC-SOP-005", "ONX-MO-PRC-SOP-006", "ONX-BO-HR-SOP-004"):
        tenant.session.add(
            SopDefinition(
                id="sop_" + code + tenant.organization_id[-5:],
                organization_id=tenant.organization_id,
                code=code,
                name_vi="Test catalogue",
                block="BO" if "BO-HR" in code else "MO",
                department="HR" if "BO-HR" in code else "PRC",
                owner_role_key="procurement_lead",
                source="human",
            )
        )
    await tenant.commit()
    return tenant


class FixtureRuntime:
    name = "workflow_evidence"

    def __init__(self, stage, validator):
        self.stage = stage
        self.validator = validator

    async def execute(self, task, context, *, record_usage=None, **kwargs):
        brief = task.input["brief"]
        assert not {
            "test_cvs",
            "interview_technical",
            "interview_hr",
            "offer_acceptance",
            "onboarding_evidence",
            "delivery",
        }.intersection(brief)
        key = self.stage.key
        if key == "plan":
            output = {
                "material_plan": [
                    {k: m[k] for k in ("material_id", "quantity", "technical_spec", "long_lead")}
                    for m in brief["boq"]
                ],
                "schedule": ["Order pump before G3; ten-day pipe/cable lead time"],
                "missing_information": [],
            }
        elif key == "rfq":
            output = {
                "rfq": "Draft RFQ, not sent externally",
                "supplier_ids": [s["supplier_id"] for s in brief["suppliers"]],
                "quote_register": [
                    {
                        "supplier_id": s["supplier_id"],
                        **{k: q[k] for k in ("material_id", "quantity", "unit_price")},
                    }
                    for s in brief["suppliers"]
                    for q in s["quotes"]
                ],
            }
        elif key == "qualification":
            output = {
                "suppliers": [
                    {
                        "supplier_id": s["supplier_id"],
                        "classification": "green" if s["legal_valid"] else "red",
                        "reason": "Legal evidence checked",
                        "legal_review": s["legal_ref"],
                        "financial_review": s["financial_ref"],
                        "hse_review": s["hse_ref"],
                    }
                    for s in brief["suppliers"]
                ]
            }
        elif key == "quality":
            output = {
                "assessments": [
                    {
                        "supplier_id": s["supplier_id"],
                        "material_id": q["material_id"],
                        "accepted": q["spec_compliant"],
                        "certificate_ref": q["certificate_ref"],
                        "reason": "Exact technical/certificate fixture checked",
                    }
                    for s in brief["suppliers"]
                    for q in s["quotes"]
                ],
                "missing_evidence": ["NCC-C has no valid certificates"],
            }
        elif key == "comparison":
            awards = []
            for m in brief["boq"]:
                valid = [
                    (s, q)
                    for s in brief["suppliers"]
                    if s["legal_valid"]
                    for q in s["quotes"]
                    if q["material_id"] == m["material_id"] and q["spec_compliant"]
                ]
                s, q = min(valid, key=lambda row: row[1]["unit_price"])
                awards.append(
                    {
                        "supplier_id": s["supplier_id"],
                        **{k: q[k] for k in ("material_id", "quantity", "unit_price")},
                    }
                )
            output = {
                "comparison": [
                    {
                        "supplier_id": s["supplier_id"],
                        "material_id": q["material_id"],
                        "total_price": q["quantity"] * q["unit_price"],
                        "delivery_days": q["delivery_days"],
                        "warranty_months": q["warranty_months"],
                        "eligible": q["spec_compliant"] and s["legal_valid"],
                        "reason": "Compared quote and legal/quality evidence",
                    }
                    for s in brief["suppliers"]
                    for q in s["quotes"]
                ],
                "recommended_awards": awards,
                "reasons": [
                    "Choose the lowest compliant quote; preserve delivery and warranty requirements"
                ],
            }
        else:
            from ai_orchestrator.domain.procurement_negotiation import negotiation_facts

            output = {
                "material_options": negotiation_facts(brief, task.input["prior"]),
                "proposed_actions": [
                    {
                        "material_id": brief["boq"][0]["material_id"],
                        "supplier_id": task.input["prior"]["comparison"]["recommended_awards"][0][
                            "supplier_id"
                        ],
                        "topic": "request_payment_terms",
                        "status": "proposed_not_agreed",
                    }
                ],
                "unresolved_terms": ["vat", "freight", "payment_terms", "incoterms"],
                "risks": [],
            }
        self.validator(output)
        if record_usage:
            await record_usage(
                ModelResponse(provider="unit-fake", model_used="fixture-not-real-model")
            )
        return AgentResult(
            status=AgentResultStatus.COMPLETED,
            summary="Verified unit fixture",
            task_id=task.task_id,
            execution_id=task.execution_id,
            output=output,
        )


async def new_run(prepared, mode="simulation", brief=None):
    root = await create_workflow(
        prepared.session,
        prepared.organization_id,
        "procurement",
        mode,
        brief or procurement_fixture(),
    )
    await prepared.commit()
    return root


async def test_full_simulation_logs_system_reviews_and_preserves_no_real_approval(prepared, db):
    root = await new_run(prepared)
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    report = await service.run(root)
    assert report["status"] == "completed", report
    assert report["completed"] == report["total"] == 13
    assert report["summary"]["simulated_reviews"] == 2
    assert report["summary"]["human_approvals"] == 0
    assert report["evidence"]["real_model_calls"] == 0
    assert report["evidence"]["fake_model_calls"] == 6
    assert report["summary"]["three_way_match"]["matched"] is True
    async with db.tenant_session(prepared.organization_id) as session:
        assert (
            not (
                await session.execute(
                    select(Approval).where(Approval.organization_id == prepared.organization_id)
                )
            )
            .scalars()
            .all()
        )
        reviews = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.organization_id == prepared.organization_id,
                        AuditLog.action == "workflow.review.simulated",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(reviews) == 2
        assert {r.actor_type for r in reviews} == {"system"}
    assert (await service.run(root))["completed"] == 13


async def test_live_run_stops_before_material_quality_approval_and_ordinary_run_cannot_bypass(
    prepared, db
):
    root = await new_run(prepared, "live")
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    report = await service.run(root)
    assert report["status"] == "blocked", report
    gate = next(s for s in report["stages"] if s["key"] == "material_review")
    assert gate["status"] == "waiting_for_approval"
    assert next(s for s in report["stages"] if s["key"] == "comparison")["status"] == "assigned"
    async with db.tenant_session(prepared.organization_id) as session:
        with pytest.raises(PreconditionError, match="controller"):
            await TaskExecutionService(
                session,
                prepared.organization_id,
                runtime=type("Ordinary", (), {"name": "ordinary"})(),
            ).execute_task(gate["id"])
    again = await service.run(root)
    assert again["completed"] == report["completed"]
    assert again["status"] == "blocked"


async def test_invoice_mismatch_blocks_for_correction_without_cancelling_close(prepared, db):
    brief = procurement_fixture()
    for row in brief["delivery"]["invoice_lines"]:
        row["unit_price"] += 1
    root = await new_run(prepared, brief=brief)
    report = await BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=FixtureRuntime
    ).run(root)
    assert report["status"] == "blocked", report
    match = next(s for s in report["stages"] if s["key"] == "three_way_match")
    assert match["status"] == "waiting_for_input"
    assert match["output"]["awaiting_correction"] is True
    assert match["output"]["conclusion"] == "not_matched"
    assert {d["field"] for d in match["output"]["discrepancies"]} == {"unit_price"}
    assert match["output"]["payment_executed"] is False
    assert next(s for s in report["stages"] if s["key"] == "close")["status"] == "assigned"
    assert report["correction"]["stage_key"] == "delivery"
    assert all(s["status"] not in {"failed", "canceled"} for s in report["stages"]), report[
        "stages"
    ]


@pytest.mark.parametrize("discrepancy", ["price", "grn_zero", "invoice_zero"])
async def test_corrected_invoice_resumes_same_workflow_to_matched_and_close(
    prepared, db, discrepancy
):
    brief = procurement_fixture()
    good_delivery = copy.deepcopy(brief["delivery"])
    if discrepancy == "price":
        for row in brief["delivery"]["invoice_lines"]:
            row["unit_price"] += 1
    else:
        document = "grn_lines" if discrepancy == "grn_zero" else "invoice_lines"
        for row in brief["delivery"][document]:
            row["quantity"] = 0
    root = await new_run(prepared, brief=brief)
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    report = await service.run(root)
    assert report["status"] == "blocked"
    actor = Actor(id="human-1", kind=ActorType.HUMAN, is_privileged_human=True)

    evidence = good_delivery
    with pytest.raises(PreconditionError, match="discrepancy changed"):
        await service.correct_evidence(
            root, "delivery", evidence, "Old tab", actor, expected_version="stale"
        )
    await service.correct_evidence(
        root,
        "delivery",
        evidence,
        "Invoice price was keyed wrongly",
        actor,
        expected_version=report["correction"]["version"],
    )
    with pytest.raises(PreconditionError):
        await service.correct_evidence(
            root, "delivery", evidence, "duplicate pending correction", actor
        )
    resumed = await service.run(root)
    assert resumed["status"] == "completed", resumed
    match = next(s for s in resumed["stages"] if s["key"] == "three_way_match")
    assert match["output"]["matched"] is True
    assert match["output"]["conclusion"] == "matched"
    assert resumed["summary"]["payment_executed"] is False
    assert resumed["summary"]["po_status"] == "draft_not_issued"
    # The upstream model stages were not re-run: only the affected evidence re-derived.
    assert resumed["evidence"]["fake_model_calls"] == 6
    corrections = resumed["evidence_corrections"]
    assert len(corrections) == 1
    assert corrections[0]["actor"] == "human-1"
    assert corrections[0]["previous_hash"] != corrections[0]["new_hash"]
    assert corrections[0]["reason"].startswith("Invoice")
    assert corrections[0]["superseded_match_hash"]
    # A second correction is refused once nothing is waiting.
    with pytest.raises(PreconditionError):
        await service.correct_evidence(root, "delivery", evidence, "again please", actor)


async def test_reuse_run_copies_only_validated_artifacts_from_identical_brief(prepared, db):
    first = await new_run(prepared)
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    initial = await service.run(first)
    assert initial["status"] == "completed"
    async with db.tenant_session(prepared.organization_id) as session:
        second = await create_workflow(
            session,
            prepared.organization_id,
            "procurement",
            "simulation",
            procurement_fixture(),
            reuse_source=first,
        )
    result = await service.run(second)
    assert result["status"] == "completed"
    assert result["evidence"]["fake_model_calls"] == 0
    reused = [s for s in result["stages"] if s.get("reused_from")]
    assert len(reused) == 6


async def test_model_stage_missing_input_pauses_then_supplement_completes(prepared, db):
    import copy

    class InputRequestRuntime:
        name = "workflow_evidence"

        def __init__(self, stage, validator):
            self.stage = stage
            self.validator = validator

        async def execute(self, task, context, *, record_usage=None, **kwargs):
            if self.stage.key != "plan":
                return await FixtureRuntime(self.stage, self.validator).execute(
                    task, context, record_usage=record_usage
                )
            supplement = task.input.get("requested_input_supplement") or []
            if not supplement:
                return AgentResult(
                    status=AgentResultStatus.NEEDS_INPUT,
                    task_id=task.task_id,
                    execution_id=task.execution_id,
                    summary="Cần công suất động cơ cho PUMP-01",
                    output={
                        "request_input": {
                            "question": "Cần công suất động cơ cho PUMP-01",
                            "missing": ["motor_power"],
                            "reason": "BOQ không nêu công suất động cơ",
                        }
                    },
                )
            if len(supplement) == 1:
                return AgentResult(
                    status=AgentResultStatus.NEEDS_INPUT,
                    task_id=task.task_id,
                    execution_id=task.execution_id,
                    summary="Cần xác nhận điện áp",
                    output={
                        "request_input": {
                            "question": "Điện áp bao nhiêu?",
                            "missing": ["voltage"],
                            "reason": "Cần xác nhận",
                        }
                    },
                )
            answer = supplement[0]["answer"]
            assert supplement[1]["answer"] == "380 V"
            brief = task.input["brief"]
            output = {
                "material_plan": [
                    {
                        "material_id": m["material_id"],
                        "quantity": m["quantity"],
                        "technical_spec": m["technical_spec"],
                        "long_lead": m["long_lead"],
                    }
                    for m in brief["boq"]
                ],
                "schedule": [
                    "Theo tiến độ G3",
                    f"Bổ sung PUMP-01: {answer}; {supplement[1]['answer']}",
                ],
                "missing_information": [],
            }
            # A clarification adds a source-attributed fact; it must not replace
            # an immutable BOQ specification behind the reviewer's back.
            changed = copy.deepcopy(output)
            next(r for r in changed["material_plan"] if r["material_id"] == "PUMP-01")[
                "technical_spec"
            ] = answer
            with pytest.raises(ValueError, match="must equal the BOQ"):
                self.validator(changed)
            self.validator(output)
            if record_usage:
                await record_usage(
                    ModelResponse(provider="unit-fake", model_used="input-request-fixture")
                )
            return AgentResult(
                status=AgentResultStatus.COMPLETED,
                task_id=task.task_id,
                execution_id=task.execution_id,
                summary="Plan completed with the supplied specification",
                output=output,
            )

    root = await new_run(prepared)
    service = BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=InputRequestRuntime
    )
    report = await service.run(root)
    assert report["status"] == "blocked", report
    assert report["requested_input"]["stage_key"] == "plan"
    assert "PUMP-01" in report["requested_input"]["question"]
    assert next(s for s in report["stages"] if s["key"] == "plan")["status"] == (
        "waiting_for_input"
    )
    actor = Actor(id="human-2", kind=ActorType.HUMAN, is_privileged_human=True)
    again = await service.run(root)
    assert again["requested_input"] == report["requested_input"]
    submissions = await asyncio.gather(
        *(
            service.supply_input(
                root,
                "plan",
                "Động cơ bơm 15 kW",
                "Bổ sung từ hồ sơ kỹ thuật",
                actor,
                expected_version=report["requested_input"]["version"],
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(value, dict) for value in submissions) == 1
    assert sum(isinstance(value, PreconditionError) for value in submissions) == 1
    with pytest.raises(PreconditionError):
        await service.supply_input(root, "plan", "another answer", "duplicate pending", actor)
    second_question = await service.run(root)
    assert second_question["requested_input"]["question"] == "Điện áp bao nhiêu?"
    assert (await service.run(root))["requested_input"] == second_question["requested_input"]
    with pytest.raises(PreconditionError, match="question changed"):
        await service.supply_input(
            root,
            "plan",
            "stale answer",
            "Old tab",
            actor,
            expected_version=report["requested_input"]["version"],
        )
    await service.supply_input(
        root,
        "plan",
        "380 V",
        "Xác nhận điện áp",
        actor,
        expected_version=second_question["requested_input"]["version"],
    )
    resumed = await service.run(root)
    assert resumed["status"] == "completed", resumed
    assert len(resumed["model_supplements"]["plan"]) == 2
    plan_output = next(s for s in resumed["stages"] if s["key"] == "plan")["output"]
    pump = next(r for r in plan_output["material_plan"] if r["material_id"] == "PUMP-01")
    assert pump["technical_spec"] == next(
        r["technical_spec"] for r in procurement_fixture()["boq"] if r["material_id"] == "PUMP-01"
    )
    assert any("Động cơ bơm 15 kW; 380 V" in row for row in plan_output["schedule"])
    assert resumed["model_supplements"]["plan"][0]["answer"] == "Động cơ bơm 15 kW"
    assert resumed["model_supplements"]["plan"][0]["actor"] == "human-2"


async def test_report_cannot_cross_tenants(prepared, other_tenant, db):
    root = await new_run(prepared)
    with pytest.raises(NotFoundError):
        await BusinessWorkflowService(db, other_tenant.organization_id).report(root)


async def test_execution_finish_after_reload_handles_numeric_zero_and_increment(prepared, db):
    root = await new_run(prepared)
    async with db.tenant_session(prepared.organization_id) as session:
        row = await ExecutionRepository(session, prepared.organization_id).start(
            task_id=root, agent_id=None, runtime_adapter="probe", model_profile="none"
        )
        eid = str(row.id)
    async with db.tenant_session(prepared.organization_id) as session:
        row = await ExecutionRepository(session, prepared.organization_id).finish(
            eid, status="completed", cost_usd=0.001
        )
        assert float(row.cost_usd) == 0.001


@pytest.mark.parametrize("tamper", [False, True])
async def test_real_human_review_resumes_only_the_exact_approved_artifact(prepared, db, tamper):
    root = await new_run(prepared, "live")
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    report = await service.run(root)
    gate = next(s for s in report["stages"] if s["key"] == "material_review")
    async with db.tenant_session(prepared.organization_id) as session:
        approval = (
            await session.execute(
                select(Approval).where(
                    Approval.organization_id == prepared.organization_id,
                    Approval.task_id == gate["id"],
                )
            )
        ).scalar_one()
        human = (
            (
                await session.execute(
                    select(User).where(
                        User.organization_id == prepared.organization_id,
                        User.is_privileged.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )
        assert human is not None
        await ApprovalService(session, prepared.organization_id).decide(
            approval.id,
            approver=Actor(id=human.id, kind=ActorType.HUMAN, is_privileged_human=True),
            approve=True,
            note="Integration-only review of the exact quality artifact",
        )
        if tamper:
            quality_id = next(s["id"] for s in report["stages"] if s["key"] == "quality")
            quality = await session.get(Task, quality_id)
            quality.output = {**quality.output, "missing_evidence": ["Altered after decision"]}
    resumed = await service.run(root)
    next_gate = next(s for s in resumed["stages"] if s["key"] == "award_review")
    if tamper:
        assert resumed["status"] == "failed", resumed
        assert next_gate["status"] == "canceled"
    else:
        assert resumed["status"] == "blocked", resumed
        reviewed = next(s for s in resumed["stages"] if s["key"] == "material_review")
        assert reviewed["output"]["human_decision"] is True
        assert reviewed["output"]["decided_by"] == human.id
        assert next_gate["status"] == "waiting_for_approval"
        assert next(s for s in resumed["stages"] if s["key"] == "po")["status"] == "assigned"


async def _approve_gate(db, organization_id, gate_id, note):
    async with db.tenant_session(organization_id) as session:
        approval = (
            await session.execute(
                select(Approval).where(
                    Approval.organization_id == organization_id,
                    Approval.task_id == gate_id,
                )
            )
        ).scalar_one()
        human = (
            (
                await session.execute(
                    select(User).where(
                        User.organization_id == organization_id,
                        User.is_privileged.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )
        assert human is not None
        await ApprovalService(session, organization_id).decide(
            approval.id,
            approver=Actor(id=human.id, kind=ActorType.HUMAN, is_privileged_human=True),
            approve=True,
            note=note,
        )


async def test_live_synthetic_procurement_completes_through_both_gates_and_sandbox_delivery(
    prepared, db
):
    """A labelled synthetic purchase runs live with real gates, a draft PO and a
    three-way match over sandbox GRN/invoice; no production action is claimed."""
    brief = procurement_fixture()
    root = await new_run(prepared, "live", brief)
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)

    report = await service.run(root)
    assert report["status"] == "blocked", report
    material = next(s for s in report["stages"] if s["key"] == "material_review")
    assert material["status"] == "waiting_for_approval"
    await _approve_gate(
        db, prepared.organization_id, material["id"], "Reviewed the quality artifact"
    )

    report = await service.run(root)
    award = next(s for s in report["stages"] if s["key"] == "award_review")
    assert award["status"] == "waiting_for_approval", report
    await _approve_gate(
        db, prepared.organization_id, award["id"], "Approved the selection proposal"
    )

    report = await service.run(root)
    assert report["status"] == "completed", report
    summary = report["summary"]
    assert summary["synthetic"] is True
    assert summary["human_approvals"] == 2
    assert summary["simulated_reviews"] == 0
    assert summary["po_status"] == "draft_not_issued"
    assert summary["payment_executed"] is False
    assert summary["three_way_match"]["matched"] is True
    # Highest legal quote per material: PIPE-01 A 60000*100 + CABLE-01 B 175000*200
    # + PUMP-01 A 18000000*2; the cheapest supplier is legally red and excluded.
    assert summary["total_vnd"] == 77_000_000
    chosen = {
        line["material_id"]: line["supplier_id"]
        for line in summary["selected_materials_and_suppliers"]
    }
    assert chosen == {"PIPE-01": "NCC-TEST-A", "CABLE-01": "NCC-TEST-B", "PUMP-01": "NCC-TEST-A"}
    assert report["completed"] == 13


async def test_live_synthetic_procurement_refuses_a_real_delivery_label(prepared, db):
    brief = procurement_fixture()
    brief["delivery"] = {**brief["delivery"], "synthetic": False, "grn": [], "invoice": []}
    root = await new_run(prepared, "live", brief)
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    report = await service.run(root)
    material = next(s for s in report["stages"] if s["key"] == "material_review")
    await _approve_gate(db, prepared.organization_id, material["id"], "Reviewed")
    report = await service.run(root)
    award = next(s for s in report["stages"] if s["key"] == "award_review")
    await _approve_gate(db, prepared.organization_id, award["id"], "Approved")
    report = await service.run(root)
    assert report["status"] == "failed", report
    delivery = next(s for s in report["stages"] if s["key"] == "delivery")
    assert delivery["status"] == "failed"
    assert "Synthetic warehouse/invoice fixture is required" in (delivery["error"] or "")


async def test_live_real_procurement_records_delivery_in_the_console_shape(prepared, db):
    """The console sends per-line `grn_lines`/`invoice_lines`. A real run must
    accept that shape, keep the `grn`/`invoice` comparison, and stay real."""

    brief = procurement_fixture()
    brief["synthetic"] = False
    for supplier in brief["suppliers"]:
        supplier["synthetic"] = False
    # The console renders one row per awarded PO line: PIPE-01/NCC-TEST-A,
    # CABLE-01/NCC-TEST-B, PUMP-01/NCC-TEST-A (the cheapest vendor is red).
    awarded = {("NCC-TEST-A", "PIPE-01"), ("NCC-TEST-B", "CABLE-01"), ("NCC-TEST-A", "PUMP-01")}
    brief["delivery"] = {
        "source": "site:daily-delivery-report",
        "synthetic": False,
        "grn_lines": [
            {key: row[key] for key in ("supplier_id", "material_id", "quantity")}
            for row in brief["delivery"]["grn_lines"]
            if (row["supplier_id"], row["material_id"]) in awarded
        ],
        "invoice_lines": [
            dict(row)
            for row in brief["delivery"]["invoice_lines"]
            if (row["supplier_id"], row["material_id"]) in awarded
        ],
    }
    root = await new_run(prepared, "live", brief)
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    report = await service.run(root)
    material = next(s for s in report["stages"] if s["key"] == "material_review")
    await _approve_gate(db, prepared.organization_id, material["id"], "Reviewed")
    report = await service.run(root)
    award = next(s for s in report["stages"] if s["key"] == "award_review")
    await _approve_gate(db, prepared.organization_id, award["id"], "Approved")
    report = await service.run(root)
    assert report["status"] == "completed", [
        (s["key"], s["status"], s["error"]) for s in report["stages"] if s["status"] != "completed"
    ]
    summary = report["summary"]
    assert summary["synthetic"] is False
    assert summary["three_way_match"]["matched"] is True
    assert summary["payment_executed"] is False
    delivery = next(s for s in report["stages"] if s["key"] == "delivery")["output"]
    assert len(delivery["grn"]) == 3 and len(delivery["invoice"]) == 3
    assert delivery["synthetic"] is False


async def test_failed_runtime_leaves_no_running_execution(prepared, db):
    class BrokenRuntime(FixtureRuntime):
        async def execute(self, *args, **kwargs):
            raise ValueError("Deliberate provider artifact failure")

    root = await new_run(prepared)
    report = await BusinessWorkflowService(
        db,
        prepared.organization_id,
        runtime_factory=BrokenRuntime,
    ).run(root)
    assert report["status"] == "failed"
    from ai_orchestrator.persistence.models import Execution

    async with db.tenant_session(prepared.organization_id) as session:
        ids = [root, *(s["id"] for s in report["stages"])]
        running = (
            await session.execute(
                select(Execution.id).where(
                    Execution.organization_id == prepared.organization_id,
                    Execution.task_id.in_(ids),
                    Execution.status == "running",
                )
            )
        ).all()
        assert not running


async def test_same_brief_does_not_reuse_artifact_whose_source_input_changed(prepared, db):
    brief = procurement_fixture()
    for row in brief["delivery"]["invoice_lines"]:
        row["unit_price"] += 1
    first = await new_run(prepared, brief=brief)
    report = await BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=FixtureRuntime
    ).run(first)
    async with db.tenant_session(prepared.organization_id) as session:
        comparison = await session.get(
            Task, next(s["id"] for s in report["stages"] if s["key"] == "comparison")
        )
        comparison.input = {
            **comparison.input,
            "prior": {"brief": {"boss_brief": "Different source"}},
        }
        retry = await create_workflow(
            session,
            prepared.organization_id,
            "procurement",
            "simulation",
            brief,
            reuse_source=first,
        )
    retried = await BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=FixtureRuntime
    ).run(retry)
    comparison = next(s for s in retried["stages"] if s["key"] == "comparison")
    assert comparison["status"] == "completed"
    assert comparison["reused_from"] is None
    assert retried["evidence"]["fake_model_calls"] == 1
    # The bad invoice no longer fails the run: it blocks for correction.
    assert retried["status"] == "blocked"
    assert next(s for s in retried["stages"] if s["key"] == "three_way_match")["status"] == (
        "waiting_for_input"
    )


async def test_cancel_after_a_recorded_model_call_settles_every_execution(prepared, db):
    import asyncio

    from ai_orchestrator.persistence.models import Execution

    class InterruptedRuntime(FixtureRuntime):
        async def execute(self, task, context, *, record_usage=None, **kwargs):
            await record_usage(
                ModelResponse(provider="unit-fake", model_used="interrupted-fixture")
            )
            raise asyncio.CancelledError("Test interruption after ledger checkpoint")

    root = await new_run(prepared)
    service = BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=InterruptedRuntime
    )
    with pytest.raises(asyncio.CancelledError):
        await service.run(root)
    report = await service.report(root)
    assert report["status"] == "blocked"
    assert report["lifecycle"]["state"] == "suspended"
    assert report["evidence"]["fake_model_calls"] == 1
    async with db.tenant_session(prepared.organization_id) as session:
        running = (
            await session.execute(
                select(Execution.id).where(
                    Execution.organization_id == prepared.organization_id,
                    Execution.task_id.in_([root, *(s["id"] for s in report["stages"])]),
                    Execution.status == "running",
                )
            )
        ).all()
        assert not running


async def test_generic_task_controls_preserve_business_workflow_boundaries(client, prepared, db):
    from tests.integration.test_console_management import _human_headers

    class FailedRuntime(FixtureRuntime):
        async def execute(self, *args, **kwargs):
            raise ValueError("Deliberate acceptance failure")

    root = await new_run(prepared)
    report = await BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=FailedRuntime
    ).run(root)
    assert report["status"] == "failed"
    headers = await _human_headers(prepared)
    blocked = await client.post("/api/v1/tasks/" + root + "/run", headers=headers)
    assert blocked.status_code == 409
    task_report = await client.get("/api/v1/tasks/" + root + "/report", headers=headers)
    assert task_report.json()["task"]["workflow_id"] == root
    retried = await client.post("/api/v1/tasks/" + root + "/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["business_workflow"] is True
    new_id = retried.json()["task_id"]
    fresh = await client.get("/api/v1/workflows/" + new_id, headers=headers)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["total"] == 13
    assert all(s["status"] == "assigned" for s in fresh.json()["stages"])
    repeated = await client.post("/api/v1/tasks/" + root + "/retry", headers=headers)
    assert repeated.status_code == 200
    assert repeated.json()["task_id"] == new_id
    assert repeated.json()["already_active"] is True
    first_stage = fresh.json()["stages"][0]["id"]
    denied_cancel = await client.post("/api/v1/tasks/" + first_stage + "/cancel", headers=headers)
    assert denied_cancel.status_code == 409
    canceled = await client.post("/api/v1/tasks/" + new_id + "/cancel", headers=headers)
    assert canceled.status_code == 200, canceled.text
    closed = await client.get("/api/v1/workflows/" + new_id, headers=headers)
    assert closed.json()["status"] == "canceled"
    assert all(s["status"] == "canceled" for s in closed.json()["stages"])


async def test_cancel_interrupts_an_inflight_workflow_without_waiting_for_model(
    client, prepared, db
):
    import asyncio

    from ai_orchestrator.application.workflow_drivers import WorkflowDrivers
    from ai_orchestrator.domain.workflow_lifecycle import WorkflowKind
    from tests.integration.test_console_management import _human_headers

    entered = asyncio.Event()

    class PausedRuntime(FixtureRuntime):
        async def execute(self, *args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

    root = await new_run(prepared)
    headers = await _human_headers(prepared)

    async def execute(org, root_id, kind):
        await BusinessWorkflowService(db, org, runtime_factory=PausedRuntime).run(root_id)

    drivers = WorkflowDrivers(db, handler=execute)
    await client._transport.app.state.workflow_drivers.shutdown()
    client._transport.app.state.workflow_drivers = drivers
    assert drivers.start(prepared.organization_id, root, WorkflowKind.BUSINESS)
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        canceled = await asyncio.wait_for(
            client.post("/api/v1/tasks/" + root + "/cancel", headers=headers), timeout=5
        )
        assert canceled.status_code == 200, canceled.text
        closed = await client.get("/api/v1/workflows/" + root, headers=headers)
        assert closed.json()["status"] == "canceled"
        assert all(s["status"] in {"completed", "canceled"} for s in closed.json()["stages"])
    finally:
        await drivers.shutdown()


@pytest.mark.parametrize("no_shortlist", [True, False])
async def test_hiring_waits_for_a_revision_when_no_candidate_can_be_selected(
    prepared, db, tmp_path, monkeypatch, no_shortlist
):
    from ai_orchestrator.application import business_workflow
    from ai_orchestrator.integrations import recruitment_mail

    monkeypatch.setattr(business_workflow, "DEV_DATA_DIR", tmp_path)
    monkeypatch.setattr(recruitment_mail, "DEV_DATA_DIR", tmp_path)
    records, calls = {}, []

    class Mailbox:
        def __init__(self, org):
            self.org = org

        def send_tests(self, root, cvs):
            records[root] = [
                {
                    **recruitment_mail.store_cv(
                        cv["text"].encode(), cv["filename"], self.org, root
                    ),
                    "synthetic": True,
                }
                for cv in cvs
            ]
            return {
                "sent": [{"sha256": cv["sha256"]} for cv in records[root]],
                "transport": "mock-file-drop",
                "synthetic": True,
            }

        def read_cvs(self, root):
            return {
                "cvs": records[root],
                "readonly": True,
                "messages": [],
                "rejected": [],
                "protocol": "mock-file-drop",
            }

    class Runtime(HiringFixtureRuntime):
        async def execute(self, task, context, **kwargs):
            calls.append(self.stage.key)
            if self.stage.key == "scoring" and no_shortlist:
                original = self.validator

                def validator(output):
                    levels = {
                        "mechanical": "average",
                        "electrical": "good",
                        "coordination": "average",
                        "commissioning": "average",
                        "hse": "average",
                        "documentation": "poor",
                    }
                    for criterion in output["candidates"][0]["criteria"]:
                        criterion["level"] = levels[criterion["key"]]
                    original(output)

                self.validator = validator
            return await super().execute(task, context, **kwargs)

    brief = hiring_fixture()
    if not no_shortlist:
        brief["interview_hr"]["transcripts"][0]["result"] = "fail"
    root = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "simulation", brief
    )
    await prepared.commit()
    service = BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=Runtime, mailbox_factory=Mailbox
    )
    report = await service.run(root)
    assert report["status"] == "blocked", report
    assert report["waiting"]["code"] == (
        "no_eligible_candidates" if no_shortlist else "no_interview_qualified_candidates"
    )
    assert report["waiting"]["highest_score"] == (68 if no_shortlist else 100)
    assert report["waiting"]["threshold"] == 70
    active = next(stage for stage in report["stages"] if stage["status"] != "completed")
    assert active["key"] == ("interview_technical" if no_shortlist else "selection")
    assert active["status"] == "waiting_for_input"
    assert "selection" not in calls and "offer" not in calls
    assert report["completed"] == (10 if no_shortlist else 12)
    scores = next(stage["output"] for stage in report["stages"] if stage["key"] == "scoring")
    before = list(calls)
    async with db.tenant_session(prepared.organization_id) as session:
        executions = await ExecutionRepository(session, prepared.organization_id).list_for_task(
            root
        )
        execution_count = len(executions)
    again = await service.run(root)
    assert calls == before
    assert again["waiting"] == report["waiting"]
    assert next(stage["output"] for stage in again["stages"] if stage["key"] == "scoring") == scores
    async with db.tenant_session(prepared.organization_id) as session:
        assert (
            len(await ExecutionRepository(session, prepared.organization_id).list_for_task(root))
            == execution_count
        )
        audit = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.task_id == active["id"],
                    AuditLog.action == "workflow.hiring.awaiting_candidates",
                )
            )
        ).all()
        assert len(audit) == 1


@pytest.mark.parametrize("custom_role", [False, True])
async def test_structured_revision_requires_approval_and_keeps_old_evidence(
    prepared, db, custom_role
):
    import copy

    from ai_orchestrator.application.business_workflow import payload_hash
    from ai_orchestrator.application.workflow_revisions import WorkflowRevisions
    from ai_orchestrator.domain.workflow_revision import HiringBrief
    from tests.integration.test_console_management import _human_headers

    await _human_headers(prepared)
    user = (
        await prepared.session.execute(
            select(User).where(
                User.organization_id == prepared.organization_id,
                User.email == "console-review@example.test",
            )
        )
    ).scalar_one()
    actor = Actor(id=user.id, kind=ActorType.HUMAN, is_privileged_human=True)
    brief = hiring_fixture()
    if custom_role:
        brief.update(
            position="HR specialist",
            rubric_threshold=80,
            rubric_spec=[
                {"key": "recruitment", "label": "Tuyển dụng", "max_points": 60},
                {"key": "employee_relations", "label": "Quan hệ lao động", "max_points": 40},
            ],
        )
    root = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "simulation", brief
    )
    service = WorkflowRevisions(prepared.session, prepared.organization_id)
    edited = HiringBrief.model_validate(
        {k: brief[k] for k in HiringBrief.model_fields if k in brief}
    )
    edited.salary_max = 40000000
    before = copy.deepcopy(brief)
    proposal = await service.propose(
        root, edited, payload_hash(brief), "Boss raised the salary ceiling", actor
    )
    assert proposal["snapshot"]["diff"] == [
        {"field": "salary_max", "before": 35000000, "after": 40000000}
    ]
    assert "offer_acceptance" in proposal["snapshot"]["affected_stages"]
    with pytest.raises(PreconditionError, match="human must approve"):
        await service.apply(proposal["approval_id"], actor)
    checker = (
        (
            await prepared.session.execute(
                select(User).where(
                    User.organization_id == prepared.organization_id,
                    User.id != user.id,
                    User.is_privileged.is_(True),
                )
            )
        )
        .scalars()
        .first()
    )
    reviewer = Actor(id=checker.id, kind=ActorType.HUMAN, is_privileged_human=True)
    await ApprovalService(prepared.session, prepared.organization_id).decide(
        proposal["approval_id"], approve=True, approver=reviewer
    )
    replacement = await service.apply(proposal["approval_id"], actor)
    assert (await service.apply(proposal["approval_id"], actor)) == replacement
    source = await prepared.session.get(Task, root)
    new = await prepared.session.get(Task, replacement["id"])
    assert source.input["brief"] == before
    assert new.input["brief"]["salary_max"] == 40000000
    if custom_role:
        assert new.input["brief"]["position"] == "HR specialist"
        assert new.input["brief"]["rubric_spec"] == before["rubric_spec"]
        assert new.input["brief"]["rubric_threshold"] == 80
    assert (
        not {"interview_technical", "interview_hr", "offer_acceptance", "onboarding_evidence"}
        & new.input["brief"].keys()
    )
    assert new.input["mode"] == "simulation" and new.input["revision_of"] == root
    assert new.status == "assigned" and replacement["started"] is False
    with pytest.raises(PreconditionError, match="reload"):
        await service.propose(root, edited, "a" * 64, "Stale source should fail", actor)


async def test_revision_api_approval_routes_to_fresh_live_campaign(client, prepared):
    from ai_orchestrator.application.business_workflow import payload_hash
    from tests.integration.test_console_management import _human_headers

    headers = await _human_headers(prepared)
    brief = hiring_fixture()
    for key in list(brief):
        if key.startswith("test_") or key in {
            "interview_technical",
            "interview_hr",
            "offer_acceptance",
            "onboarding_evidence",
        }:
            brief.pop(key)
    brief["synthetic"] = False
    root = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", brief
    )
    await prepared.commit()
    edited = {
        key: brief[key]
        for key in ("position", "boss_brief", "salary_min", "salary_max", "start_date")
    }
    edited["position"] = "Kỹ sư trưởng MEP"
    response = await client.post(
        f"/api/v1/workflows/{root}/revisions",
        headers=headers,
        json={
            "brief": edited,
            "expected_hash": payload_hash(brief),
            "reason": "Boss changed the requested seniority",
        },
    )
    assert response.status_code == 201, response.text
    proposal = response.json()
    review = await client.get("/api/v1/approvals/" + proposal["approval_id"], headers=headers)
    assert review.json()["action_payload"]["revision"]["diff"][0]["after"] == edited["position"]
    from ai_orchestrator.security.auth import issue_access_token

    checker = (
        (
            await prepared.session.execute(
                select(User).where(
                    User.organization_id == prepared.organization_id,
                    User.email != "console-review@example.test",
                    User.is_privileged.is_(True),
                )
            )
        )
        .scalars()
        .first()
    )
    checker_headers = {
        "Authorization": "Bearer "
        + issue_access_token(
            user_id=checker.id,
            organization_id=prepared.organization_id,
            role="admin",
            is_org_admin=True,
            is_privileged=True,
            token_version=checker.token_version,
        ),
        "x-organization-id": prepared.organization_id,
    }
    await prepared.commit()
    self_review = await client.post(
        "/api/v1/approvals/" + proposal["approval_id"] + "/approve", headers=headers, json={}
    )
    assert self_review.status_code == 403
    response = await client.post(
        "/api/v1/approvals/" + proposal["approval_id"] + "/approve",
        headers=checker_headers,
        json={},
    )
    assert response.status_code == 200, response.text
    revised = await client.get(
        "/api/v1/workflows/" + response.json()["revision"]["id"], headers=headers
    )
    assert revised.json()["mode"] == "live"
    assert revised.json()["brief"]["position"] == edited["position"]
    assert revised.json()["completed"] == 0


async def test_procurement_live_intake_creates_unstarted_source_campaign(client, prepared):
    from tests.integration.test_console_management import _human_headers
    from tests.unit.test_procurement_intake import source_intake

    headers = await _human_headers(prepared)
    response = await client.post(
        "/api/v1/workflows/procurement", headers=headers, json=source_intake()
    )
    assert response.status_code == 201, response.text
    report = (
        await client.get("/api/v1/workflows/" + response.json()["id"], headers=headers)
    ).json()
    assert report["mode"] == "live" and report["completed"] == 0 and report["total"] == 13
    assert report["evidence"]["real_model_calls"] == 0
    malformed = source_intake()
    malformed["suppliers"][0]["quote_ref"] = "fixture:fake"
    assert (
        await client.post("/api/v1/workflows/procurement", headers=headers, json=malformed)
    ).status_code == 422


async def test_enriched_business_output_still_rejects_undeclared_fields(prepared, db):
    class ForgedRuntime(FixtureRuntime):
        async def execute(self, task, context, **kwargs):
            result = await super().execute(task, context, **kwargs)
            if self.stage.key == "comparison":
                # Added after the raw artifact and independent arithmetic checks.
                result.output["forged_model_authority"] = "approved"
            return result

    root = await new_run(prepared)
    report = await BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=ForgedRuntime
    ).run(root)
    assert report["status"] == "failed", report
    async with db.tenant_session(prepared.organization_id) as session:
        failed = (
            await session.execute(
                select(Task).where(
                    Task.parent_task_id == root, Task.input["stage_key"].astext == "comparison"
                )
            )
        ).scalar_one()
        assert failed.status == "failed"
        assert failed.failure_category == "output_contract_unmet"
        assert "additionalProperties" in failed.last_error


async def test_report_uses_declared_stage_order_when_creation_clock_is_reversed(prepared, db):
    from datetime import UTC, datetime, timedelta

    from ai_orchestrator.domain.business_workflow import WORKFLOWS

    root_id = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "simulation", hiring_fixture()
    )
    tasks = (
        await prepared.session.scalars(
            select(Task).where(
                Task.organization_id == prepared.organization_id, Task.parent_task_id == root_id
            )
        )
    ).all()
    stage_order = {stage.key: index for index, stage in enumerate(WORKFLOWS["mep_hiring"])}
    timestamp = datetime.now(UTC)
    for task in tasks:
        task.created_at = timestamp - timedelta(seconds=stage_order[task.input["stage_key"]])
    await prepared.commit()
    report = await BusinessWorkflowService(db, prepared.organization_id).report(root_id)
    assert [stage["key"] for stage in report["stages"]] == list(stage_order)


async def test_synthetic_hiring_keeps_real_approval_gate(client, prepared, db):
    """Fictional inputs are labelled without silently approving the workflow."""
    from tests.integration.test_console_management import _human_headers

    headers = await _human_headers(prepared)
    response = await client.post(
        "/api/v1/workflows/hiring",
        headers=headers,
        json={
            "position": "SYNTHETIC acceptance MEP engineer",
            "boss_brief": "Fictional workflow acceptance only; no recruitment is authorized.",
            "salary_min": 20000000,
            "salary_max": 30000000,
            "start_date": "2026-11-01",
            "synthetic": True,
        },
    )
    assert response.status_code == 201, response.text
    root_id = response.json()["id"]
    assert response.json()["synthetic"] is True
    report = await BusinessWorkflowService(db, prepared.organization_id).run(root_id)
    assert report["synthetic"] is True
    assert report["mode"] == "live"
    assert report["status"] == "blocked"
    active = next(stage for stage in report["stages"] if stage["status"] != "completed")
    assert active["key"] == "headcount_review"
    assert active["status"] == "waiting_for_approval"
    assert report["evidence"]["real_model_calls"] == 0
    async with db.tenant_session(prepared.organization_id) as session:
        approvals = (
            await session.scalars(
                select(Approval).where(
                    Approval.organization_id == prepared.organization_id,
                    Approval.task_id == active["id"],
                )
            )
        ).all()
        assert len(approvals) == 1
        assert approvals[0].status == "pending"


async def test_candidate_identity_is_content_hash_not_filename(prepared, db, tmp_path, monkeypatch):
    """Two different CVs that share a filename stay two distinct candidates.

    Identity is the content SHA-256, so a shared filename can neither merge two
    applicants nor let interview evidence for one stand in for the other. The
    live campaign uploaded distinct filenames, so the collision is pinned here.
    """
    import hashlib

    from ai_orchestrator.application import hiring_intake
    from ai_orchestrator.application.hiring_intake import receive_cv
    from ai_orchestrator.integrations import recruitment_mail

    monkeypatch.setattr(recruitment_mail, "DEV_DATA_DIR", tmp_path)
    monkeypatch.setattr(hiring_intake, "DEV_DATA_DIR", tmp_path)

    brief = {**hiring_fixture(), "synthetic": True}
    root_id = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", brief
    )
    await prepared.commit()
    async with db.tenant_session(prepared.organization_id) as session:
        stages = (await session.scalars(select(Task).where(Task.parent_task_id == root_id))).all()
        for stage in stages:
            if stage.input["stage_key"] in {
                "brief",
                "headcount_review",
                "jd",
                "jd_review",
                "rubric",
                "rubric_review",
            }:
                stage.status = "completed"
    first = b"SYNTHETIC Alpha. Eight years of HVAC and electrical coordination."
    second = b"SYNTHETIC Beta. One year of office administration only."
    async with db.tenant_session(prepared.organization_id) as session:
        human = (
            (
                await session.execute(
                    select(User).where(
                        User.organization_id == prepared.organization_id,
                        User.is_privileged.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )
        actor = Actor(id=human.id, kind=ActorType.HUMAN, is_privileged_human=True)
        received = [
            await receive_cv(
                session,
                prepared.organization_id,
                root_id,
                filename="candidate-cv.txt",
                content=content,
                synthetic=True,
                actor=actor,
            )
            for content in (first, second)
        ]
    assert [r["candidate_id"] for r in received] == [
        hashlib.sha256(first).hexdigest(),
        hashlib.sha256(second).hexdigest(),
    ]
    assert received[0]["candidate_id"] != received[1]["candidate_id"]
    async with db.tenant_session(prepared.organization_id) as session:
        root = await session.get(Task, root_id)
        stored = root.constraints["manual_cv_intake"]
    assert {cv["filename"] for cv in stored} == {"candidate-cv.txt"}
    assert {cv["candidate_id"] for cv in stored} == {
        received[0]["candidate_id"],
        received[1]["candidate_id"],
    }


async def test_manual_cv_upload_preserves_provenance_and_requires_explicit_run(
    client, prepared, other_tenant, db, tmp_path, monkeypatch
):
    """Fictional source upload survives fresh sessions without executing or mailing."""
    import hashlib

    from ai_orchestrator.application import hiring_intake
    from ai_orchestrator.domain.business_workflow import HIRING
    from ai_orchestrator.integrations import recruitment_mail
    from tests.integration.api_client import auth_headers
    from tests.integration.test_console_management import _human_headers

    monkeypatch.setattr(recruitment_mail, "DEV_DATA_DIR", tmp_path)
    monkeypatch.setattr(hiring_intake, "DEV_DATA_DIR", tmp_path)
    headers = await _human_headers(prepared)
    brief = {**hiring_fixture(), "synthetic": True}
    root_id = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", brief
    )
    await prepared.commit()
    endpoint = "/api/v1/workflows/" + root_id + "/cvs"
    data = b"SYNTHETIC candidate. Five years of MEP engineering and BIM coordination."
    files = {"file": ("fictional.txt", data, "text/plain")}
    # Creation/upload cannot silently bypass either prior human review.
    denied = await client.post(endpoint, headers=headers, files=files, data={"synthetic": "true"})
    assert denied.status_code == 409, denied.text
    async with db.tenant_session(prepared.organization_id) as session:
        stages = (await session.scalars(select(Task).where(Task.parent_task_id == root_id))).all()
        for stage in stages:
            if stage.input["stage_key"] in {
                "brief",
                "headcount_review",
                "jd",
                "jd_review",
                "rubric",
                "rubric_review",
            }:
                stage.status = "completed"  # Explicit offline setup, not a real approval receipt.
    denied = await client.post(
        endpoint,
        headers={
            k: v for k, v in auth_headers(prepared.organization_id).items() if k != "Content-Type"
        },
        files=files,
        data={"synthetic": "true"},
    )
    assert denied.status_code == 403
    wrong = await client.post(endpoint, headers=headers, files=files, data={"synthetic": "false"})
    assert wrong.status_code == 422, wrong.text
    from sqlalchemy import text

    async with db.engine.begin() as controller_lock:
        await controller_lock.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:org), hashtext(:root))"),
            {"org": prepared.organization_id, "root": root_id},
        )
        busy = await client.post(endpoint, headers=headers, files=files, data={"synthetic": "true"})
        assert busy.status_code == 409, busy.text
        assert "running" in busy.json()["error"]["message"]
    response = await client.post(endpoint, headers=headers, files=files, data={"synthetic": "true"})
    assert response.status_code == 201, response.text
    digest = hashlib.sha256(data).hexdigest()
    assert response.json()["candidate_id"] == digest
    assert response.json()["started"] is False
    # Untrusted malformed files are refused without publishing an orphan source.
    malformed = await client.post(
        endpoint,
        headers=headers,
        files={"file": ("broken.docx", b"not a zip", "application/octet-stream")},
        data={"synthetic": "true"},
    )
    assert malformed.status_code == 422, malformed.text
    assert "cannot be read" in malformed.json()["error"]["message"]
    assert not (
        tmp_path
        / "recruitment"
        / prepared.organization_id
        / root_id
        / (hashlib.sha256(b"not a zip").hexdigest() + ".docx")
    ).exists()
    import subprocess

    def timeout_pdf(*args):
        raise subprocess.TimeoutExpired("private-parser-path", 20)

    with monkeypatch.context() as parser_patch:
        parser_patch.setattr(recruitment_mail, "extract_cv", timeout_pdf)
        bad_pdf = await client.post(
            endpoint,
            headers=headers,
            files={"file": ("broken.pdf", b"%PDF-fake", "application/pdf")},
            data={"synthetic": "true"},
        )
    assert bad_pdf.status_code == 422, bad_pdf.text
    assert "private-parser-path" not in bad_pdf.text
    assert not (
        tmp_path
        / "recruitment"
        / prepared.organization_id
        / root_id
        / (hashlib.sha256(b"%PDF-fake").hexdigest() + ".pdf")
    ).exists()
    foreign = await client.post(
        endpoint,
        headers=await _human_headers(other_tenant),
        files=files,
        data={"synthetic": "true"},
    )
    assert foreign.status_code == 404, foreign.text
    duplicate = await client.post(
        endpoint, headers=headers, files=files, data={"synthetic": "true"}
    )
    assert duplicate.json()["duplicate"] is True
    assert duplicate.json()["count"] == 1
    async with db.tenant_session(prepared.organization_id) as session:
        root = await session.get(Task, root_id)
        records = root.constraints["manual_cv_intake"]
        assert len(records) == 1
        assert records[0]["synthetic"] is True
        assert records[0]["untrusted"] is True
        assert root.status == "assigned"
        assert not await session.scalar(select(Approval.id).where(Approval.task_id == root_id))
    service = BusinessWorkflowService(db, prepared.organization_id)
    intake = next(stage for stage in HIRING if stage.key == "cv_intake")
    output = await service._mechanical(root_id, intake, "live", brief, {})
    assert output["protocol"] == "manual-upload"
    assert output["cvs"][0]["candidate_id"] == digest
    assert output["cvs"][0]["text"] == data.decode()
    assert output["cvs"][0]["source"] == "manual_cv"
    async with db.tenant_session(prepared.organization_id) as session:
        stage = await session.scalar(
            select(Task).where(
                Task.parent_task_id == root_id, Task.input["stage_key"].astext == "cv_intake"
            )
        )
        stage.status = "completed"
    frozen = await client.post(endpoint, headers=headers, files=files, data={"synthetic": "true"})
    assert frozen.status_code == 409, frozen.text


async def test_unconfigured_recruitment_mailbox_waits_for_manual_cv(prepared, db, monkeypatch):
    """Missing connector capability must not irreversibly fail an HR campaign."""
    from ai_orchestrator.config.settings import reset_settings_cache

    monkeypatch.setenv("AO_RECRUITMENT_MAIL_ORG", "not-this-tenant")
    reset_settings_cache()
    root_id = await create_workflow(
        prepared.session,
        prepared.organization_id,
        "mep_hiring",
        "live",
        {**hiring_fixture(), "synthetic": True},
    )
    await prepared.commit()
    async with db.tenant_session(prepared.organization_id) as session:
        stages = (await session.scalars(select(Task).where(Task.parent_task_id == root_id))).all()
        for stage in stages:
            if stage.input["stage_key"] in {
                "brief",
                "headcount_review",
                "jd",
                "jd_review",
                "rubric",
                "rubric_review",
            }:
                stage.status = "completed"  # Offline setup only.
    service = BusinessWorkflowService(db, prepared.organization_id)
    report = await service.run(root_id)
    assert report["status"] == "blocked", report
    stage = next(s for s in report["stages"] if s["key"] == "cv_intake")
    assert stage["status"] == "waiting_for_input"
    assert stage["output"]["reason"].startswith("Upload CVs")
    assert report["mail_intake"]["manual_upload_allowed"] is True
    assert report["evidence"]["real_model_calls"] == 0
    reset_settings_cache()


async def test_interview_evidence_api_requires_received_candidate_id_not_filename(
    client, prepared, db, monkeypatch
):
    from ai_orchestrator.application.workflow_drivers import WorkflowDrivers
    from tests.integration.test_console_management import _human_headers

    headers = await _human_headers(prepared)
    root_id = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", hiring_fixture()
    )
    await prepared.commit()
    first, second = "a" * 64, "b" * 64
    async with db.tenant_session(prepared.organization_id) as session:
        intake = await session.scalar(
            select(Task).where(
                Task.parent_task_id == root_id, Task.input["stage_key"].astext == "cv_intake"
            )
        )
        intake.status = "completed"  # Offline phase setup, not a real recruitment receipt.
        intake.output = {
            "cvs": [
                {"candidate_id": first, "filename": "same.pdf"},
                {"candidate_id": second, "filename": "same.pdf"},
            ]
        }
    continuations = []

    async def continuation(self, org, root, *args, **kwargs):
        continuations.append((org, root))
        return True

    monkeypatch.setattr(WorkflowDrivers, "submit", continuation)
    endpoint = f"/api/v1/workflows/{root_id}/evidence"
    record = {
        "source": "authorized interview record",
        "synthetic": False,
        "transcripts": [
            {"filename": "same.pdf", "result": "pass", "notes": "Actual recorded discussion."}
        ],
    }
    rejected = await client.post(
        endpoint, headers=headers, json={"stage_key": "interview_technical", "evidence": record}
    )
    assert rejected.status_code == 422, rejected.text
    assert continuations == []
    async with db.tenant_session(prepared.organization_id) as session:
        root = await session.get(Task, root_id)
        assert root.input["brief"]["interview_technical"]["synthetic"] is True
    record["transcripts"][0]["candidate_id"] = second
    accepted = await client.post(
        endpoint, headers=headers, json={"stage_key": "interview_technical", "evidence": record}
    )
    assert accepted.status_code == 200, accepted.text
    assert continuations == [(prepared.organization_id, root_id)]
    async with db.tenant_session(prepared.organization_id) as session:
        root = await session.get(Task, root_id)
        assert (
            root.input["brief"]["interview_technical"]["transcripts"][0]["candidate_id"] == second
        )


async def test_hr_role_intake_preserves_custom_rubric_and_rejects_invalid_before_task_creation(
    client, prepared, db
):
    from tests.integration.test_console_management import _human_headers

    headers = await _human_headers(prepared)
    brief = {
        "position": "Chuyên viên nhân sự",
        "boss_brief": (
            "Recruit a HR specialist for recruitment and employee relations; "
            "require source evidence."
        ),
        "salary_min": 15000000,
        "salary_max": 20000000,
        "start_date": "2026-11-01",
        "rubric_threshold": 80,
        "rubric_spec": [
            {"key": "criterion_0", "label": "Tuyển dụng", "max_points": 60},
            {"key": "criterion_1", "label": "Quan hệ lao động", "max_points": 40},
        ],
    }
    for changes in (
        {"rubric_spec": None},
        {"rubric_spec": []},
        {"rubric_threshold": True},
        {"rubric_spec": [{"key": "bad", "max_points": 99}]},
    ):
        response = await client.post(
            "/api/v1/workflows/hiring", json={**brief, **changes}, headers=headers
        )
        assert response.status_code == 422, response.text
    response = await client.post("/api/v1/workflows/hiring", json=brief, headers=headers)
    assert response.status_code == 201, response.text
    async with db.tenant_session(prepared.organization_id) as session:
        root = await session.get(Task, response.json()["id"])
        assert root.input["brief"]["rubric_spec"] == brief["rubric_spec"]
        assert root.input["brief"]["rubric_threshold"] == 80
        assert "Chuyên viên nhân sự" in root.title
        assert "MEP" not in root.title
        assert root.status == "assigned"


async def test_workflow_export_preserves_full_draft_and_cannot_cross_tenants(
    client, prepared, db, other_tenant
):
    from tests.integration.api_client import auth_headers
    from tests.integration.test_console_management import _human_headers

    headers = await _human_headers(prepared)
    root = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", hiring_fixture()
    )
    await prepared.commit()
    service = BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=HiringFixtureRuntime
    )
    report = await service.run(root)
    headcount = next(stage for stage in report["stages"] if stage["key"] == "headcount_review")
    await _approve_gate(
        db, prepared.organization_id, headcount["id"], "Synthetic review of headcount only"
    )
    report = await service.run(root)
    assert report["status"] == "blocked"
    assert (
        next(stage for stage in report["stages"] if stage["key"] == "jd_review")["status"]
        == "waiting_for_approval"
    )
    # Preserve a long stored artifact without regeneration, pagination or truncation.
    long_text = "Source-grounded draft: " + ("Phối hợp nhân sự và kiểm tra nguồn. " * 400)
    async with db.tenant_session(prepared.organization_id) as session:
        jd = await session.scalar(
            select(Task).where(
                Task.organization_id == prepared.organization_id,
                Task.parent_task_id == root,
                Task.input["stage_key"].astext == "jd",
            )
        )
        jd.output = {**jd.output, "requirements": [long_text]}
        await session.commit()
    response = await client.get(
        "/api/v1/workflows/" + root + "/artifacts/download", headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert "attachment" in response.headers["content-disposition"]
    assert "text/markdown" in response.headers["content-type"]
    assert long_text in response.text
    assert "State: blocked" in response.text
    assert "Status: waiting_for_approval" in response.text
    assert "Human approval recorded: false" in response.text
    assert "Human approval recorded: true" in response.text
    assert "Approval actor ID: " in response.text
    assert "does not establish that a named person independently reviewed" in response.text
    assert "development no-auth actors" in response.text
    assert "synthetic: true" in response.text
    assert "không phải offer đã gửi" in response.text
    assert "ONX-BO-HR-SOP-004" in response.text
    forbidden = await client.get(
        "/api/v1/workflows/" + root + "/artifacts/download",
        headers=auth_headers(other_tenant.organization_id),
    )
    assert forbidden.status_code == 404, forbidden.text


async def test_hiring_retry_resets_bound_human_evidence_and_reuses_only_unchanged_inputs(
    client, prepared, db, tmp_path, monkeypatch
):
    from ai_orchestrator.application import business_workflow, hiring_intake
    from ai_orchestrator.application.hiring_intake import receive_cv
    from tests.integration.test_console_management import _human_headers

    monkeypatch.setattr(business_workflow, "DEV_DATA_DIR", tmp_path)
    monkeypatch.setattr(hiring_intake, "DEV_DATA_DIR", tmp_path)
    headers = await _human_headers(prepared)

    class FailOnboarding(HiringFixtureRuntime):
        async def execute(self, task, context, **kwargs):
            if self.stage.key == "onboarding_plan":
                raise ValueError("Deliberate failure after reviewed offer")
            return await super().execute(task, context, **kwargs)

    brief = hiring_fixture()
    root = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", brief
    )
    await prepared.commit()
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FailOnboarding)
    report = await service.run(root)
    for _ in range(30):
        if report["status"] == "failed":
            break
        active = next(s for s in report["stages"] if s["status"] != "completed")
        if active["status"] == "waiting_for_approval":
            await _approve_gate(
                db, prepared.organization_id, active["id"], "Synthetic retry regression"
            )
        elif active["key"] == "cv_intake":
            async with db.tenant_session(prepared.organization_id) as session:
                human = await session.scalar(
                    select(User).where(
                        User.organization_id == prepared.organization_id,
                        User.is_privileged.is_(True),
                    )
                )
                actor = Actor(id=human.id, kind=ActorType.HUMAN, is_privileged_human=True)
                for cv in brief["test_cvs"]:
                    await receive_cv(
                        session,
                        prepared.organization_id,
                        root,
                        filename=cv["filename"],
                        content=cv["text"].encode(),
                        synthetic=True,
                        actor=actor,
                    )
                await session.commit()
        else:
            raise AssertionError(active)
        offer = next(s for s in report["stages"] if s["key"] == "offer")
        if offer["status"] == "completed":
            async with db.tenant_session(prepared.organization_id) as session:
                source = await session.get(Task, root)
                acceptance = {
                    **source.input["brief"]["offer_acceptance"],
                    "offer_hash": offer["artifact_hash"],
                }
                source.input = {
                    **source.input,
                    "brief": {**source.input["brief"], "offer_acceptance": acceptance},
                }
                await session.commit()
        report = await service.run(root)
    assert report["status"] == "failed", report
    assert (
        next(s for s in report["stages"] if s["key"] == "offer_acceptance")["status"] == "completed"
    )
    response = await client.post(f"/api/v1/workflows/{root}/retry", headers=headers)
    assert response.status_code == 201, response.text
    retry_id = response.json()["id"]
    evidence_keys = {
        "interview_technical",
        "interview_hr",
        "offer_acceptance",
        "onboarding_evidence",
    }
    async with db.tenant_session(prepared.organization_id) as session:
        source = await session.get(Task, root)
        retry = await session.get(Task, retry_id)
        assert "offer_acceptance" in source.input["brief"]
        assert not evidence_keys & retry.input["brief"].keys()
    fresh_service = BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=HiringFixtureRuntime
    )
    fresh = await fresh_service.run(retry_id)
    for key in ("headcount_review", "jd_review", "rubric_review"):
        gate = next(s for s in fresh["stages"] if s["key"] == key)
        assert gate["status"] == "waiting_for_approval"
        await _approve_gate(
            db, prepared.organization_id, gate["id"], "Fresh synthetic review; never inherited"
        )
        fresh = await fresh_service.run(retry_id)
    assert {s["key"] for s in fresh["stages"] if s["reused_from"]} == {"jd", "rubric"}
    assert (
        next(s for s in fresh["stages"] if s["key"] == "cv_intake")["status"] == "waiting_for_input"
    )
    assert all(s["output"] == {} for s in fresh["stages"] if s["key"] in evidence_keys)
    # Re-upload the original CV documents, then prove each interview and the
    # acceptance pause again rather than replaying old bound evidence.
    async with db.tenant_session(prepared.organization_id) as session:
        for cv in brief["test_cvs"]:
            await receive_cv(
                session,
                prepared.organization_id,
                retry_id,
                filename=cv["filename"],
                content=cv["text"].encode(),
                synthetic=True,
                actor=actor,
            )
        await session.commit()
    fresh = await fresh_service.run(retry_id)
    requested = []
    for _ in range(15):
        active = next(s for s in fresh["stages"] if s["status"] != "completed")
        if active["status"] == "waiting_for_approval":
            await _approve_gate(
                db, prepared.organization_id, active["id"], "Fresh review of retry artifacts"
            )
        elif active["key"] in {"interview_technical", "interview_hr", "offer_acceptance"}:
            assert active["status"] == "waiting_for_input"
            requested.append(active["key"])
            if active["key"] == "offer_acceptance":
                break
            async with db.tenant_session(prepared.organization_id) as session:
                task = await session.get(Task, retry_id)
                task.input = {
                    **task.input,
                    "brief": {
                        **task.input["brief"],
                        active["key"]: copy.deepcopy(brief[active["key"]]),
                    },
                }
                await session.commit()
        else:
            raise AssertionError(active)
        fresh = await fresh_service.run(retry_id)
    assert requested == ["interview_technical", "interview_hr", "offer_acceptance"]
    old_gate_ids = {s["id"] for s in report["stages"] if s["key"].endswith("review")}
    new_gate_ids = {s["id"] for s in fresh["stages"] if s["key"].endswith("review")}
    assert len(old_gate_ids) == len(new_gate_ids) == 7
    assert old_gate_ids.isdisjoint(new_gate_ids)
    async with db.tenant_session(prepared.organization_id) as session:
        changed = {**brief, "salary_max": brief["salary_max"] + 1}
        changed_id = await create_workflow(
            session, prepared.organization_id, "mep_hiring", "live", changed, reuse_source=root
        )
    changed_report = await fresh_service.run(changed_id)
    gate = next(s for s in changed_report["stages"] if s["key"] == "headcount_review")
    await _approve_gate(db, prepared.organization_id, gate["id"], "Changed business brief")
    changed_report = await fresh_service.run(changed_id)
    assert changed_report["status"] == "failed"
    assert "identical brief" in changed_report["error"]


async def test_simulation_retry_preserves_explicitly_synthetic_fixture_evidence(prepared):
    brief = hiring_fixture()
    original = copy.deepcopy(brief)
    source = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "simulation", brief
    )
    retry_id = await create_workflow(
        prepared.session,
        prepared.organization_id,
        "mep_hiring",
        "simulation",
        brief,
        reuse_source=source,
    )
    retry = await prepared.session.get(Task, retry_id)
    assert retry.input["brief"] == original
    assert retry.input["mode"] == "simulation"
    assert retry.input["brief"]["synthetic"] is True
    assert brief == original


async def test_completed_procurement_retry_revalidates_reuse_and_requires_fresh_gates_and_delivery(
    prepared, db, client
):
    from tests.integration.test_console_management import _human_headers

    brief = procurement_fixture()
    root = await new_run(prepared, "live", brief)
    service = BusinessWorkflowService(db, prepared.organization_id, runtime_factory=FixtureRuntime)
    original = await service.run(root)
    for key in ("material_review", "award_review"):
        gate = next(s for s in original["stages"] if s["key"] == key)
        await _approve_gate(db, prepared.organization_id, gate["id"], "Original synthetic review")
        original = await service.run(root)
    assert original["status"] == "completed"
    old_gate_ids = {
        s["id"] for s in original["stages"] if s["key"] in {"material_review", "award_review"}
    }
    old_negotiation = next(s for s in original["stages"] if s["key"] == "negotiation")
    async with db.tenant_session(prepared.organization_id) as session:
        task = await session.get(Task, old_negotiation["id"])
        task.output = {
            "negotiation_record": ["NCC A is the only eligible supplier for PIPE and PUMP"],
            "commercial_conditions": ["No evidence of supplier agreement"],
            "risks": [],
        }
    headers = await _human_headers(prepared)
    response = await client.post(f"/api/v1/workflows/{root}/retry", json={}, headers=headers)
    assert response.status_code == 201, response.text
    retry_id = response.json()["id"]
    repeated = await client.post(f"/api/v1/workflows/{root}/retry", json={}, headers=headers)
    assert repeated.json()["id"] == retry_id
    assert repeated.json()["already_active"] is True
    async with db.tenant_session(prepared.organization_id) as session:
        retry_root = await session.get(Task, retry_id)
        assert "delivery" not in retry_root.input["brief"]
        source_root = await session.get(Task, root)
        assert source_root.input["brief"]["delivery"] == brief["delivery"]
        assert source_root.status == "completed"
    retry_report = await service.run(retry_id)
    for key in ("material_review", "award_review"):
        gate = next(s for s in retry_report["stages"] if s["key"] == key)
        assert gate["id"] not in old_gate_ids
        assert gate["status"] == "waiting_for_approval"
        await _approve_gate(db, prepared.organization_id, gate["id"], "Fresh synthetic review")
        retry_report = await service.run(retry_id)
    assert retry_report["status"] == "blocked"
    assert (
        next(s for s in retry_report["stages"] if s["key"] == "delivery")["status"]
        == "waiting_for_input"
    )
    model_stages = [
        s
        for s in retry_report["stages"]
        if s["key"] in {"plan", "rfq", "qualification", "quality", "comparison", "negotiation"}
    ]
    assert all(s["reused_from"] for s in model_stages if s["key"] != "negotiation")
    negotiation = next(s for s in model_stages if s["key"] == "negotiation")
    assert negotiation["reused_from"] is None
    assert len(negotiation["output"]["material_options"][0]["eligible_supplier_ids"]) == 2
    assert retry_report["evidence"]["fake_model_calls"] == 1
    assert retry_report["evidence"]["real_model_calls"] == 0


async def test_procurement_structured_revision_renews_gates_and_preserves_lineage(prepared):
    from ai_orchestrator.application.business_workflow import payload_hash
    from ai_orchestrator.application.workflow_revisions import WorkflowRevisions
    from ai_orchestrator.domain.procurement_intake import ProcurementIntake
    from tests.integration.test_console_management import _human_headers

    await _human_headers(prepared)
    users = list(
        (
            await prepared.session.scalars(
                select(User).where(
                    User.organization_id == prepared.organization_id, User.is_privileged.is_(True)
                )
            )
        ).all()
    )
    proposer = next(user for user in users if user.email == "console-review@example.test")
    checker = next(user for user in users if user.id != proposer.id)
    actor = Actor(id=proposer.id, kind=ActorType.HUMAN, is_privileged_human=True)
    reviewer = Actor(id=checker.id, kind=ActorType.HUMAN, is_privileged_human=True)
    brief = procurement_fixture()
    root_id = await create_workflow(
        prepared.session, prepared.organization_id, "procurement", "live", brief
    )
    source = await prepared.session.get(Task, root_id)
    source.input = {
        **source.input,
        "physical_call_campaign": "revision-existing",
        "physical_campaign_call_cap": 3,
        "physical_call_cap": 2,
    }
    edited = ProcurementIntake.model_validate(
        {key: value for key, value in brief.items() if key in ProcurementIntake.model_fields}
    )
    edited.material_review_owner = "New synthetic material reviewer"
    before = copy.deepcopy(source.input)
    service = WorkflowRevisions(prepared.session, prepared.organization_id)
    proposal = await service.propose(
        root_id,
        edited,
        payload_hash(brief),
        "Change material review owner for the revised package",
        actor,
    )
    assert proposal["snapshot"]["workflow_kind"] == "procurement"
    assert proposal["snapshot"]["affected_stages"]
    assert "delivery" not in proposal["snapshot"]["brief"]
    with pytest.raises(PreconditionError, match="human must approve"):
        await service.apply(proposal["approval_id"], actor)
    await ApprovalService(prepared.session, prepared.organization_id).decide(
        proposal["approval_id"], approve=True, approver=reviewer
    )
    result = await service.apply(proposal["approval_id"], actor)
    assert await service.apply(proposal["approval_id"], actor) == result
    replacement = await prepared.session.get(Task, result["id"])
    assert source.input == before
    assert replacement.input["business_workflow"] == "procurement"
    assert replacement.input["mode"] == "live"
    assert replacement.input["brief"]["material_review_owner"] == edited.material_review_owner
    assert "delivery" not in replacement.input["brief"]
    assert replacement.input["revision_of"] == source.id
    assert replacement.input["revision_source_hash"] == payload_hash(brief)
    assert replacement.input["physical_call_campaign"] == "revision-existing"
    assert replacement.input["physical_campaign_call_cap"] == 3
    assert replacement.input["physical_call_cap"] == 2
    assert replacement.status == "assigned" and result["started"] is False
    assert not list(
        (
            await prepared.session.scalars(
                select(Approval).where(
                    Approval.organization_id == prepared.organization_id,
                    Approval.task_id == replacement.id,
                )
            )
        ).all()
    )


async def test_procurement_revision_api_rejects_hiring_brief(client, prepared):
    from ai_orchestrator.application.business_workflow import payload_hash
    from tests.integration.test_console_management import _human_headers

    headers = await _human_headers(prepared)
    brief = procurement_fixture()
    root = await create_workflow(
        prepared.session, prepared.organization_id, "procurement", "simulation", brief
    )
    await prepared.commit()
    hiring = hiring_fixture()
    response = await client.post(
        f"/api/v1/workflows/{root}/revisions",
        headers=headers,
        json={
            "brief": {
                key: hiring[key]
                for key in ("position", "boss_brief", "salary_min", "salary_max", "start_date")
            },
            "expected_hash": payload_hash(brief),
            "reason": "Wrong workflow kind must be rejected",
        },
    )
    assert response.status_code == 422, response.text


async def test_procurement_revision_api_validates_source_hash_and_returns_review(client, prepared):
    from ai_orchestrator.application.business_workflow import payload_hash
    from ai_orchestrator.domain.procurement_intake import ProcurementIntake
    from tests.integration.test_console_management import _human_headers

    headers = await _human_headers(prepared)
    brief = procurement_fixture()
    root = await create_workflow(
        prepared.session, prepared.organization_id, "procurement", "simulation", brief
    )
    await prepared.commit()
    detail = await client.get(f"/api/v1/workflows/{root}", headers=headers)
    assert detail.status_code == 200, detail.text
    source = detail.json()
    assert len(source["brief"]["boq"]) == 3
    assert len(source["brief"]["suppliers"]) == 3
    assert "delivery" not in source["brief"]
    assert source["brief_hash"] == payload_hash(brief)
    ProcurementIntake.model_validate(source["brief"])
    changed = {key: value for key, value in brief.items() if key in ProcurementIntake.model_fields}
    changed["material_review_owner"] = "Replacement synthetic procurement reviewer"
    body = {
        "brief": changed,
        "expected_hash": "a" * 64,
        "reason": "New procurement reviewer requested by the project team",
    }
    stale = await client.post(f"/api/v1/workflows/{root}/revisions", headers=headers, json=body)
    assert stale.status_code == 409, stale.text
    body["expected_hash"] = payload_hash(brief)
    response = await client.post(f"/api/v1/workflows/{root}/revisions", headers=headers, json=body)
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["snapshot"]["workflow_kind"] == "procurement"
    assert result["snapshot"]["brief"]["material_review_owner"] == changed["material_review_owner"]
    assert result["snapshot"]["source_root"] == root
    assert result["approval_id"]


async def test_scoring_reuse_refreshes_legacy_notes_from_same_verified_sources_without_model(
    prepared, db
):
    from ai_orchestrator.application.business_workflow import (
        _model_brief,
        payload_hash,
        validate_artifact,
    )
    from ai_orchestrator.domain.business_workflow import WORKFLOWS
    from ai_orchestrator.persistence.models import ModelUsage

    text = "Missing documents were tracked in a spreadsheet and escalated."
    ident = "b" * 64
    spec = [{"key": "records", "max_points": 100}]
    brief = {
        **hiring_fixture(),
        "position": "HR specialist",
        "rubric_spec": spec,
        "rubric_threshold": 70,
    }
    prior = {}
    for stage in WORKFLOWS["mep_hiring"]:
        if stage.key == "scoring":
            break
        if not stage.simulation_only:
            prior[stage.key] = {}
    prior["rubric"] = {"criteria": spec, "threshold": 70}
    prior["cv_intake"] = {"cvs": [{"candidate_id": ident, "text": text}]}
    old = {
        "candidates": [
            {
                "candidate_id": ident,
                "criteria": [
                    {
                        "key": "records",
                        "level": "good",
                        "evidence_quote": text,
                        "reason": "CV records tracking and escalation.",
                    }
                ],
                "strengths": ["Zero policy exceptions across every HR activity."],
                "gaps": ["No evidence of escalation exists."],
                "interview_questions": ["Giải thích quy trình đối chiếu hồ sơ."],
            }
        ]
    }
    validate_artifact("scoring", old, brief, prior)
    old = copy.deepcopy(old)
    source = await create_workflow(
        prepared.session, prepared.organization_id, "mep_hiring", "live", brief
    )
    fresh = await create_workflow(
        prepared.session,
        prepared.organization_id,
        "mep_hiring",
        "live",
        brief,
        reuse_source=source,
    )
    tasks = list(
        (
            await prepared.session.scalars(
                select(Task).where(Task.parent_task_id.in_([source, fresh]))
            )
        ).all()
    )
    source_score = next(
        task
        for task in tasks
        if task.parent_task_id == source and task.input["stage_key"] == "scoring"
    )
    source_score_id = source_score.id
    source_score.status = "completed"
    source_score.output = copy.deepcopy(old)
    source_score.input = {
        **source_score.input,
        "brief": _model_brief(brief),
        "prior": copy.deepcopy(prior),
    }
    for task in tasks:
        key = task.input["stage_key"]
        if task.parent_task_id == fresh and key in prior:
            task.status = "completed"
            task.output = copy.deepcopy(prior[key])
    await prepared.commit()

    def forbid_model(stage, validator):
        raise AssertionError("Validated scoring reuse must not generate a model request")

    report = await BusinessWorkflowService(
        db, prepared.organization_id, runtime_factory=forbid_model
    ).run(fresh)
    scoring = next(stage for stage in report["stages"] if stage["key"] == "scoring")
    assert scoring["status"] == "completed", report
    assert scoring["reused_from"] == source_score_id
    updated = scoring["output"]["candidates"][0]
    original = old["candidates"][0]
    for key in (
        "candidate_id",
        "source_sha256",
        "score",
        "recommendation",
        "interview_questions",
    ):
        assert updated[key] == original[key]
    for refreshed, previous in zip(updated["criteria"], original["criteria"], strict=True):
        assert {key: value for key, value in refreshed.items() if key != "reason"} == {
            key: value for key, value in previous.items() if key != "reason"
        }
        assert refreshed["reason"] != previous["reason"]
        assert text in refreshed["reason"]
        assert "rubric" in refreshed["reason"]
    assert updated["strengths"] != original["strengths"]
    assert text in " ".join(updated["strengths"])
    assert updated["gaps"] != original["gaps"]
    assert "chưa được xác minh độc lập" in " ".join(updated["gaps"])
    async with db.tenant_session(prepared.organization_id) as session:
        persisted_old = await session.get(Task, source_score_id)
        assert persisted_old.output == old
        persisted_new = await session.get(Task, scoring["id"])
        assert persisted_new.constraints["scoring_summary_policy"] == (
            "source_composed_reasons_and_notes_v2"
        )
        audit = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.task_id == scoring["id"], AuditLog.action == "workflow.artifact.reused"
                )
            )
        ).one()
        assert (
            audit.context["scoring_summary_policy"]
            == persisted_new.constraints["scoring_summary_policy"]
        )
        assert audit.context["artifact_hash"] == payload_hash(scoring["output"])
        assert not list(
            (
                await session.scalars(select(ModelUsage).where(ModelUsage.task_id == scoring["id"]))
            ).all()
        )
