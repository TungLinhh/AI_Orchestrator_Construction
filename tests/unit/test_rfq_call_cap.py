"""The executor's cap and campaign helpers never trust task input."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.config.settings import reset_settings_cache
from ai_orchestrator.domain.errors import PreconditionError


@pytest.mark.parametrize("raw", [None, True, False, -1, 0, "3", 3.5, 999])
def test_invalid_and_over_cap_values_fall_back_to_the_operator_ceiling(monkeypatch, raw) -> None:
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "2")
    reset_settings_cache()
    try:
        task = SimpleNamespace(
            input={
                "source_facts": {"schema": "rfq-source-facts/v1"},
                "physical_call_cap": raw,
            }
        )
        assert TaskExecutionService._physical_call_cap(task) == 2
    finally:
        reset_settings_cache()


def test_a_missing_cap_still_gets_the_operator_ceiling_for_a_source_task(monkeypatch) -> None:
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "4")
    reset_settings_cache()
    try:
        task = SimpleNamespace(input={"source_facts": {"schema": "rfq-source-facts/v1"}})
        assert TaskExecutionService._physical_call_cap(task) == 4
    finally:
        reset_settings_cache()


def test_the_durable_campaign_stamped_on_the_task_is_used(monkeypatch) -> None:
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "new-operator-campaign")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "9")
    reset_settings_cache()
    try:
        task = SimpleNamespace(
            input={
                "source_facts": {"schema": "rfq-source-facts/v1"},
                "physical_call_campaign": "original-campaign",
                "physical_campaign_call_cap": 3,
            }
        )
        assert TaskExecutionService._physical_call_campaign(task) == (
            "original-campaign",
            3,
        )
    finally:
        reset_settings_cache()


def test_a_legacy_source_task_without_a_stamp_falls_back_to_settings(monkeypatch) -> None:
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "operator-campaign")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "9")
    reset_settings_cache()
    try:
        task = SimpleNamespace(input={"source_facts": {"schema": "rfq-source-facts/v1"}})
        assert TaskExecutionService._physical_call_campaign(task) == ("operator-campaign", 9)
    finally:
        reset_settings_cache()


def test_an_incomplete_campaign_configuration_is_refused(monkeypatch) -> None:
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "campaign-without-cap")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "0")
    reset_settings_cache()
    try:
        task = SimpleNamespace(input={"source_facts": {"schema": "rfq-source-facts/v1"}})
        with pytest.raises(PreconditionError, match="campaign"):
            TaskExecutionService._physical_call_campaign(task)
    finally:
        reset_settings_cache()


def test_non_source_tasks_do_not_get_a_campaign(monkeypatch) -> None:
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_ID", "operator-campaign")
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP", "9")
    reset_settings_cache()
    try:
        task = SimpleNamespace(input={"physical_call_campaign": "copied"})
        assert TaskExecutionService._physical_call_campaign(task) == (None, None)
    finally:
        reset_settings_cache()


def test_a_later_setting_may_tighten_but_never_raise_the_stored_cap(monkeypatch) -> None:
    monkeypatch.setenv("AO_PROCUREMENT_RFQ_PHYSICAL_CALL_CAP", "1")
    reset_settings_cache()
    try:
        task = SimpleNamespace(
            input={
                "source_facts": {"schema": "rfq-source-facts/v1"},
                "physical_call_cap": 4,
            }
        )
        assert TaskExecutionService._physical_call_cap(task) == 1
    finally:
        reset_settings_cache()
