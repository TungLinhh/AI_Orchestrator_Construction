"""Render accepted report data to real files; no model-generated binary content."""

from __future__ import annotations

import io
import json
import zipfile
from html import escape
from pathlib import Path
from typing import Any

from docx import Document
from openpyxl import Workbook
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

pdfmetrics.registerFont(
    TTFont(
        "SourceReport",
        str(Path(__file__).resolve().parents[1] / "report_assets" / "DejaVuSans.ttf"),
    )
)


def _sales_sections(output: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """Every accepted Sales section as (heading, body lines).

    The writer and the export share this description so a field cannot be in the
    accepted artifact and silently absent from the downloaded document.
    """
    sections: list[tuple[str, list[str]]] = []
    crm_fields = output.get("crm_fields")
    if isinstance(crm_fields, list) and crm_fields:
        body = [
            f"{row['field']}: {row['value']} "
            f"[{row['grounding']}; {row['rule_scope']}; {row['source_id'] or 'no source'}]"
            for row in crm_fields
        ]
        sections.append(("CRM fields / Trường CRM", body))
    screening = output.get("screening")
    if isinstance(screening, list) and screening:
        body = [
            f"{row['criterion']}: {row['status']} "
            f"[{row['grounding']}; {row['rule_scope']}; {row['source_id'] or 'no source'}]"
            for row in screening
        ]
        sections.append(("Screening / Sàng lọc", body))
    rules = output.get("rules")
    if isinstance(rules, list) and rules:
        body = [
            f"[{row['rule_scope']}] {row['rule']} ({row['source_id'] or 'no source'})"
            for row in rules
        ]
        sections.append(("Rules and policy scope / Quy tắc và phạm vi", body))
    score = output.get("score_analysis")
    if isinstance(score, dict):
        body = [
            f"score={score['value']}/{score['maximum']} "
            f"threshold={score['threshold']} "
            f"threshold_scope={score['threshold_scope']} "
            f"grounding={score['grounding']} calculation={score['calculation']}",
            f"verification={score.get('verification', 'unverified')}",
        ]
        for component in score.get("components") or []:
            body.append(
                f"component {component['criterion']}: {component['value']}/{component['weight']}"
            )
        sections.append(("Score (inferred calculation) / Điểm (tính toán suy luận)", body))
    risks = output.get("risks")
    if isinstance(risks, list) and risks:
        body = []
        for index, row in enumerate(risks, 1):
            body.append(f"Risk {index}: {row['risk']}")
            body.append(f"  basis: {row['basis']}")
            body.append(f"  conditional_impact: {row['conditional_impact']}")
            body.append(f"  confirming_owner: {row['confirming_owner']}")
            body.append(f"  next_action: {row['next_action']}")
        sections.append(("Risk analysis / Phân tích rủi ro", body))
    decision = output.get("decision")
    if isinstance(decision, dict):
        sections.append(
            (
                "Go/No-Go recommendation / Đề xuất Go/No-Go",
                [
                    f"recommendation: {decision['recommendation']}",
                    f"reason: {decision['reason']}",
                    f"awaiting_authority: {str(decision['awaiting_authority']).lower()}",
                ],
            )
        )
    return sections


def _grounding_summary(output: dict[str, Any]) -> list[str] | None:
    grounding = output.get("grounding")
    if not isinstance(grounding, list) or not grounding:
        return None
    counts = {label: 0 for label in ("confirmed_fact", "inferred", "proposed", "missing")}
    for entry in grounding:
        basis = entry.get("basis")
        if basis in counts:
            counts[basis] += 1
    return [f"{label}={counts[label]}" for label in counts]


def missing_export_sections(
    output: dict[str, Any], manifest: dict[str, Any], rendered: str
) -> list[str]:
    """Accepted sections that did not reach the rendered document.

    This is deliberately a check over the produced text, not over the code: a
    section can exist in the database and be dropped by one writer branch.
    """
    missing: list[str] = []

    def need(label: str, value: Any) -> None:
        if value is None:
            return
        text = str(value)
        if text and text not in rendered:
            missing.append(label + ": " + text[:80])

    need("summary", output.get("summary"))
    for finding in output.get("findings") or []:
        need("finding text", finding.get("text"))
        need("finding quote", finding.get("quote"))
    for limitation in output.get("limitations") or []:
        need("limitation", limitation)
    for key, value in (output.get("deliverables") or {}).items():
        need("deliverable " + key, value)
    for entry in output.get("grounding") or []:
        need("grounding claim", entry.get("claim"))
        need("grounding basis", entry.get("basis"))
        need("grounding source", entry.get("source_id"))
    for key in ("winner", "total_vnd"):
        if key in output:
            need(key, output[key])
    for heading, body in _sales_sections(output):
        for line in body:
            need(heading, line)
    if isinstance(output.get("crm_fields"), list):
        for row in output["crm_fields"]:
            need("CRM field", row.get("field"))
            need("CRM value", row.get("value"))
    if isinstance(output.get("screening"), list):
        for row in output["screening"]:
            need("screening criterion", row.get("criterion"))
            need("screening status", row.get("status"))
    if isinstance(output.get("risks"), list):
        for row in output["risks"]:
            for field in ("risk", "basis", "conditional_impact", "confirming_owner", "next_action"):
                need("risk " + field, row.get(field))
    if isinstance(output.get("decision"), dict):
        need("decision recommendation", output["decision"].get("recommendation"))
        need("decision reason", output["decision"].get("reason"))
    summary = _grounding_summary(output)
    if summary is not None:
        for item in summary:
            need("grounding label", item)
    for source in manifest.get("sources", []):
        need("source id", source.get("id"))
        need("source sha256", source.get("sha256"))
    need("manifest sha256", manifest.get("sha256"))
    return missing


def render_exports(
    title: str,
    output: dict[str, Any],
    manifest: dict[str, Any],
    originals: list[tuple[str, bytes]] | None = None,
) -> dict[str, tuple[bytes, str]]:
    label = (
        "CONTAINS MOCK SOURCES / CÓ NGUỒN MOCK"
        if any(s["synthetic"] for s in manifest["sources"])
        else "DRAFT FOR REVIEW / BẢN NHÁP ĐỂ RÀ SOÁT"
    )
    lines = [title, label, output["summary"]]
    if "winner" in output:
        lines.append(f"Winner: {output['winner']} | Total VND: {output['total_vnd']}")
    doc = Document()
    doc.add_heading(title, 0)
    doc.add_paragraph(label)
    doc.add_paragraph(output["summary"])
    if "winner" in output:
        doc.add_paragraph(lines[-1])
    table = doc.add_table(rows=1, cols=3)
    for cell, text in zip(
        table.rows[0].cells, ("Finding", "Source / location", "Verbatim evidence"), strict=True
    ):
        cell.text = text
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Report"

    def row(values: list[Any]) -> None:
        sheet.append(values)
        # Uploaded/model text must remain literal text, never spreadsheet formulas.
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    row([title, label])
    row(["Summary", output["summary"]])
    if "winner" in output:
        row(["Winner", output["winner"], "Total VND", output["total_vnd"]])
    row(["Finding", "Source", "Locator", "Quote"])
    for finding in output["findings"]:
        cells = table.add_row().cells
        cells[0].text = finding["text"]
        cells[1].text = finding["source_id"] + " / " + finding["locator"]
        cells[2].text = finding["quote"]
        row([finding["text"], finding["source_id"], finding["locator"], finding["quote"]])
        lines.append(
            f"- {finding['text']}\n  "
            f"[{finding['source_id']} / {finding['locator']}] {finding['quote']}"
        )
    if output.get("deliverables"):
        doc.add_heading("SOP deliverables / Đầu ra SOP", level=1)
        lines.append("SOP deliverables / Đầu ra SOP")
        for key, value in output["deliverables"].items():
            doc.add_heading(key, level=2)
            doc.add_paragraph(value)
            row(["SOP deliverable", key, value])
            lines.append(f"{key}: {value}")
        doc.add_heading("Grounding / Cơ sở nhận định", level=1)
        for entry in output.get("grounding", []):
            value = (
                f"{entry['deliverable']} [{entry['basis']}; "
                f"{entry['source_id'] or 'no source'}] {entry['claim']}"
            )
            doc.add_paragraph(value)
            row(
                [
                    "Grounding",
                    entry["deliverable"],
                    entry["basis"],
                    entry["source_id"],
                    entry["claim"],
                ]
            )
            lines.append(value)
        summary = _grounding_summary(output)
        if summary is not None:
            summary_line = "Grounding labels / Nhãn cơ sở: " + " | ".join(summary)
            doc.add_paragraph(summary_line)
            row(["Grounding labels", " | ".join(summary)])
            lines.append(summary_line)
    for heading, body in _sales_sections(output):
        doc.add_heading(heading, level=1)
        lines.append(heading)
        for value in body:
            doc.add_paragraph(value)
            row([heading, value])
            lines.append(value)
    doc.add_heading("Limitations / Giới hạn", level=1)
    for limitation in output["limitations"]:
        doc.add_paragraph(limitation)
        row(["Limitation", limitation])
        lines.append("- " + limitation)
    doc.add_heading("Source manifest", level=1)
    for source in manifest["sources"]:
        text = (
            f"{source['id']} | {source['filename']} | SHA-256 {source['sha256']} | "
            f"{source['classification']} | mock={source['synthetic']}"
        )
        doc.add_paragraph(text)
        row(["Source manifest", text])
        lines.append(text)
    doc.add_paragraph("Manifest SHA-256: " + manifest["sha256"])
    row(["Manifest SHA-256", manifest["sha256"]])
    lines.append("Manifest SHA-256: " + manifest["sha256"])
    missing = missing_export_sections(output, manifest, "\n".join(lines))
    if missing:
        raise ValueError(
            "Export is missing accepted report sections: " + "; ".join(sorted(set(missing)))
        )
    sheet.freeze_panes = "A5"
    for column, width in [("A", 55), ("B", 45), ("C", 28), ("D", 80)]:
        sheet.column_dimensions[column].width = width
    docx, xlsx = io.BytesIO(), io.BytesIO()
    doc.save(docx)
    workbook.save(xlsx)
    pdf = io.BytesIO()
    styles = getSampleStyleSheet()
    for style in styles.byName.values():
        style.fontName = "SourceReport"
        style.alignment = TA_LEFT
        style.wordWrap = "CJK"
    story = []
    for index, value in enumerate(lines):
        story.extend(
            [
                Paragraph(
                    escape(value).replace("\n", "<br/>"),
                    styles["Heading1"] if index == 0 else styles["BodyText"],
                ),
                Spacer(1, 8),
            ]
        )
    SimpleDocTemplate(pdf, pagesize=A4, title=title).build(story)
    exports = {
        "pdf": (pdf.getvalue(), "application/pdf"),
        "docx": (
            docx.getvalue(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        "xlsx": (
            xlsx.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        "json": (
            json.dumps(
                {"output": output, "manifest": manifest}, ensure_ascii=False, indent=2
            ).encode(),
            "application/json",
        ),
        "md": ("\n\n".join(lines).encode(), "text/markdown; charset=utf-8"),
    }
    packet = io.BytesIO()
    with zipfile.ZipFile(packet, "w", zipfile.ZIP_DEFLATED) as archive:
        for extension, (content, _) in exports.items():
            archive.writestr("report." + extension, content)
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for name, content in originals or []:
            archive.writestr("sources/" + name, content)
    exports["zip"] = (packet.getvalue(), "application/zip")
    return exports
