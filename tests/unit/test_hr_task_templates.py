"""Ready HR templates carry business inputs, not reference model answers."""

from ai_orchestrator.application.scenarios import by_key, catalogue


def test_hr_ready_templates_are_complete_direct_synthetic_work():
    rows = {row["key"]: row for row in catalogue()}
    for key in ("hr-interview-invitation", "hr-onboarding-checklist"):
        scenario = by_key(key)
        assert scenario is not None
        row = rows[key]
        assert row["synthetic"] is True
        assert row["direct_owner"] is True
        assert row["agent_name"] == "HR Agent"
        assert row["task_type"] == "analysis"
        assert "DỮ LIỆU GIẢ LẬP" in row["goal"]
        assert len(row["goal"]) > 800
        assert "không gửi" in row["goal"]
        assert "expected_values" not in row
        assert "const" not in str(row["expected_output_schema"])
        assert set(row["expected_output_schema"]["required"]) == set(scenario.expected_output)
    invitation = rows["hr-interview-invitation"]["goal"]
    for fact in ("28/10/2026", "09:00", "09:45", "26/10/2026", "hr@example.invalid"):
        assert fact in invitation
    onboarding = rows["hr-onboarding-checklist"]["goal"]
    assert "02/11/2026" in onboarding
    for day in range(1, 8):
        assert f"ngày {day}" in onboarding


def test_legacy_hierarchy_exercises_retain_their_dispatch():
    assert by_key("hiring-pipeline").direct_owner is False
    assert by_key("offer-approval").direct_owner is False
    assert "02/11/2026" in by_key("offer-approval").goal
