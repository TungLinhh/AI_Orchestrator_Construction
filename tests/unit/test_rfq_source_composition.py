"""RFQ facts come from a confirmed snapshot, never from model prose.

The live 2026-10-20 campaign failed because the model repeatedly copied
``Ghế Demo-E20`` as ``Ghé``, ``Gế`` or ``Ghazi``.  These tests exercise the
replacement control: exact item, quantity, address and dates are composed from
the versioned source record, while the model may only contribute a checklist
that passes its own fact check.
"""

from __future__ import annotations

import copy

import pytest

from ai_orchestrator.api.sources import _rfq_form_markdown
from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.domain.output_contract import contract_violations, schema_from_fields
from ai_orchestrator.domain.rfq_source import (
    RFQ_FACTS,
    SourceFactsError,
    compose_if_supported,
    compose_rfq,
    facts_problem,
    source_sha256,
    source_snapshot,
)


def _scenario():
    scenario = by_key("procurement-rfq-draft")
    assert scenario is not None
    return scenario


def test_snapshot_is_versioned_hashed_and_complete():
    snapshot = _scenario().source_facts
    assert snapshot["schema"] == "rfq-source-facts/v1"
    assert snapshot["version"] == 1
    assert snapshot["confirmed"] is True
    assert snapshot["sha256"] == source_sha256(RFQ_FACTS)
    assert snapshot["snapshot_id"].endswith(snapshot["sha256"][:16])
    assert facts_problem(snapshot) is None


def test_composer_overrides_wrong_model_facts_with_exact_source_values():
    output = compose_rfq(
        _scenario().source_facts,
        {
            "rfq_email": "Gế Demo-E20 tại địa chỉ sai",
            "quotation_form": {"item": "Ghazi Demo-E20", "quantity": 21},
            "approval_gates": {"status": "đã duyệt"},
        },
    )
    assert output["quotation_form"]["item"] == "Ghế Demo-E20"
    assert output["quotation_form"]["quantity"] == 20
    assert output["rfq_email"].count("Ghế Demo-E20") >= 1
    assert "Gế Demo-E20" not in output["rfq_email"]
    assert "Ghazi Demo-E20" not in output["rfq_email"]
    assert output["quotation_form"]["response_fields"]["supplier"] == ""
    assert all(value == "" for value in output["quotation_form"]["response_fields"].values())


def test_email_keeps_vietnamese_accents_address_and_dates_from_source():
    email = compose_rfq(_scenario().source_facts, {})["rfq_email"]
    for exact in (
        "RFQ-DEMO-2026-101",
        "Ghế Demo-E20",
        "20 Ghế Demo-E20",
        "số 100 đường Hư Cấu, TP.HCM",
        "26/10/2026",
        "30/10/2026",
        "06/11/2026",
        "16/11/2026",
        "Asia/Ho_Chi_Minh",
        "08:30-17:00",
        "50.000.000 VND",
        "may@example.invalid",
        "la@example.invalid",
        "thumua@example.invalid",
        "chưa gửi",
        "chưa đặt hàng",
    ):
        assert exact in email
    assert "đã gửi" not in email
    assert "đã đặt hàng" not in email


def test_approval_sequence_is_composed_and_keeps_unknown_signer():
    gates = compose_rfq(_scenario().source_facts, {})["approval_gates"]
    assert gates["before_rfq"] == {
        "reviewer": "Trưởng nhóm Thu mua Demo",
        "checks": ["nội dung", "danh sách nhận"],
    }
    assert gates["before_purchase"] == {
        "finance_reviewer": "Kế toán Demo",
        "checks": ["thuế", "ngân sách"],
        "purchase_approver": "chưa xác định",
        "order_signer": "chưa xác định",
    }
    assert gates["status"] == "chờ phê duyệt, chưa gửi RFQ, chưa đặt hàng"


def test_model_checklist_is_used_only_when_it_keeps_source_facts():
    safe = [
        "Đối chiếu 20 Ghế Demo-E20 đúng thông số và tên hàng đã xác nhận.",
        "Kiểm tra báo giá hiệu lực ít nhất đến 06/11/2026 và ngày hết hiệu lực.",
        "Đối chiếu thuế, phí vận chuyển/lắp ráp và tổng thanh toán cả thuế/phí.",
        "Xác nhận giao đủ tại số 100 đường Hư Cấu, TP.HCM trong 16/11/2026.",
        "Kiểm tra bảo hành 24 tháng và điều kiện thanh toán 15 ngày lịch.",
    ]
    accepted = compose_rfq(_scenario().source_facts, {"review_checklist": safe})
    assert accepted["review_checklist"] == safe
    assert accepted["source_provenance"]["model_contribution"] == ["review_checklist"]
    assert "review_checklist" not in accepted["source_provenance"]["composed_fields"]

    unsafe = compose_rfq(
        _scenario().source_facts,
        {"review_checklist": [item.replace("Ghế Demo-E20", "Gế Demo-E20") for item in safe]},
    )
    assert unsafe["review_checklist"] != safe
    assert "Ghế Demo-E20" in unsafe["review_checklist"][0]
    assert unsafe["source_provenance"]["model_contribution"] == []
    assert "review_checklist" in unsafe["source_provenance"]["composed_fields"]


def test_missing_or_altered_snapshot_pauses_instead_of_inventing():
    incomplete = source_snapshot({key: value for key, value in RFQ_FACTS.items() if key != "item"})
    assert "item" in (facts_problem(incomplete) or "")

    altered = copy.deepcopy(_scenario().source_facts)
    altered["facts"]["item"] = "Gế Demo-E20"
    assert "thay đổi" in (facts_problem(altered) or "")
    with pytest.raises(SourceFactsError):
        compose_rfq(altered, {})

    wrong_version = copy.deepcopy(_scenario().source_facts)
    wrong_version["version"] = 99
    assert "phiên bản" in (facts_problem(wrong_version) or "").lower()


def test_composed_output_satisfies_the_declared_contract_and_export_is_consistent():
    output = compose_rfq(_scenario().source_facts, {})
    schema = schema_from_fields(_scenario().expected_output)
    assert contract_violations(output, schema) == ()

    rendered = _rfq_form_markdown(output)
    assert rendered is not None
    assert "| Tên hàng | Ghế Demo-E20 |" in rendered
    assert "| Số lượng | 20 |" in rendered
    assert "| Ngày hết hiệu lực báo giá |  |" in rendered
    assert "| Nhà cung cấp |  |" in rendered
    # The request date belongs in the email, not in a blank supplier cell.
    assert "06/11/2026" not in rendered


def test_composer_is_not_applied_to_tasks_without_a_registered_snapshot():
    assert compose_if_supported({"brief": "free text"}, {}) is None
    assert compose_if_supported({"source_facts": {"schema": "other/v1"}}, {}) is None


def test_provenance_does_not_claim_the_composed_document_is_model_text():
    output = compose_rfq(_scenario().source_facts, {})
    provenance = output["source_provenance"]
    assert provenance["composer"] == "rfq-deterministic-v1"
    assert provenance["confirmed"] is True
    assert provenance["sha256"] == _scenario().source_facts["sha256"]
    assert "không phải nguyên văn model" in provenance["note"]
    assert "review_checklist" in provenance["composed_fields"]


def test_content_check_catches_wrong_facts_blank_cells_and_approval_inversion():
    from ai_orchestrator.domain.rfq_source import rfq_content_problems

    snapshot = _scenario().source_facts
    output = compose_rfq(snapshot, {})
    assert rfq_content_problems(output, snapshot) == ()

    wrong_item = copy.deepcopy(output)
    wrong_item["quotation_form"]["item"] = "Gế Demo-E20"
    assert rfq_content_problems(wrong_item, snapshot)

    filled_supplier = copy.deepcopy(output)
    filled_supplier["quotation_form"]["response_fields"]["supplier"] = "Nhà cung cấp tự điền"
    assert rfq_content_problems(filled_supplier, snapshot)

    inverted = copy.deepcopy(output)
    inverted["approval_gates"]["before_purchase"]["checks"] = ["nội dung", "danh sách nhận"]
    assert rfq_content_problems(inverted, snapshot)

    claimed = copy.deepcopy(output)
    claimed["rfq_email"] = claimed["rfq_email"].replace("CHƯA GỬI", "ĐÃ GỬI")
    assert rfq_content_problems(claimed, snapshot)

    no_provenance = copy.deepcopy(output)
    del no_provenance["source_provenance"]
    assert rfq_content_problems(no_provenance, snapshot)
