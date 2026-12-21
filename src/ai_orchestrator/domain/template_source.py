"""Structured source facts for the three public HR and Procurement templates.

The three publicly exposed templates -- the interview invitation, the seven-day
onboarding plan and the quote comparison -- were previously driven by a long
free-text brief. A model that re-typed a candidate name or a total was not
caught until a reader noticed. This module gives each template a small,
versioned source record, validates it, composes the factual fields from it, and
checks the composed artifact against the record independently.

This is the *source* representation. It is deliberately not a copy of the RFQ
36-field record: an interview, an onboarding week and a quote comparison hold
different facts. What they share is the control: a confirmed snapshot with a
digest, a deterministic composer, and a content check that re-derives its
answer instead of trusting the composer.

Pure: no I/O, no clock, no provider import. ``datetime.date`` is used for
calendar arithmetic only.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, TypeGuard, cast

from ai_orchestrator.domain.rfq_source import SourceFactsError, source_sha256

HR_INTERVIEW_SCHEMA = "hr-interview-facts/v1"
HR_ONBOARDING_SCHEMA = "hr-onboarding-facts/v1"
PROCUREMENT_QUOTES_SCHEMA = "procurement-quotes-facts/v1"

TEMPLATE_SOURCE_SCHEMAS: frozenset[str] = frozenset(
    {HR_INTERVIEW_SCHEMA, HR_ONBOARDING_SCHEMA, PROCUREMENT_QUOTES_SCHEMA}
)

SOURCE_VERSION = 1

#: Claims a draft may not make. Each one asserts that an action already
#: happened. The check looks for these exact phrases in composed output; a
#: sentence such as "chưa gửi" or "chờ phê duyệt" does not match.
FORBIDDEN_CLAIMS = (
    "đã gửi",
    "đã duyệt",
    "đã tuyển",
    "đã đặt hàng",
    "đã thanh toán",
    "đã ký",
    "đã phát hành",
)

_WEEKDAYS = (
    "thứ Hai",
    "thứ Ba",
    "thứ Tư",
    "thứ Năm",
    "thứ Sáu",
    "thứ Bảy",
    "Chủ nhật",
)
_DAY_KEYS = ("day", "date", "theme", "objective", "actions", "owner", "evidence", "check")
_QUOTE_KEYS = (
    "id",
    "supplier",
    "unit_price_vnd",
    "freight_vnd",
    "delivery_date",
    "warranty_months",
    "valid_until",
    "payment_terms",
)

_HR_INTERVIEW_DEFAULT: dict[str, Any] = {
    "company": "O-Nexus Demo",
    "role": "Chuyên viên Thu mua",
    "candidate": "Nguyễn An",
    "approved_by": "Người phụ trách HR Demo",
    "interviewer": "Trưởng nhóm Thu mua Demo",
    "contact_email": "hr@example.invalid",
    "response_deadline": "17:00 ngày 26/10/2026",
    "preparation": "CV và một ví dụ thực tế về xử lý báo giá chênh lệch",
    "sensitive_documents": "Không cần chuẩn bị giấy tờ cá nhân nhạy cảm",
    "status": (
        "Bản nháp chờ Người phụ trách HR Demo kiểm tra; chưa gửi, chưa xác nhận "
        "lịch, chưa có quyết định tuyển dụng"
    ),
    "interview": {
        "date": "28/10/2026",
        "time": "09:00-09:45",
        "timezone": "Asia/Ho_Chi_Minh",
        "format": "trực tiếp",
        "location": "Phòng Demo A, tầng 2, số 100 đường Hư Cấu, TP.HCM",
    },
}

_HR_ONBOARDING_DEFAULT: dict[str, Any] = {
    "company": "O-Nexus Demo",
    "employee": "Lê Bình",
    "role": "Chuyên viên Thu mua",
    "start_weekday": "thứ Hai",
    "start_date": "02/11/2026",
    "office": "văn phòng Demo TP.HCM",
    "work_schedule": "thứ Hai-thứ Sáu, 08:30-17:30, giờ Việt Nam",
    "manager": "Trưởng nhóm Thu mua Demo",
    "hr_contact": "HR Demo",
    "it_contact": "IT Demo",
    "qa_contact": "QA Demo",
    "approval": {
        "manager": "Quản lý trực tiếp xác nhận kế hoạch và phạm vi quyền truy cập",
        "it": "IT Demo chỉ cấp tài khoản sau yêu cầu và phê duyệt của quản lý",
        "hr": "HR Demo giữ quyết định nhân sự",
    },
    "days": [
        {
            "day": 1,
            "date": "02/11/2026",
            "theme": "Giới thiệu và an toàn",
            "objective": "Hiểu cơ cấu tổ chức, nội quy và kênh báo sự cố.",
            "actions": (
                "Gặp HR Demo, quản lý trực tiếp và đầu mối an toàn; tham quan khu vực làm việc."
            ),
            "owner": "HR Demo và quản lý trực tiếp",
            "evidence": "Biên bản giới thiệu và danh mục tài liệu đã đọc",
            "check": "Nhân sự mới giải thích được kênh báo sự cố.",
        },
        {
            "day": 2,
            "date": "03/11/2026",
            "theme": "Chính sách bảo mật và quyền truy cập",
            "objective": "Biết dữ liệu nào được phép dùng và ai phê duyệt quyền.",
            "actions": "Đọc chính sách bảo mật, lập yêu cầu quyền tối thiểu.",
            "owner": "HR Demo, IT Demo và quản lý trực tiếp",
            "evidence": "Yêu cầu quyền tối thiểu đã được quản lý phê duyệt",
            "check": "Không có tài khoản nào được cấp trước phê duyệt.",
        },
        {
            "day": 3,
            "date": "04/11/2026",
            "theme": "Quy trình đề nghị mua",
            "objective": "Hiểu bước đề nghị, phê duyệt và bằng chứng của hồ sơ mua.",
            "actions": "Đi qua một hồ sơ đề nghị mua giả lập cùng Thu mua Demo.",
            "owner": "Thu mua Demo",
            "evidence": "Hồ sơ mẫu có đủ bước đề nghị và phê duyệt",
            "check": "Phân biệt được đề nghị mua với đơn mua khi đơn được phát hành.",
        },
        {
            "day": 4,
            "date": "05/11/2026",
            "theme": "So sánh báo giá giả lập",
            "objective": "Tính đúng tổng chi phí và kiểm tra điều kiện bắt buộc.",
            "actions": "Làm bài tập với ba báo giá hư cấu và ghi lại công thức.",
            "owner": "Thu mua Demo",
            "evidence": "Bảng tính có công thức và kết quả từng báo giá",
            "check": "Không tự áp thuế hoặc tuyên bố đã chọn nhà cung cấp.",
        },
        {
            "day": 5,
            "date": "06/11/2026",
            "theme": "Phối hợp QA",
            "objective": "Hiểu điểm kiểm soát chất lượng trong hồ sơ mua hàng.",
            "actions": "Quan sát một cuộc rà soát mẫu cùng QA Demo.",
            "owner": "QA Demo",
            "evidence": "Ghi chú các điểm kiểm tra chất lượng",
            "check": "Nêu được khi nào cần chuyển hồ sơ cho QA.",
        },
        {
            "day": 6,
            "date": "09/11/2026",
            "theme": "Thực hành hồ sơ mua hàng giả lập",
            "objective": "Tự hoàn thành một hồ sơ không có giao dịch thật.",
            "actions": "Chuẩn bị hồ sơ, tự kiểm tra và nhờ người hướng dẫn rà soát.",
            "owner": "Nhân sự mới và Thu mua Demo",
            "evidence": "Hồ sơ giả lập đã được người hướng dẫn rà soát",
            "check": "Không phát hành đơn, không thanh toán, không gửi email ra ngoài.",
        },
        {
            "day": 7,
            "date": "10/11/2026",
            "theme": "Quản lý phản hồi và xác nhận nhu cầu đào tạo tiếp",
            "objective": "Tổng kết tuần đầu và xác định nhu cầu đào tạo tiếp theo.",
            "actions": "Họp với quản lý, ghi điểm còn thiếu và đề xuất hỗ trợ.",
            "owner": "Quản lý trực tiếp và HR Demo",
            "evidence": "Biên bản cuộc họp tổng kết tuần đầu",
            "check": "Có kế hoạch học tiếp và không kết luận kết quả thử việc.",
        },
    ],
}

_PAYMENT_TERMS = (
    "Thanh toán 100% trong 15 ngày lịch sau nghiệm thu và nhận đủ hóa đơn hợp lệ, không đặt cọc"
)

_PROCUREMENT_QUOTES_DEFAULT: dict[str, Any] = {
    "case_code": "DEMO-CMP-2026-102",
    "date": "02/11/2026",
    "item": "Ghế Demo-E20",
    "quantity": 20,
    "currency": "VND",
    "tax_rate": 0.10,
    "budget_cap_vnd": 46_000_000,
    "delivery_deadline": "16/11/2026",
    "min_warranty_months": 24,
    "award_deadline": "06/11/2026",
    "payment_terms": _PAYMENT_TERMS,
    "approvals": {
        "reviewer": "Trưởng nhóm Thu mua Demo",
        "finance": "Kế toán Demo",
        "purchase_approver": "Giám đốc Vận hành Demo",
        "status": "chờ phê duyệt",
    },
    "quotes": {
        "a": {
            "id": "A",
            "supplier": "Mây Demo",
            "unit_price_vnd": 2_000_000,
            "freight_vnd": 1_000_000,
            "delivery_date": "13/11/2026",
            "warranty_months": 24,
            "valid_until": "06/11/2026",
            "payment_terms": _PAYMENT_TERMS,
        },
        "b": {
            "id": "B",
            "supplier": "Lá Demo",
            "unit_price_vnd": 1_900_000,
            "freight_vnd": 2_000_000,
            "delivery_date": "20/11/2026",
            "warranty_months": 24,
            "valid_until": "06/11/2026",
            "payment_terms": _PAYMENT_TERMS,
        },
        "c": {
            "id": "C",
            "supplier": "Sương Demo",
            "unit_price_vnd": 2_050_000,
            "freight_vnd": 0,
            "delivery_date": "12/11/2026",
            "warranty_months": 36,
            "valid_until": "06/11/2026",
            "payment_terms": _PAYMENT_TERMS,
        },
    },
}

_DEFAULTS: dict[str, dict[str, Any]] = {
    HR_INTERVIEW_SCHEMA: _HR_INTERVIEW_DEFAULT,
    HR_ONBOARDING_SCHEMA: _HR_ONBOARDING_DEFAULT,
    PROCUREMENT_QUOTES_SCHEMA: _PROCUREMENT_QUOTES_DEFAULT,
}

_OUTPUT_KEYS: dict[str, tuple[str, ...]] = {
    HR_INTERVIEW_SCHEMA: ("email_subject", "email_body", "hr_checklist", "limitations"),
    HR_ONBOARDING_SCHEMA: (
        "preboarding",
        "seven_day_plan",
        "approval_gates",
        "review_questions",
    ),
    PROCUREMENT_QUOTES_SCHEMA: (
        "cost_comparison",
        "eligibility",
        "recommendation",
        "risks_and_approvals",
    ),
}

_QUOTE_LEAF_LABELS: dict[str, str] = {
    "id": "mã báo giá",
    "supplier": "nhà cung cấp",
    "unit_price_vnd": "đơn giá (VND)",
    "freight_vnd": "phí vận chuyển/lắp ráp (VND)",
    "delivery_date": "ngày giao",
    "warranty_months": "bảo hành (tháng)",
    "valid_until": "hiệu lực đến",
    "payment_terms": "điều kiện thanh toán",
}


def _quote_labels() -> dict[str, str]:
    labels: dict[str, str] = {
        "case_code": "Mã hồ sơ",
        "date": "Ngày hồ sơ",
        "item": "Mặt hàng",
        "quantity": "Số lượng",
        "currency": "Tiền tệ",
        "tax_rate": "Thuế suất VAT",
        "budget_cap_vnd": "Ngân sách tối đa (VND)",
        "delivery_deadline": "Hạn giao hàng",
        "min_warranty_months": "Bảo hành tối thiểu (tháng)",
        "award_deadline": "Hạn phát hành đơn mua",
        "payment_terms": "Điều kiện thanh toán",
        "approvals.reviewer": "Người rà soát",
        "approvals.finance": "Người xác nhận tài chính",
        "approvals.purchase_approver": "Người duyệt mua",
        "approvals.status": "Trạng thái duyệt",
    }
    for key in ("a", "b", "c"):
        ident = key.upper()
        for leaf, label in _QUOTE_LEAF_LABELS.items():
            labels[f"quotes.{key}.{leaf}"] = f"Báo giá {ident}: {label}"
    return labels


_LABELS: dict[str, dict[str, str]] = {
    HR_INTERVIEW_SCHEMA: {
        "company": "Công ty",
        "role": "Vị trí",
        "candidate": "Ứng viên",
        "approved_by": "Người xác nhận nội dung",
        "interviewer": "Người phỏng vấn",
        "contact_email": "Email liên hệ",
        "response_deadline": "Hạn phản hồi",
        "preparation": "Nội dung cần chuẩn bị",
        "sensitive_documents": "Giấy tờ nhạy cảm",
        "status": "Trạng thái nguồn",
        "interview.date": "Ngày phỏng vấn",
        "interview.time": "Giờ phỏng vấn",
        "interview.timezone": "Múi giờ",
        "interview.format": "Hình thức",
        "interview.location": "Địa điểm",
    },
    HR_ONBOARDING_SCHEMA: {
        "company": "Công ty",
        "employee": "Nhân sự mới",
        "role": "Vị trí",
        "start_weekday": "Thứ bắt đầu",
        "start_date": "Ngày bắt đầu",
        "office": "Văn phòng",
        "work_schedule": "Lịch làm việc",
        "manager": "Quản lý trực tiếp",
        "hr_contact": "Đầu mối HR",
        "it_contact": "Đầu mối IT",
        "qa_contact": "Đầu mối QA",
        "approval.manager": "Phê duyệt kế hoạch của quản lý",
        "approval.it": "Điều kiện cấp tài khoản của IT",
        "approval.hr": "Quyết định nhân sự của HR",
        "days": "Bảy ngày làm việc đầu tiên",
    },
    PROCUREMENT_QUOTES_SCHEMA: _quote_labels(),
}

_VN_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")


def _deep_copy(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _leaf_paths(node: dict[str, Any], prefix: str = "") -> list[str]:
    paths: list[str] = []
    for key, value in node.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            paths.extend(_leaf_paths(value, path))
        else:
            paths.append(path)
    return paths


_REQUIRED_PATHS: dict[str, tuple[str, ...]] = {
    schema: tuple(_leaf_paths(default)) for schema, default in _DEFAULTS.items()
}


def _require_schema(schema: object) -> str:
    if not isinstance(schema, str) or schema not in _DEFAULTS:
        raise SourceFactsError("Bộ dữ kiện nguồn không được hỗ trợ: " + str(schema))
    return schema


def is_template_schema(schema: object) -> TypeGuard[str]:
    """Whether *schema* names one of the three structured template sources."""
    return isinstance(schema, str) and schema in TEMPLATE_SOURCE_SCHEMAS


def template_defaults(schema: str) -> dict[str, Any]:
    """A fresh copy of the canonical source facts for *schema*."""
    selected = _require_schema(schema)
    return cast(dict[str, Any], _deep_copy(_DEFAULTS[selected]))


def template_fact_paths(schema: str, facts: dict[str, Any] | None = None) -> list[str]:
    """Every editable leaf path in the canonical source shape, in source order.

    Lists are single paths because an editor replaces a list wholesale. *facts*
    is accepted for symmetry with ``source_fact_paths``; the editable shape is
    always the canonical one, so a missing field can still be supplied.
    """
    selected = _require_schema(schema)
    del facts
    return _leaf_paths(_DEFAULTS[selected])


def template_labels(schema: str) -> dict[str, str]:
    """Vietnamese labels for every editable leaf of *schema*."""
    selected = _require_schema(schema)
    return dict(_LABELS[selected])


def _get(path: str, facts: dict[str, Any]) -> Any:
    value: Any = facts
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict, tuple)):
        return not value
    return False


def _parse_vn_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    match = _VN_DATE.search(value)
    if match is None:
        return None
    try:
        return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
    except ValueError:
        return None


def _vn_date(value: date) -> str:
    return f"{value.day:02d}/{value.month:02d}/{value.year}"


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation, ValueError:
        return None
    return result if result.is_finite() else None


def _next_workdays(start: date, count: int) -> list[date]:
    result = [start]
    cursor = start
    while len(result) < count:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            result.append(cursor)
    return result


def _expected_workdays(facts: dict[str, Any]) -> list[date] | None:
    start = _parse_vn_date(facts.get("start_date"))
    if start is None:
        return None
    return _next_workdays(start, 7)


def template_snapshot(
    schema: str,
    facts: dict[str, Any] | None = None,
    *,
    confirmed: bool = True,
    confirmed_by: str | None = None,
    confirmed_actor_kind: str | None = None,
    revision: int = 1,
    previous_sha256: str | None = None,
) -> dict[str, Any]:
    """Build the versioned envelope stored on a task and passed to the composer.

    The shape matches ``rfq_source.source_snapshot`` and the digest is the same
    function over the facts, so a template source and an RFQ source are
    comparable and cannot drift silently.
    """
    selected = _require_schema(schema)
    chosen = _DEFAULTS[selected] if facts is None else facts
    if not isinstance(chosen, dict):
        raise SourceFactsError("Dữ kiện nguồn phải là một object.")
    copied = cast(dict[str, Any], _deep_copy(chosen))
    digest = source_sha256(copied)
    envelope: dict[str, Any] = {
        "schema": selected,
        "version": SOURCE_VERSION,
        "snapshot_id": f"{selected}:{digest[:16]}",
        "sha256": digest,
        "confirmed": bool(confirmed),
        "revision": max(1, int(revision)),
        "facts": copied,
    }
    if confirmed_by is not None:
        envelope["confirmed_by"] = confirmed_by
    if confirmed_actor_kind is not None:
        envelope["confirmed_actor_kind"] = confirmed_actor_kind
    if previous_sha256 is not None:
        envelope["previous_sha256"] = previous_sha256
    return envelope


def _interview_consistency(facts: dict[str, Any]) -> str | None:
    interview = facts.get("interview")
    if not isinstance(interview, dict):
        return "Dữ kiện lịch phỏng vấn phải là một object."
    interview_date = _parse_vn_date(interview.get("date"))
    if interview_date is None:
        return "Ngày phỏng vấn phải có dạng DD/MM/YYYY và là ngày hợp lệ."
    deadline = _parse_vn_date(facts.get("response_deadline"))
    if deadline is None:
        return "Hạn phản hồi phải có dạng DD/MM/YYYY và là ngày hợp lệ."
    if deadline > interview_date:
        return (
            f"Hạn phản hồi {_vn_date(deadline)} nằm sau ngày phỏng vấn "
            f"{_vn_date(interview_date)}. Vui lòng sửa một trong hai ngày."
        )
    return None


def _onboarding_consistency(facts: dict[str, Any]) -> str | None:
    start = _parse_vn_date(facts.get("start_date"))
    if start is None:
        return "Ngày bắt đầu phải có dạng DD/MM/YYYY và là ngày hợp lệ."
    if start.weekday() >= 5:
        return (
            f"Ngày bắt đầu {_vn_date(start)} rơi vào cuối tuần. "
            "Vui lòng chọn một ngày làm việc từ thứ Hai đến thứ Sáu."
        )
    weekday = _WEEKDAYS[start.weekday()]
    declared = facts.get("start_weekday")
    if isinstance(declared, str) and declared.strip().lower() != weekday.lower():
        return (
            f"start_weekday ghi '{declared}' nhưng start_date {_vn_date(start)} là "
            f"{weekday}. Vui lòng sửa cho khớp."
        )
    days = facts.get("days")
    if not isinstance(days, list) or len(days) != 7:
        return "Kế hoạch hội nhập phải có đúng 7 ngày làm việc."
    expected = _next_workdays(start, 7)
    for index, item in enumerate(days):
        if not isinstance(item, dict):
            return f"days[{index}] phải là một object."
        for field in _DAY_KEYS:
            if _is_blank(item.get(field)):
                return f"Thiếu dữ kiện days[{index}].{field}."
        if item.get("day") != index + 1:
            return f"days[{index}].day phải là {index + 1}."
        parsed = _parse_vn_date(item.get("date"))
        if parsed != expected[index]:
            return (
                f"days[{index}].date phải là {_vn_date(expected[index])} "
                f"(ngày làm việc thứ {index + 1} tính từ {_vn_date(start)}), "
                f"không phải {item.get('date')}."
            )
    return None


def _quotes_consistency(facts: dict[str, Any]) -> str | None:
    quantity = facts.get("quantity")
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
        return "Số lượng phải là số nguyên dương."
    tax_rate = _decimal(facts.get("tax_rate"))
    if tax_rate is None or tax_rate < 0 or tax_rate > 1:
        return "Thuế suất VAT phải là số thập phân trong khoảng 0..1 (ví dụ 0.10)."
    cap = facts.get("budget_cap_vnd")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
        return "Ngân sách tối đa phải là số nguyên VND dương."
    min_warranty = facts.get("min_warranty_months")
    if not isinstance(min_warranty, int) or isinstance(min_warranty, bool) or min_warranty < 0:
        return "Bảo hành tối thiểu phải là số tháng nguyên không âm."
    for path in ("date", "delivery_deadline", "award_deadline"):
        if _parse_vn_date(facts.get(path)) is None:
            return f"{path} phải có dạng DD/MM/YYYY và là ngày hợp lệ."
    quotes = facts.get("quotes")
    if not isinstance(quotes, dict) or len(quotes) < 2:
        return "Cần ít nhất hai báo giá để so sánh."
    seen: list[str] = []
    for key, quote in quotes.items():
        if not isinstance(quote, dict):
            return f"quotes.{key} phải là một object."
        ident = quote.get("id")
        if not isinstance(ident, str) or ident.strip().upper() not in {"A", "B", "C"}:
            return f"quotes.{key}.id phải là A, B hoặc C."
        if str(key).strip().lower() != ident.strip().lower():
            return f"quotes.{key}.id phải khớp khóa báo giá ({key.upper()})."
        seen.append(ident.strip().upper())
        unit_price = quote.get("unit_price_vnd")
        if not isinstance(unit_price, int) or isinstance(unit_price, bool) or unit_price <= 0:
            return f"quotes.{key}.unit_price_vnd phải là số nguyên VND dương."
        freight = quote.get("freight_vnd")
        if not isinstance(freight, int) or isinstance(freight, bool) or freight < 0:
            return f"quotes.{key}.freight_vnd phải là số nguyên VND không âm."
        warranty = quote.get("warranty_months")
        if not isinstance(warranty, int) or isinstance(warranty, bool) or warranty < 0:
            return f"quotes.{key}.warranty_months phải là số tháng nguyên không âm."
        for field in ("delivery_date", "valid_until"):
            if _parse_vn_date(quote.get(field)) is None:
                return f"quotes.{key}.{field} phải có dạng DD/MM/YYYY và là ngày hợp lệ."
    if len(set(seen)) != len(seen):
        return "Mã báo giá bị trùng; mỗi báo giá phải có id A, B hoặc C riêng."
    return None


def template_facts_problem(snapshot: Any) -> str | None:
    """Return a user-facing question when the snapshot cannot support drafting.

    ``None`` means the source is complete, confirmed, unaltered and internally
    consistent. A missing fact is a reason to ask the user, never a reason to
    invent a value.
    """
    if not isinstance(snapshot, dict):
        return "Thiếu dữ liệu nguồn có cấu trúc. Vui lòng xác nhận lại hồ sơ."
    schema = snapshot.get("schema")
    if not isinstance(schema, str) or schema not in _DEFAULTS:
        return "Hồ sơ nguồn không đúng schema được hỗ trợ. Vui lòng xác nhận lại dữ liệu nguồn."
    if snapshot.get("version") != SOURCE_VERSION:
        return "Phiên bản dữ kiện nguồn không được hỗ trợ. Vui lòng xác nhận phiên bản mới."
    facts = snapshot.get("facts")
    if not isinstance(facts, dict):
        return "Hồ sơ nguồn thiếu phần dữ kiện. Vui lòng xác nhận lại dữ liệu nguồn."
    if snapshot.get("confirmed") is not True:
        return "Dữ kiện nguồn chưa được xác nhận. Vui lòng xác nhận snapshot trước khi soạn."
    missing = [path for path in _REQUIRED_PATHS[schema] if _is_blank(_get(path, facts))]
    if missing:
        return (
            "Còn thiếu dữ kiện nguồn: "
            + ", ".join(missing)
            + ". Vui lòng bổ sung trước khi soạn; hệ thống không tự tạo tên, ngày, "
            "số tiền hoặc người duyệt."
        )
    if snapshot.get("sha256") != source_sha256(facts):
        return (
            "Dữ kiện nguồn đã thay đổi sau khi xác nhận. Vui lòng tạo phiên bản nguồn "
            "mới trước khi chạy lại."
        )
    if schema == HR_INTERVIEW_SCHEMA:
        return _interview_consistency(facts)
    if schema == HR_ONBOARDING_SCHEMA:
        return _onboarding_consistency(facts)
    return _quotes_consistency(facts)


def template_merge_facts(
    schema: str, facts: dict[str, Any], patch: dict[str, Any]
) -> dict[str, Any]:
    """Apply a nested edit to a copy of the source facts.

    Only keys in the canonical shape may be edited. A nested object is merged
    key by key; a list is replaced wholesale and validated afterwards, because
    merging a seven-day plan element by element would leave a half-edited week.
    """
    selected = _require_schema(schema)
    if not isinstance(patch, dict) or not patch:
        raise SourceFactsError("Không có trường nguồn nào để cập nhật.")
    if not isinstance(facts, dict):
        raise SourceFactsError("Dữ kiện nguồn phải là một object.")
    canonical = _DEFAULTS[selected]

    def known(path: tuple[str, ...]) -> bool:
        node: Any = canonical
        for part in path:
            if not isinstance(node, dict) or part not in node:
                return False
            node = node[part]
        return True

    def walk(target: dict[str, Any], changes: dict[str, Any], path: tuple[str, ...]) -> None:
        for field, value in changes.items():
            if not isinstance(field, str) or not field:
                raise SourceFactsError("Tên trường nguồn không hợp lệ.")
            child = (*path, field)
            if not known(child):
                raise SourceFactsError("Trường nguồn không được phép chỉnh: " + ".".join(child))
            if isinstance(value, dict) and isinstance(target.get(field), dict):
                walk(target[field], value, child)
                continue
            target[field] = _deep_copy(value)

    copied = cast(dict[str, Any], _deep_copy(facts))
    walk(copied, patch, ())
    return copied


def _vnd(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def _percent(rate: Any) -> str:
    decimal_rate = _decimal(rate)
    if decimal_rate is None:
        return "0%"
    percent = (decimal_rate * 100).normalize()
    text = f"{percent:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text + "%"


def _compose_interview(facts: dict[str, Any]) -> dict[str, Any]:
    interview = facts["interview"]
    subject = f"BẢN NHÁP - Thư mời phỏng vấn {facts['candidate']} - {interview['date']}"
    body = (
        f"Chào anh/chị {facts['candidate']},\n\n"
        f"{facts['company']} trân trọng mời anh/chị tham dự buổi phỏng vấn vòng đầu "
        f"cho vị trí {facts['role']}.\n\n"
        f"- Thời gian: {interview['time']} ngày {interview['date']} "
        f"(múi giờ {interview['timezone']}).\n"
        f"- Hình thức: {interview['format']}.\n"
        f"- Địa điểm: {interview['location']}.\n"
        f"- Người phỏng vấn: {facts['interviewer']}.\n"
        f"- Nội dung chuẩn bị: {facts['preparation']}.\n"
        f"- Giấy tờ cần lưu ý: {facts['sensitive_documents']}.\n"
        f"- Vui lòng phản hồi trước {facts['response_deadline']}.\n"
        f"- Liên hệ: {facts['contact_email']}.\n\n"
        f"Người xác nhận nội dung theo nguồn: {facts['approved_by']}.\n\n"
        "Đây là bản nháp do trợ lý HR soạn để người phụ trách kiểm tra. Thư chưa "
        "được gửi, lịch chưa được xác nhận với ứng viên và chưa có quyết định "
        "tuyển dụng.\n\n"
        f"Trạng thái nguồn: {facts['status']}.\n\n"
        "Trân trọng,\n"
        f"Bộ phận HR - {facts['company']}"
    )
    checklist = (
        f"- [ ] Đối chiếu tên ứng viên {facts['candidate']}, vị trí {facts['role']} "
        f"và lịch {interview['time']} ngày {interview['date']} "
        f"({interview['timezone']}).\n"
        f"- [ ] Xác nhận {facts['interviewer']} còn trống lịch và địa điểm "
        f"{interview['location']} còn phù hợp.\n"
        f"- [ ] Kiểm tra nội dung gửi ứng viên: {facts['preparation']}; lưu ý "
        f"{facts['sensitive_documents']}.\n"
        f"- [ ] Gửi thư sau khi {facts['approved_by']} kiểm tra nội dung; ghi lại "
        "thời điểm gửi.\n"
        f"- [ ] Theo dõi phản hồi trước {facts['response_deadline']} qua "
        f"{facts['contact_email']}.\n"
        "- [ ] Chỉ cập nhật trạng thái xác nhận khi có phản hồi thật; không tự kết "
        "luận tuyển dụng."
    )
    limitations = (
        "Bản nháp chưa gửi email, chưa xác nhận lịch với ứng viên và chưa có quyết "
        "định tuyển dụng. Không có lời hứa về lương, đãi ngộ hay kết quả tuyển "
        "dụng. Việc gửi thư và xác nhận lịch vẫn chờ người phụ trách HR thực hiện."
    )
    return {
        "email_subject": subject,
        "email_body": body,
        "hr_checklist": checklist,
        "limitations": limitations,
    }


def _compose_onboarding(facts: dict[str, Any]) -> dict[str, Any]:
    approval = facts["approval"]
    preboarding = (
        f"- {facts['hr_contact']}: xác nhận hồ sơ, ngày bắt đầu "
        f"{facts['start_weekday']} {facts['start_date']} và đầu mối liên hệ; chưa "
        "hoàn tất hồ sơ nhân sự.\n"
        f"- {facts['manager']}: xác nhận kế hoạch tuần đầu và phạm vi quyền truy "
        "cập cần thiết.\n"
        f"- {facts['it_contact']}: chỉ cấp tài khoản sau khi có yêu cầu và phê "
        "duyệt của quản lý; chưa tạo tài khoản.\n"
        f"- {facts['hr_contact']} và {facts['manager']}: chuẩn bị chỗ ngồi, thiết "
        f"bị và lịch giới thiệu tại {facts['office']}; ghi bằng chứng bàn giao.\n"
        f"- {facts['employee']}: đọc hướng dẫn an toàn, bảo mật và quy trình mua "
        "hàng trước ngày đầu."
    )
    parts: list[str] = []
    for item in facts["days"]:
        parsed = _parse_vn_date(item["date"])
        weekday = _WEEKDAYS[parsed.weekday()] if parsed is not None else ""
        parts.append(
            f"Ngày {item['day']} - {weekday} {item['date']}: {item['theme']}.\n"
            f"  Mục tiêu: {item['objective']}\n"
            f"  Hành động: {item['actions']}\n"
            f"  Owner: {item['owner']}\n"
            f"  Bằng chứng: {item['evidence']}\n"
            f"  Kiểm tra: {item['check']}"
        )
    plan = "\n\n".join(parts) + ("\n\nToàn bộ kế hoạch đang ở trạng thái dự kiến; chưa thực hiện.")
    gates = (
        f"- Quản lý trực tiếp: {approval['manager']}.\n"
        f"- IT: {approval['it']}.\n"
        f"- HR: {approval['hr']}.\n"
        "- Mọi thay đổi quyền truy cập phải có yêu cầu và bằng chứng phê duyệt; "
        "đây là việc dự kiến, chưa thực hiện."
    )
    questions = (
        f"- {facts['employee']} có giải thích đúng kênh báo sự cố và quy tắc bảo "
        "mật không?\n"
        "- Hồ sơ mua hàng giả lập có phân biệt rõ đề nghị, phê duyệt và đơn mua "
        "không?\n"
        "- Quyền truy cập được cấp có đúng phạm vi tối thiểu và có bằng chứng phê "
        "duyệt không?\n"
        f"- Điểm nào cần {facts['manager']} và {facts['hr_contact']} hỗ trợ thêm "
        "trong 30 ngày tới?\n"
        "- Có hành động nào bị hiểu nhầm là đã xong việc hoặc đã chi tiền không?"
    )
    return {
        "preboarding": preboarding,
        "seven_day_plan": plan,
        "approval_gates": gates,
        "review_questions": questions,
    }


def _quote_amounts(
    quantity: int, unit_price: int, freight: int, tax_rate: Any
) -> tuple[int, int, int]:
    goods = quantity * unit_price
    before_tax = goods + freight
    rate = _decimal(tax_rate) or Decimal(0)
    vat = int((Decimal(before_tax) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return goods, vat, before_tax + vat


def _quote_rows(facts: dict[str, Any]) -> list[dict[str, Any]]:
    quantity = int(facts["quantity"])
    cap = int(facts["budget_cap_vnd"])
    deadline = _parse_vn_date(facts["delivery_deadline"])
    min_warranty = int(facts["min_warranty_months"])
    rows: list[dict[str, Any]] = []
    for key in sorted(facts["quotes"]):
        quote = facts["quotes"][key]
        goods, vat, total = _quote_amounts(
            quantity,
            int(quote["unit_price_vnd"]),
            int(quote["freight_vnd"]),
            facts["tax_rate"],
        )
        delivery = _parse_vn_date(quote["delivery_date"])
        eligible = (
            total <= cap
            and delivery is not None
            and deadline is not None
            and delivery <= deadline
            and int(quote["warranty_months"]) >= min_warranty
        )
        rows.append(
            {
                "id": str(quote["id"]).upper(),
                "supplier": str(quote["supplier"]),
                "unit_price": int(quote["unit_price_vnd"]),
                "freight": int(quote["freight_vnd"]),
                "goods": goods,
                "before_tax": goods + int(quote["freight_vnd"]),
                "vat": vat,
                "total": total,
                "delivery": delivery,
                "delivery_text": str(quote["delivery_date"]),
                "warranty": int(quote["warranty_months"]),
                "valid_until": str(quote["valid_until"]),
                "eligible": eligible,
            }
        )
    rows.sort(key=lambda row: row["id"])
    return rows


def _rank_eligible(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    eligible = [row for row in rows if row["eligible"]]
    return sorted(
        eligible,
        key=lambda row: (
            row["total"],
            -row["warranty"],
            row["delivery"] or date.max,
        ),
    )


def _compose_quotes(facts: dict[str, Any]) -> dict[str, Any]:
    rows = _quote_rows(facts)
    cap = int(facts["budget_cap_vnd"])
    rate_text = _percent(facts["tax_rate"])
    quantity = int(facts["quantity"])
    deadline_text = str(facts["delivery_deadline"])
    deadline = _parse_vn_date(deadline_text)
    min_warranty = int(facts["min_warranty_months"])

    comparison = [
        f"Hồ sơ {facts['case_code']} ngày {facts['date']}: {quantity} "
        f"{facts['item']}, tiền tệ {facts['currency']}, thuế VAT {rate_text}.",
        "",
        "| Mã | Nhà cung cấp | Đơn giá (VND) | Tiền hàng | Phí VC/lắp ráp | "
        "Tổng trước VAT | VAT | Tổng thanh toán | Ngày giao | Bảo hành |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for row in rows:
        comparison.append(
            f"| {row['id']} | {row['supplier']} | {_vnd(row['unit_price'])} | "
            f"{_vnd(row['goods'])} | {_vnd(row['freight'])} | "
            f"{_vnd(row['before_tax'])} | {_vnd(row['vat'])} | "
            f"{_vnd(row['total'])} | {row['delivery_text']} | "
            f"{row['warranty']} tháng |"
        )
    remaining = "; ".join(
        f"{row['id']} {_vnd(cap - row['total'])} VND"
        + ("" if row["total"] <= cap else " (vượt ngân sách)")
        for row in rows
    )
    comparison.extend(
        [
            "",
            f"Công thức: tiền hàng = {quantity} x đơn giá; tổng trước VAT = tiền "
            f"hàng + phí; VAT = {rate_text} x tổng trước VAT; tổng thanh toán = "
            f"tổng trước VAT + VAT. Ngân sách tối đa {_vnd(cap)} VND. Còn lại: "
            f"{remaining}.",
        ]
    )

    eligibility = [
        f"| Mã | Tổng ≤ {_vnd(cap)} VND | Giao ≤ {deadline_text} | "
        f"Bảo hành ≥ {min_warranty} tháng | Kết quả |",
        "|---|---|---|---|---|",
    ]
    for row in rows:
        total_mark = "Đạt" if row["total"] <= cap else "Không đạt"
        delivery_ok = (
            row["delivery"] is not None and deadline is not None and row["delivery"] <= deadline
        )
        delivery_mark = "Đạt" if delivery_ok else "Không đạt"
        warranty_mark = "Đạt" if row["warranty"] >= min_warranty else "Không đạt"
        outcome = "Đủ điều kiện" if row["eligible"] else "Loại"
        eligibility.append(
            f"| {row['id']} | {total_mark} ({_vnd(row['total'])} VND) | "
            f"{delivery_mark} ({row['delivery_text']}) | "
            f"{warranty_mark} ({row['warranty']} tháng) | {outcome} |"
        )
    ranked = _rank_eligible(rows)
    if ranked:
        eligibility.extend(
            [
                "",
                "Đủ cả ba điều kiện: "
                + ", ".join(f"{row['id']} - {row['supplier']}" for row in ranked)
                + ".",
            ]
        )
    else:
        eligibility.extend(["", "Không báo giá nào đủ cả ba điều kiện bắt buộc."])

    if ranked:
        winner = ranked[0]
        recommendation = (
            f"ĐỀ XUẤT CHỜ PHÊ DUYỆT: chọn {winner['id']} - {winner['supplier']}, "
            f"tổng thanh toán {_vnd(winner['total'])} VND, giao "
            f"{winner['delivery_text']}, bảo hành {winner['warranty']} tháng. "
        )
        if len(ranked) > 1:
            backup = ranked[1]
            recommendation += (
                f"Phương án dự phòng: {backup['id']} - {backup['supplier']}, "
                f"tổng thanh toán {_vnd(backup['total'])} VND, giao "
                f"{backup['delivery_text']}, bảo hành {backup['warranty']} tháng. "
            )
        else:
            recommendation += "Không có phương án dự phòng đủ điều kiện. "
        recommendation += (
            "Tiêu chí: tổng thanh toán thấp nhất; nếu bằng nhau chọn bảo hành dài "
            "hơn; nếu vẫn bằng chọn ngày giao sớm hơn. Chưa có nhà cung cấp nào "
            "trúng thầu, chưa phát hành đơn mua và chưa thanh toán. Đề xuất chỉ có "
            "hiệu lực sau khi các cổng duyệt bên dưới hoàn tất."
        )
    else:
        recommendation = (
            "ĐỀ XUẤT CHỜ PHÊ DUYỆT: không có báo giá nào đủ điều kiện để chọn. "
            "Cần bổ sung báo giá đạt cả ba điều kiện trước khi trình người có thẩm "
            "quyền. Chưa có nhà cung cấp nào trúng thầu, chưa phát hành đơn mua và "
            "chưa thanh toán."
        )
    recommendation += (
        f" Các cổng duyệt: {facts['approvals']['reviewer']} rà soát nội dung; "
        f"{facts['approvals']['finance']} xác nhận thuế và ngân sách; "
        f"{facts['approvals']['purchase_approver']} ký duyệt mua. Chưa ai phê duyệt."
    )

    valid_lines = "; ".join(f"{row['id']} đến {row['valid_until']}" for row in rows)
    risks = (
        f"- Hiệu lực báo giá: {valid_lines}. Nếu đơn mua chưa được phát hành trước "
        f"{facts['award_deadline']}, phải xác nhận lại giá, phí, VAT, ngày giao và "
        "bảo hành với nhà cung cấp.\n"
        f"- Điều kiện thanh toán nguồn: {facts['payment_terms']}.\n"
        f"- {facts['approvals']['reviewer']} rà soát nội dung và điều kiện.\n"
        f"- {facts['approvals']['finance']} xác nhận thuế, ngân sách và hóa đơn.\n"
        f"- {facts['approvals']['purchase_approver']} ký duyệt mua trước khi phát "
        "hành đơn.\n"
        f"- Trạng thái: {facts['approvals']['status']}; chưa ai phê duyệt; không "
        "tuyên bố trúng thầu, không đặt hàng và không thanh toán."
    )
    return {
        "cost_comparison": "\n".join(comparison),
        "eligibility": "\n".join(eligibility),
        "recommendation": recommendation,
        "risks_and_approvals": risks,
    }


def compose_template(snapshot: Any, model_output: dict[str, Any] | None) -> dict[str, Any]:
    """Compose the factual artifact from the confirmed snapshot.

    The model may draft prose elsewhere, but every field of these artifacts is
    source-owned. *model_output* is accepted for dispatch symmetry with
    ``compose_rfq`` and deliberately not used as an oracle: a model cannot be
    the authority for a candidate name, a date or a total.
    """
    problem = template_facts_problem(snapshot)
    if problem:
        raise SourceFactsError(problem)
    del model_output
    assert isinstance(snapshot, dict)
    schema = snapshot["schema"]
    facts = snapshot["facts"]
    if schema == HR_INTERVIEW_SCHEMA:
        return _compose_interview(facts)
    if schema == HR_ONBOARDING_SCHEMA:
        return _compose_onboarding(facts)
    return _compose_quotes(facts)


def _date_tokens(text: str) -> list[tuple[str, date | None]]:
    tokens: list[tuple[str, date | None]] = []
    for match in _VN_DATE.finditer(text):
        raw = match.group(0)
        try:
            tokens.append(
                (raw, date(int(match.group(3)), int(match.group(2)), int(match.group(1))))
            )
        except ValueError:
            tokens.append((raw, None))
    return tokens


def _unexpected_dates(text: str, allowed: set[date]) -> list[str]:
    problems: list[str] = []
    for raw, parsed in _date_tokens(text):
        if parsed is None:
            problems.append(f"Ngày không hợp lệ trong bản nháp: {raw}.")
        elif parsed not in allowed:
            problems.append(f"Ngày không có trong nguồn: {raw}.")
    return problems


def _interview_content_problems(output: dict[str, Any], facts: dict[str, Any]) -> list[str]:
    interview = facts["interview"]
    problems: list[str] = []
    expected: dict[str, tuple[str, ...]] = {
        "email_subject": ("BẢN NHÁP", str(facts["candidate"]), str(interview["date"])),
        "email_body": (
            str(facts["company"]),
            str(facts["role"]),
            str(facts["candidate"]),
            str(facts["approved_by"]),
            str(facts["interviewer"]),
            str(facts["contact_email"]),
            str(facts["response_deadline"]),
            str(facts["preparation"]),
            str(facts["sensitive_documents"]),
            str(interview["date"]),
            str(interview["time"]),
            str(interview["timezone"]),
            str(interview["format"]),
            str(interview["location"]),
        ),
        "hr_checklist": (
            str(interview["date"]),
            str(facts["response_deadline"]),
            str(facts["interviewer"]),
            str(facts["contact_email"]),
        ),
        "limitations": ("chưa", "tuyển dụng"),
    }
    for field, values in expected.items():
        text = str(output.get(field, ""))
        for value in values:
            if value not in text:
                problems.append(f"{field} thiếu dữ kiện nguồn: {value}.")
    allowed = {
        parsed
        for parsed in (
            _parse_vn_date(interview["date"]),
            _parse_vn_date(facts["response_deadline"]),
        )
        if parsed is not None
    }
    problems.extend(_unexpected_dates("\n".join(str(v) for v in output.values()), allowed))
    return problems


def _onboarding_content_problems(output: dict[str, Any], facts: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    preboarding = str(output.get("preboarding", ""))
    for label, value in (
        ("nhân sự", facts["employee"]),
        ("ngày bắt đầu", facts["start_date"]),
        ("văn phòng", facts["office"]),
        ("quản lý", facts["manager"]),
        ("HR", facts["hr_contact"]),
        ("IT", facts["it_contact"]),
    ):
        if str(value) not in preboarding:
            problems.append(f"preboarding thiếu {label}: {value}.")
    plan = str(output.get("seven_day_plan", ""))
    days = facts["days"]
    for index, item in enumerate(days):
        for label, value in (
            ("ngày", item["date"]),
            ("chủ đề", item["theme"]),
            ("mục tiêu", item["objective"]),
            ("hành động", item["actions"]),
            ("owner", item["owner"]),
            ("bằng chứng", item["evidence"]),
            ("kiểm tra", item["check"]),
        ):
            if str(value) not in plan:
                problems.append(f"seven_day_plan thiếu {label} của ngày {index + 1}: {value}.")
        if f"Ngày {item['day']}" not in plan:
            problems.append(f"seven_day_plan thiếu nhãn Ngày {item['day']}.")
    gates = str(output.get("approval_gates", ""))
    for key, label in (
        ("manager", "quản lý"),
        ("it", "IT"),
        ("hr", "HR"),
    ):
        value = str(facts["approval"][key])
        if value not in gates:
            problems.append(f"approval_gates thiếu điều kiện {label}: {value}.")
    questions = str(output.get("review_questions", ""))
    for label, value in (("nhân sự", facts["employee"]), ("quản lý", facts["manager"])):
        if str(value) not in questions:
            problems.append(f"review_questions thiếu {label}: {value}.")
    expected = _expected_workdays(facts)
    allowed = set(expected) if expected is not None else set()
    problems.extend(_unexpected_dates("\n".join(str(v) for v in output.values()), allowed))
    return problems


def _independent_quote_rows(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """Recompute the comparison without calling the composer or its arithmetic.

    This is the second opinion: it uses its own loop, its own Decimal work and
    its own eligibility decision, so a bug in ``_compose_quotes`` cannot make
    the check agree with the mistake.
    """
    quantity = int(facts["quantity"])
    cap = int(facts["budget_cap_vnd"])
    min_warranty = int(facts["min_warranty_months"])
    deadline = _parse_vn_date(facts["delivery_deadline"])
    rate = Decimal(str(facts["tax_rate"]))
    rows: list[dict[str, Any]] = []
    for key in sorted(facts["quotes"]):
        quote = facts["quotes"][key]
        goods = quantity * int(quote["unit_price_vnd"])
        before_tax = goods + int(quote["freight_vnd"])
        vat = int((Decimal(before_tax) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        total = before_tax + vat
        delivery = _parse_vn_date(quote["delivery_date"])
        eligible = (
            total <= cap
            and delivery is not None
            and deadline is not None
            and delivery <= deadline
            and int(quote["warranty_months"]) >= min_warranty
        )
        rows.append(
            {
                "id": str(quote["id"]).upper(),
                "supplier": str(quote["supplier"]),
                "goods": goods,
                "before_tax": before_tax,
                "vat": vat,
                "total": total,
                "delivery": delivery,
                "delivery_text": str(quote["delivery_date"]),
                "warranty": int(quote["warranty_months"]),
                "eligible": eligible,
            }
        )
    return rows


def _line_with(text: str, prefix: str) -> str | None:
    for line in text.splitlines():
        if line.strip().startswith(prefix):
            return line
    return None


def _quotes_content_problems(output: dict[str, Any], facts: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    cost = str(output.get("cost_comparison", ""))
    eligibility = str(output.get("eligibility", ""))
    recommendation = str(output.get("recommendation", ""))
    risks = str(output.get("risks_and_approvals", ""))
    rows = _independent_quote_rows(facts)
    cap = int(facts["budget_cap_vnd"])
    rate_text = _percent(facts["tax_rate"])
    quantity = int(facts["quantity"])

    if "Công thức" not in cost:
        problems.append("cost_comparison thiếu phần công thức tính.")
    for token in (str(facts["item"]), _vnd(cap), rate_text, str(quantity)):
        if token not in cost:
            problems.append(f"cost_comparison thiếu dữ kiện nguồn: {token}.")
    for row in rows:
        line = _line_with(cost, f"| {row['id']} |")
        if line is None:
            problems.append(f"cost_comparison thiếu dòng báo giá {row['id']}.")
            continue
        for label, token in (
            ("nhà cung cấp", row["supplier"]),
            ("tiền hàng", _vnd(row["goods"])),
            ("VAT", _vnd(row["vat"])),
            ("tổng thanh toán", _vnd(row["total"])),
            ("ngày giao", row["delivery_text"]),
        ):
            if token not in line:
                problems.append(
                    f"Báo giá {row['id']} trong cost_comparison thiếu {label}: {token}."
                )
        if f"{row['warranty']} tháng" not in line:
            problems.append(f"Báo giá {row['id']} thiếu bảo hành {row['warranty']} tháng.")
    eligibility_line: dict[str, str | None] = {
        row["id"]: _line_with(eligibility, f"| {row['id']} |") for row in rows
    }
    for row in rows:
        line = eligibility_line[row["id"]]
        if line is None:
            problems.append(f"eligibility thiếu dòng báo giá {row['id']}.")
            continue
        if ("Đủ điều kiện" in line) != bool(row["eligible"]):
            problems.append(f"eligibility kết luận sai cho báo giá {row['id']}.")
        if ("Loại" in line) == bool(row["eligible"]):
            problems.append(f"eligibility thiếu kết luận loại cho báo giá {row['id']}.")
        if _vnd(row["total"]) not in line:
            problems.append(f"eligibility thiếu tổng thanh toán của {row['id']}.")

    if "CHỜ PHÊ DUYỆT" not in recommendation:
        problems.append("recommendation thiếu trạng thái CHỜ PHÊ DUYỆT.")
    chosen = {
        match.upper() for match in re.findall(r"chọn\s+([ABC])\b", recommendation, re.IGNORECASE)
    }
    eligible_rows = [row for row in rows if row["eligible"]]
    ranked = sorted(
        eligible_rows,
        key=lambda row: (row["total"], -row["warranty"], row["delivery"] or date.max),
    )
    if ranked:
        winner = ranked[0]
        if chosen != {winner["id"]}:
            problems.append(
                f"recommendation phải chọn đúng báo giá {winner['id']} "
                f"({winner['supplier']}, {_vnd(winner['total'])} VND)."
            )
        if winner["supplier"] not in recommendation:
            problems.append("recommendation thiếu tên nhà cung cấp được chọn.")
        if _vnd(winner["total"]) not in recommendation:
            problems.append("recommendation thiếu tổng thanh toán của báo giá được chọn.")
        if winner["delivery_text"] not in recommendation:
            problems.append("recommendation thiếu ngày giao của báo giá được chọn.")
    else:
        if chosen:
            problems.append("recommendation chọn một báo giá dù không báo giá nào đủ điều kiện.")
        if "không có báo giá" not in recommendation.lower():
            problems.append("recommendation phải nói rõ không có báo giá đủ điều kiện.")

    for key, label in (
        ("reviewer", "người rà soát"),
        ("finance", "người xác nhận tài chính"),
        ("purchase_approver", "người duyệt mua"),
    ):
        value = str(facts["approvals"][key])
        if value not in recommendation:
            problems.append(f"recommendation thiếu {label}: {value}.")
    if str(facts["award_deadline"]) not in risks:
        problems.append("risks_and_approvals thiếu hạn phát hành đơn mua.")
    for key, label in (
        ("reviewer", "người rà soát"),
        ("finance", "người xác nhận tài chính"),
        ("purchase_approver", "người duyệt mua"),
    ):
        value = str(facts["approvals"][key])
        if value not in risks:
            problems.append(f"risks_and_approvals thiếu {label}: {value}.")
    if str(facts["payment_terms"]) not in risks:
        problems.append("risks_and_approvals thiếu điều kiện thanh toán nguồn.")
    return problems


def template_content_problems(output: Any, snapshot: Any) -> tuple[str, ...]:
    """Independent content checks for a composed template artifact.

    A completed task with the right keys is not evidence the document is usable.
    This re-derives names, dates, totals, eligibility and the winner from the
    snapshot, and refuses action claims the source does not support.
    """
    problem = template_facts_problem(snapshot)
    if problem:
        return (problem,)
    if not isinstance(output, dict):
        return ("Bản nháp không phải đối tượng JSON.",)
    assert isinstance(snapshot, dict)
    schema = snapshot["schema"]
    facts = snapshot["facts"]
    problems: list[str] = []
    for field in _OUTPUT_KEYS[schema]:
        value = output.get(field)
        if not isinstance(value, str) or len(value.strip()) < 20:
            problems.append(f"Thiếu hoặc quá ngắn: {field}.")
    text = "\n".join(str(output.get(field, "")) for field in _OUTPUT_KEYS[schema]).lower()
    for claim in FORBIDDEN_CLAIMS:
        if claim in text:
            problems.append(f"Bản nháp khẳng định hành động chưa xảy ra: {claim}.")
    if schema == HR_INTERVIEW_SCHEMA:
        problems.extend(_interview_content_problems(output, facts))
    elif schema == HR_ONBOARDING_SCHEMA:
        problems.extend(_onboarding_content_problems(output, facts))
    else:
        problems.extend(_quotes_content_problems(output, facts))
    return tuple(problems)


def _interview_goal(facts: dict[str, Any]) -> str:
    interview = facts["interview"]
    return (
        "SYNTHETIC / DỮ LIỆU GIẢ LẬP. Chỉ soạn thảo tiếng Việt; không gửi email, "
        "không xác nhận lịch thay người và không đưa ra quyết định tuyển dụng.\n\n"
        f"Công ty: {facts['company']}. Vị trí: {facts['role']}. Ứng viên: "
        f"{facts['candidate']}. Người xác nhận nội dung: {facts['approved_by']}. "
        f"Người phỏng vấn: {facts['interviewer']}. Liên hệ: "
        f"{facts['contact_email']}.\n"
        f"Lịch phỏng vấn: {interview['time']} ngày {interview['date']}, múi giờ "
        f"{interview['timezone']}, hình thức {interview['format']}, địa điểm "
        f"{interview['location']}.\n"
        f"Hạn phản hồi của ứng viên: {facts['response_deadline']}. Chuẩn bị: "
        f"{facts['preparation']}. Giấy tờ nhạy cảm: "
        f"{facts['sensitive_documents']}.\n"
        f"Trạng thái nguồn: {facts['status']}.\n\n"
        "Sản phẩm phải trả gồm đúng bốn trường: email_subject (tiêu đề thư mời), "
        "email_body (toàn văn thư bản nháp), hr_checklist (checklist HR xác nhận "
        "lịch và theo dõi phản hồi), limitations (phạm vi bản nháp và các hành "
        "động chưa thực hiện). Dùng đúng tên, vị trí, lịch, địa điểm, người phỏng "
        "vấn và liên hệ ở trên; ghi rõ đây là bản nháp chưa gửi; không hứa lương "
        "và không khẳng định việc gửi thư, phê duyệt hay tuyển dụng đã xảy ra."
    )


def _onboarding_goal(facts: dict[str, Any]) -> str:
    days = "; ".join(
        f"ngày {item['day']} ({item['date']}): {item['theme']}" for item in facts["days"]
    )
    return (
        "SYNTHETIC / DỮ LIỆU GIẢ LẬP. Chỉ lập kế hoạch nội bộ bằng tiếng Việt; "
        "không tạo tài khoản, không gửi thư và không khai đã hoàn tất công việc.\n\n"
        f"Công ty: {facts['company']}. Nhân sự: {facts['employee']}. Vị trí: "
        f"{facts['role']}. Bắt đầu {facts['start_weekday']} {facts['start_date']} "
        f"tại {facts['office']}. Lịch làm việc: {facts['work_schedule']}. Quản lý "
        f"trực tiếp: {facts['manager']}. HR: {facts['hr_contact']}. IT: "
        f"{facts['it_contact']}. QA: {facts['qa_contact']}.\n"
        f"Điều kiện phê duyệt: quản lý - {facts['approval']['manager']}; IT - "
        f"{facts['approval']['it']}; HR - {facts['approval']['hr']}.\n"
        f"Bảy ngày làm việc: {days}.\n\n"
        "Sản phẩm phải trả gồm đúng bốn trường: preboarding (checklist trước ngày "
        "đầu với người phụ trách), seven_day_plan (đủ bảy ngày, ngày lịch, mục "
        "tiêu, hành động, owner, bằng chứng và tiêu chí kiểm tra), approval_gates "
        "(các việc phải chờ quản lý hoặc HR xác nhận), review_questions (câu hỏi "
        "kiểm tra và nhu cầu hỗ trợ sau bảy ngày). Ghi rõ mọi việc đang ở trạng "
        "thái dự kiến, chưa thực hiện; không tự quyết định quyền truy cập hay kết "
        "quả thử việc."
    )


def _quotes_goal(facts: dict[str, Any]) -> str:
    quote_lines: list[str] = []
    for key in sorted(facts["quotes"]):
        quote = facts["quotes"][key]
        quote_lines.append(
            f"{quote['id']}: {quote['supplier']}, đơn giá "
            f"{_vnd(int(quote['unit_price_vnd']))} VND/đơn vị, phí vận chuyển/lắp "
            f"ráp {_vnd(int(quote['freight_vnd']))} VND cả lô, giao "
            f"{quote['delivery_date']}, bảo hành {quote['warranty_months']} tháng, "
            f"hiệu lực đến {quote['valid_until']}, thanh toán "
            f"{quote['payment_terms']}"
        )
    return (
        "SYNTHETIC / DỮ LIỆU GIẢ LẬP. Chỉ phân tích bằng tiếng Việt; không gửi "
        "email, không đặt hàng, không thanh toán và không tuyên bố việc phê duyệt "
        "đã xảy ra.\n\n"
        f"Hồ sơ {facts['case_code']} ngày {facts['date']} mua {facts['quantity']} "
        f"{facts['item']}, tiền tệ {facts['currency']}, VAT {_percent(facts['tax_rate'])} "
        "áp dụng cho cả tiền hàng và phí vận chuyển/lắp ráp.\n"
        f"Điều kiện bắt buộc: tổng thanh toán không quá "
        f"{_vnd(int(facts['budget_cap_vnd']))} VND, giao trước hoặc trong "
        f"{facts['delivery_deadline']}, bảo hành tối thiểu "
        f"{facts['min_warranty_months']} tháng. Hạn phát hành đơn mua dự kiến: "
        f"{facts['award_deadline']}.\n"
        + "\n".join(quote_lines)
        + f"\nĐiều kiện thanh toán chung: {facts['payment_terms']}.\n"
        f"Người rà soát: {facts['approvals']['reviewer']}. Người xác nhận tài "
        f"chính: {facts['approvals']['finance']}. Người duyệt mua: "
        f"{facts['approvals']['purchase_approver']}. Trạng thái: "
        f"{facts['approvals']['status']}.\n\n"
        "Sản phẩm phải trả gồm đúng bốn trường: cost_comparison (bảng ba báo giá "
        "với công thức, VAT và tổng thanh toán), eligibility (kiểm tra từng điều "
        "kiện cho từng nhà cung cấp), recommendation (đề xuất theo thứ tự tổng "
        "thanh toán thấp nhất, bảo hành dài hơn, ngày giao sớm hơn, và trạng thái "
        "CHỜ PHÊ DUYỆT), risks_and_approvals (rủi ro hạn hiệu lực và checklist rà "
        "soát, ký duyệt). Không dùng thang điểm tự đặt; không khẳng định việc "
        "trúng thầu, phát hành đơn mua hay thanh toán đã xảy ra."
    )


def template_goal(snapshot: dict[str, Any]) -> str:
    """The model-visible brief, rendered from the confirmed source record.

    A source edit changes this text, so the model cannot keep drafting against
    the previous candidate, date or quote set while the composer uses the new
    one.
    """
    problem = template_facts_problem(snapshot)
    if problem:
        raise SourceFactsError(problem)
    schema = snapshot["schema"]
    facts = snapshot["facts"]
    if schema == HR_INTERVIEW_SCHEMA:
        return _interview_goal(facts)
    if schema == HR_ONBOARDING_SCHEMA:
        return _onboarding_goal(facts)
    return _quotes_goal(facts)


__all__ = [
    "FORBIDDEN_CLAIMS",
    "HR_INTERVIEW_SCHEMA",
    "HR_ONBOARDING_SCHEMA",
    "PROCUREMENT_QUOTES_SCHEMA",
    "SOURCE_VERSION",
    "TEMPLATE_SOURCE_SCHEMAS",
    "compose_template",
    "is_template_schema",
    "template_content_problems",
    "template_defaults",
    "template_fact_paths",
    "template_facts_problem",
    "template_goal",
    "template_labels",
    "template_merge_facts",
    "template_snapshot",
]
