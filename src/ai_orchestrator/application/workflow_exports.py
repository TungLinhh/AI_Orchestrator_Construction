"""Render a tenant-authorized persisted workflow without model interpretation."""

from __future__ import annotations

from typing import Any

from ai_orchestrator.domain.business_workflow import WORKFLOWS


def _content(value: Any, level: int = 3) -> str:
    if isinstance(value, dict):
        return "\n\n".join(
            f"{'#' * min(level, 6)} {key}\n\n{_content(item, level + 1)}"
            for key, item in value.items()
        )
    if isinstance(value, list):
        return (
            "\n\n".join(f"{index}. {_content(item, level)}" for index, item in enumerate(value, 1))
            or "(none recorded)"
        )
    if value is None:
        return "(not recorded)"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def render_workflow_bundle(report: dict[str, Any]) -> str:
    """Keep complete stored values and separate artifacts from authorization."""
    synthetic = bool(report.get("synthetic"))
    sections = [
        "# " + report["title"],
        "## Trạng thái và phạm vi / Status and scope\n\n"
        + f"Workflow: {report['id']}\n\n"
        + f"State: {report['status']}; stages: {report['completed']}/{report['total']}\n\n"
        + f"Mode: {report['mode']}; synthetic: {str(synthetic).lower()}\n\n"
        + "Đây là hồ sơ đã lưu tại thời điểm tải, không phải bản tạo lại bằng AI. "
        "Hoàn tất một bước soạn thảo không đồng nghĩa đã được người duyệt. "
        "Dự thảo offer/hợp đồng không phải offer đã gửi hoặc hợp đồng đã ký; "
        "kế hoạch onboarding không chứng minh đã thực hiện.\n\n"
        + "This export does not authorize external actions. Simulated reviews, synthetic "
        "onboarding and sandbox access are not real human decisions or production activity. "
        "Human approval recorded below describes the stored approval mechanism and actor ID; "
        "it does not establish that a named person independently reviewed the artifact. "
        "Synthetic browser automation or development no-auth actors must not be presented "
        "as real human acceptance.",
        "## Yêu cầu gốc / Original brief\n\n" + _content(report.get("brief", {})),
        "## Nguồn quy trình / Procedure sources\n\n" + _content(report.get("sources", [])),
    ]
    if report.get("error"):
        sections.append("## Current blocker\n\n" + str(report["error"]))
    gate_keys = {stage.key for stage in WORKFLOWS[report["kind"]] if stage.kind == "gate"}
    for stage in report["stages"]:
        output = stage.get("output") or {}
        state = (
            f"Task: {stage['id']}\n\nStage: {stage['key']}\n\nStatus: {stage['status']}"
            + f"\n\nArtifact SHA-256: {stage.get('artifact_hash') or '(not recorded)'}"
        )
        if stage["key"] in gate_keys:
            real_approval = (
                output.get("human_decision") is True and output.get("decision") == "approved"
            )
            state += "\n\nHuman approval recorded: " + str(real_approval).lower()
            state += "\n\nApproval actor ID: " + str(output.get("decided_by") or "(not recorded)")
            state += "\n\nApproval record ID: " + str(output.get("approval_id") or "(not recorded)")
        if stage.get("error"):
            state += "\n\nError: " + str(stage["error"])
        sections.append(
            "## "
            + stage["title"]
            + "\n\n"
            + state
            + "\n\n"
            + (_content(output) if output else "Chưa có sản phẩm / No artifact recorded.")
        )
    sections.extend(
        [
            "## Tổng kết đã lưu / Persisted summary\n\n" + _content(report.get("summary", {})),
            "## Chứng cứ thực thi / Execution evidence\n\n" + _content(report.get("evidence", {})),
        ]
    )
    return "\n\n".join(sections) + "\n"
