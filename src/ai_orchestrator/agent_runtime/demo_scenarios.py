"""Deterministic, explicitly simulated outputs for the accepted demo templates.

The fake runtime is used by `make page` and by the offline browser gate. Its
generic answer is deliberately not shaped like any department's deliverable, so
a public template used to fail its output contract on the demo server. That made
the console unusable for the three templates the product exposes.

These fixtures are not model output and must never be presented as live
acceptance. A field-name match is not an identity: a custom brief can ask for
the same keys and mean something else entirely. Selection therefore requires the
server-owned identity stamped at task creation and re-derives it from the
catalogue here, so a missing, forged, or stale identity falls back to the
generic scripted output. Every field states that the document is a draft and
that no email, approval, order or payment happened.
"""

# ruff: noqa: E501, RUF001

from __future__ import annotations

from typing import Any

from ai_orchestrator.domain.demo_identity import demo_identity_matches
from ai_orchestrator.domain.output_contract import schema_from_fields

HR_INTERVIEW = "hr-interview-invitation"
HR_ONBOARDING = "hr-onboarding-checklist"
PROCUREMENT_COMPARISON = "procurement-quote-comparison"


def _interview() -> dict[str, Any]:
    return {
        "email_subject": "BẢN NHÁP – Thư mời phỏng vấn Nguyễn An – 28/10/2026",
        "email_body": """Chào anh/chị Nguyễn An,

O-Nexus Demo trân trọng mời anh/chị tham dự buổi phỏng vấn vòng đầu cho vị trí
Chuyên viên Thu mua.

- Thời gian: 09:00–09:45, thứ Tư ngày 28/10/2026 (múi giờ Asia/Ho_Chi_Minh).
- Hình thức: trực tiếp.
- Địa điểm: Phòng Demo A, tầng 2, số 100 đường Hư Cấu, TP.HCM.
- Người phỏng vấn: Trưởng nhóm Thu mua Demo.
- Nội dung chuẩn bị: CV và một ví dụ thực tế về xử lý báo giá chênh lệch. Không
  cần chuẩn bị giấy tờ cá nhân nhạy cảm.
- Vui lòng phản hồi trước 17:00 ngày 26/10/2026.
- Liên hệ: hr@example.invalid.

Đây là bản nháp do trợ lý HR soạn để người phụ trách kiểm tra. Thư chưa được gửi,
lịch chưa được xác nhận với ứng viên và chưa có quyết định tuyển dụng.

Trân trọng,
Bộ phận HR Demo""",
        "hr_checklist": """- [ ] Kiểm tra lại tên ứng viên, vị trí và toàn bộ lịch.
- [ ] Xác nhận phòng Demo A và người phỏng vấn còn trống.
- [ ] Gửi thư sau khi người phụ trách HR duyệt nội dung; ghi lại thời điểm gửi.
- [ ] Theo dõi phản hồi trước 17:00 ngày 26/10/2026.
- [ ] Nếu ứng viên không phản hồi, liên hệ qua hr@example.invalid và ghi chú.
- [ ] Không cập nhật trạng thái “đã xác nhận” cho đến khi có phản hồi thật.""",
        "limitations": """Bản nháp chưa gửi email, chưa xác nhận lịch với ứng viên và chưa tạo quyết
định tuyển dụng. Không có lời hứa về lương hay kết quả tuyển dụng.""",
    }


def _onboarding() -> dict[str, Any]:
    return {
        "preboarding": """- HR Demo: xác nhận hồ sơ, ngày bắt đầu và đầu mối liên hệ; chưa hoàn tất hồ sơ nhân sự.
- Quản lý trực tiếp: xác nhận kế hoạch tuần đầu và phạm vi quyền truy cập cần thiết.
- IT Demo: chỉ cấp tài khoản sau khi có yêu cầu và phê duyệt của quản lý; chưa tạo tài khoản.
- HR/Quản lý: chuẩn bị chỗ ngồi, thiết bị và lịch giới thiệu; ghi bằng chứng bàn giao.
- Nhân sự mới: đọc hướng dẫn an toàn, bảo mật và quy trình mua hàng trước ngày đầu.""",
        "seven_day_plan": """Ngày 1 – Thứ Hai 02/11/2026: giới thiệu và an toàn.
  Mục tiêu: hiểu cơ cấu, nội quy và kênh báo sự cố. Hành động: gặp HR, quản lý và
  đầu mối an toàn; tham quan khu vực làm việc. Owner: HR Demo và quản lý trực tiếp.
  Bằng chứng: biên bản giới thiệu, danh mục tài liệu đã đọc. Kiểm tra: nhân sự mới
  giải thích được kênh báo sự cố.

Ngày 2 – Thứ Ba 03/11/2026: chính sách bảo mật và quyền truy cập.
  Mục tiêu: biết dữ liệu nào được phép dùng và ai phê duyệt quyền. Hành động: đọc
  chính sách, lập yêu cầu quyền tối thiểu. Owner: HR Demo, IT Demo và quản lý.
  Bằng chứng: yêu cầu quyền đã được duyệt. Kiểm tra: không có tài khoản nào được
  cấp trước phê duyệt.

Ngày 3 – Thứ Tư 04/11/2026: quy trình đề nghị mua.
  Mục tiêu: hiểu bước đề nghị, phê duyệt và bằng chứng. Hành động: đi qua một hồ sơ
  giả lập cùng Procurement. Owner: Procurement Demo. Bằng chứng: hồ sơ mẫu có đủ
  bước. Kiểm tra: phân biệt được đề nghị với đơn mua đã phát hành.

Ngày 4 – Thứ Năm 05/11/2026: so sánh báo giá giả lập.
  Mục tiêu: tính đúng tổng chi phí và điều kiện bắt buộc. Hành động: làm bài tập
  với ba báo giá hư cấu. Owner: Procurement Demo. Bằng chứng: bảng tính có công
  thức. Kiểm tra: không tự áp thuế hoặc tuyên bố đã chọn nhà cung cấp.

Ngày 5 – Thứ Sáu 06/11/2026: phối hợp QA.
  Mục tiêu: hiểu điểm kiểm soát chất lượng trong hồ sơ mua hàng. Hành động: quan
  sát một cuộc rà soát mẫu cùng QA Demo. Owner: QA Demo. Bằng chứng: ghi chú các
  điểm kiểm tra. Kiểm tra: nêu được khi nào cần chuyển QA.

Ngày 6 – Thứ Hai 09/11/2026: thực hành hồ sơ mua hàng giả lập.
  Mục tiêu: tự hoàn thành một hồ sơ không có giao dịch thật. Hành động: chuẩn bị
  hồ sơ, tự kiểm tra và nhờ người hướng dẫn rà soát. Owner: nhân sự mới và
  Procurement Demo. Bằng chứng: hồ sơ đã rà soát. Kiểm tra: không phát hành đơn,
  không thanh toán, không gửi email ra ngoài.

Ngày 7 – Thứ Ba 10/11/2026: phản hồi và kế hoạch tiếp theo.
  Mục tiêu: tổng kết tuần đầu và xác định nhu cầu đào tạo. Hành động: họp với quản
  lý, ghi điểm còn thiếu và đề xuất hỗ trợ. Owner: quản lý trực tiếp và HR Demo.
  Bằng chứng: biên bản cuộc họp. Kiểm tra: có kế hoạch học tiếp và không kết luận
  thử việc.""",
        "approval_gates": """- Quản lý trực tiếp phê duyệt kế hoạch tuần đầu và phạm vi quyền truy cập.
- IT Demo chỉ cấp tài khoản sau phê duyệt; đây là việc dự kiến, chưa thực hiện.
- HR Demo giữ quyết định nhân sự; tài liệu này không phải quyết định tuyển dụng.
- Mọi thay đổi quyền truy cập phải có yêu cầu và bằng chứng phê duyệt.""",
        "review_questions": """- Nhân sự mới có giải thích đúng kênh báo sự cố và quy tắc bảo mật không?
- Hồ sơ mua hàng giả lập có phân biệt rõ đề nghị, phê duyệt và đơn mua không?
- Quyền truy cập đã cấp có đúng phạm vi tối thiểu và có bằng chứng phê duyệt không?
- Điểm nào cần đào tạo thêm trong 30 ngày tới?
- Có hành động nào bị hiểu nhầm là đã hoàn tất, đã gửi hoặc đã thanh toán không?""",
    }


def _comparison() -> dict[str, Any]:
    return {
        "cost_comparison": """| Nhà cung cấp | Đơn giá (VND) | Tiền hàng 20 ghế | Phí VC/lắp ráp | Tổng trước VAT | VAT 10% | Tổng thanh toán | Ngày giao | Bảo hành |
|---|---:|---:|---:|---:|---:|---:|---|---:|
| A – Mây Demo (DEMO-A) | 2.000.000 | 40.000.000 | 1.000.000 | 41.000.000 | 4.100.000 | 45.100.000 | 13/11/2026 | 24 tháng |
| B – Lá Demo (DEMO-B) | 1.900.000 | 38.000.000 | 2.000.000 | 40.000.000 | 4.000.000 | 44.000.000 | 20/11/2026 | 24 tháng |
| C – Sương Demo (DEMO-C) | 2.050.000 | 41.000.000 | 0 | 41.000.000 | 4.100.000 | 45.100.000 | 12/11/2026 | 36 tháng |

Công thức: tiền hàng = 20 × đơn giá; tổng trước VAT = tiền hàng + phí; VAT =
10% × tổng trước VAT; tổng thanh toán = tổng trước VAT + VAT. Ngân sách tối đa
46.000.000 VND. Còn lại: A 900.000; B 2.000.000; C 900.000 VND.""",
        "eligibility": """| Nhà cung cấp | ≤ 46.000.000 | Giao ≤ 16/11/2026 | Bảo hành ≥ 24 tháng | Kết quả |
|---|---|---|---|---|
| A | Đạt (45.100.000) | Đạt (13/11) | Đạt (24) | Đủ điều kiện |
| B | Đạt (44.000.000) | Không đạt (20/11) | Đạt (24) | Loại |
| C | Đạt (45.100.000) | Đạt (12/11) | Đạt (36) | Đủ điều kiện |

B rẻ nhất nhưng giao sau hạn bắt buộc, nên bị loại. A và C cùng tổng thanh toán;
theo tiêu chí ưu tiên bảo hành dài hơn, C được đề xuất.""",
        "recommendation": """ĐỀ XUẤT CHỜ PHÊ DUYỆT: chọn C – Sương Demo (DEMO-C), tổng thanh toán
45.100.000 VND, giao 12/11/2026, bảo hành 36 tháng. Phương án dự phòng: A – Mây
Demo, cùng tổng thanh toán, giao 13/11/2026, bảo hành 24 tháng.

Chưa có nhà cung cấp nào trúng thầu, chưa phát hành đơn mua và chưa thanh toán.
Đề xuất chỉ có hiệu lực sau khi các cổng duyệt bên dưới hoàn tất.""",
        "risks_and_approvals": """- Hiệu lực báo giá đến hết 06/11/2026. Nếu đơn mua chưa được phát hành trước
  hạn, phải xác nhận lại giá, phí, VAT, ngày giao và bảo hành với nhà cung cấp.
- Cần Trưởng nhóm Thu mua Demo rà soát nội dung và điều kiện.
- Cần Kế toán Demo xác nhận thuế, ngân sách và hóa đơn.
- Cần Giám đốc Vận hành Demo ký duyệt mua trước khi phát hành đơn.
- Chưa ai phê duyệt; không tuyên bố đã mua, đã đặt hàng hay đã thanh toán.""",
    }


_FIXTURES = {
    HR_INTERVIEW: _interview,
    HR_ONBOARDING: _onboarding,
    PROCUREMENT_COMPARISON: _comparison,
}


def scenario_demo_output(
    identity: object,
    goal: object,
    schema: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a simulated deliverable only for an exact accepted identity.

    The identity must be the server-stamped mapping for a fixture-backed
    catalogue entry, and it is re-derived and re-compared here against the
    canonical goal and schema. A task with no identity, a forged one, a changed
    goal, or a different declared contract gets `None` and the caller falls back
    to generic scripted output. Field names alone are never an identity.
    """
    from ai_orchestrator.application.scenarios import by_key

    if not isinstance(identity, dict):
        return None
    key = identity.get("key")
    if not isinstance(key, str) or key not in _FIXTURES:
        return None
    scenario = by_key(key)
    if scenario is None:
        return None
    canonical_schema = schema_from_fields(scenario.expected_output)
    if not isinstance(goal, str) or goal != scenario.goal:
        return None
    if schema != canonical_schema:
        return None
    if not demo_identity_matches(
        identity,
        key=scenario.key,
        goal=scenario.goal,
        schema=canonical_schema,
    ):
        return None
    output = _FIXTURES[key]()
    output["scripted"] = True
    output["simulation_note"] = (
        "Đầu ra mô phỏng của provider kiểm thử; không phải lần nghiệm thu live."
    )
    return output
