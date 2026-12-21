"""Dispatch deterministic source composition for structured task inputs.

Two registered source representations exist: the RFQ source and the templated
HR/Procurement sources. Both need the same three answers after a run: the
composed artifact, the independent content problems, and the contract the final
output is held to. This module is the single dispatch point so a caller does not
need to import each source module and guess which one applies.

Pure: no I/O, no clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

RFQ_COMPOSER = "rfq-deterministic-v1"
TEMPLATE_COMPOSER = "template-deterministic-v1"


@dataclass(frozen=True)
class ComposedSource:
    """The composed artifact plus the checks a caller still has to respect.

    ``schema`` is the final output contract when the composer renders one (the
    RFQ contract follows its snapshot). Template artifacts use the catalogue's
    declared contract, so no schema is returned and ``None`` means "keep the one
    the task already carries".
    """

    output: dict[str, Any]
    problems: tuple[str, ...]
    schema: dict[str, Any] | None
    composer: str


def is_rfq_snapshot(snapshot: object) -> bool:
    """Whether *snapshot* is the RFQ source record, not a template record."""
    from ai_orchestrator.domain.rfq_source import RFQ_SOURCE_SCHEMA

    return isinstance(snapshot, dict) and snapshot.get("schema") == RFQ_SOURCE_SCHEMA


def source_facts_problem(snapshot: object) -> str | None:
    """Return the missing/invalid-source question for any registered source.

    ``None`` means a confirmed, hash-matching source with every required fact.
    RFQ-only cap and campaign rules must not be applied to template sources, so
    callers use this dispatcher rather than importing the RFQ validator alone.
    """
    from ai_orchestrator.domain import rfq_source, template_source

    if is_rfq_snapshot(snapshot):
        return rfq_source.facts_problem(snapshot)
    if isinstance(snapshot, dict) and template_source.is_template_schema(snapshot.get("schema")):
        return template_source.template_facts_problem(snapshot)
    return "Dữ kiện nguồn không được hỗ trợ. Vui lòng xác nhận lại hồ sơ nguồn."


def compose_source_output(
    task_input: dict[str, Any], model_output: dict[str, Any] | None
) -> ComposedSource | None:
    """Compose the artifact registered for this task's source snapshot.

    Returns ``None`` for a task with no structured source or an unknown schema,
    which leaves free-text work untouched. A ``SourceFactsError`` from the
    composer is not caught: an incomplete or altered snapshot is a reason to
    stop and ask, not to fall back to model prose.
    """
    if not isinstance(task_input, dict):
        return None
    snapshot = task_input.get("source_facts")
    if not isinstance(snapshot, dict):
        return None

    # Local imports keep this module cheap to import from the domain package
    # and make the dependency direction obvious: dispatch depends on sources,
    # never the other way around.
    from ai_orchestrator.domain import rfq_source, template_source

    if snapshot.get("schema") == rfq_source.RFQ_SOURCE_SCHEMA:
        output = rfq_source.compose_rfq(snapshot, model_output)
        return ComposedSource(
            output=output,
            problems=rfq_source.rfq_content_problems(output, snapshot),
            schema=rfq_source.rfq_output_schema(snapshot),
            composer=RFQ_COMPOSER,
        )
    if template_source.is_template_schema(snapshot.get("schema")):
        output = template_source.compose_template(snapshot, model_output)
        output["source_provenance"] = {
            "composer": TEMPLATE_COMPOSER,
            "source_sha256": snapshot.get("sha256"),
            "model_contribution": [],
            "note": (
                "Tài liệu được hệ thống dựng từ nguồn đã xác nhận; không phải nguyên văn model."
            ),
        }
        return ComposedSource(
            output=output,
            problems=template_source.template_content_problems(output, snapshot),
            schema=None,
            composer=TEMPLATE_COMPOSER,
        )
    return None


__all__ = [
    "RFQ_COMPOSER",
    "TEMPLATE_COMPOSER",
    "ComposedSource",
    "compose_source_output",
    "is_rfq_snapshot",
    "source_facts_problem",
]
