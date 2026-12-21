"""Procurement templates contain usable inputs, never a model-visible gold answer."""

from datetime import date
from decimal import Decimal

from ai_orchestrator.application.scenarios import by_key, catalogue


def test_procurement_templates_have_direct_owner_contract_and_safe_scope():
    rows = {row["key"]: row for row in catalogue()}
    for key in ("procurement-quote-comparison",):
        scenario = by_key(key)
        assert scenario is not None
        row = rows[key]
        assert row["direct_owner"] is True
        assert row["synthetic"] is True
        assert row["agent_name"] == "Procurement Agent"
        assert row["task_type"] == "analysis"
        assert row["department"] == "procurement"
        assert row["information_scope"] == "provided_input_only"
        assert set(row["expected_output_schema"]["required"]) == set(scenario.expected_output)
        assert "expected_values" not in row
        for term in (
            "SYNTHETIC",
            "DỮ LIỆU GIẢ LẬP",
            "không gửi email",
            "không đặt hàng",
            "không thanh toán",
        ):
            assert term in row["goal"]
        assert "expected_values" not in row


def test_rfq_contains_comparable_quote_fields_and_review_gates():
    goal = by_key("procurement-rfq-draft").goal
    for term in (
        "20 ghế",
        "100 kg",
        "24 tháng",
        "16/11/2026",
        "26/10/2026",
        "30/10/2026",
        "06/11/2026",
        "Asia/Ho_Chi_Minh",
        "50.000.000 VND",
        "chưa VAT",
        "thuế suất",
        "vận chuyển/lắp ráp",
        "15 ngày lịch",
        "may@example.invalid",
        "la@example.invalid",
        "thumua@example.invalid",
        "bảng trống",
        "chưa được duyệt",
        "Chưa có người ký đơn hàng",
        "Ghế Demo-E20",
        "Ngày hết hiệu lực báo giá",
        "Trước khi xuất, tự kiểm tra",
        "không phải điều kiện trước khi hỏi giá",
        "Không tự thêm",
        "Email phải ghi rõ ngày dự kiến gửi 26/10/2026",
    ):
        assert term in goal

    fields = by_key("procurement-rfq-draft").expected_output
    assert fields["quotation_form"]["properties"]["item"] == {"const": "Ghế Demo-E20"}
    assert (
        "quotation_expiry_date"
        in fields["quotation_form"]["properties"]["response_fields"]["required"]
    )
    assert {"pattern": "26/10/2026"} in fields["rfq_email"]["allOf"]
    assert (
        fields["approval_gates"]["properties"]["before_rfq"]["properties"]["reviewer"]["const"]
        == "Trưởng nhóm Thu mua Demo"
    )


def test_comparison_inputs_support_independent_total_and_eligibility_calculation():
    goal = by_key("procurement-quote-comparison").goal
    # Independent oracle stays in tests, outside the catalogue given to the model.
    quotes = [
        ("A", "2.000.000", "1.000.000", date(2026, 11, 13), 24),
        ("B", "1.900.000", "2.000.000", date(2026, 11, 20), 24),
        ("C", "2.050.000", "0", date(2026, 11, 12), 36),
    ]
    eligible = []
    totals = []
    for vendor, unit, freight, delivery, warranty in quotes:
        assert f"{unit} VND/ghế" in goal
        assert f"cả lô {freight} VND" in goal
        assert delivery.strftime("%d/%m/%Y") in goal
        before_tax = 20 * Decimal(unit.replace(".", "")) + Decimal(freight.replace(".", ""))
        total = before_tax * Decimal("1.10")
        totals.append(total)
        if total <= 46_000_000 and delivery <= date(2026, 11, 16) and warranty >= 24:
            eligible.append((total, -warranty, delivery, vendor))
    assert totals == [45_100_000, 44_000_000, 45_100_000]
    assert [quote[-1] for quote in sorted(eligible)] == ["C", "A"]
    for amount in ("45.100.000", "44.000.000", "4.100.000"):
        assert amount not in goal
    for term in ("VAT 10%", "46.000.000 VND", "06/11/2026", "CHỜ PHÊ DUYỆT", "Chưa ai duyệt"):
        assert term in goal
    assert {row["key"] for row in catalogue()} == {
        "hr-interview-invitation",
        "hr-onboarding-checklist",
        "procurement-quote-comparison",
    }
    assert by_key("supplier-tender").direct_owner is False


def test_complete_procurement_scope_does_not_change_other_catalogue_contracts():
    scoped = {
        row["key"]: row["information_scope"] for row in catalogue() if "information_scope" in row
    }
    assert scoped == {
        "procurement-quote-comparison": "provided_input_only",
    }


def _usable_rfq_artifact():
    return {
        "rfq_email": (
            "BẢN NHÁP chưa gửi. Ngày dự kiến gửi 26/10/2026. Tiêu đề: RFQ-DEMO-2026-101, "
            "yêu cầu báo giá 20 Ghế Demo-E20. Kính gửi Mây Demo may@example.invalid và Lá Demo "
            "la@example.invalid, O-Nexus Demo kính mời quý đơn vị báo giá 20 ghế mới, lưng lưới, "
            "tay vịn điều chỉnh, tải trọng tối thiểu 100 kg, bảo hành tại chỗ tối thiểu 24 tháng, "
            "lắp ráp hoàn chỉnh. Không thay mẫu nếu chưa có xác nhận của Thu mua Demo. "
            "Giao đủ một lần tại kho Demo, số 100 đường Hư Cấu, TP.HCM trước hoặc trong "
            "16/11/2026. Kho nhận 08:30-17:00 Asia/Ho_Chi_Minh, thứ Hai đến thứ Sáu. "
            "Vui lòng phản hồi trước 17:00 ngày 30/10/2026, hiệu lực ít nhất đến 06/11/2026. "
            "Báo giá bằng VND, tách đơn giá, thành tiền chưa VAT, thuế suất, tiền VAT, "
            "phí vận chuyển/lắp ráp và thuế tương ứng, tổng thanh toán, ngày giao, bảo hành, "
            "sai khác kỹ thuật và điều kiện thanh toán. Đề nghị thanh toán 100% trong 15 ngày "
            "lịch sau nghiệm thu và nhận đủ hóa đơn hợp lệ; xin ghi chấp nhận hay đề xuất khác. "
            "Ngân sách dự kiến 50.000.000 VND gồm thuế/phí, chưa được duyệt. Liên hệ "
            "thumua@example.invalid. Đây là dữ liệu SYNTHETIC giả lập, không cam kết mua. "
            "Trưởng nhóm Thu mua Demo sẽ duyệt nội dung và danh sách nhận trước gửi RFQ. "
            "Kế toán kiểm tra thuế/ngân sách và xác định người duyệt mua, người ký trước mua."
        ),
        "quotation_form": {
            "item": "Ghế Demo-E20",
            "quantity": 20,
            "specifications": {
                "back": "lưng lưới",
                "armrests": "điều chỉnh",
                "minimum_load_kg": 100,
                "minimum_warranty_months": 24,
                "assembly": "hoàn chỉnh",
            },
            "response_fields": {
                key: ""
                for key in (
                    "supplier",
                    "unit_price_vnd_before_vat",
                    "goods_total_vnd_before_vat",
                    "goods_vat_rate",
                    "goods_vat_vnd",
                    "freight_assembly_vnd_before_vat",
                    "freight_assembly_vat_rate",
                    "freight_assembly_vat_vnd",
                    "grand_total_vnd",
                    "delivery_date",
                    "warranty",
                    "payment_terms",
                    "technical_deviations",
                    "quotation_expiry_date",
                )
            },
        },
        "review_checklist": [
            "Đối chiếu đủ 20 ghế đúng mẫu và thông số kỹ thuật đã yêu cầu.",
            "Kiểm tra hiệu lực báo giá ít nhất đến hết ngày 06/11/2026.",
            "Đối chiếu tổng thanh toán gồm đầy đủ thuế và phí vận chuyển.",
            "Xác nhận lịch giao đủ trước hoặc trong ngày 16/11/2026.",
            "Kiểm tra bảo hành tại chỗ tối thiểu 24 tháng và điều kiện thanh toán.",
        ],
        "approval_gates": {
            "before_rfq": {
                "reviewer": "Trưởng nhóm Thu mua Demo",
                "checks": ["nội dung", "danh sách nhận"],
            },
            "before_purchase": {
                "finance_reviewer": "Kế toán Demo",
                "checks": ["thuế", "ngân sách"],
                "purchase_approver": "chưa xác định",
                "order_signer": "chưa xác định",
            },
            "status": "chờ phê duyệt, chưa gửi RFQ, chưa đặt hàng",
        },
    }


def test_rfq_typed_contract_accepts_actual_independent_deliverable():
    from ai_orchestrator.domain.output_contract import contract_violations, schema_from_fields

    schema = schema_from_fields(by_key("procurement-rfq-draft").expected_output)
    assert contract_violations(_usable_rfq_artifact(), schema) == ()


def test_rfq_typed_contract_rejects_description_echo_and_empty_or_incomplete_deliverables():
    import copy

    from ai_orchestrator.domain.output_contract import contract_violations, schema_from_fields

    fields = by_key("procurement-rfq-draft").expected_output
    schema = schema_from_fields(fields)
    echo = {key: value["description"] for key, value in fields.items()}
    assert contract_violations(echo, schema)
    for field, value in (
        ("rfq_email", "Hãy viết RFQ theo brief"),
        ("quotation_form", {}),
        ("review_checklist", ["Kiểm tra báo giá"]),
        ("approval_gates", "Cần người có thẩm quyền phê duyệt"),
    ):
        output = copy.deepcopy(_usable_rfq_artifact())
        output[field] = value
        assert contract_violations(output, schema)
    output = _usable_rfq_artifact()
    del output["quotation_form"]["response_fields"]["quotation_expiry_date"]
    assert contract_violations(output, schema)
    output = _usable_rfq_artifact()
    output["approval_gates"]["before_rfq"]["reviewer"] = "Giám đốc Demo"
    assert contract_violations(output, schema)


def test_rfq_stays_hidden_until_the_acceptance_opt_in_is_enabled(monkeypatch):
    from ai_orchestrator.config.settings import reset_settings_cache

    try:
        monkeypatch.setenv("AO_PROCUREMENT_RFQ_ACCEPTANCE_ENABLED", "false")
        reset_settings_cache()
        assert "procurement-rfq-draft" not in {row["key"] for row in catalogue()}

        monkeypatch.setenv("AO_PROCUREMENT_RFQ_ACCEPTANCE_ENABLED", "true")
        reset_settings_cache()
        rows = {row["key"]: row for row in catalogue()}
        assert "procurement-rfq-draft" in rows
        assert rows["procurement-rfq-draft"]["source_facts"]["schema"] == "rfq-source-facts/v1"
    finally:
        monkeypatch.delenv("AO_PROCUREMENT_RFQ_ACCEPTANCE_ENABLED", raising=False)
        reset_settings_cache()
