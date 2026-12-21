"""API scope validation and narrowing across runtime input overrides."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from ai_orchestrator.api.tasks import CreateDelegationRequest, CreateTaskRequest
from ai_orchestrator.application.task_execution import TaskExecutionService
from ai_orchestrator.domain.task_information import InformationScope, information_scope


@pytest.mark.parametrize("scope", ["provided_input_only", "authorized_context"])
@pytest.mark.parametrize("kind", ["task", "delegation"])
def test_task_and_delegation_api_validate_supported_information_scope(scope, kind):
    if kind == "task":
        body = CreateTaskRequest(
            title="Source draft",
            goal="Prepare supplied facts",
            input={"information_scope": scope, "brief": "Source"},
        )
    else:
        body = CreateDelegationRequest(
            target_agent_id="agent",
            objective="Prepare supplied facts",
            input={"information_scope": scope, "brief": "Source"},
        )
    assert body.input["information_scope"] == scope
    assert information_scope({}) == InformationScope.AUTHORIZED_CONTEXT


@pytest.mark.parametrize("invalid", ["unrestricted", "database_only", None, False])
def test_task_api_rejects_invalid_information_scope(invalid):
    with pytest.raises(ValidationError):
        CreateTaskRequest(
            title="Source draft",
            goal="Prepare supplied facts",
            input={"information_scope": invalid},
        )
    with pytest.raises(ValidationError):
        CreateDelegationRequest(
            target_agent_id="agent",
            objective="Prepare supplied facts",
            input={"information_scope": invalid},
        )


@pytest.mark.parametrize(
    "stored,override",
    [
        ("provided_input_only", "authorized_context"),
        ("authorized_context", "provided_input_only"),
    ],
)
def test_runtime_input_override_cannot_widen_provided_information_scope(stored, override):
    service = TaskExecutionService.__new__(TaskExecutionService)
    task = SimpleNamespace(
        input={"information_scope": stored}, task_type="analysis", parent_task_id=None
    )
    actual = service._input_the_agent_sees(task, {"information_scope": override, "brief": "Source"})
    assert actual["information_scope"] == "provided_input_only"
    assert actual["brief"] == "Source"
