"""Source fidelity of the actual procurement artifact acceptance path."""

import copy

import pytest

from ai_orchestrator.application.business_workflow import validate_artifact
from ai_orchestrator.application.workflow_fixtures import procurement_fixture
from ai_orchestrator.domain.procurement_intake import ProcurementIntake


def _comparison():
    brief = procurement_fixture()
    prior = {
        "qualification": {
            "suppliers": [
                {
                    "supplier_id": s["supplier_id"],
                    "classification": "green" if s["legal_valid"] else "red",
                }
                for s in brief["suppliers"]
            ]
        },
        "quality": {
            "assessments": [
                {
                    "supplier_id": s["supplier_id"],
                    "material_id": q["material_id"],
                    "accepted": q["spec_compliant"],
                }
                for s in brief["suppliers"]
                for q in s["quotes"]
            ]
        },
    }
    output = {
        "comparison": [
            {
                "supplier_id": s["supplier_id"],
                "material_id": q["material_id"],
                "total_price": q["quantity"] * q["unit_price"],
                "delivery_days": q["delivery_days"],
                "warranty_months": q["warranty_months"],
                "eligible": s["legal_valid"] and q["spec_compliant"],
                "reason": "Supplied quotation and QA record",
            }
            for s in brief["suppliers"]
            for q in s["quotes"]
        ],
        "recommended_awards": [
            {
                "supplier_id": brief["suppliers"][0]["supplier_id"],
                **{k: q[k] for k in ("material_id", "quantity", "unit_price")},
            }
            for q in brief["suppliers"][0]["quotes"]
        ],
    }
    return brief, prior, output


def test_synthetic_fixture_can_use_actual_intake_contract():
    fixture = procurement_fixture()
    fixture.pop("delivery")
    intake = ProcurementIntake.model_validate(fixture)
    assert intake.synthetic is True
    assert len(intake.boq) == 3
    assert len(intake.suppliers) == 3


def test_comparison_accepts_source_evidence_and_recomputes_total():
    brief, prior, output = _comparison()
    validate_artifact("comparison", output, brief, prior)
    assert output["total_vnd"] == 78000000


@pytest.mark.parametrize(
    "field,value",
    [
        ("total_price", 1),
        ("delivery_days", 0),
        ("warranty_months", 999),
        ("eligible", False),
    ],
)
def test_comparison_refuses_fabricated_commercial_evidence(field, value):
    brief, prior, output = _comparison()
    output["comparison"][0][field] = value
    with pytest.raises(ValueError, match="reviewed source evidence"):
        validate_artifact("comparison", output, brief, prior)


def test_comparison_cannot_omit_red_supplier_or_duplicate_pair():
    brief, prior, output = _comparison()
    output["comparison"][-1] = copy.deepcopy(output["comparison"][0])
    with pytest.raises(ValueError, match="every supplier/material pair"):
        validate_artifact("comparison", output, brief, prior)


def test_rfq_register_refuses_missing_or_invented_quotations():
    brief = procurement_fixture()
    output = {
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
    validate_artifact("rfq", output, brief, {})
    forged = copy.deepcopy(output)
    forged["quote_register"][0]["unit_price"] = 1
    with pytest.raises(ValueError, match="supplied quotations"):
        validate_artifact("rfq", forged, brief, {})
    output["quote_register"].pop()
    with pytest.raises(ValueError, match="every supplier/material pair"):
        validate_artifact("rfq", output, brief, {})


@pytest.mark.parametrize(
    "field,value", [("technical_spec", "Unverified substitute"), ("long_lead", False)]
)
def test_material_plan_cannot_silently_change_critical_requirement(field, value):
    brief = procurement_fixture()
    plan = [
        {k: m[k] for k in ("material_id", "quantity", "technical_spec", "long_lead")}
        for m in brief["boq"]
    ]
    plan[-1][field] = value
    with pytest.raises(ValueError, match="must equal the BOQ"):
        validate_artifact("plan", {"material_plan": plan}, brief, {})


async def test_typed_example_endpoint_is_read_only_and_requires_admin():
    from unittest.mock import Mock

    from fastapi import FastAPI, HTTPException
    from httpx import ASGITransport, AsyncClient

    from ai_orchestrator.api.business_workflows import router
    from ai_orchestrator.api.deps import get_context

    app = FastAPI()
    app.include_router(router)
    context = Mock()
    app.dependency_overrides[get_context] = lambda: context
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.get("/workflows/examples/intake?kind=procurement")
        assert result.status_code == 200
        body = result.json()
        assert body["synthetic"] is True
        assert "delivery" not in body["intake"]
        ProcurementIntake.model_validate(body["intake"])
        context.require_admin.assert_called_once()
        assert context.session.mock_calls == []
        context.require_admin.side_effect = HTTPException(status_code=403)
        assert (await client.get("/workflows/examples/intake?kind=procurement")).status_code == 403


def _negotiation():
    from ai_orchestrator.domain.procurement_negotiation import negotiation_facts

    brief, prior, comparison = _comparison()
    prior["comparison"] = comparison
    output = {
        "material_options": negotiation_facts(brief, prior),
        "proposed_actions": [
            {
                "material_id": "PIPE-01",
                "supplier_id": "NCC-TEST-B",
                "topic": "request_payment_terms",
                "status": "proposed_not_agreed",
            }
        ],
        "unresolved_terms": ["vat", "freight", "payment_terms", "incoterms"],
        "risks": [{"material_id": "PUMP-01", "kind": "long_lead"}],
    }
    return brief, prior, output


def test_negotiation_keeps_all_eligible_alternatives_distinct_from_award():
    from ai_orchestrator.application.workflow_schemas import artifact_schema, validate_shape

    brief, prior, output = _negotiation()
    validate_shape(output, artifact_schema("negotiation"))
    validate_artifact("negotiation", output, brief, prior)
    for material in output["material_options"]:
        assert material["eligible_supplier_ids"] == ["NCC-TEST-A", "NCC-TEST-B"]
        assert material["selected_supplier_id"] == "NCC-TEST-A"


@pytest.mark.parametrize(
    "problem",
    [
        "selected_is_exclusive",
        "false_single_source_risk",
        "invented_price",
        "invented_delivery",
        "invented_warranty",
        "supplier_agreed",
        "invented_terms",
        "red_supplier_proposal",
        "unknown_risk",
        "legacy_exclusivity_prose",
    ],
)
def test_negotiation_rejects_source_inconsistent_exclusivity_and_terms(problem):
    from ai_orchestrator.application.workflow_schemas import artifact_schema, validate_shape

    brief, prior, output = _negotiation()
    if problem == "selected_is_exclusive":
        output["material_options"][0]["eligible_supplier_ids"] = ["NCC-TEST-A"]
    elif problem == "false_single_source_risk":
        output["risks"].append({"material_id": "PIPE-01", "kind": "single_eligible_supplier"})
    elif problem == "invented_price":
        output["material_options"][0]["quoted_unit_price"] = 1
    elif problem == "invented_delivery":
        output["material_options"][0]["delivery_days"] = 0
    elif problem == "invented_warranty":
        output["material_options"][0]["warranty_months"] = 100
    elif problem == "supplier_agreed":
        output["proposed_actions"][0]["status"] = "agreed"
    elif problem == "invented_terms":
        output["unresolved_terms"].remove("payment_terms")
    elif problem == "red_supplier_proposal":
        output["proposed_actions"][0]["supplier_id"] = "NCC-TEST-C"
    elif problem == "unknown_risk":
        output["risks"][0]["kind"] = "Only A can supply this material"
    else:
        output = {
            "negotiation_record": ["NCC A is the only eligible supplier"],
            "commercial_conditions": ["Payment agreed net 30"],
            "risks": [],
        }
    with pytest.raises(ValueError):
        validate_shape(output, artifact_schema("negotiation"))
        validate_artifact("negotiation", output, brief, prior)
