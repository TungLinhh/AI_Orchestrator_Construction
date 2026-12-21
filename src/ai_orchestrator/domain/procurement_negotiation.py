"""Negotiation proposals keep eligibility distinct from award selection."""

from typing import Any

UNRESOLVED_TERMS = ("vat", "freight", "payment_terms", "incoterms")
PROPOSAL_TOPICS = (
    "confirm_delivery",
    "confirm_warranty",
    "request_payment_terms",
    "request_freight_quote",
    "request_tax_basis",
)
RISK_KINDS = (
    "long_lead",
    "single_eligible_supplier",
    "selected_supplier_dependency",
    "commercial_terms_unconfirmed",
)


def negotiation_facts(brief: dict[str, Any], prior: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive factual options from legal/QA reviews, never award prose."""
    qualifications = {
        row["supplier_id"]: row["classification"] for row in prior["qualification"]["suppliers"]
    }
    quality = {
        (row["supplier_id"], row["material_id"]): row["accepted"]
        for row in prior["quality"]["assessments"]
    }
    awards = {row["material_id"]: row for row in prior["comparison"]["recommended_awards"]}
    facts = []
    for material in brief["boq"]:
        material_id = material["material_id"]
        award = awards[material_id]
        eligible = []
        selected_quote = None
        for supplier in brief["suppliers"]:
            supplier_id = supplier["supplier_id"]
            for quote in supplier["quotes"]:
                if quote["material_id"] != material_id:
                    continue
                if (
                    qualifications.get(supplier_id) in {"green", "yellow"}
                    and quality.get((supplier_id, material_id)) is True
                ):
                    eligible.append(supplier_id)
                if supplier_id == award["supplier_id"]:
                    selected_quote = quote
        if selected_quote is None or award["supplier_id"] not in eligible:
            raise ValueError("Negotiation requires a selected source-valid supplier")
        facts.append(
            {
                "material_id": material_id,
                "selected_supplier_id": award["supplier_id"],
                "eligible_supplier_ids": sorted(eligible),
                "quantity": material["quantity"],
                "quoted_unit_price": selected_quote["unit_price"],
                "delivery_days": selected_quote["delivery_days"],
                "warranty_months": selected_quote["warranty_months"],
            }
        )
    return facts


def validate_negotiation(
    output: dict[str, Any], brief: dict[str, Any], prior: dict[str, Any]
) -> None:
    expected = {row["material_id"]: row for row in negotiation_facts(brief, prior)}
    rows = output["material_options"]
    if len(rows) != len(expected) or {row["material_id"] for row in rows} != set(expected):
        raise ValueError("Negotiation must cover every BOQ material exactly once")
    for row in rows:
        source = expected[row["material_id"]]
        alternatives = row["eligible_supplier_ids"]
        if len(alternatives) != len(set(alternatives)) or set(alternatives) != set(
            source["eligible_supplier_ids"]
        ):
            raise ValueError(
                "Negotiation eligible alternatives must equal all reviewed eligible suppliers; "
                "selected is not exclusive"
            )
        if any(
            row[field] != value
            for field, value in source.items()
            if field != "eligible_supplier_ids"
        ):
            raise ValueError(
                "Negotiation selected supplier and commercial values must equal "
                "source quotation and award"
            )
    if len(output["unresolved_terms"]) != len(UNRESOLVED_TERMS) or set(
        output["unresolved_terms"]
    ) != set(UNRESOLVED_TERMS):
        raise ValueError("Unsupported VAT, freight, payment and Incoterms must remain unresolved")
    for action in output["proposed_actions"]:
        material = expected.get(action["material_id"])
        if material is None or action["supplier_id"] not in material["eligible_supplier_ids"]:
            raise ValueError("Negotiation proposals must reference a reviewed eligible alternative")
        if action["status"] != "proposed_not_agreed" or action["topic"] not in PROPOSAL_TOPICS:
            raise ValueError("Negotiation actions are proposals, never supplier-agreed terms")
    materials = {row["material_id"]: row for row in brief["boq"]}
    for risk in output["risks"]:
        material = expected.get(risk["material_id"])
        if material is None or risk["kind"] not in RISK_KINDS:
            raise ValueError("Negotiation risk must reference a known material and risk kind")
        if (
            risk["kind"] == "single_eligible_supplier"
            and len(material["eligible_supplier_ids"]) != 1
        ):
            raise ValueError("Single eligible supplier risk contradicts reviewed alternatives")
        if (
            risk["kind"] == "long_lead"
            and materials[risk["material_id"]].get("long_lead") is not True
        ):
            raise ValueError("Long-lead risk must match the source BOQ")
