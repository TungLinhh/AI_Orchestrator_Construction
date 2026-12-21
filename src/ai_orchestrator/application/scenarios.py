"""Real pieces of work, written out in full so an agent can actually do them.

The "Give work" form took a free-text goal and a choice of agent. That is a
developer interface: it asks the person using it to know both what work exists
and who does it, which is exactly the two things the organisation exists to hold.

So the work is written here -- a purchase requisition with a supplier and an
amount, a CV with a history, a customer with a complaint -- and handed over
whole. Three reasons that matters:

* **An agent can finish one.** "Reconcile the tender documents" names a task with
  no document, no supplier and no amount, so the only completion available is
  prose about the absence of documents. A requisition for 47,000,000 VND of
  steel against a named supplier can be checked against a limit, and the answer
  is a decision rather than a sentence.
* **The work has a home.** Each scenario names the department that owns it, which
  is what makes the three-tier delegation worth running: the CEO cannot do this,
  the office cannot do this, and the department can.
* **The artefacts come from the data, not from the imagination.** A quote that
  invents a supplier is not wrong in an interesting way -- it is wrong in the way
  that matters, which is a reviewer approving a purchase against a supplier who
  does not exist.

Every amount is fictional, every person is fictional, and every document id is in
the reserved-looking range so nobody mistakes the corpus for a record of a real
company.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ai_orchestrator.domain.output_contract import schema_from_fields
from ai_orchestrator.domain.rfq_source import source_snapshot
from ai_orchestrator.domain.template_source import (
    HR_INTERVIEW_SCHEMA,
    HR_ONBOARDING_SCHEMA,
    PROCUREMENT_QUOTES_SCHEMA,
    template_snapshot,
)
from ai_orchestrator.seed import DEPARTMENTS as _SEED_DEPARTMENTS


@dataclass(frozen=True, slots=True)
class Scenario:
    """One piece of work, complete enough that finishing it is possible.

    `expected_output` is not decoration: it is the contract the run is held to,
    and it is the reason a stage can fail for producing the wrong thing. A task
    with no declared output can be "completed" by writing anything at all, which
    is how a platform learns to say yes to work it did not do.
    """

    key: str
    title: str
    #: Vietnamese, because the people reading the board are the people this is
    #: for, and a demo written only in the language of the codebase is a demo
    #: its own authors are the only audience for.
    goal: str
    #: Which department owns it. Drives the delegation the run should perform,
    #: and is checked afterwards -- a run that finished without reaching this
    #: department has not demonstrated anything.
    department: str
    #: The office that department reports to. Stated rather than looked up, and
    #: the reason is worth being plain about: the scripted runner below routes
    #: from this field, so it is told the answer rather than finding it. Finding
    #: it is the live model's job, and the two are not claimed to be the same
    #: thing -- this harness proves the chain reaches the owning department and
    #: that the department produces its declared output. It does not prove a
    #: model picks the right office, and nothing here should be read as saying it
    #: does. Left out, the fallback picked whichever name sorted first, and all
    #: seven scenarios went to Back Office and then Finance regardless of what
    #: they were about.
    office: str
    task_type: str = "analysis"
    expected_output: dict[str, object] = field(default_factory=dict)
    #: Facts a run needs that are not otherwise in the database.
    context: dict[str, object] = field(default_factory=dict)
    #: Shown on the picker. Says what a person would expect to come back.
    deliverable: str = ""
    #: What the **chief** is asked, in one line, with no data in it.
    #:
    #: Separate from `goal` on purpose, and the separation is load-bearing. `goal`
    #: is the material a department works from -- the policy, the three amounts. Hand
    #: that to the chief and the chief answers it: two consecutive real-model runs
    #: failed with `no_delegation` because the cheapest answer to "here is the
    #: policy and here are the three claims, decide" is to decide. The chief has
    #: to be given something it *cannot* answer alone, or the first tier of the
    #: organisation is decorative.
    objective: str = ""
    #: The first draft that must stop for a human before later stages can run.
    human_review_field: str = ""
    #: Every scenario is fictional data, so no run is mistaken for a real
    #: company's record and no gold answer is treated as production truth.
    synthetic: bool = True
    #: Ready-to-run department work bypasses the hierarchy demonstration.
    direct_owner: bool = False
    #: Complete examples may narrow execution to their supplied brief and calculator.
    information_scope: Literal["provided_input_only"] | None = None
    #: A versioned source snapshot the platform composes factual output from.
    #: Empty for scenarios whose source lives only in the free-text brief.
    source_facts: dict[str, object] = field(default_factory=dict)


#: The catalogue. Ordered so the cheapest, most self-contained work comes first:
#: it is what a person should run first, because it is the one most likely to
#: work first time.
SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        key="hr-interview-invitation",
        title="HR · Demo: soạn thư mời phỏng vấn",
        department="hr",
        office="back-office",
        direct_owner=True,
        task_type="analysis",
        source_facts=template_snapshot(HR_INTERVIEW_SCHEMA),
        objective="Soạn thư mời phỏng vấn và checklist xác nhận từ brief đầy đủ.",
        goal=(
            "DỮ LIỆU GIẢ LẬP — mọi người, tổ chức và địa chỉ sau đều là hư cấu. "
            "Bạn là trợ lý HR; chỉ soạn thảo, không gửi email hay xác nhận lịch thay người. "
            "Viết tiếng Việt.\n\n"
            "Công ty thử nghiệm O-Nexus Demo tuyển Chuyên viên Thu mua. Ứng viên Nguyễn An "
            "đã được người phụ trách HR demo duyệt mời vòng phỏng vấn đầu; "
            "không có quyết định tuyển. "
            "Lịch được quản lý xác nhận: 09:00-09:45 ngày 28/10/2026, múi giờ Asia/Ho_Chi_Minh. "
            "Hình thức trực tiếp, Phòng Demo A, tầng 2, số 100 đường Hư Cấu, TP.HCM. "
            "Người phỏng vấn: Trưởng nhóm Thu mua Demo; liên hệ hr@example.invalid. "
            "Ứng viên phản hồi trước 17:00 ngày 26/10/2026; chuẩn bị CV và ví dụ một lần xử lý "
            "báo giá chênh lệch, không cần giấy tờ cá nhân nhạy cảm.\n\n"
            "Trả sản phẩm dùng được ngay để người HR kiểm tra: email có tiêu đề, chào hỏi, "
            "vị trí, lịch/múi giờ/địa điểm, thời lượng, chuẩn bị, hạn phản hồi và liên hệ; "
            "checklist HR xác nhận lịch và nhận phản hồi; lưu ý đây là bản nháp chưa gửi. "
            "Giữ đúng các dữ kiện, không hứa mức lương hoặc đã tuyển dụng."
        ),
        expected_output={
            "email_subject": "Tiêu đề thư mời phỏng vấn bằng tiếng Việt",
            "email_body": "Toàn văn email bản nháp đầy đủ thông tin trong brief",
            "hr_checklist": "Checklist xác nhận và theo dõi phản hồi của HR",
            "limitations": "Phạm vi bản nháp và các hành động chưa thực hiện",
        },
        deliverable="Email bản nháp đầy đủ + checklist HR; chưa gửi email, chưa quyết định tuyển.",
    ),
    Scenario(
        key="hr-onboarding-checklist",
        title="HR · Demo: lập checklist hội nhập 7 ngày",
        department="hr",
        office="back-office",
        direct_owner=True,
        task_type="analysis",
        source_facts=template_snapshot(HR_ONBOARDING_SCHEMA),
        objective="Lập kế hoạch hội nhập 7 ngày làm việc với người phụ trách và bằng chứng.",
        goal=(
            "DỮ LIỆU GIẢ LẬP — không phải hồ sơ nhân sự thật. Chỉ lập kế hoạch nội bộ bằng "
            "tiếng Việt, không tạo tài khoản, không gửi thư "
            "và không khai đã hoàn tất công việc.\n\n"
            "Nhân sự demo Lê Bình, vị trí Chuyên viên Thu mua, bắt đầu thứ Hai 02/11/2026 "
            "tại văn phòng Demo TP.HCM; làm thứ Hai-thứ Sáu, 08:30-17:30, giờ Việt Nam. "
            "Quản lý trực tiếp là Trưởng nhóm Thu mua Demo; HR Demo phụ trách hồ sơ và hội nhập; "
            "IT Demo phụ trách cấp tài khoản khi có yêu cầu và phê duyệt của quản lý; QA Demo "
            "phụ trách hướng dẫn quy trình chất lượng. Người quản lý xác nhận kế hoạch và quyền "
            "truy cập, HR giữ quyết định nhân sự. "
            "Không có mật khẩu hoặc dữ liệu khách hàng thật.\n\n"
            "Yêu cầu bảy ngày làm việc đầu: ngày 1 giới thiệu và an toàn; ngày 2 chính sách "
            "bảo mật và quyền truy cập; ngày 3 quy trình đề nghị mua; ngày 4 so sánh báo giá "
            "giả lập; ngày 5 phối hợp QA; ngày 6 thực hành hồ sơ mua hàng giả lập; ngày 7 "
            "quản lý phản hồi và xác nhận nhu cầu đào tạo tiếp.\n\n"
            "Xuất kế hoạch từng ngày có ngày lịch, mục tiêu, hành động cụ thể, người phụ trách, "
            "bằng chứng cần ghi và tiêu chí kiểm tra. Thêm checklist chuẩn bị trước ngày đầu, "
            "các điểm chờ phê duyệt và câu hỏi kiểm tra cuối kỳ. Mọi hành động đang ở trạng thái "
            "dự kiến/chưa thực hiện; không tự quyết định quyền truy cập hay kết quả thử việc."
        ),
        expected_output={
            "preboarding": "Checklist chuẩn bị trước ngày đầu với người phụ trách",
            "seven_day_plan": "Đủ bảy ngày làm việc, ngày lịch, owner, hành động và bằng chứng",
            "approval_gates": "Các việc phải chờ quản lý hoặc HR xác nhận",
            "review_questions": "Câu hỏi kiểm tra và nhu cầu hỗ trợ sau bảy ngày",
        },
        deliverable=(
            "Kế hoạch 7 ngày làm việc có owner, bằng chứng và điểm chờ duyệt; chưa thực thi."
        ),
    ),
    Scenario(
        key="procurement-rfq-draft",
        information_scope="provided_input_only",
        source_facts=source_snapshot(),
        title="Thu mua · Demo: soạn yêu cầu báo giá RFQ",
        department="procurement",
        office="front-office",
        direct_owner=True,
        objective="Soạn RFQ có thông số, bảng trả giá và checklist duyệt trước khi gửi.",
        goal=(
            "SYNTHETIC / DỮ LIỆU GIẢ LẬP. Mọi đơn vị, người và địa chỉ đều hư cấu. "
            "Chỉ soạn tiếng Việt, không gửi email, không đặt hàng, không thanh toán.\n\n"
            "O-Nexus Demo cần RFQ-DEMO-2026-101 cho 20 ghế Demo-E20 mới, ghế xoay lưng lưới, "
            "tay vịn điều chỉnh, tải trọng tối thiểu 100 kg, bảo hành tại chỗ tối thiểu "
            "24 tháng, lắp ráp hoàn chỉnh. Giao một lần, đủ số lượng tại kho Demo, "
            "số 100 đường Hư Cấu, TP.HCM trước hoặc trong 16/11/2026. "
            "Kho nhận 08:30-17:00 Asia/Ho_Chi_Minh từ thứ Hai đến thứ Sáu. "
            "Không thay mẫu nếu chưa có xác nhận của Thu mua Demo.\n\n"
            "Dự kiến gửi 26/10/2026; hạn nhận báo giá 17:00 ngày 30/10/2026 "
            "Asia/Ho_Chi_Minh. Người nhận dự kiến Mây Demo tại may@example.invalid và "
            "Lá Demo tại la@example.invalid; bên mua thumua@example.invalid. "
            "Báo giá bằng VND, hiệu lực ít nhất đến 06/11/2026, nêu đơn giá chưa VAT, "
            "thành tiền, thuế suất và tiền VAT, phí vận chuyển/lắp ráp chưa VAT và VAT "
            "tương ứng, tổng thanh toán cả thuế/phí, ngày giao, bảo hành và sai khác kỹ thuật. "
            "Không tự áp thuế suất khi chưa nhận báo giá. Đề nghị thanh toán 100% trong "
            "15 ngày lịch sau nghiệm thu và nhận đủ hóa đơn hợp lệ; yêu cầu nhà cung cấp "
            "ghi rõ chấp nhận hay đề xuất khác.\n\n"
            "Ngân sách dự kiến tối đa 50.000.000 VND gồm mọi thuế/phí, chưa được duyệt. "
            "Trưởng nhóm Thu mua Demo duyệt nội dung và danh sách nhận trước khi gửi. "
            "Kế toán Demo kiểm tra thuế và ngân sách trước trình người có thẩm quyền duyệt mua. "
            "Phân biệt trình tự: trước khi hỏi giá/gửi RFQ chỉ cần Trưởng nhóm Thu mua Demo "
            "duyệt nội dung và danh sách nhận theo brief này. Kiểm tra thuế/ngân sách và "
            "xác định người có thẩm quyền duyệt mua, người ký đơn hàng là bước trước khi "
            "mua/phát hành đơn hàng, không phải điều kiện trước khi hỏi giá. Không tự thêm "
            "quy tắc thẩm quyền hoặc điều kiện chặn gửi RFQ. "
            "Chưa có người ký đơn hàng được chỉ định. Trả email RFQ có tiêu đề và toàn văn, "
            "bảng trống để nhà cung cấp điền đủ dữ liệu so sánh, checklist kiểm tra báo giá "
            "và các điểm chờ duyệt. Trong bảng trả giá, ghi chính xác tên hàng Ghế Demo-E20, "
            "số lượng 20 và thông số đã cho; để trống phần nhà cung cấp cần trả lời. "
            "Bảng bắt buộc có trường Ngày hết hiệu lực báo giá để nhà cung cấp điền, "
            "kèm yêu cầu hiệu lực ít nhất đến 06/11/2026. Trước khi xuất, tự kiểm tra "
            "email và bảng cùng ghi đúng Ghế Demo-E20, đủ thông số, số lượng, hạn nhận, "
            "ngày hết hiệu lực, thuế/phí, giao hàng, thanh toán và điểm chờ duyệt. "
            "Email phải ghi rõ ngày dự kiến gửi 26/10/2026; checklist tách bước duyệt trước "
            "gửi RFQ với bước rà soát/phê duyệt trước mua, đúng trình tự trên. "
            "Sửa mọi sai khác hoặc thiếu trường trước khi trả kết quả. "
            "Ghi bản nháp chưa gửi, không hứa mua hoặc suy diễn đã cấp vốn. "
            "Xuất JSON theo schema: rfq_email là toàn văn email thực tế; quotation_form là "
            "object item/quantity/specifications/response_fields, response_fields giữ các ô "
            "trả lời rỗng theo schema, quotation_expiry_date là ô ngày hết hiệu lực báo giá. "
            "review_checklist là mảng ít nhất năm thao tác kiểm tra cụ thể. approval_gates "
            "là object before_rfq/before_purchase/status theo đúng trình tự nguồn. "
            "Không chép mô tả trường làm kết quả; phải soạn sản phẩm hoàn chỉnh. "
            "Với các trường const, sao chép chính xác giá trị từ schema, gồm dấu tiếng Việt. "
            "Chỉ dùng tiếng Việt ngoài mã trường, tên riêng và đơn vị kỹ thuật. "
            "Không bổ sung quy tắc phê duyệt hay hạn chế sử dụng biểu mẫu ngoài brief."
        ),
        expected_output={
            "rfq_email": {
                "description": "Email RFQ bản nháp đầy đủ, có tiêu đề và ngày dự kiến gửi",
                "type": "string",
                "minLength": 900,
                "allOf": [
                    {"pattern": fact}
                    for fact in (
                        "RFQ-DEMO-2026-101",
                        "26/10/2026",
                        "30/10/2026",
                        "06/11/2026",
                        "16/11/2026",
                        "Demo-E20",
                        "Asia/Ho_Chi_Minh",
                        "chưa gửi",
                    )
                ],
            },
            "quotation_form": {
                "description": "Biểu mẫu báo giá thực tế, giữ dữ kiện hàng và để trống câu trả lời",
                "type": "object",
                "additionalProperties": False,
                "required": ["item", "quantity", "specifications", "response_fields"],
                "properties": {
                    "item": {"const": "Ghế Demo-E20"},
                    "quantity": {"const": 20},
                    "specifications": {
                        "type": "object",
                        "required": [
                            "back",
                            "armrests",
                            "minimum_load_kg",
                            "minimum_warranty_months",
                            "assembly",
                        ],
                        "additionalProperties": False,
                        "properties": {
                            "back": {"const": "lưng lưới"},
                            "armrests": {"const": "điều chỉnh"},
                            "minimum_load_kg": {"const": 100},
                            "minimum_warranty_months": {"const": 24},
                            "assembly": {"const": "hoàn chỉnh"},
                        },
                    },
                    "response_fields": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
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
                        ],
                        "properties": {
                            key: {"const": ""}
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
                },
            },
            "review_checklist": {
                "description": "Checklist kiểm tra báo giá cụ thể, không chép chỉ dẫn",
                "type": "array",
                "minItems": 5,
                "uniqueItems": True,
                "items": {"type": "string", "minLength": 35},
            },
            "approval_gates": {
                "description": "Trình tự trước RFQ và trước mua; chưa xác định người ký",
                "type": "object",
                "additionalProperties": False,
                "required": ["before_rfq", "before_purchase", "status"],
                "properties": {
                    "before_rfq": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["reviewer", "checks"],
                        "properties": {
                            "reviewer": {"const": "Trưởng nhóm Thu mua Demo"},
                            "checks": {"const": ["nội dung", "danh sách nhận"]},
                        },
                    },
                    "before_purchase": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "finance_reviewer",
                            "checks",
                            "purchase_approver",
                            "order_signer",
                        ],
                        "properties": {
                            "finance_reviewer": {"const": "Kế toán Demo"},
                            "checks": {"const": ["thuế", "ngân sách"]},
                            "purchase_approver": {"const": "chưa xác định"},
                            "order_signer": {"const": "chưa xác định"},
                        },
                    },
                    "status": {"const": "chờ phê duyệt, chưa gửi RFQ, chưa đặt hàng"},
                },
            },
        },
        deliverable="RFQ bản nháp + bảng trả giá + checklist; chưa gửi hoặc cam kết mua.",
    ),
    Scenario(
        key="procurement-quote-comparison",
        information_scope="provided_input_only",
        source_facts=template_snapshot(PROCUREMENT_QUOTES_SCHEMA),
        title="Thu mua · Demo: so sánh báo giá và đề xuất chờ duyệt",
        department="procurement",
        office="front-office",
        direct_owner=True,
        objective="Chuẩn hóa tổng chi phí ba báo giá và đề xuất theo điều kiện bắt buộc.",
        goal=(
            "SYNTHETIC / DỮ LIỆU GIẢ LẬP. Mọi nhà cung cấp và chính sách là hư cấu, "
            "không phải hướng dẫn thuế hay thẩm quyền thực tế. Chỉ phân tích tiếng Việt, "
            "không gửi email, không đặt hàng, không thanh toán và không tuyên bố đã duyệt.\n\n"
            "Hồ sơ DEMO-CMP-2026-102 ngày 02/11/2026 mua một lô 20 ghế Demo-E20. "
            "Cả ba nhà cung cấp xác nhận cùng mẫu, hàng mới, lưng lưới, tay vịn điều chỉnh, "
            "tải trọng 100 kg, lắp ráp hoàn chỉnh, bảo hành tại chỗ. Cùng địa điểm kho Demo "
            "TP.HCM. Ngày giao dưới đây được cam kết nếu đơn mua được người có thẩm quyền "
            "phát hành chậm nhất 06/11/2026. Chưa có đơn mua nào được phát hành.\n\n"
            "Tất cả giá bằng VND, chưa VAT. Trong bài toán giả lập này VAT 10% áp dụng cho "
            "cả tiền hàng và phí vận chuyển/lắp ráp; không phí khác, không chiết khấu. "
            "A: Mây Demo, mã DEMO-A, đơn giá 2.000.000 VND/ghế; phí vận chuyển/lắp ráp "
            "cả lô 1.000.000 VND; giao 13/11/2026; bảo hành 24 tháng. "
            "B: Lá Demo, mã DEMO-B, đơn giá 1.900.000 VND/ghế; phí vận chuyển/lắp ráp "
            "cả lô 2.000.000 VND; giao 20/11/2026; bảo hành 24 tháng. "
            "C: Sương Demo, mã DEMO-C, đơn giá 2.050.000 VND/ghế; phí vận chuyển/lắp ráp "
            "cả lô 0 VND; giao 12/11/2026; bảo hành 36 tháng. "
            "Cả ba báo giá hiệu lực đến hết 06/11/2026, thanh toán 100% trong 15 ngày lịch "
            "sau nghiệm thu và nhận đủ hóa đơn hợp lệ, không đặt cọc.\n\n"
            "Điều kiện bắt buộc: tổng thanh toán cả lô không quá 46.000.000 VND, giao đủ "
            "trước hoặc trong 16/11/2026, bảo hành tối thiểu 24 tháng. Loại khỏi danh sách "
            "đề xuất nếu vi phạm bất kỳ điều kiện nào. Trong số còn lại ưu tiên tổng thanh toán "
            "thấp nhất; nếu bằng nhau chọn bảo hành dài hơn, nếu vẫn bằng chọn ngày giao sớm hơn. "
            "Không dùng thang điểm tự đặt.\n\n"
            "Tính từng báo giá: số lượng nhân đơn giá, tiền hàng cộng phí trước thuế, VAT, "
            "tổng thanh toán và phần ngân sách còn lại, ghi công thức để kiểm tra. Bảng so sánh "
            "cả ba có giá, ngày giao, bảo hành, thanh toán và đạt/không đạt từng điều kiện. "
            "Giải thích lựa chọn và phương án dự phòng. Nêu rủi ro lỡ hạn 06/11/2026 và việc "
            "cần xác nhận lại khi đó. Chính sách demo yêu cầu Trưởng nhóm Thu mua Demo rà soát, "
            "Kế toán Demo xác nhận thuế/ngân sách, Giám đốc Vận hành Demo ký duyệt mua. "
            "Chưa ai duyệt. Kết thúc bằng đề xuất CHỜ PHÊ DUYỆT và checklist hồ sơ cần ký, "
            "không tuyên bố trúng thầu."
        ),
        expected_output={
            "cost_comparison": "Bảng ba báo giá với công thức, VAT và tổng thanh toán",
            "eligibility": "Kiểm tra từng điều kiện bắt buộc cho từng nhà cung cấp",
            "recommendation": "Đề xuất và dự phòng theo thứ tự tiêu chí, còn chờ duyệt",
            "risks_and_approvals": "Rủi ro hạn hiệu lực và checklist rà soát, ký duyệt",
        },
        deliverable="Bảng giá đã thuế/phí, điều kiện, đề xuất và dự phòng chờ duyệt.",
    ),
    Scenario(
        key="expense-policy",
        objective=(
            "Quyết định duyệt hay từ chối 3 khoản chi này theo chính sách của "
            "công ty, và nêu rõ khoản nào cần cấp trên."
        ),
        office="back-office",
        title="Chấm nhận 3 khoản chi vượt hạn mức",
        goal=(
            "Kiểm tra 3 khoản chi dưới đây so với chính sách chi phí của công ty, "
            "và đề xuất duyệt hoặc từ chối từng khoản kèm lý do.\n\n"
            "Chính sách: mỗi khoản dưới 5.000.000 VND không cần duyệt; "
            "từ 5.000.000 đến 20.000.000 VND cần trưởng bộ phận duyệt; "
            "trên 20.000.000 VND phải có Giám đốc điều hành duyệt.\n\n"
            "1. Công ty Minh Châu, hóa đơn thuê xe 6 tháng: 3.600.000 VND, "
            "có đơn vị cung cấp, đủ chứng từ.\n"
            "2. Văn phòng pháp luật, phí tư vấn hợp đồng nhà thầu Bãi Trầm: "
            "32.000.000 VND, có hợp đồng.\n"
            "3. Cửa hàng Kiên Phát, tiền thuê kho hàng quý II: 18.500.000 VND, "
            "thiếu hợp đồng thuê kho."
        ),
        department="finance",
        task_type="decision",
        expected_output={
            "verdicts": "mỗi khoản: duyệt / duyệt có điều kiện / từ chối",
            "reason": "lý do theo chính sách",
        },
        deliverable="Quyết định 3 khoản, mỗi khoản một dòng kèm lý do",
        context={"policy": "5tr duyệt trưởng; >20tr duyệt GĐH", "currency": "VND"},
    ),
    Scenario(
        key="supplier-tender",
        objective=("Chọn nhà thầu cho gói thiết bị điều hòa dự án Bãi Trầm, nêu lý do và rủi ro."),
        office="front-office",
        title="So sánh 3 báo giá thiết bị HVAC",
        goal=(
            "So sánh 3 báo giá thiết bị điều hòa cho dự án Bãi Trầm và "
            "đề xuất nhà thầu trúng thầu.\n\n"
            "Báo giá A — Công ty Cơ Điện Hải Phòng: 1.240.000.000 VND, "
            "bảo hành 3 năm, giao 45 ngày.\n"
            "Báo giá B — Công ty Điện Lạnh Việt: 1.180.000.000 VND, bảo hành 2 năm, giao 60 ngày.\n"
            "Báo giá C — Công ty Toàn Cầu: 1.090.000.000 VND, bảo hành 2 năm, giao 90 ngày.\n\n"
            "Tiêu chí theo thứ tự ưu tiên: giá, bảo hành, thời gian giao. "
            "Nêu rõ điểm mạnh và điểm yếu của lựa chọn đề xuất."
        ),
        department="procurement",
        task_type="decision",
        expected_output={
            "winner": {
                "description": "mã báo giá được chọn",
                "type": "string",
                "enum": ["A", "B", "C"],
            },
            "reason": "lý do theo tiêu chí",
            "risk": "rủi ro thấy được",
        },
        deliverable="Báo giá được chọn kèm lý do và rủi ro",
        context={"project": "Bãi Trầm", "currency": "VND"},
    ),
    Scenario(
        key="cv-screen",
        objective="Đánh giá hồ sơ ứng viên theo thang điểm của dự án và kết luận có điều kiện.",
        office="middle-office",
        title="Rà soát CV kỹ sư chất lượng",
        goal=(
            "Đọc CV dưới đây và chấm điểm theo thang 3 mức của dự án: "
            "Tốt 100%, Trung bình 60%, Kém 20%.\n\n"
            "Hồ sơ Nguyễn Minh Tuấn — 7 năm kiểm soát chất lượng tại xây dựng, "
            "3 năm quản lý nhà thầu, chứng chỉ QA/QC nội bộ còn hiệu lực, "
            "từng trực site dự án cầu Vĩnh Tuyên (2.500 căn).\n\n"
            "Yêu cầu vị trí: 5 năm QA/QC dự án dân dụng, chứng chỉ, biết lập Hồ sơ nghiệm thu.\n\n"
            "Cho điểm từng tiêu chí và kết luận có điều kiện, không nói chung chung."
        ),
        department="qa",
        task_type="review",
        expected_output={
            "score": "điểm 100/60/20 theo từng tiêu chí",
            "verdict": "kết luận có điều kiện cụ thể",
        },
        deliverable="Điểm theo tiêu chí + kết luận có điều kiện",
    ),
    Scenario(
        key="customer-complaint",
        objective=(
            "Xử lý khiếu nại khách hàng về thấm nước: đánh giá trách nhiệm, đề xuất "
            "bồi thường, soạn thư trả lời."
        ),
        office="front-office",
        title="Xử lý khiếu nại khách hàng lớn",
        goal=(
            "Khách hàng Công ty Đông Á phản ánh 40 căn hộ bị thấm nước sau mưa, "
            "đã gửi 3 lần qua bản tin. Họ yêu cầu giải quyết trong 15 ngày.\n\n"
            "Hợp đồng quy định bảo hành 24 tháng; căn hộ bàn giao tháng 3 năm nay, "
            "nên còn trong thời hạn. Khách đã đóng 70% giá trị căn hộ.\n\n"
            "Soạn: (1) đánh giá trách nhiệm của chủ đầu tư, (2) đề xuất phương án bồi thường, "
            "(3) nội dung trả lời khách hàng. Nêu rõ điều khoản hợp đồng áp dụng."
        ),
        department="sales",
        task_type="analysis",
        expected_output={
            "liability": "đánh giá trách nhiệm",
            "compensation": "phương án bồi thường cụ thể",
            "reply": "nội dung trả lời",
        },
        deliverable="Đánh giá trách nhiệm + phương án bồi thường + thư trả lời",
    ),
    Scenario(
        key="contract-review",
        objective="Rà soát hợp đồng thầu phụ và đề xuất sửa các điều khoản rủi ro cho chủ đầu tư.",
        office="middle-office",
        title="Rà soát hợp đồng thầu phụ",
        goal=(
            "Rà soát hợp đồng thầu phụ sau và nêu các điều khoản rủi ro cho chủ đầu tư.\n\n"
            "Điểm cần chú ý: phạt chậm bàn giao 0,03%/ngày nhưng không có trần; "
            "bảo hành 6 tháng trong khi công trình chính là 24 tháng; "
            "không có điều khoản buộc bồi thường khi chủ thầu sai khối lượng nghiệm thu; "
            "thanh toán 60/40 nhưng 40% cuối chỉ trả sau khi công trình đã nghiệm thu.\n\n"
            "Cho từng điểm: vì sao là rủi ro, và nên đề xuất sửa thế nào."
        ),
        department="design",
        task_type="review",
        expected_output={
            "risks": "từng điều khoản rủi ro",
            "proposed_changes": "đề xuất sửa cụ thể",
        },
        deliverable="Danh sách rủi ro + đề xuất sửa điều khoản",
    ),
    Scenario(
        key="progress-report",
        objective="Lập báo cáo tiến độ dự án Bãi Trầm cho ban lãnh đạo, nêu rõ vấn đề cần quyết.",
        office="middle-office",
        title="Báo cáo tiến độ dự án Bãi Trầm",
        goal=(
            "Tổng hợp tiến độ dự án Bãi Trầm trong 3 tháng gần nhất.\n\n"
            "Khoản 1 (hạ tầng): 82% khối lượng, đúng hạn.\n"
            "Khoản 2 (thân vỏ): 64%, chậm 12 ngày do chờ cấp thép.\n"
            "Khoản 3 (nội thất 240 căn): 41%, trễ 25 ngày, rủi ro cao.\n\n"
            "Tổng tiến độ dự án và các khoản vay đã ký: 1.820 tỷ đồng.\n\n"
            "Báo cáo cho ban lãnh đạo: tiến độ, 2 vấn đề cần quyết định, và đề xuất cụ thể. "
            "Không dùng phần trăm đẹp — nêu số thật kèm ngày."
        ),
        department="design",
        task_type="report",
        expected_output={
            "progress": {
                "description": "tiến độ theo từng khoản",
                "x-source-summary": True,
            },
            "decisions_needed": "vấn đề cần lãnh đạo quyết",
            "recommendation": "đề xuất cụ thể",
        },
        deliverable="Báo cáo 3 phần: tiến độ, quyết định cần, đề xuất",
    ),
    Scenario(
        key="offer-approval",
        objective=(
            "Đề xuất mức lương và ngày bắt đầu cho ứng viên, và cho biết có cần "
            "trình cấp trên duyệt không."
        ),
        office="back-office",
        title="Duyệt lương và ngày bắt đầu cho ứng viên",
        goal=(
            "Đề xuất mức lương và ngày bắt đầu cho ứng viên dưới đây, theo lương thị trường "
            "và ngân sách đã duyệt cho vị trí.\n\n"
            "Hồ sơ Trần Thị Mai — 6 năm thu mua, 2 năm trưởng nhóm, "
            "ứng viên đề nghị 28 triệu/tháng. Đây là dữ liệu giả lập. "
            "Ứng viên có thể bắt đầu 02/11/2026; quản lý đề nghị cùng ngày.\n"
            "Thị trường cho vị trí này: 22-27 triệu. Ngân sách đã duyệt tối đa 26 triệu.\n"
            "Quy chế: trả cao hơn thị trường tối đa 5% và cần Giám đốc điều hành duyệt.\n\n"
            "Cho ra: mức đề xuất, ngày bắt đầu, và nêu rõ việc này có cần trình Giám đốc "
            "điều hành duyệt hay không."
        ),
        department="hr",
        task_type="decision",
        expected_output={
            "salary": "mức lương đề xuất bằng số",
            "start_date": "ngày bắt đầu",
            "needs_exec_approval": "có cần trình GĐH duyệt không",
        },
        deliverable="Mức lương + ngày bắt đầu + kết luận có cần GĐH duyệt",
        context={"budget_cap_vnd": 26_000_000, "market": "22-27tr"},
    ),
    Scenario(
        key="hiring-pipeline",
        human_review_field="jd",
        objective=(
            "Soạn JD cho vị trí Kỹ sư Chất lượng, xây dựng rubric chấm điểm và rà soát "
            "hồ sơ ứng viên, theo thứ tự đó"
        ),
        office="back-office",
        title="Tuyển Kỹ sư Chất lượng: JD → rubric → CV",
        goal=(
            "Tuyển một Kỹ sư Chất lượng cho nhà máy Bãi Trầm. Làm theo đúng ba bước sau, "
            "mỗi bước dựa vào bước trước, và dừng lại để người duyệt ở đúng chỗ.\n\n"
            "BƯỚC 1 — JD (cần người duyệt). Viết mô tả công việc: nhiệm vụ, yêu cầu bắt buộc, "
            "yêu cầu ưu tiên, mức lương dự kiến và nơi làm việc. JD là văn bản công khai, "
            "nên **phần lương và điều khoản phải được một người duyệt trước khi đăng** — "
            "hãy yêu cầu phê duyệt cho phần đó và ghi rõ bạn đang chờ.\n\n"
            "BƯỚC 2 — Rubric (cần người duyệt). Từ JD đó, xây dựng thang chấm điểm có trọng "
            "số: mỗi tiêu chí, mức độ tốt/khá/trung bình/kém, và điểm số cụ thể cho từng "
            "mức. Rubric quyết định ai được tham gia phỏng vấn, nên **phải được người duyệt "
            "trước khi dùng để chấm**.\n\n"
            "BƯỚC 3 — Rà soát CV. Dùng rubric đã duyệt để chấm hồ sơ dưới đây, chấm theo "
            "đúng tiêu chí và trọng số đã định nghĩa, rồi kết luận ai đi phỏng vấn.\n\n"
            "Hồ sơ ứng viên:\n"
            "— Nguyễn Thị Lan: 7 năm QA trong ngành điện tử, chứng chỉ ISO 9001 Lead "
            "Auditor, từng dẫn dắt 3 audit nhà cung cấp, thành thạo SAP QM.\n"
            "— Trần Minh Hùng: 4 năm kiểm soát chất lượng sản xuất cơ khí, đọc bản vẽ kỹ "
            "thuật, biết kiểm tra theo ISO 9001 nhưng chưa từng dẫn dắt audit.\n"
            "— Lê Thị Mai: 9 năm ở phòng QC ngành dệt may, "
            "mạnh kiểm tra chất lượng ngoại quan, yếu về "
            "kiểm tra hệ thống và phân tích dữ liệu lỗi."
        ),
        department="hr",
        task_type="coordination",
        expected_output={
            "jd": {"description": "mô tả công việc đã soạn", "x-human-review-order": 1},
            "rubric": {"description": "thang chấm điểm và trọng số", "x-human-review-order": 2},
            "shortlist": "kết luận mỗi ứng viên và ai đi phỏng vấn",
            "approvals_needed": "những phần đang chờ người duyệt",
        },
        deliverable=(
            "JD, rubric có trọng số, và kết luận shortlist — với hai phần cần người duyệt "
            "được nêu rõ"
        ),
        context={"company": "Bãi Trầm", "currency": "VND", "role": "Kỹ sư Chất lượng"},
    ),
    Scenario(
        key="bom-sourcing",
        objective=(
            "Lập danh mục vật tư cho dự án Bãi Trầm và phân tích chất lượng nhà cung cấp "
            "theo từng nhóm linh kiện"
        ),
        office="front-office",
        title="BOM dự án Bãi Trầm + đánh giá nhà cung cấp",
        goal=(
            "Dự án Bãi Trầm cần lắp đặt một dây chuyền lạnh công nghiệp. Hãy làm hai việc.\n\n"
            "VIỆC 1 — BOM. Lập danh mục vật tư (BOM) gồm các nhóm sau, với số lượng, đơn vị "
            "và chủng loại đề xuất: máy nén xoay 50HP, tủ điện tối thiểu 400kW, dàn trao "
            "đổi nhiệt bằng nhựp gọn, ống thép đồng kích thước DN150, van điện từ, và bơm "
            "tuần hoàn.\n\n"
            "VIỆC 2 — Đánh giá chất lượng. Với từng nhóm, so sánh chất lượng của các nhà cung "
            "cấp dưới đây theo đúng tiêu chí kỹ thuật **và** rủi ro vận hành, rồi chọn "
            "đề xuất. Nêu rõ điểm mạnh, điểm yếu và rủi ro của lựa chọn đề xuất.\n\n"
            "Nhà cung cấp:\n"
            "A — Cơ Điện Hải Phòng: máy nén Đặc Quốc 3 năm, tủ điện Schneider, có chứng "
            "chỉ ISO 9001 và bảo hành tại chỗ trong 24 giờ.\n"
            "B — Điện Lạnh Việt: máy nén Copeland, tủ điện tiết kiệm năng lượng hơn, "
            "chứng chỉ ISO 9001 nhưng bảo hành qua đại lý và không có kho phụ tùng tại chỗ.\n"
            "C — Toàn Cầu: giá thấp nhất, không có chứng chỉ ISO 9001, bảo hành 12 tháng, "
            "nhiều dự án tương tự đã hoàn thành.\n\n"
            "Lưu ý quy trình: **phần chọn nhà cung cấp cuối cùng cần người ký duyệt** vì nó "
            "gắn với chi phí cam kết. Hãy làm đến mức đề xuất và nêu rõ phần nào đang chờ "
            "phê duyệt."
        ),
        department="procurement",
        task_type="coordination",
        expected_output={
            "bom": "danh mục vật tư theo từng nhóm",
            "quality_comparison": "đánh giá chất lượng từng nhóm giữa các nhà cung cấp",
            "recommended": "lựa chọn đề xuất kèm lý do",
            "approvals_needed": "những phần đang chờ người ký",
        },
        deliverable=(
            "BOM đầy đủ, đánh giá chất lượng theo từng nhóm linh kiện, và lựa chọn đề xuất chờ ký"
        ),
        context={"project": "Bãi Trầm", "currency": "VND"},
    ),
    Scenario(
        key="site-safety-review",
        objective="Đánh giá rủi ro an toàn tại công trường và lập biện pháp khắc phục cụ thể.",
        office="middle-office",
        title="Đánh giá 3 phát hiện an toàn công trường",
        goal=(
            "Rà soát ba phát hiện tại công trường Bãi Trầm và đề xuất xử lý. "
            "Đây là báo cáo đề xuất, chưa ra lệnh thi công hoặc gửi ra ngoài.\n\n"
            "1. Giàn giáo cao 6 m thiếu lan can tầng trên, có 2 công nhân đang làm việc.\n"
            "2. Cáp điện tạm đi qua lối xe nâng, vỏ cáp bị rách nhưng chưa ngắt điện.\n"
            "3. Kho sơn 40 lít có bình chữa cháy còn hạn, "
            "nhưng thiếu thông gió và biển cấm lửa.\n\n"
            "Với từng phát hiện, phân loại mức độ rủi ro, nêu biện pháp tức thời, "
            "người chịu trách nhiệm và bằng chứng cần có trước khi cho làm việc lại. "
            "Ưu tiên xử lý theo nguy cơ gây thương tích nghiêm trọng."
        ),
        department="qa",
        expected_output={
            "hazards": "ba phát hiện kèm mức độ rủi ro và thứ tự ưu tiên",
            "corrective_actions": "biện pháp tức thời, người phụ trách, bằng chứng xác nhận",
        },
        deliverable="Báo cáo rủi ro và biện pháp khắc phục cho ba phát hiện",
    ),
    Scenario(
        key="access-review",
        objective=(
            "Review three access requests against the access policy and report the "
            "backup restore-test status"
        ),
        office="back-office",
        title="Review access requests + backup status",
        goal=(
            "Ba yêu cầu cấp quyền đang chờ xem xét. Với từng yêu cầu, nêu rõ: người được "
            "cấp, vai trò, hệ thống liên quan, và ngày thu hồi. Nếu thiếu bất kỳ mục nào, "
            "hãy từ chối yêu cầu đó và nói rõ thiếu gì.\n\n"
            "Yêu cầu 1: Nguyễn Văn An, vai trò Kế toán viên, hệ thống SAP phân hệ FI, "
            "ngày thu hồi 2026-12-31.\n"
            "Yêu cầu 2: Trần Thị Bình, vai trò Quản trị kho, hệ thống WMS, "
            "không nêu ngày thu hồi.\n"
            "Yêu cầu 3: Lê Văn Cường, vai trò Xem báo cáo, hệ thống BI, "
            "ngày thu hồi 2026-06-30 (đã qua).\n\n"
            "Sau đó báo cáo tình trạng sao lưu: lần kiểm thử phục hồi gần nhất là "
            "ngày 2026-09-15, kết quả đạt, phạm vi toàn bộ CSDL ERP."
        ),
        department="it",
        task_type="decision",
        expected_output={
            "decisions": "mỗi yêu cầu: duyệt / từ chối kèm lý do",
            "missing": "mục còn thiếu của yêu cầu bị từ chối",
            "backup_status": {
                "description": "ngày kiểm thử phục hồi gần nhất và kết quả",
                "x-source-summary": True,
            },
        },
        deliverable="Quyết định 3 yêu cầu kèm lý do và tình trạng sao lưu",
        context={"policy": "đủ 4 mục mới duyệt; thiếu là từ chối"},
    ),
)


def department_name(slug: str) -> str:
    """The department's name from its slug, read from the seed.

    So a scenario says `"qa"` and the roster says `"QA/QC-HSE"`, and the two are
    the same unit because one of them says so. Two hand-written slug-to-name maps
    is how "QA" and "Quality" end up as two different departments.
    """
    for spec in _SEED_DEPARTMENTS[1:]:
        if spec.slug == slug:
            return spec.name
    msg = f"no seeded department has the slug {slug!r}"
    raise KeyError(msg)


def agent_for(slug: str) -> str:
    """The agent that does a department's work, by the department's slug."""
    from ai_orchestrator.application.playbook import agent_for as _agent_for

    name = _agent_for(department_name(slug))
    if name is None:  # pragma: no cover - the seed and the playbook are asserted equal
        msg = f"the department {slug!r} has no agent in the playbook's map"
        raise KeyError(msg)
    return name


def by_key(key: str) -> Scenario | None:
    return next((s for s in SCENARIOS if s.key == key), None)


# Only templates accepted through real-model UI runs belong in the picker.
# Scenario definitions remain available for offline evaluation and historical tasks.
UI_ACCEPTED_SCENARIOS = frozenset(
    {
        "hr-interview-invitation",
        "hr-onboarding-checklist",
        "procurement-quote-comparison",
    }
)


def _ui_accepted() -> frozenset[str]:
    """Public picker set, plus an explicit acceptance-only opt-in.

    The RFQ stays out of the normal catalogue until a live content acceptance
    passes. A dedicated acceptance process may set the setting to exercise the
    real UI without exposing the template to ordinary users.
    """
    from ai_orchestrator.config.settings import get_settings

    if get_settings().procurement_rfq_acceptance_enabled:
        return UI_ACCEPTED_SCENARIOS | {"procurement-rfq-draft"}
    return UI_ACCEPTED_SCENARIOS


def catalogue() -> list[dict[str, object]]:
    """The picker payload: everything the page needs, nothing it does not."""
    accepted = _ui_accepted()
    return [
        {
            "key": s.key,
            "title": s.title,
            "goal": s.goal,
            "department": s.department,
            # The route, stated. Without these two a scenario picked in the
            # browser carries no routing fact at all, and the work stops at the
            # office that received it.
            "office": s.office,
            "agent_name": agent_for(s.department),
            "task_type": s.task_type,
            "expected_output": s.expected_output,
            "expected_output_schema": schema_from_fields(s.expected_output),
            "deliverable": s.deliverable,
            "synthetic": s.synthetic,
            "direct_owner": s.direct_owner,
            **({"information_scope": s.information_scope} if s.information_scope else {}),
            **({"source_facts": s.source_facts} if s.source_facts else {}),
        }
        for s in SCENARIOS
        if s.key in accepted
    ]
