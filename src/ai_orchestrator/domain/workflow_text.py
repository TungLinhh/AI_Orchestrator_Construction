"""Keep generated prose readable while preserving source quotations and names."""

import re
from typing import Any


def validate_generated_text(value: Any, allowed_names: set[str] | None = None) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key != "evidence_quote":
                validate_generated_text(child, allowed_names)
    elif isinstance(value, list):
        for child in value:
            validate_generated_text(child, allowed_names)
    elif isinstance(value, str):
        if re.search(r"</?(?:arg_key|arg_value|tool_call|parameter)\b", value, re.I):
            raise ValueError("Replace protocol placeholders with actual artifact text")
        prose = value
        for name in sorted(allowed_names or (), key=len, reverse=True):
            if name:
                prose = prose.replace(name, "")
        if re.search(r"[\u4e00-\u9fff]", prose):
            raise ValueError(
                "Use Vietnamese or English consistently for generated prose; preserve source"
                " quotations and names but replace unexplained Chinese fragments"
            )


# A role title and a recruitment request are not a reviewed delegation matrix.
# Current hiring intake has no structured, approved DOA source. Keep that gap
# explicit in the artifact rather than turning a plausible model sentence into
# corporate authority. This policy text is validated, never silently composed.
JD_AUTHORITY_POLICY = (
    "Chính sách hệ thống khi thiếu nguồn DOA: chưa xác nhận ma trận thẩm quyền "
    "(DOA) của vị trí. Vị trí chỉ lập đề xuất và "
    "chuyển người có thẩm quyền phê duyệt; không tự phê duyệt tuyển dụng, lương "
    "hoặc ngân sách. Cần người phụ trách xác nhận ma trận DOA trước khi giao quyền."
)


def validate_jd_authority(authority: str) -> None:
    """Hiring intake cannot establish corporate authority from free-form prose."""
    if authority != JD_AUTHORITY_POLICY:
        raise ValueError(
            "JD approval authority is unconfirmed: no reviewed DOA matrix was supplied. "
            "Use the exact system policy text for Thẩm quyền (DOA): " + JD_AUTHORITY_POLICY
        )


JD_KPI_POLICY = (
    "Chính sách hệ thống khi thiếu nguồn KPI: chưa có chỉ tiêu hiệu suất công việc "
    "được người phụ trách xác nhận. Cần xác định chỉ số, cách đo, nguồn dữ liệu và "
    "mục tiêu trước khi dùng để đánh giá nhân viên. Trọng số và ngưỡng rubric chỉ "
    "dùng sàng lọc ứng viên, không phải KPI công việc."
)


def validate_jd_kpis(section: str, kpis: list[str]) -> None:
    """Do not promote recruitment screening settings into performance targets."""
    if section != JD_KPI_POLICY or kpis != [JD_KPI_POLICY]:
        raise ValueError(
            "No confirmed job-performance KPI source was supplied. Screening rubric "
            "weights and threshold cannot become employee performance targets. Use "
            "the exact system KPI policy text in the KPI section and as the sole kpis "
            "entry: " + JD_KPI_POLICY
        )
