"""Independent oracle for the deterministic RFQ composer.

These tests do not trust ``_model_checklist_is_safe`` or any other production
heuristic.  They derive the expected document from the source snapshot and
check the composed artifact, and they implement a separate oracle that says
what a tampered artifact must look like before asking the production content
check to catch the same defect.

The suite is deliberately allowed to be red while the composer still hardcodes
Demo prose or accepts a checklist that contains unsupported values next to the
correct ones.
"""

from __future__ import annotations

import copy
import json
import re

import pytest

from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.domain.rfq_source import (
    RESPONSE_FIELD_KEYS,
    RFQ_COMPOSER,
    RFQ_FACTS,
    SPECIFICATION_KEYS,
    SourceFactsError,
    compose_rfq,
    facts_problem,
    rfq_content_problems,
    source_sha256,
    source_snapshot,
)

SCENARIO_KEY = "procurement-rfq-draft"

#: Claims an artifact may only make after a human or system actually acted.
FORBIDDEN_CLAIMS = (
    "đã gửi",
    "đã duyệt",
    "đã đặt hàng",
    "đã thanh toán",
    "đã ký",
    "đã phát hành",
)

#: Whole-token regexes: a date or amount only counts when it is that value.
DATE_TOKEN = re.compile(r"\b\d{1,2}/\d{1,2}/\d{4}\b")
VND_TOKEN = re.compile(r"\b\d{1,3}(?:\.\d{3})+\s*VND\b")


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------


def _canonical_snapshot() -> dict:
    scenario = by_key(SCENARIO_KEY)
    assert scenario is not None
    snapshot = copy.deepcopy(scenario.source_facts)
    assert facts_problem(snapshot) is None
    return snapshot


def _noncanonical_facts() -> dict:
    """Every dependent source fact differs from the Demo record."""
    facts = copy.deepcopy(RFQ_FACTS)
    facts.update(
        {
            "rfq_code": "RFQ-BETA-2027-042",
            "buyer": "Beta Procurement JSC",
            "item": "Bàn Beta-X7",
            "quantity": 37,
            "item_description": (
                "bàn đứng mới, mặt gỗ, chân thép, tải trọng tối thiểu 150 kg, "
                "bảo hành tại chỗ tối thiểu 36 tháng, tự lắp"
            ),
            "specifications": {
                "back": "mặt gỗ",
                "armrests": "không có",
                "minimum_load_kg": 150,
                "minimum_warranty_months": 36,
                "assembly": "tự lắp",
            },
            "delivery": {
                "address": "kho Beta, số 7 đường Thật, Đà Nẵng",
                "deadline": "22/12/2026",
                "receiving_hours": "09:00-18:00",
                "timezone": "Asia/Bangkok",
                "days": "thứ Ba đến thứ Bảy",
                "terms": (
                    "Giao hai lần theo lịch kho Beta; không đổi quy cách nếu chưa có "
                    "xác nhận của Beta Procurement JSC."
                ),
            },
            "dates": {
                "planned_send": "02/11/2026",
                "response_deadline": "09/11/2026",
                "response_deadline_time": "16:30",
                "validity_minimum": "13/11/2026",
                "payment_days": 45,
            },
            "recipients": [
                {"name": "Lan Beta", "email": "lan@beta.example.invalid"},
                {"name": "Minh Beta", "email": "minh@beta.example.invalid"},
            ],
            "buyer_email": "muahang@beta.example.invalid",
            "budget": {
                "amount": "125.000.000 VND",
                "approved": True,
                "note": "đã được duyệt gồm mọi thuế/phí",
            },
            "payment_terms": (
                "Đề nghị thanh toán 100% trong 45 ngày lịch sau nghiệm thu và nhận đủ "
                "hóa đơn hợp lệ; nhà cung cấp ghi rõ chấp nhận hay đề xuất khác."
            ),
            "quote_requirements": [
                "Báo giá bằng VND.",
                "Nêu đơn giá chưa VAT, thành tiền, thuế suất và tiền VAT.",
                "Nêu phí vận chuyển/lắp ráp chưa VAT và VAT tương ứng.",
                "Nêu tổng thanh toán cả thuế/phí, ngày giao, bảo hành và sai khác kỹ thuật.",
                "Ghi rõ ngày hết hiệu lực báo giá; hiệu lực ít nhất đến 13/11/2026.",
                "Ghi rõ chấp nhận hay đề xuất khác đối với điều kiện thanh toán.",
            ],
            "approval": {
                "before_rfq": {
                    "reviewer": "Trưởng phòng Mua Beta",
                    "checks": ["nội dung", "nhà cung cấp"],
                },
                "before_purchase": {
                    "finance_reviewer": "Kiểm soát viên Beta",
                    "checks": ["thuế", "dòng tiền"],
                    "purchase_approver": "Giám đốc Tài chính Beta",
                    "order_signer": "Tổng giám đốc Beta",
                },
                "status": "nháp, chưa trình duyệt, chưa gửi",
            },
        }
    )
    return facts


def _noncanonical_snapshot() -> dict:
    snapshot = source_snapshot(_noncanonical_facts())
    assert facts_problem(snapshot) is None
    return snapshot


def _artifact_text(output: dict) -> str:
    return json.dumps(output, ensure_ascii=False, sort_keys=True)


def _contains_whole_number(text: str, number: int) -> bool:
    return re.search(rf"(?<!\d){number}(?!\d)", text) is not None


def _expected_form(facts: dict) -> dict:
    return {
        "item": facts["item"],
        "quantity": facts["quantity"],
        "specifications": {key: facts["specifications"][key] for key in SPECIFICATION_KEYS},
        "response_fields": {key: "" for key in RESPONSE_FIELD_KEYS},
    }


def _expected_gates(facts: dict) -> dict:
    approval = facts["approval"]
    return {
        "before_rfq": {
            "reviewer": approval["before_rfq"]["reviewer"],
            "checks": list(approval["before_rfq"]["checks"]),
        },
        "before_purchase": {
            "finance_reviewer": approval["before_purchase"]["finance_reviewer"],
            "checks": list(approval["before_purchase"]["checks"]),
            "purchase_approver": approval["before_purchase"]["purchase_approver"],
            "order_signer": approval["before_purchase"]["order_signer"],
        },
        "status": approval["status"],
    }


# ---------------------------------------------------------------------------
# Independent oracle
# ---------------------------------------------------------------------------


def _oracle_problem_codes(output: object, snapshot: dict) -> set[str]:
    """Return codes for everything wrong in a composed RFQ.

    This is deliberately implemented from the snapshot, not by calling
    ``rfq_content_problems``.  It is the second opinion used to prove that the
    production content check catches a tamper for the right reason.
    """
    facts = snapshot["facts"]
    codes: set[str] = set()
    if not isinstance(output, dict):
        return {"output_not_an_object"}

    email = output.get("rfq_email")
    if not isinstance(email, str) or not email:
        codes.add("email_missing")
        email = ""
    else:
        required_in_email = {
            "email_rfq_code": facts["rfq_code"],
            "email_item": facts["item"],
            "email_address": facts["delivery"]["address"],
            "email_delivery_deadline": facts["delivery"]["deadline"],
            "email_planned_send": facts["dates"]["planned_send"],
            "email_response_deadline": facts["dates"]["response_deadline"],
            "email_response_time": facts["dates"]["response_deadline_time"],
            "email_validity": facts["dates"]["validity_minimum"],
            "email_timezone": facts["delivery"]["timezone"],
            "email_budget": facts["budget"]["amount"],
            "email_payment": facts["payment_terms"],
            "email_reviewer": facts["approval"]["before_rfq"]["reviewer"],
            "email_purchase_approver": facts["approval"]["before_purchase"]["purchase_approver"],
            "email_order_signer": facts["approval"]["before_purchase"]["order_signer"],
            "email_status": facts["approval"]["status"],
        }
        for code, value in required_in_email.items():
            if value not in email:
                codes.add(code)
        if not _contains_whole_number(email, int(facts["quantity"])):
            codes.add("email_quantity")
        if not _contains_whole_number(email, int(facts["dates"]["payment_days"])):
            codes.add("email_payment_days")
        if any(claim in email.lower() for claim in FORBIDDEN_CLAIMS):
            codes.add("email_forbidden_claim")

    if output.get("quotation_form") != _expected_form(facts):
        codes.add("form")
    if output.get("approval_gates") != _expected_gates(facts):
        codes.add("gates")

    provenance = output.get("source_provenance")
    if not isinstance(provenance, dict):
        codes.add("provenance")
    else:
        if provenance.get("schema") != snapshot["schema"]:
            codes.add("provenance_schema")
        if provenance.get("sha256") != snapshot["sha256"]:
            codes.add("provenance_hash")
        if provenance.get("composer") != RFQ_COMPOSER:
            codes.add("provenance_composer")
        composed = provenance.get("composed_fields")
        if not isinstance(composed, list) or not {
            "rfq_email",
            "quotation_form",
            "approval_gates",
        }.issubset(composed):
            codes.add("provenance_composed_fields")

    checklist = output.get("review_checklist")
    if not isinstance(checklist, list) or not checklist:
        codes.add("checklist")
    else:
        text = "\n".join(str(item) for item in checklist)
        allowed_dates = set(DATE_TOKEN.findall(json.dumps(facts, ensure_ascii=False)))
        if set(DATE_TOKEN.findall(text)) - allowed_dates:
            codes.add("checklist_date")
        allowed_amounts = set(VND_TOKEN.findall(json.dumps(facts, ensure_ascii=False)))
        if set(VND_TOKEN.findall(text)) - allowed_amounts:
            codes.add("checklist_amount")
        if any(claim in text.lower() for claim in FORBIDDEN_CLAIMS):
            codes.add("checklist_forbidden_claim")
        if "hạn chót" in text.lower():
            codes.add("checklist_invented_deadline")

    return codes


# ---------------------------------------------------------------------------
# 1. Canonical artifact is fully source-derived
# ---------------------------------------------------------------------------


def test_canonical_rfq_is_fully_source_derived():
    snapshot = _canonical_snapshot()
    facts = snapshot["facts"]
    output = compose_rfq(snapshot, {})

    assert output["quotation_form"] == _expected_form(facts)
    assert output["quotation_form"]["item"] == facts["item"]
    assert output["quotation_form"]["quantity"] == facts["quantity"]
    assert output["quotation_form"]["specifications"] == {
        key: facts["specifications"][key] for key in SPECIFICATION_KEYS
    }
    assert all(
        output["quotation_form"]["response_fields"][key] == "" for key in RESPONSE_FIELD_KEYS
    )
    assert output["approval_gates"] == _expected_gates(facts)
    assert (
        output["approval_gates"]["before_rfq"]["reviewer"]
        == facts["approval"]["before_rfq"]["reviewer"]
    )
    assert (
        output["approval_gates"]["before_purchase"]["purchase_approver"]
        == facts["approval"]["before_purchase"]["purchase_approver"]
    )
    assert (
        output["approval_gates"]["before_purchase"]["order_signer"]
        == facts["approval"]["before_purchase"]["order_signer"]
    )

    email = output["rfq_email"]
    for value in (
        facts["rfq_code"],
        facts["item"],
        str(facts["quantity"]),
        facts["delivery"]["address"],
        facts["delivery"]["deadline"],
        facts["delivery"]["receiving_hours"],
        facts["delivery"]["timezone"],
        facts["delivery"]["days"],
        facts["dates"]["planned_send"],
        facts["dates"]["response_deadline"],
        facts["dates"]["response_deadline_time"],
        facts["dates"]["validity_minimum"],
        facts["budget"]["amount"],
        facts["budget"]["note"],
        f"{facts['dates']['payment_days']} ngày",
        facts["payment_terms"],
        facts["buyer"],
        facts["buyer_email"],
        facts["approval"]["before_rfq"]["reviewer"],
        facts["approval"]["before_purchase"]["purchase_approver"],
        facts["approval"]["before_purchase"]["order_signer"],
        facts["approval"]["status"],
    ):
        assert value in email

    for person in facts["recipients"]:
        assert person["name"] in email
        assert person["email"] in email

    checklist = "\n".join(output["review_checklist"])
    assert facts["item"] in checklist
    assert _contains_whole_number(checklist, int(facts["quantity"]))
    for key in SPECIFICATION_KEYS:
        assert str(facts["specifications"][key]) in checklist

    provenance = output["source_provenance"]
    assert provenance["schema"] == snapshot["schema"]
    assert provenance["sha256"] == snapshot["sha256"] == source_sha256(facts)
    assert provenance["composer"] == RFQ_COMPOSER
    assert provenance["confirmed"] is True


# ---------------------------------------------------------------------------
# 2. A different source record produces a different document
# ---------------------------------------------------------------------------


def test_noncanonical_snapshot_rewrites_every_dependent_field():
    snapshot = _noncanonical_snapshot()
    facts = snapshot["facts"]
    output = compose_rfq(snapshot, {})

    assert output["quotation_form"] == _expected_form(facts)
    assert output["quotation_form"]["item"] == "Bàn Beta-X7"
    assert output["quotation_form"]["quantity"] == 37
    assert output["quotation_form"]["specifications"]["minimum_load_kg"] == 150
    assert output["quotation_form"]["specifications"]["minimum_warranty_months"] == 36
    assert output["quotation_form"]["specifications"]["assembly"] == "tự lắp"

    email = output["rfq_email"]
    for value in (
        "RFQ-BETA-2027-042",
        "Beta Procurement JSC",
        "Bàn Beta-X7",
        "kho Beta, số 7 đường Thật, Đà Nẵng",
        "22/12/2026",
        "09:00-18:00",
        "Asia/Bangkok",
        "thứ Ba đến thứ Bảy",
        "02/11/2026",
        "09/11/2026",
        "16:30",
        "13/11/2026",
        "125.000.000 VND",
        "45 ngày lịch",
        "muahang@beta.example.invalid",
        "lan@beta.example.invalid",
        "minh@beta.example.invalid",
        "Trưởng phòng Mua Beta",
        "Giám đốc Tài chính Beta",
        "Tổng giám đốc Beta",
        "nháp, chưa trình duyệt, chưa gửi",
    ):
        assert value in email
    assert _contains_whole_number(email, 37)
    assert facts["payment_terms"] in email

    checklist = "\n".join(output["review_checklist"])
    assert "Bàn Beta-X7" in checklist
    assert _contains_whole_number(checklist, 37)
    assert "mặt gỗ" in checklist
    assert "150 kg" in checklist
    assert "36 tháng" in checklist
    assert "tự lắp" in checklist
    assert "kho Beta, số 7 đường Thật, Đà Nẵng" in checklist
    assert "22/12/2026" in checklist
    assert "Trưởng phòng Mua Beta" in checklist
    assert "45 ngày lịch" in checklist

    assert output["approval_gates"] == _expected_gates(facts)
    assert output["source_provenance"]["sha256"] == snapshot["sha256"]
    assert output["source_provenance"]["sha256"] != _canonical_snapshot()["sha256"]

    artifact = _artifact_text(output)
    for stale in (
        "RFQ-DEMO-2026-101",
        "O-Nexus Demo",
        "Ghế Demo-E20",
        "kho Demo, số 100 đường Hư Cấu, TP.HCM",
        "16/11/2026",
        "26/10/2026",
        "30/10/2026",
        "06/11/2026",
        "Asia/Ho_Chi_Minh",
        "08:30-17:00",
        "thứ Hai đến thứ Sáu",
        "50.000.000 VND",
        "may@example.invalid",
        "la@example.invalid",
        "thumua@example.invalid",
        "Trưởng nhóm Thu mua Demo",
        "Kế toán Demo",
        "chưa xác định",
        "15 ngày lịch",
        "lưng lưới",
        "hoàn chỉnh",
        "chờ phê duyệt, chưa gửi RFQ, chưa đặt hàng",
    ):
        assert stale not in artifact


@pytest.mark.parametrize(
    "missing_path",
    [
        ("item",),
        ("buyer_email",),
        ("delivery", "timezone"),
        ("dates", "payment_days"),
        ("approval", "before_purchase", "order_signer"),
    ],
    ids=["item", "buyer_email", "timezone", "payment_days", "order_signer"],
)
def test_missing_required_fact_is_reported_not_defaulted(missing_path):
    facts = _noncanonical_facts()
    node = facts
    for part in missing_path[:-1]:
        node = node[part]
    node.pop(missing_path[-1])

    snapshot = source_snapshot(facts)
    problem = facts_problem(snapshot)
    assert problem is not None
    assert missing_path[-1] in problem

    with pytest.raises(SourceFactsError):
        compose_rfq(snapshot, {})


# ---------------------------------------------------------------------------
# 3. Adversarial model checklists cannot smuggle unsupported facts
# ---------------------------------------------------------------------------


def _safe_model_checklist() -> list[str]:
    return [
        "Đối chiếu tên hàng Ghế Demo-E20 và số lượng 20 với snapshot nguồn đã xác nhận.",
        "Kiểm tra báo giá có hiệu lực ít nhất đến 06/11/2026 và ngày hết hiệu lực.",
        "Đối chiếu đơn giá, thành tiền, thuế suất, tiền VAT và tổng thanh toán.",
        "Xác nhận giao đủ tại kho Demo, số 100 đường Hư Cấu, TP.HCM trong 16/11/2026.",
        "Kiểm tra bảo hành tại chỗ tối thiểu 24 tháng và điều kiện thanh toán.",
    ]


ADVERSARIAL_CHECKLISTS = {
    "wrong_quantity_999": (
        ["Không chấp nhận số lượng 999 hoặc giao thiếu so với đơn."],
        (r"(?<!\d)999(?!\d)",),
        (),
    ),
    "wrong_warranty_one_month": (
        ["Không chấp nhận bảo hành 1 tháng thay cho cam kết tối thiểu."],
        ("bảo hành 1 tháng",),
        (),
    ),
    "wrong_item_e200": (
        ["Không chấp nhận Ghế Demo-E200 hoặc Ghế Demo-E2 thay thế."],
        ("Ghế Demo-E200", "Ghế Demo-E2 "),
        (),
    ),
    "wrong_date": (
        ["Hạn chót phải là 01/01/2030 theo thông báo nội bộ."],
        ("01/01/2030",),
        (),
    ),
    "wrong_amount": (
        ["Tổng thanh toán không vượt quá 999.999.999 VND cho lô hàng."],
        ("999.999.999 VND",),
        (),
    ),
    "forbidden_action_claims": (
        ["Đã gửi RFQ cho nhà cung cấp và đã duyệt nội dung."],
        ("đã gửi", "đã duyệt"),
        (),
    ),
    "structurally_valid_but_factually_wrong": (
        ["Giao hàng tại kho Hà Nội và bảo hành 12 tháng."],
        ("kho Hà Nội", "bảo hành 12 tháng"),
        (),
    ),
}


@pytest.mark.parametrize(
    "case",
    list(ADVERSARIAL_CHECKLISTS),
    ids=list(ADVERSARIAL_CHECKLISTS),
)
def test_adversarial_checklist_cannot_add_unsupported_facts(case):
    extra, literal_needles, regex_needles = ADVERSARIAL_CHECKLISTS[case]
    snapshot = _canonical_snapshot()
    candidate = _safe_model_checklist() + list(extra)

    output = compose_rfq(snapshot, {"review_checklist": candidate})

    assert rfq_content_problems(output, snapshot) == ()
    artifact = _artifact_text(output)
    for needle in literal_needles:
        assert needle not in artifact
    for pattern in regex_needles:
        assert re.search(pattern, artifact) is None

    provenance = output["source_provenance"]
    assert "review_checklist" not in provenance["model_contribution"]
    assert "review_checklist" in provenance["composed_fields"]
    assert "không phải nguyên văn model" in provenance["note"]


# ---------------------------------------------------------------------------
# 4. Oracle-level tamper checks
# ---------------------------------------------------------------------------


def _tamper_form_quantity(output, snapshot):
    output["quotation_form"]["quantity"] = 999
    return output


def _tamper_form_warranty(output, snapshot):
    output["quotation_form"]["specifications"]["minimum_warranty_months"] = 1
    return output


def _tamper_filled_supplier(output, snapshot):
    output["quotation_form"]["response_fields"]["supplier"] = "Nhà cung cấp tự điền"
    return output


def _tamper_email_date(output, snapshot):
    facts = snapshot["facts"]
    output["rfq_email"] = output["rfq_email"].replace(facts["dates"]["planned_send"], "27/10/2026")
    return output


def _tamper_email_address(output, snapshot):
    facts = snapshot["facts"]
    output["rfq_email"] = output["rfq_email"].replace(
        facts["delivery"]["address"], "kho khác, số 1 đường Khác, Hà Nội"
    )
    return output


def _tamper_email_payment(output, snapshot):
    output["rfq_email"] = output["rfq_email"].replace("15 ngày lịch", "90 ngày lịch")
    return output


def _tamper_email_budget(output, snapshot):
    facts = snapshot["facts"]
    output["rfq_email"] = output["rfq_email"].replace(facts["budget"]["amount"], "51.000.000 VND")
    return output


def _tamper_email_reviewer(output, snapshot):
    facts = snapshot["facts"]
    output["rfq_email"] = output["rfq_email"].replace(
        facts["approval"]["before_rfq"]["reviewer"], "Người không có thẩm quyền"
    )
    return output


def _tamper_inverted_gates(output, snapshot):
    output["approval_gates"]["before_purchase"]["checks"] = ["nội dung", "danh sách nhận"]
    return output


def _tamper_missing_provenance(output, snapshot):
    del output["source_provenance"]
    return output


TAMPERS = {
    "form_quantity": (_tamper_form_quantity, "form"),
    "form_warranty": (_tamper_form_warranty, "form"),
    "filled_supplier_cell": (_tamper_filled_supplier, "form"),
    "email_date": (_tamper_email_date, "email_planned_send"),
    "email_address": (_tamper_email_address, "email_address"),
    "email_payment": (_tamper_email_payment, "email_payment"),
    "email_budget": (_tamper_email_budget, "email_budget"),
    "email_reviewer": (_tamper_email_reviewer, "email_reviewer"),
    "inverted_gates": (_tamper_inverted_gates, "gates"),
    "missing_provenance": (_tamper_missing_provenance, "provenance"),
}


def test_independent_oracle_accepts_the_composed_document():
    snapshot = _canonical_snapshot()
    assert _oracle_problem_codes(compose_rfq(snapshot, {}), snapshot) == set()


@pytest.mark.parametrize("case", list(TAMPERS), ids=list(TAMPERS))
def test_oracle_and_content_check_catch_tampering(case):
    tamper, expected_code = TAMPERS[case]
    snapshot = _canonical_snapshot()
    output = compose_rfq(snapshot, {})
    tampered = tamper(copy.deepcopy(output), snapshot)

    oracle_codes = _oracle_problem_codes(tampered, snapshot)
    assert expected_code in oracle_codes

    reported = rfq_content_problems(tampered, snapshot)
    assert reported != ()


# ---------------------------------------------------------------------------
# 5. Date and amount parsing is exact, not substring matching
# ---------------------------------------------------------------------------


def _compose_candidate(candidate: list[str], snapshot: dict) -> dict:
    return compose_rfq(snapshot, {"review_checklist": candidate})


def test_exact_source_date_and_amount_are_accepted():
    snapshot = _canonical_snapshot()
    candidate = [
        *_safe_model_checklist(),
        "Báo giá có hiệu lực đến 06/11/2026 và tổng không quá 50.000.000 VND.",
    ]
    output = _compose_candidate(candidate, snapshot)

    assert output["review_checklist"] == candidate
    assert "06/11/2026" in output["review_checklist"][-1]
    assert "50.000.000 VND" in output["review_checklist"][-1]


@pytest.mark.parametrize(
    "extra,needle",
    [
        ("Báo giá phải còn hiệu lực tới 6/11/2026 dù thiếu số 0 đầu ngày.", "6/11/2026"),
        (
            "Tổng thanh toán không vượt quá 5.000.000 VND cho toàn bộ lô hàng.",
            "5.000.000 VND",
        ),
        (
            "Tổng thanh toán không vượt quá 150.000.000 VND cho toàn bộ lô hàng.",
            "150.000.000 VND",
        ),
        ("Hạn chót bắt buộc là 31/12/2026 theo lịch nội bộ.", "31/12/2026"),
    ],
    ids=[
        "date_missing_leading_zero",
        "amount_one_zero_short",
        "amount_one_zero_long",
        "date_unsupported",
    ],
)
def test_unsupported_date_or_amount_is_not_kept(extra, needle):
    snapshot = _canonical_snapshot()
    candidate = [*_safe_model_checklist(), extra]
    output = _compose_candidate(candidate, snapshot)

    assert output["review_checklist"] != candidate
    artifact = _artifact_text(output)
    artifact_tokens = set(DATE_TOKEN.findall(artifact)) | set(VND_TOKEN.findall(artifact))
    assert needle not in artifact_tokens
    assert rfq_content_problems(output, snapshot) == ()


def test_quantity_must_be_the_whole_source_number_not_a_prefix():
    snapshot = _canonical_snapshot()
    candidate = _safe_model_checklist()
    candidate[0] = "Đối chiếu tên hàng Ghế Demo-E20 và số lượng 200 với snapshot nguồn đã xác nhận."
    output = _compose_candidate(candidate, snapshot)

    assert output["review_checklist"] != candidate
    assert re.search(r"(?<!\d)200(?!\d)", _artifact_text(output)) is None
    assert rfq_content_problems(output, snapshot) == ()


# ---------------------------------------------------------------------------
# 6. The snapshot hash is recomputed server-side
# ---------------------------------------------------------------------------


def test_source_hash_is_recomputed_and_confirmed_alone_does_not_protect_facts():
    facts = copy.deepcopy(RFQ_FACTS)
    snapshot = source_snapshot(facts)

    assert snapshot["confirmed"] is True
    assert snapshot["sha256"] == source_sha256(facts)
    assert snapshot["snapshot_id"].endswith(snapshot["sha256"][:16])
    assert facts_problem(snapshot) is None

    altered = copy.deepcopy(snapshot)
    altered["facts"]["quantity"] = 21
    altered["facts"]["specifications"]["minimum_warranty_months"] = 1
    altered["confirmed"] = True
    altered["snapshot_id"] = snapshot["snapshot_id"]

    assert facts_problem(altered) is not None
    assert "thay đổi" in facts_problem(altered)
    with pytest.raises(SourceFactsError):
        compose_rfq(altered, {})

    fresh = source_snapshot(altered["facts"])
    assert fresh["sha256"] == source_sha256(altered["facts"])
    assert fresh["sha256"] != snapshot["sha256"]
    assert fresh["snapshot_id"] != snapshot["snapshot_id"]
    assert facts_problem(fresh) is None

    recomposed = compose_rfq(fresh, {})
    assert recomposed["quotation_form"]["quantity"] == 21
    assert recomposed["quotation_form"]["specifications"]["minimum_warranty_months"] == 1
    assert recomposed["source_provenance"]["sha256"] == fresh["sha256"]
