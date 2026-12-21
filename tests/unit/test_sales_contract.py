"""Structural Sales contract: the audit gaps are rejected by code, not by prose.

The fixtures below are deliberately different from the ones used while writing
the validator: different field names, two sources, a Go recommendation and a
risk whose basis is a source field rather than a quotation. A contract that only
passes one memorised fixture is the gap this file exists to catch.
"""

from __future__ import annotations

import copy

import pytest

from ai_orchestrator.application.source_exports import missing_export_sections
from ai_orchestrator.domain.source_report import (
    GROUNDING_LABELS,
    SALES_DELIVERABLE_KEYS,
    SalesRequirements,
    report_schema,
    validate_report,
    validate_revision_lineage,
)

pytestmark = pytest.mark.unit

SALES_KEYS = SALES_DELIVERABLE_KEYS
DELIVERY = "The client requires delivery by 30 November."
RETENTION = "Retention is 5 percent for twelve months."


def sources():
    return [
        {
            "id": "src_charter",
            "filename": "charter.txt",
            "segments": [
                {"locator": "charter.txt#lines:1-1", "text": DELIVERY},
                {"locator": "charter.txt#lines:2-2", "text": RETENTION},
            ],
            "tables": [],
            "warnings": [],
        },
        {
            "id": "src_note",
            "filename": "note.txt",
            "segments": [
                {
                    "locator": "note.txt#lines:1-1",
                    "text": "The client has not confirmed the maintenance budget.",
                }
            ],
            "tables": [],
            "warnings": [],
        },
    ]


def findings():
    return [
        {
            "text": "Delivery date is a contractual requirement.",
            "source_id": "src_charter",
            "locator": "charter.txt#lines:1-1",
            "quote": DELIVERY,
        },
        {
            "text": "The maintenance budget is unconfirmed.",
            "source_id": "src_note",
            "locator": "note.txt#lines:1-1",
            "quote": "The client has not confirmed the maintenance budget.",
        },
    ]


def sales_requirements():
    """Confirmed operator input; the model output is never its own authority."""
    return {
        "required_crm_fields": [
            "client_delivery_date",
            "maintenance_budget",
            "trial_margin",
        ],
        "screening_criteria": [
            "delivery date in writing",
            "budget confirmed",
            "trial margin floor",
        ],
        "crm_field_scopes": {
            "client_delivery_date": "official_sop",
            "maintenance_budget": "official_sop",
            "trial_margin": "operator_test",
        },
        "screening_scopes": {
            "delivery date in writing": "official_sop",
            "budget confirmed": "official_sop",
            "trial margin floor": "operator_test",
        },
        "rubric": [
            {"criterion": "delivery commitment", "max_points": 40},
            {"criterion": "budget confirmation", "max_points": 20},
            {"criterion": "trial margin", "max_points": 40},
        ],
        "threshold": 70,
        "threshold_scope": "operator_test",
        "official_rules": ["A written delivery date is required before submission"],
        "operator_rules": ["The trial margin floor applies only to this campaign"],
        "confirmed_by": "Sales Director",
    }


def sales_report():
    return {
        "summary": "The opportunity is recommendable only with a written delivery commitment.",
        "findings": findings(),
        "limitations": ["Synthetic trial sources; no customer contact was made."],
        "deliverables": {
            "opportunity_record": "Qualification record with source-prescribed fields.",
            "exclusion_screen": "Screen applied, one criterion remains unverified.",
            "score": "60/100",
            "go_no_go": "Recommendation awaits the Sales Director.",
            "reason": "Delivery commitment and budget confirmation are still open.",
        },
        "grounding": [
            {
                "deliverable": "opportunity_record",
                "source_id": "src_charter",
                "claim": "The delivery date is stated in the charter.",
                "basis": "confirmed_fact",
            },
            {
                "deliverable": "exclusion_screen",
                "source_id": "src_note",
                "claim": "Budget confirmation is absent.",
                "basis": "missing",
            },
            {
                "deliverable": "score",
                "source_id": "src_charter",
                "claim": "The score is a calculation over the trial weights.",
                "basis": "inferred",
            },
            {
                "deliverable": "go_no_go",
                "source_id": "src_charter",
                "claim": "The recommendation is proposed for a person to approve.",
                "basis": "proposed",
            },
            {
                "deliverable": "reason",
                "source_id": "src_note",
                "claim": "The missing budget is why the recommendation is conditional.",
                "basis": "confirmed_fact",
            },
        ],
        "crm_fields": [
            {
                "field": "client_delivery_date",
                "value": "30 November",
                "grounding": "confirmed_fact",
                "rule_scope": "official_sop",
                "source_id": "src_charter",
            },
            {
                "field": "maintenance_budget",
                "value": "not confirmed",
                "grounding": "missing",
                "rule_scope": "official_sop",
                "source_id": None,
            },
            {
                "field": "trial_margin",
                "value": "operator target only",
                "grounding": "inferred",
                "rule_scope": "operator_test",
                "source_id": "src_charter",
            },
        ],
        "screening": [
            {
                "criterion": "delivery date in writing",
                "status": "pass",
                "grounding": "confirmed_fact",
                "rule_scope": "official_sop",
                "source_id": "src_charter",
            },
            {
                "criterion": "budget confirmed",
                "status": "unverified",
                "grounding": "missing",
                "rule_scope": "official_sop",
                "source_id": None,
            },
            {
                "criterion": "trial margin floor",
                "status": "not_applicable",
                "grounding": "inferred",
                "rule_scope": "operator_test",
                "source_id": "src_charter",
            },
        ],
        "rules": [
            {
                "rule": "A written delivery date is required before submission",
                "rule_scope": "official_sop",
                "source_id": "src_charter",
            },
            {
                "rule": "The trial margin floor applies only to this campaign",
                "rule_scope": "operator_test",
                "source_id": "src_charter",
            },
        ],
        "score_analysis": {
            "value": 60,
            "maximum": 100,
            "threshold": 70,
            "threshold_scope": "operator_test",
            "grounding": "inferred",
            "calculation": "40 + 20 + 0 = 60",
            "components": [
                {"criterion": "delivery commitment", "weight": 40, "value": 40},
                {"criterion": "budget confirmation", "weight": 20, "value": 20},
                {"criterion": "trial margin", "weight": 40, "value": 0},
            ],
            "verification": "verified",
        },
        "risks": [
            {
                "risk": "Delivery slips and the offer misses the client window",
                "basis": DELIVERY,
                "conditional_impact": (
                    "If delivery moves past 30 November, the submission is invalid."
                ),
                "confirming_owner": "Sales Director",
                "next_action": "Obtain a signed delivery schedule from the client.",
            },
            {
                # A source field is a legitimate basis, not only a quotation.
                "risk": "Retention held longer than planned",
                "basis": "client_delivery_date",
                "conditional_impact": "If retention exceeds twelve months, cash flow tightens.",
                "confirming_owner": "Finance Manager",
                "next_action": "Confirm retention terms with Finance before pricing.",
            },
        ],
        "decision": {
            "recommendation": "Go",
            "reason": "Delivery is written and the score is close to the trial threshold.",
            "awaiting_authority": True,
        },
    }


def validate(report, *, sop_code="ONX-FO-BD-SOP-001", requirements=True):
    validate_report(
        report,
        sources(),
        None,
        SALES_KEYS,
        sop_code,
        sales_requirements=sales_requirements() if requirements else None,
    )


def test_variant_sales_report_is_accepted():
    validate(sales_report())


def test_sales_schema_carries_structural_fields_and_shared_sops_do_not():
    schema = report_schema(False, SALES_KEYS, "ONX-FO-BD-SOP-001")
    for key in (
        "crm_fields",
        "screening",
        "rules",
        "score_analysis",
        "risks",
        "decision",
    ):
        assert key in schema["required"]
    assert schema["properties"]["risks"]["items"]["required"] == [
        "risk",
        "basis",
        "conditional_impact",
        "confirming_owner",
        "next_action",
    ]
    shared = report_schema(False, ("brief_summary", "decision_note"), "ONX-BO-HR-SOP-004")
    assert "risks" not in shared["properties"]
    assert "decision" not in shared["properties"]


@pytest.mark.parametrize(
    "field", ["risk", "basis", "conditional_impact", "confirming_owner", "next_action"]
)
def test_risk_missing_any_of_the_five_fields_is_rejected(field):
    report = sales_report()
    del report["risks"][0][field]
    with pytest.raises(ValueError):
        validate(report)


def test_risk_with_unnamed_owner_is_rejected():
    report = sales_report()
    report["risks"][0]["confirming_owner"] = "TBD"
    with pytest.raises(ValueError, match="named role or person"):
        validate(report)


def test_risk_basis_paraphrase_is_rejected():
    report = sales_report()
    report["risks"][0]["basis"] = "The client wants delivery at the end of November."
    with pytest.raises(ValueError, match="verbatim"):
        validate(report)


def test_list_of_missing_facts_is_not_a_risk_analysis():
    report = sales_report()
    report["risks"] = [
        "Missing budget",
        "Missing client signature",
        "Missing delivery confirmation",
    ]
    with pytest.raises(ValueError, match="risk"):
        validate(report)


def test_derived_score_labelled_confirmed_fact_is_rejected():
    report = sales_report()
    report["score_analysis"]["grounding"] = "confirmed_fact"
    with pytest.raises(ValueError, match="derived score"):
        validate(report)


def test_grounding_cannot_call_the_score_a_confirmed_fact():
    report = sales_report()
    score = next(entry for entry in report["grounding"] if entry["deliverable"] == "score")
    score["basis"] = "confirmed_fact"
    with pytest.raises(ValueError, match="derived score"):
        validate(report)


def test_grounding_cannot_call_the_recommendation_a_confirmed_fact():
    report = sales_report()
    decision = next(entry for entry in report["grounding"] if entry["deliverable"] == "go_no_go")
    decision["basis"] = "confirmed_fact"
    with pytest.raises(ValueError, match="Go/No-Go"):
        validate(report)


def test_unsupported_grounding_label_is_rejected():
    report = sales_report()
    report["grounding"][0]["basis"] = "probably_true"
    with pytest.raises(ValueError, match="Grounding"):
        validate(report)


def test_go_without_awaiting_authority_is_rejected():
    report = sales_report()
    report["decision"]["awaiting_authority"] = False
    with pytest.raises(ValueError, match="awaiting a person"):
        validate(report)


def test_inventing_an_authority_decider_is_rejected():
    report = sales_report()
    report["decision"]["decided_by"] = "Sales Agent"
    with pytest.raises(ValueError):
        validate(report)


def test_operator_and_official_rules_stay_distinguishable():
    report = sales_report()
    report["rules"][1]["rule_scope"] = "confirmed"
    with pytest.raises(ValueError, match="rule_scope"):
        validate(report)
    # The accepted variant keeps both scopes; the derivation is inferred while
    # the operator threshold itself stays an operator rule.
    validate(sales_report())
    assert {row["rule_scope"] for row in sales_report()["rules"]} == {
        "official_sop",
        "operator_test",
    }


def test_calculation_must_state_the_rubric_arithmetic():
    report = sales_report()
    report["score_analysis"]["calculation"] = "2 + 2 = 4"
    with pytest.raises(ValueError, match=r"calculation|arithmetic"):
        validate(report)


def test_deliverable_score_must_agree_with_score_analysis():
    report = sales_report()
    report["deliverables"]["score"] = "99/100"
    with pytest.raises(ValueError, match=r"deliverables\.score"):
        validate(report)


def test_operator_rule_cannot_be_relabelled_as_official_sop():
    report = sales_report()
    report["rules"][1]["rule_scope"] = "official_sop"
    with pytest.raises(ValueError, match=r"scope|authoritative|official"):
        validate(report)


@pytest.mark.parametrize(
    "mutation",
    [
        "bool_points",
        "negative_threshold",
        "duplicate_field",
        "duplicate_rubric",
        "overlap_rules",
        "missing_confirmer",
    ],
)
def test_sales_requirements_parser_rejects_malformed_input(mutation):
    raw = copy.deepcopy(sales_requirements())
    if mutation == "bool_points":
        raw["rubric"][0]["max_points"] = True
    elif mutation == "negative_threshold":
        raw["threshold"] = -1
    elif mutation == "duplicate_field":
        raw["required_crm_fields"].append("CLIENT_DELIVERY_DATE")
    elif mutation == "duplicate_rubric":
        raw["rubric"].append({"criterion": "Delivery Commitment", "max_points": 5})
    elif mutation == "overlap_rules":
        raw["operator_rules"].append(raw["official_rules"][0])
    else:
        raw["confirmed_by"] = "  "
    with pytest.raises(ValueError):
        SalesRequirements.parse(raw)


def test_risk_basis_cannot_cite_an_inferred_or_missing_crm_field():
    report = sales_report()
    report["crm_fields"][2]["grounding"] = "inferred"
    report["risks"][1]["basis"] = "trial_margin"
    with pytest.raises(ValueError, match=r"verbatim|source field"):
        validate(report)


def test_invented_crm_field_or_screening_criterion_is_rejected():
    report = sales_report()
    report["crm_fields"].append(
        {
            "field": "invented_field",
            "value": "made up",
            "grounding": "missing",
            "rule_scope": "official_sop",
            "source_id": None,
        }
    )
    with pytest.raises(ValueError, match="CRM fields must match"):
        validate(report)

    report = sales_report()
    report["screening"].append(
        {
            "criterion": "invented criterion",
            "status": "unverified",
            "grounding": "missing",
            "rule_scope": "operator_test",
            "source_id": None,
        }
    )
    with pytest.raises(ValueError, match="Screening criteria must match"):
        validate(report)


def test_missing_required_crm_field_is_rejected():
    report = sales_report()
    report["crm_fields"].pop()
    with pytest.raises(ValueError, match="CRM fields must match"):
        validate(report)


def test_score_without_authoritative_rubric_must_be_unverified():
    report = sales_report()
    for row in report["crm_fields"] + report["screening"]:
        row["rule_scope"] = "operator_test"
    report["rules"] = [report["rules"][1]]
    report["score_analysis"]["verification"] = "unverified"
    validate(report, requirements=False)
    report["score_analysis"]["verification"] = "verified"
    with pytest.raises(ValueError, match="unverified"):
        validate(report, requirements=False)


def test_official_rule_without_matching_guidance_is_rejected():
    report = sales_report()
    for row in report["crm_fields"] + report["screening"]:
        row["rule_scope"] = "operator_test"
    report["rules"] = [report["rules"][0]]
    with pytest.raises(ValueError, match="SOP guidance"):
        validate(report, requirements=False)


def test_confirmed_crm_field_without_a_selected_source_is_rejected():
    report = sales_report()
    report["crm_fields"][0]["source_id"] = None
    with pytest.raises(ValueError, match="confirmed_fact CRM field"):
        validate(report)


def test_sales_export_contains_every_accepted_section():
    import io
    import zipfile

    from docx import Document
    from openpyxl import load_workbook

    from ai_orchestrator.application.source_exports import render_exports

    report = sales_report()
    manifest = {
        "sha256": "manifest-sha",
        "sources": [
            {
                "id": source["id"],
                "filename": source["filename"],
                "sha256": "file-" + source["id"],
                "classification": "internal",
                "synthetic": True,
            }
            for source in sources()
        ],
    }
    exports = render_exports("Sales opportunity", report, manifest)
    text = exports["md"][0].decode()
    assert missing_export_sections(report, manifest, text) == []
    for row in report["risks"]:
        for field in ("risk", "basis", "conditional_impact", "confirming_owner", "next_action"):
            assert row[field] in text
    assert report["decision"]["recommendation"] in text
    assert "awaiting_authority: true" in text
    assert "confirmed_fact=" in text
    assert "inferred=" in text
    assert "proposed=" in text
    assert "missing=" in text
    assert "official_sop" in text and "operator_test" in text
    doc = Document(io.BytesIO(exports["docx"][0]))
    docx_text = "\n".join(paragraph.text for paragraph in doc.paragraphs)
    assert all(row["next_action"] in docx_text for row in report["risks"])
    sheet = load_workbook(io.BytesIO(exports["xlsx"][0])).active
    xlsx_text = "\n".join(str(cell.value) for row in sheet for cell in row)
    assert all(row["confirming_owner"] in xlsx_text for row in report["risks"])
    with zipfile.ZipFile(io.BytesIO(exports["zip"][0])) as packet:
        assert report["risks"][0]["conditional_impact"] in packet.read("report.md").decode()


def test_export_gap_is_detected_when_a_section_is_dropped():
    report = sales_report()
    manifest = {"sha256": "manifest-sha", "sources": []}
    text = report["summary"]
    gaps = missing_export_sections(report, manifest, text)
    assert any("risk next_action" in gap for gap in gaps)
    assert any("decision recommendation" in gap for gap in gaps)
    assert any("CRM field" in gap for gap in gaps)


def test_grounding_label_vocabulary_is_the_four_labels():
    assert GROUNDING_LABELS == ("confirmed_fact", "inferred", "proposed", "missing")


# --------------------------------------------------------------- revision


def revision_input(**overrides):
    payload = {
        "sop_code": "ONX-FO-BD-SOP-001",
        "sop_keys": list(SALES_KEYS),
        "sales_requirements": sales_requirements(),
        "source_revision": {
            "previous_task_id": "tsk_original",
            "previous_manifest_id": "smf_original",
            "version": 2,
        },
    }
    payload.update(overrides)
    return payload


def test_revision_preserves_goal_sop_and_lineage():
    original = revision_input()
    validate_revision_lineage(
        original_task_id="tsk_original",
        original_goal="Qualify the opportunity.",
        original_input=original,
        revision_goal="Qualify the opportunity.",
        revision_input=copy.deepcopy(original),
    )


@pytest.mark.parametrize(
    "mutation",
    ["goal", "sop_code", "sop_keys", "sales_requirements", "relation", "manifest", "version"],
)
def test_revision_that_loses_lineage_is_rejected(mutation):
    original = revision_input()
    revision = copy.deepcopy(original)
    goal = "Qualify the opportunity."
    if mutation == "goal":
        goal = "A different goal."
    elif mutation == "sop_code":
        revision["sop_code"] = "ONX-BO-HR-SOP-004"
    elif mutation == "sop_keys":
        revision["sop_keys"] = ["screening"]
    elif mutation == "sales_requirements":
        revision["sales_requirements"]["threshold"] = 80
    elif mutation == "relation":
        revision.pop("source_revision")
    elif mutation == "manifest":
        revision["source_revision"]["previous_manifest_id"] = None
    else:
        revision["source_revision"]["version"] = 1
    with pytest.raises(ValueError, match=r"[Rr]evision"):
        validate_revision_lineage(
            original_task_id="tsk_original",
            original_goal="Qualify the opportunity.",
            original_input=original,
            revision_goal=goal,
            revision_input=revision,
        )


@pytest.mark.parametrize("section", ["crm_fields", "screening"])
@pytest.mark.parametrize("index", [0, 2])
def test_field_and_criterion_scope_cannot_be_relabelled(section, index):
    report = sales_report()
    row = report[section][index]
    row["rule_scope"] = "operator_test" if row["rule_scope"] == "official_sop" else "official_sop"
    with pytest.raises(ValueError, match="authoritative input scope"):
        validate(report)


@pytest.mark.parametrize(
    "value", ["60/100; final score 99/100", "60/1000", "160/100", "60/100 (correct)"]
)
def test_score_mirror_is_a_canonical_value_not_untrusted_prose(value):
    report = sales_report()
    report["deliverables"]["score"] = value
    with pytest.raises(ValueError, match=r"deliverables\.score"):
        validate(report)


def test_calculation_cannot_hide_conflicting_arithmetic_in_prose():
    report = sales_report()
    report["score_analysis"]["calculation"] += "; final total = 99"
    with pytest.raises(ValueError, match="arithmetic"):
        validate(report)


def test_legacy_requirements_default_to_operator_scope_without_inventing_authority():
    raw = sales_requirements()
    raw.pop("crm_field_scopes")
    raw.pop("screening_scopes")
    requirements = SalesRequirements.parse(raw)
    assert set(dict(requirements.crm_field_scopes).values()) == {"operator_test"}
    assert set(dict(requirements.screening_scopes).values()) == {"operator_test"}
    report = sales_report()
    with pytest.raises(ValueError, match="authoritative input scope"):
        validate_report(
            report,
            sources(),
            None,
            SALES_KEYS,
            "ONX-FO-BD-SOP-001",
            sales_requirements=requirements,
        )


@pytest.mark.parametrize("mutation", ["missing", "extra", "invalid", "duplicate"])
def test_authoritative_scope_map_needs_exact_valid_coverage(mutation):
    raw = sales_requirements()
    mapping = raw["crm_field_scopes"]
    if mutation == "missing":
        mapping.pop("trial_margin")
    elif mutation == "extra":
        mapping["invented"] = "official_sop"
    elif mutation == "invalid":
        mapping["trial_margin"] = "verified"
    else:
        mapping["TRIAL_MARGIN"] = "operator_test"
    with pytest.raises(ValueError, match="crm_field_scopes"):
        SalesRequirements.parse(raw)


def test_legacy_operator_input_can_complete_with_operator_scopes():
    raw = sales_requirements()
    raw.pop("crm_field_scopes")
    raw.pop("screening_scopes")
    report = sales_report()
    for row in report["crm_fields"] + report["screening"]:
        row["rule_scope"] = "operator_test"
    validate_report(
        report,
        sources(),
        None,
        SALES_KEYS,
        "ONX-FO-BD-SOP-001",
        sales_requirements=SalesRequirements.parse(raw),
    )
