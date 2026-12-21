"""Render fixed source templates without submitting a model request."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ai_orchestrator.domain.contracts import (
    AgentContext,
    AgentResult,
    AgentResultStatus,
    RuntimeCapabilities,
)


class SourceTemplateRuntime:
    """The executor composes and validates the artifact from confirmed facts."""

    name = "source_template"

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(name=self.name, tool_calling=False)

    async def execute(
        self,
        task: Any,
        context: AgentContext,
        *,
        record_usage: Callable[[Any], Awaitable[None]] | None = None,
        execute_tool: Callable[..., Awaitable[Any]] | None = None,
    ) -> AgentResult:
        return AgentResult(
            status=AgentResultStatus.COMPLETED,
            task_id=task.task_id,
            execution_id=task.execution_id,
            summary="Bản nháp được dựng từ dữ kiện đã xác nhận, không gọi model; chờ duyệt.",
        )
