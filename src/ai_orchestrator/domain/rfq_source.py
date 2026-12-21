"""Structured RFQ source facts and deterministic factual composition.

The model is allowed to draft analysis and checklist prose, but it must not be
the authority for names, quantities, addresses or dates.  The 2026-10-20 RFQ
campaign showed the same copy drift repeatedly (``Ghế`` became ``Ghé``/``Gế``)
even after schema-constrained repair.  Repeating the instruction in a prompt is
not a control.  The control is a source snapshot that the platform validates and
a composer that writes the factual fields from that snapshot.

This module is pure: it has no I/O, no clock and no dependency on a provider.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, cast

RFQ_SOURCE_SCHEMA = "rfq-source-facts/v1"
RFQ_SOURCE_VERSION = 1
RFQ_COMPOSER = "rfq-deterministic-v1"

RESPONSE_FIELD_KEYS = (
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

SPECIFICATION_KEYS = (
    "back",
    "armrests",
    "minimum_load_kg",
    "minimum_warranty_months",
    "assembly",
)

#: The complete source record for the synthetic RFQ demonstration.  Every value
#: here is a source fact, not a generated answer.  The quote fields deliberately
#: live in ``response_fields`` and stay empty.
RFQ_FACTS: dict[str, Any] = {
    "rfq_code": "RFQ-DEMO-2026-101",
    "buyer": "O-Nexus Demo",
    "item": "Ghế Demo-E20",
    "quantity": 20,
    "item_description": (
        "ghế xoay mới, lưng lưới, tay vịn điều chỉnh, tải trọng tối thiểu "
        "100 kg, bảo hành tại chỗ tối thiểu 24 tháng, lắp ráp hoàn chỉnh"
    ),
    "specifications": {
        "back": "lưng lưới",
        "armrests": "điều chỉnh",
        "minimum_load_kg": 100,
        "minimum_warranty_months": 24,
        "assembly": "hoàn chỉnh",
    },
    "delivery": {
        "address": "kho Demo, số 100 đường Hư Cấu, TP.HCM",
        "deadline": "16/11/2026",
        "receiving_hours": "08:30-17:00",
        "timezone": "Asia/Ho_Chi_Minh",
        "days": "thứ Hai đến thứ Sáu",
        "terms": (
            "Giao một lần, đủ số lượng; không thay mẫu nếu chưa có xác nhận của Thu mua Demo."
        ),
    },
    "dates": {
        "planned_send": "26/10/2026",
        "response_deadline": "30/10/2026",
        "response_deadline_time": "17:00",
        "validity_minimum": "06/11/2026",
        "payment_days": 15,
    },
    "recipients": [
        {"name": "Mây Demo", "email": "may@example.invalid"},
        {"name": "Lá Demo", "email": "la@example.invalid"},
    ],
    "buyer_email": "thumua@example.invalid",
    "currency": "VND",
    "budget": {
        "amount": "50.000.000 VND",
        "approved": False,
        "note": "gồm mọi thuế/phí, chưa được duyệt",
    },
    "payment_terms": (
        "Đề nghị thanh toán 100% trong 15 ngày lịch sau nghiệm thu và nhận đủ "
        "hóa đơn hợp lệ; nhà cung cấp ghi rõ chấp nhận hay đề xuất khác."
    ),
    "quote_requirements": [
        "Báo giá bằng VND.",
        "Nêu đơn giá chưa VAT, thành tiền, thuế suất và tiền VAT.",
        "Nêu phí vận chuyển/lắp ráp chưa VAT và VAT tương ứng.",
        "Nêu tổng thanh toán cả thuế/phí, ngày giao, bảo hành và sai khác kỹ thuật.",
        "Ghi rõ ngày hết hiệu lực báo giá; hiệu lực ít nhất đến 06/11/2026.",
        "Ghi rõ chấp nhận hay đề xuất khác đối với điều kiện thanh toán.",
    ],
    "approval": {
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

_REQUIRED_PATHS = (
    "rfq_code",
    "buyer",
    "item",
    "quantity",
    "item_description",
    "specifications.back",
    "specifications.armrests",
    "specifications.minimum_load_kg",
    "specifications.minimum_warranty_months",
    "specifications.assembly",
    "delivery.address",
    "delivery.deadline",
    "delivery.receiving_hours",
    "delivery.timezone",
    "delivery.days",
    "delivery.terms",
    "dates.planned_send",
    "dates.response_deadline",
    "dates.response_deadline_time",
    "dates.validity_minimum",
    "dates.payment_days",
    "recipients",
    "buyer_email",
    "currency",
    "budget.amount",
    "budget.approved",
    "budget.note",
    "payment_terms",
    "quote_requirements",
    "approval.before_rfq.reviewer",
    "approval.before_rfq.checks",
    "approval.before_purchase.finance_reviewer",
    "approval.before_purchase.checks",
    "approval.before_purchase.purchase_approver",
    "approval.before_purchase.order_signer",
    "approval.status",
)


class SourceFactsError(ValueError):
    """The snapshot is incomplete or was altered after it was confirmed."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def source_sha256(facts: dict[str, Any]) -> str:
    """Hash only the source facts, so a confirmed snapshot cannot drift silently."""
    return hashlib.sha256(_canonical(facts)).hexdigest()


def source_snapshot(
    facts: dict[str, Any] | None = None,
    *,
    confirmed: bool = True,
    confirmed_by: str | None = None,
    confirmed_actor_kind: str | None = None,
    revision: int = 1,
    previous_sha256: str | None = None,
) -> dict[str, Any]:
    """Build the versioned envelope stored on a task and passed to the composer.

    ``confirmed`` is written by the server after it has recomputed the digest and
    recorded the actor. It is never accepted from a request body, because a
    caller-supplied hash and a caller-supplied ``confirmed`` flag prove nothing
    about who reviewed the facts.
    """
    selected = RFQ_FACTS if facts is None else facts
    copied = json.loads(json.dumps(selected, ensure_ascii=False))
    digest = source_sha256(copied)
    envelope: dict[str, Any] = {
        "schema": RFQ_SOURCE_SCHEMA,
        "version": RFQ_SOURCE_VERSION,
        "snapshot_id": f"{RFQ_SOURCE_SCHEMA}:{digest[:16]}",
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


def _get(path: str, facts: dict[str, Any]) -> Any:
    value: Any = facts
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def facts_problem(snapshot: Any) -> str | None:
    """Return a user-facing question when the snapshot cannot support an RFQ.

    ``None`` means the snapshot is complete and its digest matches.  A missing
    fact is a reason to ask the user, never a reason to invent a value.
    """
    if not isinstance(snapshot, dict):
        return "Thiếu dữ liệu nguồn có cấu trúc. Vui lòng xác nhận lại hồ sơ RFQ."
    if snapshot.get("schema") != RFQ_SOURCE_SCHEMA:
        return "Hồ sơ nguồn RFQ không đúng phiên bản. Vui lòng xác nhận lại dữ liệu nguồn."
    facts = snapshot.get("facts")
    if not isinstance(facts, dict):
        return "Hồ sơ nguồn RFQ thiếu phần dữ kiện. Vui lòng xác nhận lại dữ liệu nguồn."
    if snapshot.get("confirmed") is not True:
        return "Dữ kiện nguồn RFQ chưa được xác nhận. Vui lòng xác nhận snapshot trước khi soạn."
    missing = [path for path in _REQUIRED_PATHS if _get(path, facts) in (None, "", [])]
    if missing:
        return (
            "Còn thiếu dữ kiện nguồn cho RFQ: "
            + ", ".join(missing)
            + ". Vui lòng bổ sung trước khi soạn RFQ; hệ thống không tự tạo giá, thuế, "
            "người duyệt hoặc điều kiện thương mại."
        )
    expected = source_sha256(facts)
    if snapshot.get("sha256") != expected:
        return (
            "Dữ kiện nguồn RFQ đã thay đổi sau khi xác nhận. Vui lòng tạo phiên bản nguồn "
            "mới trước khi chạy lại."
        )
    if snapshot.get("version") != RFQ_SOURCE_VERSION:
        return "Phiên bản dữ kiện nguồn RFQ không được hỗ trợ. Vui lòng xác nhận phiên bản mới."
    if not facts.get("approval", {}).get("before_purchase", {}).get("purchase_approver"):
        return "Thiếu người có thẩm quyền duyệt mua; vui lòng bổ sung trước khi trình mua."
    if not facts.get("approval", {}).get("before_purchase", {}).get("order_signer"):
        return "Thiếu người ký đơn hàng; vui lòng bổ sung trước khi trình mua."
    return None


def _recipient_line(facts: dict[str, Any]) -> str:
    return ", ".join(f"{person['name']} <{person['email']}>" for person in facts["recipients"])


def _joined_checks(checks: Any) -> str:
    if isinstance(checks, list) and checks:
        return ", ".join(str(check) for check in checks)
    return "các kiểm tra đã ghi trong nguồn"


def _compose_email(facts: dict[str, Any]) -> str:
    delivery = facts["delivery"]
    dates = facts["dates"]
    budget = facts["budget"]
    approval = facts["approval"]
    specs = facts["specifications"]
    before_rfq = approval["before_rfq"]
    before_purchase = approval["before_purchase"]
    requirements = "\n".join(f"- {item}" for item in facts["quote_requirements"])
    return (
        f"BẢN NHÁP — CHƯA GỬI. Ngày dự kiến gửi: {dates['planned_send']}.\n"
        f"Tiêu đề: {facts['rfq_code']} — Yêu cầu báo giá {facts['quantity']} "
        f"{facts['item']}\n\n"
        f"Kính gửi {_recipient_line(facts)},\n\n"
        f"{facts['buyer']} đang tìm nhà cung cấp cho {facts['quantity']} "
        f"{facts['item']} mới. Mô tả: {facts['item_description']}. "
        "Thông số bắt buộc: "
        f"{specs['back']}; tay vịn {specs['armrests']}; tải trọng tối thiểu "
        f"{specs['minimum_load_kg']} kg; bảo hành tại chỗ tối thiểu "
        f"{specs['minimum_warranty_months']} tháng; lắp ráp {specs['assembly']}. "
        f"{delivery['terms']}\n\n"
        f"Giao đủ một lần tại {delivery['address']} trước hoặc trong "
        f"{delivery['deadline']}. Kho nhận {delivery['receiving_hours']} "
        f"{delivery['timezone']}, {delivery['days']}.\n\n"
        f"Vui lòng gửi báo giá trước {dates['response_deadline_time']} ngày "
        f"{dates['response_deadline']} ({delivery['timezone']}). "
        f"Báo giá có hiệu lực ít nhất đến {dates['validity_minimum']}.\n\n"
        "Nội dung báo giá cần có:\n"
        f"{requirements}\n\n"
        f"Ngân sách dự kiến tối đa {budget['amount']} {budget['note']}. "
        f"{facts['payment_terms']}\n\n"
        "Trình tự duyệt: "
        f"{before_rfq['reviewer']} duyệt {_joined_checks(before_rfq['checks'])} "
        "trước khi gửi RFQ. "
        f"{before_purchase['finance_reviewer']} kiểm tra "
        f"{_joined_checks(before_purchase['checks'])}; xác định người có thẩm quyền "
        "duyệt mua và người ký đơn hàng là bước trước khi mua/phát hành đơn hàng, "
        "không phải điều kiện trước khi hỏi giá. "
        f"Người duyệt mua: {before_purchase['purchase_approver']}; "
        f"người ký đơn hàng: {before_purchase['order_signer']}. "
        f"Trạng thái: {approval['status']}.\n\n"
        f"Liên hệ bên mua: {facts['buyer_email']}.\n\n"
        "Trân trọng,\n"
        f"{facts['buyer']}\n"
        "Đây là dữ liệu SYNTHETIC / DỮ LIỆU GIẢ LẬP; không phải cam kết mua và "
        "không phải bằng chứng gửi, duyệt hoặc đặt hàng."
    )


def _fallback_checklist(facts: dict[str, Any]) -> list[str]:
    dates = facts["dates"]
    delivery = facts["delivery"]
    specs = facts["specifications"]
    approval = facts["approval"]
    before_rfq = approval["before_rfq"]
    before_purchase = approval["before_purchase"]
    payment_days = dates["payment_days"]
    return [
        (
            f"Đối chiếu tên hàng đúng {facts['item']}, số lượng {facts['quantity']} và "
            f"đủ thông số: {specs['back']}, {specs['armrests']}, tải trọng tối thiểu "
            f"{specs['minimum_load_kg']} kg, bảo hành tối thiểu "
            f"{specs['minimum_warranty_months']} tháng, lắp ráp {specs['assembly']}."
        ),
        (
            f"Kiểm tra báo giá có hiệu lực ít nhất đến {dates['validity_minimum']} và "
            "nhà cung cấp đã ghi rõ ngày hết hiệu lực báo giá."
        ),
        (
            "Đối chiếu đơn giá, thành tiền, thuế suất, tiền VAT, phí vận chuyển/lắp ráp "
            f"và tổng thanh toán cả thuế/phí, không vượt ngân sách {facts['budget']['amount']}; "
            "không tự áp thuế suất."
        ),
        (
            f"Xác nhận giao đủ một lần tại {delivery['address']} trước hoặc trong "
            f"{delivery['deadline']}, đúng khung nhận {delivery['receiving_hours']} "
            f"{delivery['timezone']}, {delivery['days']}."
        ),
        (
            f"Kiểm tra bảo hành tại chỗ tối thiểu {specs['minimum_warranty_months']} "
            f"tháng, lắp ráp {specs['assembly']} và điều kiện thanh toán "
            f"{payment_days} ngày lịch: {facts['payment_terms']}"
        ),
        (
            f"Tách hai cổng: {before_rfq['reviewer']} duyệt "
            f"{_joined_checks(before_rfq['checks'])} trước khi gửi RFQ; "
            f"{before_purchase['finance_reviewer']} kiểm tra "
            f"{_joined_checks(before_purchase['checks'])}; người duyệt mua "
            f"{before_purchase['purchase_approver']}, người ký đơn hàng "
            f"{before_purchase['order_signer']} là bước trước mua, chưa phải điều kiện "
            "gửi RFQ."
        ),
    ]


_FORBIDDEN_CLAIMS = (
    "đã gửi",
    "đã duyệt",
    "đã đặt hàng",
    "đã thanh toán",
    "đã ký",
    "đã phát hành",
)
_DATE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{4}\b")
_VND = re.compile(r"\b\d{1,3}(?:\.\d{3})+\s*VND\b")
_NUMBER = re.compile(r"(?<!\d)\d+(?!\d)")


def _whole_number_present(text: str, value: int) -> bool:
    return re.search(rf"(?<!\d){value}(?!\d)", text) is not None


def _model_checklist_is_safe(value: Any, facts: dict[str, Any]) -> bool:
    """Whether a model checklist makes only claims the source snapshot supports.

    Substring tests are not evidence. A checklist that says ``200`` when the
    source says ``20`` contains the source text, and one that adds ``999`` next
    to the correct quantity still contains it. So numbers, dates and VND
    amounts are compared as whole tokens against the source record, and the item
    must appear as a complete token rather than as a prefix of a longer name.
    """
    if not isinstance(value, list) or len(value) < 5:
        return False
    if len(value) != len(set(value)):
        return False
    texts = [item for item in value if isinstance(item, str) and len(item.strip()) >= 35]
    if len(texts) != len(value):
        return False
    blob = "\n".join(texts)
    if any(claim in blob.lower() for claim in _FORBIDDEN_CLAIMS):
        return False
    item = str(facts["item"])
    if re.search(rf"(?<![\w-]){re.escape(item)}(?![\w-])", blob) is None:
        return False
    if not _whole_number_present(blob, int(facts["quantity"])):
        return False

    source_text = json.dumps(facts, ensure_ascii=False)
    allowed_dates = set(_DATE.findall(source_text))
    if set(_DATE.findall(blob)) - allowed_dates:
        return False
    allowed_amounts = set(_VND.findall(source_text))
    if set(_VND.findall(blob)) - allowed_amounts:
        return False
    # A model may write "20" but not "200" or "999". The source's own numbers
    # are the only numeric vocabulary the checklist is allowed to use; this also
    # catches a wrong warranty month, a wrong delivery day and a made-up amount
    # that happens to be formatted without VND.
    allowed_numbers = set(_NUMBER.findall(source_text))
    return not set(_NUMBER.findall(blob)) - allowed_numbers


def compose_rfq(snapshot: Any, model_output: dict[str, Any] | None) -> dict[str, Any]:
    """Compose the RFQ artifact from the confirmed snapshot.

    The email, item table and approval sequence are always system-composed.  A
    model checklist is retained only when it is structurally usable and contains
    no date, amount or action claim that the source snapshot cannot support.
    """
    problem = facts_problem(snapshot)
    if problem:
        raise SourceFactsError(problem)
    assert isinstance(snapshot, dict)
    facts = snapshot["facts"]
    model = model_output if isinstance(model_output, dict) else {}
    candidate = model.get("review_checklist")
    use_model_checklist = _model_checklist_is_safe(candidate, facts)
    checklist = (
        [str(item) for item in candidate]
        if use_model_checklist and isinstance(candidate, list)
        else _fallback_checklist(facts)
    )
    approval = facts["approval"]
    return {
        "rfq_email": _compose_email(facts),
        "quotation_form": {
            "item": facts["item"],
            "quantity": facts["quantity"],
            "specifications": {key: facts["specifications"][key] for key in SPECIFICATION_KEYS},
            "response_fields": {key: "" for key in RESPONSE_FIELD_KEYS},
        },
        "review_checklist": checklist,
        "approval_gates": {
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
        },
        "source_provenance": {
            "schema": snapshot["schema"],
            "version": snapshot["version"],
            "snapshot_id": snapshot.get("snapshot_id"),
            "sha256": snapshot["sha256"],
            "confirmed": bool(snapshot.get("confirmed")),
            "confirmed_by": snapshot.get("confirmed_by"),
            "confirmed_actor_kind": snapshot.get("confirmed_actor_kind"),
            "composer": RFQ_COMPOSER,
            "composed_fields": [
                "rfq_email",
                "quotation_form",
                "approval_gates",
            ]
            + ([] if use_model_checklist else ["review_checklist"]),
            "model_contribution": ["review_checklist"] if use_model_checklist else [],
            "note": (
                "Email, bảng dữ kiện và trình tự duyệt do hệ thống dựng từ snapshot nguồn; "
                "không phải nguyên văn model. "
                + (
                    "Checklist do model đề xuất và đã qua kiểm tra dữ kiện."
                    if use_model_checklist
                    else "Checklist do hệ thống dựng vì đầu ra model không đạt kiểm tra dữ kiện."
                )
            ),
        },
    }


def compose_if_supported(
    task_input: dict[str, Any], model_output: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Apply the registered composer for a task, or leave non-RFQ work untouched."""
    snapshot = task_input.get("source_facts")
    if not isinstance(snapshot, dict) or snapshot.get("schema") != RFQ_SOURCE_SCHEMA:
        return None
    return compose_rfq(snapshot, model_output)


def model_output_schema(schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """The part of the final RFQ contract the model is allowed to write.

    Source-owned fields are composed from the snapshot. Asking the model for
    them as well made the model's output validator reject a wrong item before
    the composer could ever replace it -- three retries and a failed run on the
    real PydanticAI path. This schema keeps the checklist, the only field the
    model actually contributes, and excludes every source-owned field.
    """
    if not isinstance(schema, dict):
        return None
    properties = schema.get("properties")
    if not isinstance(properties, dict) or "review_checklist" not in properties:
        return None
    checklist = properties["review_checklist"]
    if not isinstance(checklist, dict):
        return None
    return {
        "type": "object",
        # Extra fields are ignored rather than retried. A model that copies the
        # old full artifact still succeeds; the composer replaces every
        # source-owned field afterwards, and the full final schema is enforced
        # on that composed artifact.
        "additionalProperties": True,
        "required": ["review_checklist"],
        "properties": {"review_checklist": json.loads(json.dumps(checklist, ensure_ascii=False))},
        "field_meaning": {
            "review_checklist": "Checklist kiểm tra báo giá cụ thể, không chép chỉ dẫn"
        },
    }


def merge_source_facts(facts: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Apply a nested edit to a copy of the source facts.

    Only keys that already exist in the source shape may be edited. A missing
    required field is part of that shape, so it can be supplied; an invented
    key is refused rather than stored and silently ignored by the composer.
    """
    if not isinstance(patch, dict) or not patch:
        raise SourceFactsError("Không có trường nguồn nào để cập nhật.")

    def known(path: tuple[str, ...]) -> bool:
        if not path:
            return True
        node: Any = RFQ_FACTS
        for part in path:
            if not isinstance(node, dict) or part not in node:
                return False
            node = node[part]
        return True

    def walk(target: dict[str, Any], changes: dict[str, Any], path: tuple[str, ...]) -> None:
        for key, value in changes.items():
            if not isinstance(key, str) or not key:
                raise SourceFactsError("Tên trường nguồn không hợp lệ.")
            child = (*path, key)
            if not known(child):
                raise SourceFactsError("Trường nguồn không được phép chỉnh: " + ".".join(child))
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                walk(target[key], value, child)
                continue
            target[key] = json.loads(json.dumps(value, ensure_ascii=False))

    copied = cast(dict[str, Any], json.loads(json.dumps(facts, ensure_ascii=False)))
    walk(copied, patch, ())
    return copied


def rfq_content_problems(output: Any, snapshot: Any) -> tuple[str, ...]:
    """Independent content checks for a composed RFQ, not just JSON shape.

    A completed task with the right keys is not evidence the document is usable.
    This checks the facts a supplier or reviewer would act on, plus the two
    approval gates and the empty supplier cells.
    """
    problem = facts_problem(snapshot)
    if problem:
        return (problem,)
    if not isinstance(output, dict):
        return ("RFQ output is not an object",)
    facts = snapshot["facts"]
    problems: list[str] = []
    email = output.get("rfq_email")
    if not isinstance(email, str) or len(email) < 900:
        problems.append("rfq_email is missing or too short to be a complete email")
        email = ""
    for label, value in (
        ("RFQ code", facts["rfq_code"]),
        ("item", facts["item"]),
        ("quantity", str(facts["quantity"])),
        ("delivery address", facts["delivery"]["address"]),
        ("delivery deadline", facts["delivery"]["deadline"]),
        ("receiving hours", facts["delivery"]["receiving_hours"]),
        ("planned send date", facts["dates"]["planned_send"]),
        ("response deadline", facts["dates"]["response_deadline"]),
        ("response time", facts["dates"]["response_deadline_time"]),
        ("validity date", facts["dates"]["validity_minimum"]),
        ("timezone", facts["delivery"]["timezone"]),
        ("budget", facts["budget"]["amount"]),
        ("payment terms", facts["payment_terms"]),
        ("RFQ reviewer", facts["approval"]["before_rfq"]["reviewer"]),
        ("finance reviewer", facts["approval"]["before_purchase"]["finance_reviewer"]),
        ("purchase approver", facts["approval"]["before_purchase"]["purchase_approver"]),
        ("order signer", facts["approval"]["before_purchase"]["order_signer"]),
        ("approval status", facts["approval"]["status"]),
        ("buyer contact", facts["buyer_email"]),
    ):
        if value not in email:
            problems.append(f"email does not contain the exact {label}: {value}")
    if not _whole_number_present(email, int(facts["dates"]["payment_days"])):
        problems.append("email does not contain the source payment period")
    if any(claim in email.lower() for claim in _FORBIDDEN_CLAIMS):
        problems.append("email claims an action that has not happened")

    form = output.get("quotation_form")
    expected_form = {
        "item": facts["item"],
        "quantity": facts["quantity"],
        "specifications": {key: facts["specifications"][key] for key in SPECIFICATION_KEYS},
        "response_fields": {key: "" for key in RESPONSE_FIELD_KEYS},
    }
    if form != expected_form:
        problems.append("quotation_form does not match the source facts or is not blank")

    gates = output.get("approval_gates")
    expected_gates = {
        "before_rfq": {
            "reviewer": facts["approval"]["before_rfq"]["reviewer"],
            "checks": list(facts["approval"]["before_rfq"]["checks"]),
        },
        "before_purchase": {
            "finance_reviewer": facts["approval"]["before_purchase"]["finance_reviewer"],
            "checks": list(facts["approval"]["before_purchase"]["checks"]),
            "purchase_approver": facts["approval"]["before_purchase"]["purchase_approver"],
            "order_signer": facts["approval"]["before_purchase"]["order_signer"],
        },
        "status": facts["approval"]["status"],
    }
    if gates != expected_gates:
        problems.append("approval_gates do not preserve the two-gate sequence")

    checklist = output.get("review_checklist")
    if not _model_checklist_is_safe(checklist, facts):
        problems.append("review_checklist is incomplete or has unsupported claims")

    provenance = output.get("source_provenance")
    if not isinstance(provenance, dict):
        problems.append("source_provenance is missing")
    else:
        if provenance.get("schema") != snapshot["schema"]:
            problems.append("provenance schema does not match the source snapshot")
        if provenance.get("sha256") != snapshot["sha256"]:
            problems.append("provenance hash does not match the source snapshot")
        if provenance.get("composer") != RFQ_COMPOSER:
            problems.append("provenance does not name the deterministic composer")
        if "không phải nguyên văn model" not in str(provenance.get("note", "")):
            problems.append("provenance does not distinguish composed facts from model prose")
    return tuple(problems)


def rfq_goal_from_snapshot(snapshot: dict[str, Any]) -> str:
    """The model-visible brief, rendered from the confirmed source record.

    The catalogue's static goal is a friendly description for the picker. Once a
    task owns a snapshot, this function is the brief the runtime reads, so a
    source edit cannot leave the model looking at the previous item, date or
    reviewer while the composer uses the new one.
    """
    problem = facts_problem(snapshot)
    if problem:
        raise SourceFactsError(problem)
    facts = snapshot["facts"]
    delivery = facts["delivery"]
    dates = facts["dates"]
    budget = facts["budget"]
    approval = facts["approval"]
    specs = facts["specifications"]
    recipients = ", ".join(
        f"{person['name']} <{person['email']}>" for person in facts["recipients"]
    )
    requirements = "; ".join(facts["quote_requirements"])
    return (
        "SYNTHETIC / DỮ LIỆU GIẢ LẬP. Chỉ soạn tiếng Việt; không gửi email, "
        "không đặt hàng, không thanh toán.\n\n"
        f"RFQ {facts['rfq_code']} cho {facts['quantity']} {facts['item']} mới. "
        f"Mô tả: {facts['item_description']}. Thông số bắt buộc: {specs['back']}; "
        f"tay vịn {specs['armrests']}; tải trọng tối thiểu {specs['minimum_load_kg']} kg; "
        f"bảo hành tại chỗ tối thiểu {specs['minimum_warranty_months']} tháng; "
        f"lắp ráp {specs['assembly']}. {delivery['terms']}\n\n"
        f"Giao đủ một lần tại {delivery['address']} trước hoặc trong "
        f"{delivery['deadline']}. Kho nhận {delivery['receiving_hours']} "
        f"{delivery['timezone']}, {delivery['days']}. Dự kiến gửi {dates['planned_send']}; "
        f"hạn nhận báo giá {dates['response_deadline_time']} ngày "
        f"{dates['response_deadline']} {delivery['timezone']}. Người nhận dự kiến: "
        f"{recipients}. Bên mua: {facts['buyer']} <{facts['buyer_email']}>.\n\n"
        f"Báo giá bằng VND, hiệu lực ít nhất đến {dates['validity_minimum']}. "
        f"Nội dung cần có: {requirements}. Thanh toán: {facts['payment_terms']}. "
        f"Ngân sách dự kiến tối đa {budget['amount']} {budget['note']}.\n\n"
        f"Trình tự duyệt: {approval['before_rfq']['reviewer']} duyệt "
        f"{_joined_checks(approval['before_rfq']['checks'])} trước khi gửi RFQ. "
        f"{approval['before_purchase']['finance_reviewer']} kiểm tra "
        f"{_joined_checks(approval['before_purchase']['checks'])}; người duyệt mua là "
        f"{approval['before_purchase']['purchase_approver']}, người ký đơn hàng là "
        f"{approval['before_purchase']['order_signer']}; đây là bước trước mua, không "
        "phải điều kiện trước khi hỏi giá. Không tự thêm quy tắc thẩm quyền hoặc điều "
        "kiện chặn gửi RFQ.\n\n"
        "PHẦN DO AI SOẠN: chỉ trả review_checklist gồm ít nhất năm thao tác kiểm tra báo "
        "giá cụ thể. Email RFQ, bảng trả giá trống và approval_gates do hệ thống ghép từ "
        "snapshot nguồn đã xác nhận; không trả các trường đó và không tự thay dữ kiện. "
        "Checklist phải dùng đúng số lượng, ngày, số tiền, tên hàng và người duyệt trong "
        "brief; không được thêm số/ngày/số tiền ngoài nguồn, không ghi đã gửi/đã duyệt/"
        "đã đặt hàng/đã thanh toán/đã ký. Ghi rõ bản nháp chưa gửi; không hứa mua hoặc "
        "suy diễn đã cấp vốn. Trước khi xuất, tự kiểm tra checklist không mâu thuẫn nguồn."
    )


def source_fact_paths(facts: dict[str, Any] | None = None) -> list[str]:
    """Every leaf path a human may edit, in source order.

    The UI uses this to show a missing required field as an empty input instead
    of hiding it because it is absent from the current snapshot. Only paths in
    the canonical source shape are returned; an invented key is not editable.
    """
    result: list[str] = []

    def walk(node: dict[str, Any], prefix: str) -> None:
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                walk(value, path)
            else:
                result.append(path)

    walk(RFQ_FACTS if facts is None else facts, "")
    return result


def rfq_output_schema(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The final artifact contract, rendered from the same snapshot.

    A stored schema with the canonical item and dates would reject a legitimate
    revision. The contract therefore follows the source, while the composer and
    the independent content check still enforce every source-owned field.
    """
    problem = facts_problem(snapshot)
    if problem:
        raise SourceFactsError(problem)
    facts = snapshot["facts"]
    approval = facts["approval"]
    patterns = [
        facts["rfq_code"],
        facts["item"],
        str(facts["quantity"]),
        facts["delivery"]["address"],
        facts["delivery"]["deadline"],
        facts["dates"]["planned_send"],
        facts["dates"]["response_deadline"],
        facts["dates"]["validity_minimum"],
        facts["delivery"]["timezone"],
        facts["budget"]["amount"],
    ]
    return {
        "type": "object",
        "additionalProperties": True,
        "required": ["rfq_email", "quotation_form", "review_checklist", "approval_gates"],
        "properties": {
            "rfq_email": {
                "type": "string",
                "minLength": 300,
                "allOf": [{"pattern": re.escape(value)} for value in patterns],
            },
            "quotation_form": {
                "type": "object",
                "additionalProperties": False,
                "required": ["item", "quantity", "specifications", "response_fields"],
                "properties": {
                    "item": {"const": facts["item"]},
                    "quantity": {"const": facts["quantity"]},
                    "specifications": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": list(SPECIFICATION_KEYS),
                        "properties": {
                            key: {"const": facts["specifications"][key]}
                            for key in SPECIFICATION_KEYS
                        },
                    },
                    "response_fields": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": list(RESPONSE_FIELD_KEYS),
                        "properties": {key: {"const": ""} for key in RESPONSE_FIELD_KEYS},
                    },
                },
            },
            "review_checklist": {
                "type": "array",
                "minItems": 5,
                "uniqueItems": True,
                "items": {"type": "string", "minLength": 25},
            },
            "approval_gates": {"const": approval},
        },
    }
