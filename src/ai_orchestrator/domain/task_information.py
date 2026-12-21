"""Task information restrictions can narrow an agent's existing authority."""

from enum import StrEnum
from typing import Any


class InformationScope(StrEnum):
    AUTHORIZED_CONTEXT = "authorized_context"
    PROVIDED_INPUT_ONLY = "provided_input_only"


def information_scope(payload: dict[str, Any]) -> InformationScope:
    return InformationScope(payload.get("information_scope", InformationScope.AUTHORIZED_CONTEXT))
