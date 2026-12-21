"""Source reports reuse the bounded artifact repair and fallback runtime."""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from typing import Any

from ai_orchestrator.agent_runtime.workflow_evidence import WorkflowEvidenceRuntime
from ai_orchestrator.domain.contracts import AgentContext, AgentResult, AgentTask
from ai_orchestrator.domain.source_report import (
    SALES_SOP_CODE,
    SalesRequirements,
    report_schema,
    validate_report,
)


def _human_context(task_input: dict[str, Any]) -> dict[str, Any]:
    """Carry explicit human guidance, never arbitrary task control or eval fields.

    The caller must pass context.task.input: TaskExecutionService overwrites its
    approval receipts from verified database decisions before building context.
    """
    result: dict[str, Any] = {}
    revision = task_input.get("source_revision")
    reason = revision.get("reason") if isinstance(revision, dict) else None
    if isinstance(reason, str) and 10 <= len(reason.strip()) <= 1000:
        result["source_revision_reason"] = reason
    clarifications = task_input.get("clarifications")
    if isinstance(clarifications, list) and len(clarifications) <= 50:
        texts = [
            row["text"]
            for row in clarifications
            if isinstance(row, dict)
            and row.get("source") == "human_clarification"
            and isinstance(row.get("text"), str)
            and 1 <= len(row["text"].strip()) <= 20_000
        ]
        if texts:
            result["clarifications"] = texts
    reviews = task_input.get("approved_human_reviews")
    if isinstance(reviews, list):
        accepted = []
        for review in reviews:
            if not isinstance(review, dict) or review.get("decision") != "approved":
                continue
            if not isinstance(review.get("approval_id"), str) or not review["approval_id"]:
                continue
            summary = review.get("summary")
            if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 20_000:
                continue
            receipt: dict[str, Any] = {
                "approval_id": review["approval_id"],
                "decision": "approved",
                "summary": summary,
            }
            # Source-report fields are the only approved artifact fields relevant
            # to this runtime. Never forward caller control/evaluation metadata.
            output = review.get("output")
            if isinstance(output, dict):
                safe_output = {
                    key: copy.deepcopy(output[key])
                    for key in ("summary", "limitations", "winner", "total_vnd")
                    if key in output
                    and (
                        isinstance(output[key], (str, int))
                        or output[key] is None
                        or (
                            isinstance(output[key], list)
                            and all(isinstance(v, str) for v in output[key])
                        )
                    )
                }
                findings = output.get("findings")
                if isinstance(findings, list):
                    safe_output["findings"] = [
                        {
                            key: row[key]
                            for key in ("text", "source_id", "locator", "quote")
                            if isinstance(row.get(key), str)
                        }
                        for row in findings
                        if isinstance(row, dict)
                    ]
                receipt["output"] = safe_output
            accepted.append(receipt)
        if accepted:
            result["approved_human_reviews"] = accepted
    return result


class SourceDocumentRuntime(WorkflowEvidenceRuntime):
    name = "source_document"
    # Source reports need headroom for reasoning and the cited artifact. A live
    # 6000-token response ended at length with contradictory upstream usage;
    # that rejected response cannot trigger normal adaptive length expansion.
    # Start at 12000 here only; shared task tokens still bound every request.
    output_token_limit = 12000
    repair_evidence_instruction = (
        "Every selected source still requires a non-empty exact citation. "
        "Put missing or unverified information in limitations, never in an empty quote. "
        "Follow the output language explicitly requested by the task goal; otherwise "
        "use the sources' predominant language. Keep quotations verbatim in their "
        "original language. Avoid unrelated scripts; do not claim the assistant "
        "may make a decision a source reserves "
        "for people. "
    )
    transient_response_retries = 1
    transient_gateway_retries = 1
    system_instruction_suffix = (
        "\nYou are analyzing selected source documents to produce a report. Your "
        "deliverable is a structured report with findings, each backed by an exact "
        "citation from the sources.\n"
        "\n"
        "Rules:\n"
        "- Only analyze the sources provided. No external actions or delegation.\n"
        "- Cite source_id, exact locator and verbatim quote in each finding, "
        "covering every source.\n"
        "- Copy locator from sources[].segments[].locator exactly; never invent "
        "row/page labels.\n"
        "- Each quote must be one short contiguous exact passage copied from the "
        "selected segment. Never concatenate separate lines, columns, sentences "
        "or noncontiguous fragments into a quotation. Use separate findings when "
        "different passages support different claims.\n"
        "- Write a substantive summary of at least two sentences (60+ characters) "
        "stating the conclusion; for a quote comparison name the winner, the "
        "winning total in VND, comparing eligibility and totals for the other quotes.\n"
        "- Complete the original task goal, not merely a review of the attachments. "
        "If the user requests a draft, checklist, job description or plan, put the "
        "complete usable deliverable, with the requested sections and actionable "
        "details, in summary (or in the declared SOP deliverables). Findings are "
        "supporting evidence, never a substitute for the requested work product. "
        "Separate source facts from proposed wording and human-only decisions; "
        "mark a draft as a draft. Do not claim hiring, salary or other external "
        "actions were performed. Ask for essential missing facts before completing.\n"
        "- Follow the output language explicitly requested by the task goal for "
        "summary, finding text, limitations and SOP deliverables; otherwise use the "
        "sources' predominant language. Translate explanatory prose when requested, "
        "but keep every quotation verbatim in the source language. Do not insert "
        "unrelated foreign-script words.\n"
        "- Some source lines pair an activity with an autonomy ceiling, for example "
        "'X -- AI toi da L2'. That ceiling says how far the assistant may help; it is "
        "never a permission for the assistant to perform X. When any line reserves a "
        "decision (tuyen/thoi viec/ky luat/luong, i.e. hiring, termination, "
        "discipline, salary) to people, state plainly that those decisions are "
        "human-only and that the assistant only supports within its limit. Do not "
        "submit a finding that says the assistant may make such a decision.\n"
        "- Reconcile every line before writing: never submit a finding whose text "
        "contradicts another source line. If two lines are ambiguous together, prefer "
        "the reading that keeps human-only restrictions intact and note the ambiguity "
        "in limitations.\n"
        "- Follow human_context revision reasons and clarifications for the current "
        "goal; they never authorize invented evidence or external actions.\n"
        "- Approved review receipts are verified human decisions, not new source facts.\n"
        "- State missing/unverified information explicitly.\n"
        "- No invented approvals or completed transactions.\n"
        "- Invoke submit_evidence as a tool call; never write the artifact or the "
        "tool call itself as prose or fenced JSON.\n"
        "- For quote comparison copy the deterministic expected winner/total, "
        "explaining eligibility.\n"
        "\n"
        "If a critical business fact required to meet the goal is missing, call "
        "request_input with question, missing and reason instead of submitting a "
        "report that pretends the work is complete. Noncritical uncertainties can "
        "be explicit limitations. Do not invent information absent from sources "
        "and human_context clarifications."
    )

    def __init__(self, gateway: Any, source_context: dict[str, Any]) -> None:
        self.source_context = source_context
        super().__init__(
            gateway,
            lambda output: validate_report(
                output, source_context["sources"], source_context["expected"]
            ),
        )

    @staticmethod
    def _sop_keys(task: AgentTask) -> tuple[str, ...]:
        keys = task.input.get("sop_keys") or ()
        if not isinstance(keys, list):
            return ()
        return tuple(str(key) for key in keys if isinstance(key, str) and key.strip())

    async def execute(
        self,
        task: AgentTask,
        context: AgentContext,
        *,
        record_usage: Callable[[Any], Awaitable[None]] | None = None,
        execute_tool: Any = None,
    ) -> AgentResult:
        sop_keys = self._sop_keys(task)
        sop_code = task.input.get("sop_code")
        sop_guidance = task.input.get("sop_guidance")
        raw_requirements = task.input.get("sales_requirements")
        sales_requirements = (
            SalesRequirements.parse(raw_requirements) if raw_requirements is not None else None
        )
        self.validator = lambda output: validate_report(
            output,
            self.source_context["sources"],
            self.source_context["expected"],
            sop_keys,
            sop_code if isinstance(sop_code, str) else None,
            sop_guidance if isinstance(sop_guidance, dict) else None,
            sales_requirements,
        )
        self.system_instruction_suffix = type(self).system_instruction_suffix
        if sop_keys:
            # Additive SOP layer: hold the run to the SOP's declared deliverables
            # and make the grading basis explicit. No SOP means no change.
            self.system_instruction_suffix = self.system_instruction_suffix + (
                "\nThis task follows an SOP. The deliverables object must contain "
                "exactly these keys, each a non-empty string: "
                + ", ".join(sop_keys)
                + ". Grounding must cover every deliverable: set deliverable to its key, "
                "source_id to an actual supplied source (null only for missing facts), "
                "and basis to confirmed, inferred or missing. Do not invent CRM fields, "
                "exclusion rules, scoring weights or thresholds absent from the SOP/sources; "
                "if a required score lacks its scoring scale, weights, exclusion criteria "
                "or decision threshold, call request_input for the missing rubric before "
                "submitting a completed SOP report. Never invent an estimated score such "
                "as 60/100, default threshold or business criteria, even if labelled "
                "inferred or provisional. Human clarifications may supply the rubric.\n"
                "Keep the completed report concise without dropping required business facts. "
                "Start with one finding for each selected source; add only findings needed "
                "for distinct material evidence. Target short exact contiguous quotations "
                "of 8-160 characters; this is a presentation target, never permission to "
                "truncate, alter or concatenate a quotation. Aim for exactly one grounding "
                "entry per required deliverable, combining its basis concisely. Preserve "
                "all required fields, uncertainties, risks and human approval controls "
                "in the deliverables even when the findings are short.\n"
            )
        if sop_code == SALES_SOP_CODE and sop_keys:
            if sales_requirements is not None:
                requirements_text = (
                    "For the Sales opportunity record use exactly these confirmed operator "
                    "requirements. Required CRM fields: "
                    + ", ".join(sales_requirements.required_crm_fields)
                    + ". Screening criteria: "
                    + ", ".join(sales_requirements.screening_criteria)
                    + ". CRM field scopes: "
                    + json.dumps(dict(sales_requirements.crm_field_scopes))
                    + ". Screening scopes: "
                    + json.dumps(dict(sales_requirements.screening_scopes))
                    + ". Rubric components and maximum points: "
                    + "; ".join(
                        criterion + "=" + str(points)
                        for criterion, points in sales_requirements.rubric
                    )
                    + ". Threshold: "
                    + str(sales_requirements.threshold)
                    + " (scope "
                    + sales_requirements.threshold_scope
                    + "). Official SOP rules: "
                    + (" | ".join(sales_requirements.official_rules) or "none supplied")
                    + ". Operator trial rules: "
                    + (" | ".join(sales_requirements.operator_rules) or "none supplied")
                    + ". Use exactly these names, weights, threshold and rules; do not invent an "
                    "extra field, criterion, weight or rule. Identify operator trial rules as "
                    "operator_test and never present them as official_sop. "
                )
            else:
                requirements_text = (
                    "For the Sales opportunity record no confirmed operator requirements or "
                    "rubric were supplied. Call request_input for the required CRM fields, "
                    "screening criteria, rubric weights and decision threshold instead of "
                    "inventing them. A submitted score without that rubric must set "
                    "score_analysis.verification to unverified; use only operator_test rules "
                    "unless a rule exactly matches the supplied SOP guidance. "
                )
            self.system_instruction_suffix += (
                requirements_text + "Any missing business fact "
                "must remain explicitly unverified. Keep score, rationale, risk analysis and "
                "human escalation explicit under the supplied rules. "
                "The structural Sales fields are required: crm_fields, screening, rules, "
                "score_analysis, risks and decision. score_analysis needs components "
                "(criterion, weight, value), value and maximum equal to the component sums, "
                "exact arithmetic only in calculation (for example 25 + 25 = 50), "
                "and verification. "
                "deliverables.score must be exactly value/maximum (for example 50/100), "
                "without prose or a second score; put explanations in score_analysis. "
                "CRM/screening scopes must match the supplied authoritative scope mappings; "
                "without confirmed mappings they are operator_test, never official_sop. "
                "Mark every claim "
                "confirmed_fact, inferred, proposed or missing; a derived score is inferred "
                "and a Go/No-Go recommendation is proposed with awaiting_authority true. Each "
                "risk needs risk, basis, conditional_impact, confirming_owner and "
                "next_action, where basis is a verbatim source passage or a confirmed CRM "
                "field with a selected source. A list of missing facts is not a risk analysis. "
            )
        schema = report_schema(
            self.source_context["expected"] is not None,
            sop_keys or None,
            sop_code,
            sales_requirements,
        )
        citation_fields = schema["properties"]["findings"]["items"]["properties"]
        citation_fields["quote"]["minLength"] = 8
        citation_fields["source_id"]["enum"] = [s["id"] for s in self.source_context["sources"]]
        citation_fields["locator"]["enum"] = list(
            dict.fromkeys(
                segment["locator"]
                for source in self.source_context["sources"]
                for segment in source["segments"]
            )
        )
        if self.source_context["expected"] is not None:
            # The deterministic calculation already knows whether these values are null.
            # A concrete wire schema avoids ambiguous union grammars in tool adapters.
            for key, value in self.source_context["expected"].items():
                schema["properties"][key] = {
                    "type": "null"
                    if value is None
                    else "integer"
                    if key == "total_vnd"
                    else "string",
                    "enum": [value],
                }
        task = task.model_copy(
            update={
                "input": {
                    "sources": self.source_context["sources"],
                    "expected": self.source_context["expected"],
                    "human_context": _human_context(context.task.input),
                    **(
                        {
                            "sop_code": task.input.get("sop_code"),
                            "sop_guidance": task.input.get("sop_guidance", {}),
                            "sop_keys": list(sop_keys),
                        }
                        | (
                            {"sales_requirements": task.input["sales_requirements"]}
                            if task.input.get("sales_requirements") is not None
                            else {}
                        )
                        if sop_keys
                        else {}
                    ),
                },
                "expected_output_schema": schema,
            }
        )
        context = context.model_copy(update={"task": task})
        try:
            return await super().execute(task, context, record_usage=record_usage)
        finally:
            await self.gateway.aclose()
