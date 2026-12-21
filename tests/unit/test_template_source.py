"""Behaviour tests for the structured HR and Procurement template sources.

These run without a database and without a provider. They exercise the control
the templates rely on: a confirmed snapshot owns the facts, the composer writes
from it, and an independent checker re-derives names, dates, totals and the
winner instead of trusting the composer.
"""

from __future__ import annotations

import pytest

from ai_orchestrator.domain import template_source as ts
from ai_orchestrator.domain.rfq_source import (
    SourceFactsError,
    source_sha256,
    source_snapshot,
)
from ai_orchestrator.domain.source_composition import compose_source_output

SCHEMAS = (
    ts.HR_INTERVIEW_SCHEMA,
    ts.HR_ONBOARDING_SCHEMA,
    ts.PROCUREMENT_QUOTES_SCHEMA,
)


def _snapshot(schema: str, facts: dict | None = None, **kwargs: object) -> dict:
    return ts.template_snapshot(schema, facts, **kwargs)  # type: ignore[arg-type]


def _edited(schema: str, patch: dict) -> dict:
    return ts.template_merge_facts(schema, ts.template_defaults(schema), patch)


def _quote_line(text: str, ident: str) -> str:
    for line in text.splitlines():
        if line.strip().startswith(f"| {ident} |"):
            return line
    raise AssertionError(f"quote line {ident} not found in:\n{text}")


def test_the_three_public_templates_are_registered() -> None:
    assert frozenset(SCHEMAS) == ts.TEMPLATE_SOURCE_SCHEMAS
    assert ts.is_template_schema(ts.HR_INTERVIEW_SCHEMA) is True
    assert ts.is_template_schema("rfq-source-facts/v1") is False
    assert ts.is_template_schema(None) is False
    assert ts.is_template_schema({"schema": ts.HR_INTERVIEW_SCHEMA}) is False


@pytest.mark.parametrize("schema", SCHEMAS)
def test_defaults_are_complete_confirmed_and_hashed(schema: str) -> None:
    snapshot = _snapshot(schema)
    assert snapshot["schema"] == schema
    assert snapshot["version"] == 1
    assert snapshot["confirmed"] is True
    assert snapshot["revision"] == 1
    assert snapshot["sha256"] == source_sha256(snapshot["facts"])
    assert snapshot["snapshot_id"] == f"{schema}:{snapshot['sha256'][:16]}"
    assert ts.template_facts_problem(snapshot) is None


@pytest.mark.parametrize("schema", SCHEMAS)
def test_every_editable_path_has_a_vietnamese_label(schema: str) -> None:
    paths = ts.template_fact_paths(schema)
    labels = ts.template_labels(schema)
    assert paths
    assert set(paths) <= set(labels)
    assert all(labels[path].strip() for path in paths)


def test_defaults_are_returned_as_a_copy() -> None:
    first = ts.template_defaults(ts.HR_INTERVIEW_SCHEMA)
    first["candidate"] = "Người khác"
    assert ts.template_defaults(ts.HR_INTERVIEW_SCHEMA)["candidate"] == "Nguyễn An"


def test_changing_a_fact_changes_the_snapshot_digest() -> None:
    original = _snapshot(ts.HR_INTERVIEW_SCHEMA)
    changed = _snapshot(
        ts.HR_INTERVIEW_SCHEMA,
        _edited(ts.HR_INTERVIEW_SCHEMA, {"candidate": "Trần Bình"}),
    )
    assert original["sha256"] != changed["sha256"]
    assert original["snapshot_id"] != changed["snapshot_id"]
    assert ts.template_facts_problem(changed) is None


@pytest.mark.parametrize(
    ("schema", "patch", "expected_path"),
    [
        (ts.HR_INTERVIEW_SCHEMA, {"candidate": ""}, "candidate"),
        (ts.HR_ONBOARDING_SCHEMA, {"manager": "  "}, "manager"),
        (ts.PROCUREMENT_QUOTES_SCHEMA, {"quotes": {"a": {"supplier": ""}}}, "quotes.a.supplier"),
    ],
)
def test_a_missing_fact_is_reported_by_path(schema: str, patch: dict, expected_path: str) -> None:
    facts = _edited(schema, patch)
    problem = ts.template_facts_problem(_snapshot(schema, facts))
    assert problem is not None
    assert expected_path in problem
    assert "thiếu dữ kiện" in problem.lower()


def test_facts_edited_after_confirmation_are_rejected() -> None:
    snapshot = _snapshot(ts.HR_INTERVIEW_SCHEMA)
    snapshot["facts"]["candidate"] = "Trần Bình"
    problem = ts.template_facts_problem(snapshot)
    assert problem is not None
    assert "thay đổi sau khi xác nhận" in problem


def test_an_unconfirmed_snapshot_is_rejected() -> None:
    snapshot = _snapshot(ts.HR_INTERVIEW_SCHEMA, confirmed=False)
    problem = ts.template_facts_problem(snapshot)
    assert problem is not None
    assert "chưa được xác nhận" in problem


def test_unknown_schema_helpers_raise() -> None:
    with pytest.raises(SourceFactsError):
        ts.template_snapshot("custom-facts/v1")
    with pytest.raises(SourceFactsError):
        ts.template_defaults("custom-facts/v1")


def test_interview_rejects_response_deadline_after_interview_date() -> None:
    facts = _edited(
        ts.HR_INTERVIEW_SCHEMA,
        {"response_deadline": "17:00 ngày 30/10/2026"},
    )
    problem = ts.template_facts_problem(_snapshot(ts.HR_INTERVIEW_SCHEMA, facts))
    assert problem is not None
    assert "Hạn phản hồi" in problem
    assert "sau ngày phỏng vấn" in problem


def test_onboarding_uses_seven_consecutive_workdays() -> None:
    facts = ts.template_defaults(ts.HR_ONBOARDING_SCHEMA)
    assert [day["date"] for day in facts["days"]] == [
        "02/11/2026",
        "03/11/2026",
        "04/11/2026",
        "05/11/2026",
        "06/11/2026",
        "09/11/2026",
        "10/11/2026",
    ]
    snapshot = _snapshot(ts.HR_ONBOARDING_SCHEMA)
    plan = ts.compose_template(snapshot, None)["seven_day_plan"]
    for expected in ("02/11/2026", "03/11/2026", "06/11/2026", "09/11/2026", "10/11/2026"):
        assert expected in plan
    assert "07/11/2026" not in plan
    assert "08/11/2026" not in plan


def test_onboarding_rejects_a_day_date_that_does_not_follow_the_calendar() -> None:
    facts = ts.template_defaults(ts.HR_ONBOARDING_SCHEMA)
    facts["days"][5]["date"] = "10/11/2026"
    problem = ts.template_facts_problem(_snapshot(ts.HR_ONBOARDING_SCHEMA, facts))
    assert problem is not None
    assert "days[5].date" in problem
    assert "09/11/2026" in problem


def test_onboarding_rejects_a_weekend_start_date() -> None:
    facts = _edited(
        ts.HR_ONBOARDING_SCHEMA,
        {"start_date": "07/11/2026", "start_weekday": "thứ Bảy"},
    )
    problem = ts.template_facts_problem(_snapshot(ts.HR_ONBOARDING_SCHEMA, facts))
    assert problem is not None
    assert "cuối tuần" in problem


def test_merge_edits_nested_values_and_replaces_lists_wholesale() -> None:
    merged = ts.template_merge_facts(
        ts.PROCUREMENT_QUOTES_SCHEMA,
        ts.template_defaults(ts.PROCUREMENT_QUOTES_SCHEMA),
        {"quotes": {"b": {"unit_price_vnd": 1_800_000}}},
    )
    assert merged["quotes"]["b"]["unit_price_vnd"] == 1_800_000
    assert merged["quotes"]["a"]["unit_price_vnd"] == 2_000_000
    onboarding = ts.template_merge_facts(
        ts.HR_ONBOARDING_SCHEMA,
        ts.template_defaults(ts.HR_ONBOARDING_SCHEMA),
        {"days": []},
    )
    assert onboarding["days"] == []


def test_merge_refuses_unknown_keys_and_non_dict_patches() -> None:
    with pytest.raises(SourceFactsError):
        ts.template_merge_facts(
            ts.HR_INTERVIEW_SCHEMA,
            ts.template_defaults(ts.HR_INTERVIEW_SCHEMA),
            {"salary": "20.000.000"},
        )
    with pytest.raises(SourceFactsError):
        ts.template_merge_facts(
            ts.HR_INTERVIEW_SCHEMA,
            ts.template_defaults(ts.HR_INTERVIEW_SCHEMA),
            {"interview": {"room": "Phòng khác"}},
        )
    with pytest.raises(SourceFactsError):
        ts.template_merge_facts(
            ts.HR_INTERVIEW_SCHEMA,
            ts.template_defaults(ts.HR_INTERVIEW_SCHEMA),
            [],
        )


@pytest.mark.parametrize("schema", SCHEMAS)
def test_goal_is_synthetic_and_follows_the_facts(schema: str) -> None:
    goal = ts.template_goal(_snapshot(schema))
    assert "GIẢ LẬP" in goal
    low = goal.lower()
    for claim in ts.FORBIDDEN_CLAIMS:
        assert claim not in low


def test_interview_goal_changes_when_a_fact_changes() -> None:
    original = ts.template_goal(_snapshot(ts.HR_INTERVIEW_SCHEMA))
    changed_snapshot = _snapshot(
        ts.HR_INTERVIEW_SCHEMA,
        _edited(
            ts.HR_INTERVIEW_SCHEMA,
            {"candidate": "Trần Bình", "interview": {"date": "29/10/2026"}},
        ),
    )
    changed = ts.template_goal(changed_snapshot)
    assert "Nguyễn An" in original
    assert "Trần Bình" in changed
    assert "29/10/2026" in changed
    assert "Nguyễn An" not in changed


def test_interview_output_is_a_complete_draft_from_the_facts() -> None:
    snapshot = _snapshot(ts.HR_INTERVIEW_SCHEMA)
    output = ts.compose_template(snapshot, {"email_body": "model prose ignored"})
    assert set(output) == {"email_subject", "email_body", "hr_checklist", "limitations"}
    body = output["email_body"]
    for exact in (
        "Nguyễn An",
        "Chuyên viên Thu mua",
        "28/10/2026",
        "09:00-09:45",
        "Asia/Ho_Chi_Minh",
        "Phòng Demo A, tầng 2, số 100 đường Hư Cấu, TP.HCM",
        "Trưởng nhóm Thu mua Demo",
        "hr@example.invalid",
        "26/10/2026",
        "CV và một ví dụ thực tế",
        "giấy tờ cá nhân nhạy cảm",
    ):
        assert exact in body
    assert "model prose ignored" not in body
    assert "chưa" in body.lower()
    assert ts.template_content_problems(output, snapshot) == ()


def test_interview_output_changes_when_candidate_and_date_change() -> None:
    first = ts.compose_template(_snapshot(ts.HR_INTERVIEW_SCHEMA), None)
    changed_snapshot = _snapshot(
        ts.HR_INTERVIEW_SCHEMA,
        _edited(
            ts.HR_INTERVIEW_SCHEMA,
            {"candidate": "Trần Bình", "interview": {"date": "29/10/2026"}},
        ),
    )
    second = ts.compose_template(changed_snapshot, None)
    assert first != second
    assert "Nguyễn An" in first["email_body"]
    assert "Trần Bình" in second["email_body"]
    assert "29/10/2026" in second["email_body"]
    assert ts.template_content_problems(second, changed_snapshot) == ()


def test_interview_checker_catches_a_wrong_date_and_a_wrong_name() -> None:
    snapshot = _snapshot(ts.HR_INTERVIEW_SCHEMA)
    output = ts.compose_template(snapshot, None)
    wrong_date = dict(output)
    wrong_date["email_body"] = output["email_body"].replace("28/10/2026", "29/10/2026")
    date_problems = ts.template_content_problems(wrong_date, snapshot)
    assert any("email_body" in problem for problem in date_problems)
    assert any("29/10/2026" in problem for problem in date_problems)

    wrong_name = dict(output)
    wrong_name["email_body"] = output["email_body"].replace("Nguyễn An", "Trần Bình")
    name_problems = ts.template_content_problems(wrong_name, snapshot)
    assert any("Nguyễn An" in problem for problem in name_problems)


def test_interview_checker_catches_a_sent_claim() -> None:
    snapshot = _snapshot(ts.HR_INTERVIEW_SCHEMA)
    output = ts.compose_template(snapshot, None)
    claimed = dict(output)
    claimed["email_body"] = output["email_body"] + "\nEmail đã gửi cho ứng viên."
    problems = ts.template_content_problems(claimed, snapshot)
    assert any("đã gửi" in problem for problem in problems)


def test_onboarding_output_contains_all_seven_days_with_owner_and_evidence() -> None:
    snapshot = _snapshot(ts.HR_ONBOARDING_SCHEMA)
    facts = snapshot["facts"]
    output = ts.compose_template(snapshot, None)
    assert set(output) == {
        "preboarding",
        "seven_day_plan",
        "approval_gates",
        "review_questions",
    }
    plan = output["seven_day_plan"]
    for day in facts["days"]:
        assert f"Ngày {day['day']}" in plan
        assert day["date"] in plan
        assert day["theme"] in plan
        assert day["owner"] in plan
        assert day["evidence"] in plan
        assert day["check"] in plan
    assert "chưa thực hiện" in plan
    assert ts.template_content_problems(output, snapshot) == ()


def test_onboarding_checker_catches_a_wrong_day() -> None:
    snapshot = _snapshot(ts.HR_ONBOARDING_SCHEMA)
    output = ts.compose_template(snapshot, None)
    broken = dict(output)
    broken["seven_day_plan"] = output["seven_day_plan"].replace("09/11/2026", "08/11/2026")
    problems = ts.template_content_problems(broken, snapshot)
    assert any("09/11/2026" in problem for problem in problems)
    assert any("08/11/2026" in problem for problem in problems)


def test_quote_defaults_compute_each_total_and_apply_eligibility() -> None:
    snapshot = _snapshot(ts.PROCUREMENT_QUOTES_SCHEMA)
    output = ts.compose_template(snapshot, None)

    # A: 20 x 2,000,000 = 40,000,000; + 1,000,000 freight = 41,000,000;
    #    VAT 10% = 4,100,000; total 45,100,000. Eligible.
    # B: 20 x 1,900,000 = 38,000,000; + 2,000,000 freight = 40,000,000;
    #    VAT 10% = 4,000,000; total 44,000,000. Excluded because 20/11/2026
    #    is after the 16/11/2026 delivery deadline.
    # C: 20 x 2,050,000 = 41,000,000; + 0 freight = 41,000,000;
    #    VAT 10% = 4,100,000; total 45,100,000. Eligible, 36-month warranty.
    line_a = _quote_line(output["cost_comparison"], "A")
    line_b = _quote_line(output["cost_comparison"], "B")
    line_c = _quote_line(output["cost_comparison"], "C")
    assert "40.000.000" in line_a and "4.100.000" in line_a
    assert "45.100.000" in line_a
    assert "38.000.000" in line_b and "4.000.000" in line_b
    assert "44.000.000" in line_b
    assert "41.000.000" in line_c and "45.100.000" in line_c

    assert "Đủ điều kiện" in _quote_line(output["eligibility"], "A")
    assert "Loại" in _quote_line(output["eligibility"], "B")
    assert "Đủ điều kiện" in _quote_line(output["eligibility"], "C")
    assert "chọn C" in output["recommendation"]
    assert "CHỜ PHÊ DUYỆT" in output["recommendation"]
    assert "Trưởng nhóm Thu mua Demo" in output["recommendation"]
    assert "Kế toán Demo" in output["recommendation"]
    assert "Giám đốc Vận hành Demo" in output["recommendation"]
    assert "chưa phát hành đơn mua" in output["recommendation"]
    assert ts.template_content_problems(output, snapshot) == ()


def test_quote_checker_catches_a_wrong_total() -> None:
    snapshot = _snapshot(ts.PROCUREMENT_QUOTES_SCHEMA)
    output = ts.compose_template(snapshot, None)
    broken = dict(output)
    broken["cost_comparison"] = output["cost_comparison"].replace("45.100.000", "45.000.000", 1)
    problems = ts.template_content_problems(broken, snapshot)
    assert any("Báo giá A" in problem for problem in problems)


def test_quote_checker_catches_a_wrong_winner() -> None:
    snapshot = _snapshot(ts.PROCUREMENT_QUOTES_SCHEMA)
    output = ts.compose_template(snapshot, None)
    broken = dict(output)
    broken["recommendation"] = output["recommendation"].replace("chọn C", "chọn A")
    problems = ts.template_content_problems(broken, snapshot)
    assert any("chọn đúng báo giá C" in problem for problem in problems)


def test_quote_output_changes_when_a_quote_fact_changes() -> None:
    first = ts.compose_template(_snapshot(ts.PROCUREMENT_QUOTES_SCHEMA), None)
    facts = _edited(
        ts.PROCUREMENT_QUOTES_SCHEMA,
        {"quotes": {"b": {"unit_price_vnd": 1_800_000, "delivery_date": "14/11/2026"}}},
    )
    second_snapshot = _snapshot(ts.PROCUREMENT_QUOTES_SCHEMA, facts)
    second = ts.compose_template(second_snapshot, None)
    assert first != second
    assert "38.000.000" in first["cost_comparison"]
    line_b = _quote_line(second["cost_comparison"], "B")
    assert "36.000.000" in line_b
    # B becomes 20 x 1,800,000 + 2,000,000 = 38,000,000 before VAT,
    # 41,800,000 total and 14/11/2026 delivery, so it now meets every condition
    # and wins on the lowest total.
    assert "41.800.000" in line_b
    assert "chọn B" in second["recommendation"]
    assert ts.template_content_problems(second, second_snapshot) == ()


def test_quote_output_says_so_when_no_quote_is_eligible() -> None:
    facts = _edited(ts.PROCUREMENT_QUOTES_SCHEMA, {"budget_cap_vnd": 40_000_000})
    snapshot = _snapshot(ts.PROCUREMENT_QUOTES_SCHEMA, facts)
    output = ts.compose_template(snapshot, None)
    assert "không có báo giá" in output["recommendation"].lower()
    assert "chọn A" not in output["recommendation"]
    assert "chọn B" not in output["recommendation"]
    assert "chọn C" not in output["recommendation"]
    assert "CHỜ PHÊ DUYỆT" in output["recommendation"]
    assert ts.template_content_problems(output, snapshot) == ()


def test_quote_rejects_a_tax_rate_outside_zero_to_one() -> None:
    facts = _edited(ts.PROCUREMENT_QUOTES_SCHEMA, {"tax_rate": 1.5})
    problem = ts.template_facts_problem(_snapshot(ts.PROCUREMENT_QUOTES_SCHEMA, facts))
    assert problem is not None
    assert "Thuế suất" in problem


def test_dispatch_uses_the_template_composer() -> None:
    snapshot = _snapshot(ts.HR_ONBOARDING_SCHEMA)
    composed = compose_source_output({"source_facts": snapshot}, None)
    assert composed is not None
    assert composed.composer == "template-deterministic-v1"
    assert composed.schema is None
    assert composed.problems == ()
    assert "seven_day_plan" in composed.output


def test_dispatch_uses_the_rfq_composer() -> None:
    snapshot = source_snapshot()
    composed = compose_source_output({"source_facts": snapshot}, None)
    assert composed is not None
    assert composed.composer == "rfq-deterministic-v1"
    assert composed.schema is not None
    assert composed.problems == ()
    assert "rfq_email" in composed.output


def test_dispatch_returns_none_for_unknown_or_missing_sources() -> None:
    unknown = {"source_facts": {"schema": "custom-facts/v1", "facts": {}}}
    assert compose_source_output(unknown, None) is None
    assert compose_source_output({"goal": "free text"}, None) is None
    assert compose_source_output({}, None) is None


def test_dispatch_does_not_swallow_a_source_facts_error() -> None:
    snapshot = _snapshot(ts.HR_INTERVIEW_SCHEMA, confirmed=False)
    with pytest.raises(SourceFactsError):
        compose_source_output({"source_facts": snapshot}, None)
