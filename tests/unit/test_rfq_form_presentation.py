"""RFQ presentation preserves actual fields and never supplies missing answers."""

import json
import subprocess
from pathlib import Path

import pytest

from ai_orchestrator.api.sources import _rfq_form_markdown
from ai_orchestrator.application.scenarios import SCENARIOS


def rfq_output():
    scenario = next(item for item in SCENARIOS if item.key == "procurement-rfq-draft")
    schema = scenario.expected_output["quotation_form"]
    props = schema["properties"]
    return {
        "rfq_email": "Email thực tế <script>alert(1)</script>",
        "quotation_form": {
            "item": props["item"]["const"],
            "quantity": props["quantity"]["const"],
            "specifications": {
                key: item["const"] for key, item in props["specifications"]["properties"].items()
            },
            "response_fields": {
                key: item["const"] for key, item in props["response_fields"]["properties"].items()
            },
        },
    }


def test_rfq_markdown_has_fillable_rows_without_invented_answers():
    output = rfq_output()
    before = json.dumps(output, ensure_ascii=False)
    rendered = _rfq_form_markdown(output)
    assert "| Tên hàng | Ghế Demo-E20 |" in rendered
    assert "| Số lượng | 20 |" in rendered
    assert "| Ngày hết hiệu lực báo giá |  |" in rendered
    assert "| Thuế suất VAT hàng hóa |  |" in rendered
    assert "06/11/2026" not in rendered
    assert json.dumps(output, ensure_ascii=False) == before
    output["quotation_form"]["response_fields"]["supplier"] = "<script>x</script>|[x](bad)"
    assert "&lt;script&gt;" in _rfq_form_markdown(output)
    assert "&#124;" in _rfq_form_markdown(output)
    assert "&#91;x&#93;" in _rfq_form_markdown(output)


@pytest.mark.parametrize("change", ["missing", "wrong_type", "ordinary"])
def test_incomplete_and_other_answers_are_not_completed_by_renderer(change):
    output = rfq_output()
    if change == "missing":
        del output["quotation_form"]["response_fields"]["quotation_expiry_date"]
    elif change == "wrong_type":
        output["quotation_form"]["quantity"] = True
    else:
        output = {"summary": "HR result"}
    assert _rfq_form_markdown(output) is None


def test_actual_ui_rfq_renderer_escapes_values_and_keeps_blank_vendor_cells():
    source = Path("src/ai_orchestrator/web/work.js").read_text()
    helper = (
        "function rfqFormHTML(output) {"
        + source.split("function rfqFormHTML(output) {", 1)[1].split(
            "function renderAnswer(t) {", 1
        )[0]
    )
    output = rfq_output()
    output["quotation_form"]["response_fields"]["supplier"] = "<img src=x onerror=alert(1)>"
    script = (
        r"""
const assert = require('node:assert/strict');
const esc = value => value.replaceAll('&','&amp;')
    .replaceAll('<','&lt;').replaceAll('>','&gt;');
"""
        + helper
    )
    script += "\nconst output=" + json.dumps(output) + "; const html=rfqFormHTML(output);"
    script += r"""
assert.ok(html.includes('Ngày hết hiệu lực báo giá</th><td></td>'));
assert.ok(html.includes('&lt;img'));
assert.ok(!html.includes('<img'));
assert.ok(html.includes('Dữ liệu biểu mẫu gốc đã lưu (JSON)'));
assert.equal(rfqFormHTML({summary:'HR'}),'');
delete output.quotation_form.response_fields.quotation_expiry_date;
assert.equal(rfqFormHTML(output),'');
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
