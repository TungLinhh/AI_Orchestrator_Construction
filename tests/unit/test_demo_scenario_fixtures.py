"""Offline demo fixtures meet the public template contracts and stay simulated."""

from __future__ import annotations

import pytest

from ai_orchestrator.agent_runtime.demo_scenarios import scenario_demo_output
from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.domain.demo_identity import demo_identity
from ai_orchestrator.domain.output_contract import (
    contract_violations,
    required_keys,
    schema_from_fields,
)


def _identity(key: str):
    scenario = by_key(key)
    assert scenario is not None
    schema = schema_from_fields(scenario.expected_output)
    return scenario, schema, demo_identity(scenario.key, scenario.goal, schema)


@pytest.mark.parametrize(
    "key",
    ["hr-interview-invitation", "hr-onboarding-checklist", "procurement-quote-comparison"],
)
def test_each_public_template_gets_a_contract_complete_simulated_output(key: str) -> None:
    scenario, schema, identity = _identity(key)
    output = scenario_demo_output(identity, scenario.goal, schema)
    assert output is not None
    assert set(required_keys(schema)) <= set(output)
    assert output["scripted"] is True
    assert output["simulation_note"]
    assert contract_violations(output, schema) == ()


def test_the_same_schema_without_an_identity_is_not_faked() -> None:
    _, schema, _ = _identity("hr-interview-invitation")
    # A custom brief that happens to declare the same four keys is not the
    # public template and must not inherit its answer.
    assert scenario_demo_output(None, "Custom brief with the same contract", schema) is None
    assert scenario_demo_output({}, "Custom brief with the same contract", schema) is None


def test_a_forged_or_mismatched_identity_is_not_faked() -> None:
    scenario, schema, _ = _identity("hr-interview-invitation")
    other = _identity("hr-onboarding-checklist")[2]
    # The right key with another template's digests.
    assert scenario_demo_output(other, scenario.goal, schema) is None
    # The right key with an edited digest.
    forged = {**demo_identity(scenario.key, scenario.goal, schema), "goal_sha256": "0" * 64}
    assert scenario_demo_output(forged, scenario.goal, schema) is None
    # A client that adds a field is not the identity the server stamps.
    extended = {**demo_identity(scenario.key, scenario.goal, schema), "trusted": True}
    assert scenario_demo_output(extended, scenario.goal, schema) is None


def test_a_changed_goal_or_schema_is_not_faked() -> None:
    scenario, schema, identity = _identity("hr-interview-invitation")
    assert scenario_demo_output(identity, scenario.goal + " Also wire the money.", schema) is None
    different_schema = schema_from_fields({"email_subject": "subject", "email_body": "body"})
    assert scenario_demo_output(identity, scenario.goal, different_schema) is None
    assert scenario_demo_output(identity, scenario.goal, None) is None


def test_an_unknown_or_missing_scenario_is_not_faked() -> None:
    _, schema, identity = _identity("hr-interview-invitation")
    unknown = {**identity, "key": "sales-unknown"}
    assert scenario_demo_output(unknown, "anything", schema) is None
    assert scenario_demo_output("hr-interview-invitation", "anything", schema) is None


def test_procurement_recommendation_is_not_a_purchase_claim() -> None:
    scenario, schema, identity = _identity("procurement-quote-comparison")
    output = scenario_demo_output(identity, scenario.goal, schema)
    assert output is not None
    rendered = "\n".join(str(value) for value in output.values())
    assert "CHỜ PHÊ DUYỆT" in rendered
    assert "chưa phát hành đơn mua" in rendered
    assert "chưa thanh toán" in rendered


def test_hr_interview_is_explicitly_a_draft() -> None:
    scenario, schema, identity = _identity("hr-interview-invitation")
    output = scenario_demo_output(identity, scenario.goal, schema)
    assert output is not None
    assert "BẢN NHÁP" in output["email_subject"]
    assert "Thư chưa được gửi" in output["email_body"]
    limitations = " ".join(output["limitations"].split())
    assert "chưa tạo quyết định tuyển dụng" in limitations
