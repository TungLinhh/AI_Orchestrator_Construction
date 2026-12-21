"""Runtime endpoints: model profiles, tool invocation and memory.

These exist so an operator can inspect and drive the runtime without a shell.
Tool invocation goes through the same gateway an agent uses, so a human
diagnosing a problem cannot take a path an agent is denied.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text

from ai_orchestrator.api.deps import (
    ApiContext,
    check_idempotency,
    get_context,
    idem_key,
    paginate,
    require_body_tenant,
    store_idempotency,
)
from ai_orchestrator.api.health import bump
from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.audit.service import AuditService
from ai_orchestrator.domain.accounting import Reservation
from ai_orchestrator.domain.admission import Admission
from ai_orchestrator.domain.budget import Money
from ai_orchestrator.domain.enums import (
    AutonomyLevel,
    DataClassification,
    RunMode,
)
from ai_orchestrator.domain.errors import PreconditionError, ValidationError
from ai_orchestrator.domain.ids import ExecutionId, OrganizationId
from ai_orchestrator.memory import HashEmbedder, MemoryService
from ai_orchestrator.persistence.models import ModelUsage

router = APIRouter(tags=["runtime"])


class InvokeToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    task_id: str | None = None
    #: Defaults to simulation. A human invoking a side-effecting tool has to say
    #: `run_mode: live` explicitly, so an exploratory curl cannot send an email.
    run_mode: str = "simulation"


class ReleaseBudgetHoldRequest(BaseModel):
    """An operator's explicit reconciliation of one held submission.

    The actor is never taken from the body: the handler uses the authenticated
    principal and refuses anyone who is not a privileged human. The expected
    amounts are optional optimistic checks; a stale operator view is rejected
    instead of releasing a different hold than the one displayed.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=40)
    submission_id: str = Field(min_length=1, max_length=40)
    reason: str = Field(min_length=10, max_length=2000)
    expected_tokens: int | None = Field(default=None, ge=0)
    expected_cost_usd: Decimal | None = Field(default=None, ge=0)


class ModelCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: str = "default"
    prompt: str = Field(min_length=1, max_length=100_000)
    system_instructions: str = ""
    max_output_tokens: int = Field(default=500, ge=1, le=32_000)
    data_classification: str = "internal"
    organization_id: str | None = None


class WriteMemoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=1_000_000)
    tier: str = "working"
    kind: str = "note"
    title: str = ""
    classification: str = "internal"
    source_type: str = "document"
    source_ref: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    organization_id: str | None = None


class SearchMemoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=10_000)
    max_results: int = Field(default=8, ge=1, le=50)
    max_classification: str = "internal"
    organization_id: str | None = None


@router.get("/model-profiles")
async def list_model_profiles(ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    """The profile catalogue.

    Profiles name a capability requirement, not a model. Reading this list is how
    an operator answers "can I change the provider without editing agents?" —
    yes, because agents never name a provider.
    """
    from ai_orchestrator.application.model_profiles import load_profiles_from_session

    load = await load_profiles_from_session(ctx.session, ctx.organization_id)
    return {
        **paginate(
            [
                {
                    "name": p.name,
                    "description": p.description,
                    "providers": [
                        {
                            "provider": c.provider,
                            "model": c.model,
                            "weight": c.weight,
                            "max_input_tokens": c.max_input_tokens,
                            "supports_tools": c.supports_tools,
                            "supports_structured_output": c.supports_structured_output,
                            "max_classification": c.max_classification.value,
                        }
                        for c in p.candidates
                    ],
                    "fallback_profile": p.fallback_profile,
                    "max_classification": p.max_classification.value,
                    "requires_tools": p.requires_tools,
                    "requires_structured_output": p.requires_structured_output,
                    "is_active": True,
                }
                for p in load.profiles.values()
            ],
            100,
            0,
        ),
        "warnings": load.warnings,
    }


@router.post("/model/call")
async def call_model(
    body: ModelCallRequest, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Call a model through the gateway.

    Exposed so an operator can verify a credential and see the routing decision
    without writing a script. The classification travels with the request, so the
    privacy filter applies here exactly as it does for an agent.
    """
    from ai_orchestrator.application.model_profiles import build_tenant_gateway
    from ai_orchestrator.models.gateway import ModelRequest

    require_body_tenant(body.model_dump(), ctx)
    gateway = await build_tenant_gateway(ctx.organization_id, session=ctx.session)

    request = ModelRequest(
        profile=body.profile,
        system_instructions=body.system_instructions,
        prompt=body.prompt,
        max_output_tokens=body.max_output_tokens,
        data_classification=DataClassification(body.data_classification),
        organization_id=ctx.organization_id,
    )
    try:
        response = await gateway.complete(request)
    finally:
        await gateway.aclose()
    bump("model_calls_total")
    # A preview is still a model call: show the verdict, not a zeroed best-effort
    # figure. `usage`/`cost_usd` are null when the provider's report was not
    # verified, so a caller cannot mistake an unknown call for a free one.
    accounted = response.verified_usage or (response.usage if response.usage_is_measured else None)
    return {
        "model_used": response.model_used,
        "provider": response.provider,
        "text": response.text,
        "usage": accounted.to_dict() if accounted is not None else None,
        "cost_usd": str(response.cost_usd) if accounted is not None else None,
        "accounting_status": response.accounting_status.value,
        "raw_usage": response.raw_usage,
        "latency_ms": response.latency_ms,
        "routing": response.decision.to_dict() if response.decision else None,
    }


@router.get("/model/usage")
async def model_usage(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    task_id: str | None = None,
    execution_id: str | None = None,
    agent_id: str | None = None,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Recent model calls with their routing reason.

    `routing_reason` is the field that matters: a run that succeeded only because
    a fallback engaged is a different result from one that succeeded on its
    primary, and conflating them flatters the evaluation numbers.
    """
    stmt = select(ModelUsage).where(ModelUsage.organization_id == ctx.organization_id)
    if task_id:
        stmt = stmt.where(ModelUsage.task_id == task_id)
    if execution_id:
        stmt = stmt.where(ModelUsage.execution_id == execution_id)
    if agent_id:
        stmt = stmt.where(ModelUsage.agent_id == agent_id)
    total = int(
        (await ctx.session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    )
    rows = (
        (
            await ctx.session.execute(
                stmt.order_by(ModelUsage.created_at.desc(), ModelUsage.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    # Totals are split by verdict, not collapsed into one number. A verified
    # subtotal of $0 with 4 unknown calls is a different statement from a
    # genuinely free run, and the dashboard must not make them look the same.
    status_stmt = (
        select(
            ModelUsage.accounting_status,
            func.count().label("calls"),
            func.coalesce(func.sum(ModelUsage.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(ModelUsage.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(ModelUsage.reasoning_tokens), 0).label("reasoning_tokens"),
            func.coalesce(func.sum(ModelUsage.cost_usd), 0).label("cost_usd"),
        )
        .where(ModelUsage.organization_id == ctx.organization_id)
        .group_by(ModelUsage.accounting_status)
    )
    if task_id:
        status_stmt = status_stmt.where(ModelUsage.task_id == task_id)
    if execution_id:
        status_stmt = status_stmt.where(ModelUsage.execution_id == execution_id)
    if agent_id:
        status_stmt = status_stmt.where(ModelUsage.agent_id == agent_id)
    status_rows = (await ctx.session.execute(status_stmt)).all()
    by_status = {
        # A row written before the accounting contract existed has no verdict.
        # It is unaccounted, not verified; report it with unknown.
        (str(row.accounting_status) if row.accounting_status is not None else "unknown"): {
            "calls": int(row.calls),
            "input_tokens": int(row.input_tokens),
            "output_tokens": int(row.output_tokens),
            "reasoning_tokens": int(row.reasoning_tokens),
            "cost_usd": float(row.cost_usd),
        }
        for row in status_rows
    }
    verified = by_status.get(
        "verified",
        {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "cost_usd": 0.0,
        },
    )

    # Pending holds live on the budget ledger, not in model_usage: a call whose
    # usage could not be verified has no measured row, but it still holds money.
    # Attribution uses COALESCE(fk, attributed): the FK can be NULL while the
    # task/execution row is still uncommitted, and that hold must not vanish
    # from a task-filtered view during the failure window.
    holds = (
        await ctx.session.execute(
            text(
                "SELECT count(*) AS holds,"
                "       COALESCE(sum(l.tokens), 0) AS tokens,"
                "       COALESCE(sum(l.cost_usd), 0) AS cost_usd,"
                "       count(*) FILTER (WHERE EXISTS ("
                "         SELECT 1 FROM budget_ledger r"
                "         WHERE r.organization_id = l.organization_id"
                "           AND r.submission_id = l.submission_id"
                "           AND r.entry_type = 'retain'"
                "       )) AS retained"
                " FROM budget_ledger l"
                " WHERE l.organization_id = :org AND l.entry_type = 'reserve'"
                "   AND l.submission_id IS NOT NULL"
                "   AND (CAST(:task_id AS TEXT) IS NULL"
                "        OR COALESCE(l.task_id, l.attributed_task_id) = :task_id)"
                "   AND (CAST(:execution_id AS TEXT) IS NULL"
                "        OR COALESCE(l.execution_id, l.attributed_execution_id) = :execution_id)"
                "   AND NOT EXISTS ("
                "     SELECT 1 FROM budget_ledger o"
                "     WHERE o.organization_id = l.organization_id"
                "       AND o.submission_id = l.submission_id"
                "       AND o.entry_type IN ('commit', 'release')"
                "   )"
            ),
            {
                "org": ctx.organization_id,
                "task_id": task_id,
                "execution_id": execution_id,
            },
        )
    ).one()
    retained_resolved: int = (
        await ctx.session.execute(
            text(
                "SELECT count(*) AS retained"
                " FROM budget_ledger l"
                " WHERE l.organization_id = :org AND l.entry_type = 'reserve'"
                "   AND l.submission_id IS NOT NULL"
                "   AND (CAST(:task_id AS TEXT) IS NULL"
                "        OR COALESCE(l.task_id, l.attributed_task_id) = :task_id)"
                "   AND (CAST(:execution_id AS TEXT) IS NULL"
                "        OR COALESCE(l.execution_id, l.attributed_execution_id) = :execution_id)"
                "   AND EXISTS ("
                "     SELECT 1 FROM budget_ledger r"
                "     WHERE r.organization_id = l.organization_id"
                "       AND r.submission_id = l.submission_id"
                "       AND r.entry_type = 'retain'"
                "   )"
                "   AND EXISTS ("
                "     SELECT 1 FROM budget_ledger o"
                "     WHERE o.organization_id = l.organization_id"
                "       AND o.submission_id = l.submission_id"
                "       AND o.entry_type IN ('commit', 'release')"
                "   )"
            ),
            {
                "org": ctx.organization_id,
                "task_id": task_id,
                "execution_id": execution_id,
            },
        )
    ).scalar_one()
    # A cost-only overshoot has overshoot_tokens = 0. Filtering on tokens alone
    # silently hid it; either side of the difference is now enough.
    overshoot = (
        await ctx.session.execute(
            text(
                "SELECT count(*) AS calls,"
                "       COALESCE(sum(overshoot_tokens), 0) AS tokens,"
                "       COALESCE(sum(overshoot_cost_usd), 0) AS cost_usd,"
                "       count(*) FILTER (WHERE COALESCE(overshoot_tokens, 0) = 0"
                "         AND COALESCE(overshoot_cost_usd, 0) > 0) AS cost_only"
                " FROM budget_ledger"
                " WHERE organization_id = :org AND entry_type = 'commit'"
                "   AND (COALESCE(overshoot_tokens, 0) > 0"
                "        OR COALESCE(overshoot_cost_usd, 0) > 0)"
                "   AND (CAST(:task_id AS TEXT) IS NULL"
                "        OR COALESCE(task_id, attributed_task_id) = :task_id)"
                "   AND (CAST(:execution_id AS TEXT) IS NULL"
                "        OR COALESCE(execution_id, attributed_execution_id) = :execution_id)"
            ),
            {
                "org": ctx.organization_id,
                "task_id": task_id,
                "execution_id": execution_id,
            },
        )
    ).one()
    # A verified actual that arrived after its release is a corrective commit,
    # not an open hold. Its whole amount had no hold, so it is surfaced rather
    # than silently folded into the verified subtotal.
    late = (
        await ctx.session.execute(
            text(
                "SELECT count(*) AS calls,"
                "       COALESCE(sum(c.tokens), 0) AS tokens,"
                "       COALESCE(sum(c.cost_usd), 0) AS cost_usd"
                " FROM budget_ledger c"
                " WHERE c.organization_id = :org AND c.entry_type = 'commit'"
                "   AND EXISTS ("
                "     SELECT 1 FROM budget_ledger r"
                "     WHERE r.organization_id = c.organization_id"
                "       AND r.submission_id = c.submission_id"
                "       AND r.entry_type = 'release'"
                "   )"
                "   AND (CAST(:task_id AS TEXT) IS NULL"
                "        OR COALESCE(c.task_id, c.attributed_task_id) = :task_id)"
                "   AND (CAST(:execution_id AS TEXT) IS NULL"
                "        OR COALESCE(c.execution_id, c.attributed_execution_id) = :execution_id)"
            ),
            {
                "org": ctx.organization_id,
                "task_id": task_id,
                "execution_id": execution_id,
            },
        )
    ).one()
    # A committed settlement whose `model_usage` row never made it out of the
    # business transaction is still a real cost. Counting the orphan here is
    # what stops the summary from calling that state "complete".
    orphan_commits: int = (
        await ctx.session.execute(
            text(
                "SELECT count(*) FROM budget_ledger c"
                " WHERE c.organization_id = :org AND c.entry_type = 'commit'"
                "   AND c.submission_id IS NOT NULL"
                "   AND NOT EXISTS ("
                "     SELECT 1 FROM model_usage m"
                "     WHERE m.organization_id = c.organization_id"
                "       AND m.submission_id = c.submission_id"
                "   )"
                "   AND (CAST(:task_id AS TEXT) IS NULL"
                "        OR COALESCE(c.task_id, c.attributed_task_id) = :task_id)"
                "   AND (CAST(:execution_id AS TEXT) IS NULL"
                "        OR COALESCE(c.execution_id, c.attributed_execution_id)"
                "           = :execution_id)"
            ),
            {
                "org": ctx.organization_id,
                "task_id": task_id,
                "execution_id": execution_id,
            },
        )
    ).scalar_one()
    # Counter invariant: the budget row's reserved counters must equal the sum
    # of its open reserve rows. A mismatch is reported, never auto-corrected.
    counter_mismatch: int = (
        await ctx.session.execute(
            text(
                "WITH open_holds AS ("
                "  SELECT l.budget_id,"
                "         COALESCE(sum(l.tokens), 0) AS tokens,"
                "         COALESCE(sum(l.cost_usd), 0) AS cost"
                "  FROM budget_ledger l"
                "  WHERE l.organization_id = :org AND l.entry_type = 'reserve'"
                "    AND l.submission_id IS NOT NULL"
                "    AND NOT EXISTS ("
                "      SELECT 1 FROM budget_ledger o"
                "      WHERE o.organization_id = l.organization_id"
                "        AND o.submission_id = l.submission_id"
                "        AND o.entry_type IN ('commit', 'release')"
                "    )"
                "  GROUP BY l.budget_id"
                ")"
                " SELECT count(*) FROM budgets b"
                " LEFT JOIN open_holds o ON o.budget_id = b.id"
                " WHERE b.organization_id = :org"
                "   AND (CAST(:task_id AS TEXT) IS NULL OR b.scope_id = :task_id)"
                "   AND (b.reserved_tokens <> COALESCE(o.tokens, 0)"
                "        OR b.reserved_cost_usd <> COALESCE(o.cost, 0))"
            ),
            {"org": ctx.organization_id, "task_id": task_id},
        )
    ).scalar_one()
    # A cap-governed real call without a submission id is not legacy usage:
    # admission was bypassed. Keep its measured usage, but report the missing
    # hold instead of calling the accounting complete.
    unadmitted_usage = int(
        (
            await ctx.session.execute(
                text(
                    "SELECT count(*) FROM model_usage m"
                    " JOIN tasks t ON t.id = m.task_id"
                    "   AND t.organization_id = m.organization_id"
                    " WHERE m.organization_id = :org"
                    "   AND m.provider NOT IN ('fake', 'scripted', 'deterministic', 'local')"
                    "   AND (m.submission_id IS NOT NULL"
                    "        OR t.input ->> 'physical_call_cap' IS NOT NULL)"
                    "   AND NOT EXISTS (SELECT 1 FROM budget_ledger r"
                    "     WHERE r.organization_id = m.organization_id"
                    "       AND r.submission_id = m.submission_id AND r.entry_type = 'reserve')"
                    "   AND (CAST(:task_id AS TEXT) IS NULL OR m.task_id = :task_id)"
                    "   AND (CAST(:execution_id AS TEXT) IS NULL OR m.execution_id = :execution_id)"
                    "   AND (CAST(:agent_id AS TEXT) IS NULL OR m.agent_id = :agent_id)"
                ),
                {
                    "org": ctx.organization_id,
                    "task_id": task_id,
                    "execution_id": execution_id,
                    "agent_id": agent_id,
                },
            )
        ).scalar_one()
    )
    unknown_calls = by_status.get("unknown", {}).get("calls", 0)
    quarantined_calls = by_status.get("quarantined", {}).get("calls", 0)
    open_holds = int(holds.holds)
    mismatched_budgets = int(counter_mismatch)
    orphan_commit_count = int(orphan_commits)
    return {
        "items": [
            {
                "id": r.id,
                "task_id": r.task_id,
                "execution_id": r.execution_id,
                "submission_id": r.submission_id,
                "agent_id": r.agent_id,
                "provider": r.provider,
                "model_used": r.model_used,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "reasoning_tokens": r.reasoning_tokens,
                # `None`, not 0, when the provider's usage was quarantined or
                # absent. A dashboard that reads 0 here would show an unknown
                # call as a free one; `accounting_status` is the field that says
                # which it is.
                "cost_usd": float(r.cost_usd) if r.cost_usd is not None else None,
                "estimated_cost_usd": (
                    float(r.estimated_cost_usd) if r.estimated_cost_usd is not None else None
                ),
                # measured = the provider's own bill; estimated = our arithmetic
                # over verified counts. The two are never presented as one.
                "cost_basis": r.cost_basis,
                "accounting_status": r.accounting_status,
                "latency_ms": r.latency_ms,
                "routing_reason": r.routing_reason,
                "status": r.status,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
        "summary": {
            "verified": verified,
            "unknown_calls": unknown_calls,
            "quarantined_calls": quarantined_calls,
            "pending": {
                "holds": open_holds,
                "retained": int(holds.retained),
                "retained_resolved": int(retained_resolved),
                "tokens": int(holds.tokens),
                "cost_usd": float(holds.cost_usd),
            },
            "overshoot": {
                "calls": int(overshoot.calls),
                "tokens": int(overshoot.tokens),
                "cost_usd": float(overshoot.cost_usd),
                "cost_only_calls": int(overshoot.cost_only),
            },
            "late_settlements": {
                "calls": int(late.calls),
                "tokens": int(late.tokens),
                "cost_usd": float(late.cost_usd),
            },
            "orphan_commits": orphan_commit_count,
            "usage_without_reserve": unadmitted_usage,
            "invariant": {
                "counter_mismatch_budgets": mismatched_budgets,
                "ok": mismatched_budgets == 0,
            },
            "completeness": (
                "complete"
                if unknown_calls == 0
                and quarantined_calls == 0
                and open_holds == 0
                and mismatched_budgets == 0
                and orphan_commit_count == 0
                and unadmitted_usage == 0
                else "partial"
            ),
        },
        "count": len(rows),
        "total": total,
        "limit": limit,
        "offset": offset,
    }


#: Provider names that mean "no network happened". A live verdict may never be
#: built on one of these, however complete the artifact looks.
_SCRIPTED_PROVIDERS = frozenset({"fake", "scripted", "deterministic", "local"})

_ADMISSION_WORDING = {
    "reserve": (
        "A reserve row means a durable budget hold was written before a POST was "
        "attempted. It is NOT proof the POST happened: a crash, cancel or timeout "
        "between the reserve and the network leaves a reserve with no provider call."
    ),
    "post_attempted": (
        "Whether a POST left the process is unknown from the ledger alone. Only a "
        "model_usage row is evidence that the provider answered."
    ),
    "commit": (
        "A commit row settles a reserve with verified usage. It is a response "
        "receipt, not proof that a response body was accepted as a good artifact."
    ),
    "retain": (
        "A retain row keeps an unresolved hold because usage is unknown. It must "
        "stay visible and must not be counted as a verified call."
    ),
    "release": (
        "A release row returns a hold without verified usage. It does not prove a "
        "POST happened, and it does not prove one did not."
    ),
    "open_reserve": (
        "An open reserve has no commit or release. It is unresolved and blocks a "
        "live PASS until an operator reconciles it."
    ),
}


def _ledger_json(row: Any) -> dict[str, Any]:
    def money(value: Any) -> float | None:
        return float(value) if value is not None else None

    return {
        "id": row["id"],
        "entry_type": row["entry_type"],
        "submission_id": row["submission_id"],
        "tokens": int(row["tokens"]),
        "cost_usd": money(row["cost_usd"]),
        "model_used": row["model_used"],
        "accounting_status": row["accounting_status"],
        "overshoot_tokens": row["overshoot_tokens"],
        "overshoot_cost_usd": money(row["overshoot_cost_usd"]),
        "request_fingerprint": row["request_fingerprint"],
        "reservation_entry_id": row["reservation_entry_id"],
        "campaign_id": row["campaign_id"],
        "task_id": row["task_id"],
        "execution_id": row["execution_id"],
        "note": row["note"],
        "created_at": row["created_at"].isoformat(),
    }


def _usage_json(row: Any) -> dict[str, Any]:
    def money(value: Any) -> float | None:
        return float(value) if value is not None else None

    return {
        "id": row["id"],
        "submission_id": row["submission_id"],
        "execution_id": row["execution_id"],
        "agent_id": row["agent_id"],
        "provider": row["provider"],
        "model_used": row["model_used"],
        "model_profile": row["model_profile"],
        "input_tokens": row["input_tokens"],
        "output_tokens": row["output_tokens"],
        "reasoning_tokens": row["reasoning_tokens"],
        "cost_usd": money(row["cost_usd"]),
        "estimated_cost_usd": money(row["estimated_cost_usd"]),
        "cost_basis": row["cost_basis"],
        "accounting_status": row["accounting_status"],
        "routing_reason": row["routing_reason"],
        "status": row["status"],
        "latency_ms": row["latency_ms"],
        "created_at": row["created_at"].isoformat(),
    }


def _admission_authorization() -> dict[str, Any]:
    """The server's current acceptance plan, read from live settings.

    Nothing here is inferred from a task body. The script uses this to refuse a
    fake server or a missing campaign/cap plan *before* it creates a task.
    """
    from ai_orchestrator.config.settings import get_settings

    settings = get_settings()
    provider = settings.model_provider_default
    return {
        "model_provider_default": provider,
        "fake_provider": provider.strip().lower() in _SCRIPTED_PROVIDERS,
        "procurement_rfq_acceptance_enabled": settings.procurement_rfq_acceptance_enabled,
        "physical_call_cap": settings.procurement_rfq_physical_call_cap,
        "campaign_id": settings.procurement_rfq_campaign_id.strip() or None,
        "campaign_physical_call_cap": settings.procurement_rfq_campaign_physical_call_cap,
    }


def _admission_receipt(
    *,
    rows: list[dict[str, Any]],
    usage_rows: list[dict[str, Any]],
    task_input: Mapping[str, Any] | None,
    campaign_ceiling: int | None = None,
) -> dict[str, Any]:
    """Join reserve/commit/retain/release and usage by submission id.

    A reserve is an admission, not a network receipt. Keeping the states apart
    is the point: the caller must be able to answer "was there a hold?", "was
    there a response?", and "was the response verified?" independently.
    """
    by_submission: dict[str, dict[str, Any]] = {}

    def entry(submission_id: str) -> dict[str, Any]:
        return by_submission.setdefault(
            submission_id,
            {
                "submission_id": submission_id,
                "post_attempted": "unknown",
                "reserve": None,
                "commit": None,
                "retain": None,
                "release": None,
                "usage": [],
            },
        )

    for row in rows:
        submission_id = row["submission_id"]
        if submission_id is None:
            continue
        bucket = entry(str(submission_id))
        kind = row["entry_type"]
        # The partial unique index makes at most one of each per submission.
        if kind in {"reserve", "commit", "retain", "release"} and bucket[kind] is None:
            bucket[kind] = row

    for row in usage_rows:
        submission_id = row["submission_id"]
        if submission_id is None:
            continue
        entry(str(submission_id))["usage"].append(row)

    def state(bucket: dict[str, Any]) -> str:
        commit = bucket["commit"] is not None
        release = bucket["release"] is not None
        retain = bucket["retain"] is not None
        if commit and release:
            return "committed_and_released"
        if commit:
            return "committed"
        if release:
            return "released"
        if retain:
            return "retained_open"
        return "open"

    submissions: list[dict[str, Any]] = []
    for bucket in by_submission.values():
        usage = bucket["usage"]
        verified = sum(1 for u in usage if u["accounting_status"] == "verified")
        submissions.append(
            {
                **bucket,
                "state": state(bucket),
                "verified_usage_calls": verified,
            }
        )
    submissions.sort(
        key=lambda item: (
            (item["reserve"] or {}).get("created_at") or "",
            item["submission_id"],
        )
    )

    reserve_ids = {
        str(bucket["submission_id"])
        for bucket in by_submission.values()
        if bucket["reserve"] is not None
    }
    commit_ids = {
        str(bucket["submission_id"])
        for bucket in by_submission.values()
        if bucket["commit"] is not None
    }
    release_ids = {
        str(bucket["submission_id"])
        for bucket in by_submission.values()
        if bucket["release"] is not None
    }
    retained_ids = {
        str(bucket["submission_id"])
        for bucket in by_submission.values()
        if bucket["retain"] is not None
    }
    usage_ids = {
        str(row["submission_id"]) for row in usage_rows if row["submission_id"] is not None
    }
    verified_ids = {
        str(row["submission_id"])
        for row in usage_rows
        if row["submission_id"] is not None and row["accounting_status"] == "verified"
    }
    terminal_ids = commit_ids | release_ids
    open_ids = reserve_ids - terminal_ids
    retained_open_ids = open_ids & retained_ids
    unlinked_cap_usage = sum(
        1
        for row in usage_rows
        if row["submission_id"] is None
        and (task_input or {}).get("physical_call_cap") is not None
        and row["provider"] not in _SCRIPTED_PROVIDERS
    )

    return {
        "task_id": None,
        "task_found": task_input is not None,
        "submissions": submissions,
        "ledger": {
            "reserve": [row for row in rows if row["entry_type"] == "reserve"],
            "commit": [row for row in rows if row["entry_type"] == "commit"],
            "retain": [row for row in rows if row["entry_type"] == "retain"],
            "release": [row for row in rows if row["entry_type"] == "release"],
        },
        "model_usage": usage_rows,
        "summary": {
            "reserve_count": sum(
                1
                for row in rows
                if row["entry_type"] == "reserve" and row["submission_id"] is not None
            ),
            "commit_count": len(commit_ids),
            "retain_count": len(retained_ids),
            "release_count": len(release_ids),
            "resolved_reserves": len(reserve_ids & terminal_ids),
            "unresolved_reserves": len(open_ids),
            "retained_open_reserves": len(retained_open_ids),
            "usage_calls": len(usage_rows),
            "verified_usage_calls": sum(
                1 for row in usage_rows if row["accounting_status"] == "verified"
            ),
            "verified_usage_submissions": len(verified_ids),
            "commits_without_usage": len(commit_ids - usage_ids),
            "usage_without_reserve": len(usage_ids - reserve_ids) + unlinked_cap_usage,
            "post_attempts_known": 0,
            "providers": sorted({str(row["provider"]) for row in usage_rows}),
            "routing_reasons": sorted(
                {str(row["routing_reason"]) for row in usage_rows if row["routing_reason"]}
            ),
        },
        "wording": _ADMISSION_WORDING,
        "authorization": _admission_authorization(),
        "task_limits": {
            "physical_call_cap": (task_input or {}).get("physical_call_cap"),
            "physical_call_campaign": (task_input or {}).get("physical_call_campaign"),
            "physical_campaign_call_cap": (task_input or {}).get("physical_campaign_call_cap"),
            # The task's stamped cap is its request, not the campaign authority.
            # This is the durable row admission reads. They can differ after a
            # settings change, and the smaller durable value wins.
            "campaign_ceiling": campaign_ceiling,
        },
    }


@router.get("/model/admission-receipt")
async def admission_receipt(
    task_id: str | None = Query(None, min_length=1, max_length=64),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Read one task's admission receipt: holds, settlements and usage.

    Deliberately read-only and separate from `/model/usage`: the usage endpoint
    answers "what did the provider report?", while this one answers "what did the
    budget ledger admit, and which of those admissions have a verified response?".
    A reserve row is an authorisation to attempt a POST, not evidence that one
    happened. Zero usage rows, an open hold or a fake provider are all failures
    for a live acceptance verdict, and the response names each state separately
    rather than collapsing them into one "calls" number.
    """
    if task_id is None:
        return _admission_receipt(rows=[], usage_rows=[], task_input=None)

    task_row = (
        (
            await ctx.session.execute(
                text("SELECT input FROM tasks WHERE organization_id = :org AND id = :task_id"),
                {"org": ctx.organization_id, "task_id": task_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    task_input = dict(task_row["input"] or {}) if task_row is not None else None

    rows = (
        (
            await ctx.session.execute(
                text(
                    "SELECT id, entry_type, submission_id, tokens, cost_usd,"
                    "       model_used, accounting_status, overshoot_tokens,"
                    "       overshoot_cost_usd, request_fingerprint,"
                    "       reservation_entry_id, campaign_id, note,"
                    "       COALESCE(task_id, attributed_task_id) AS task_id,"
                    "       COALESCE(execution_id, attributed_execution_id) AS execution_id,"
                    "       created_at"
                    " FROM budget_ledger"
                    " WHERE organization_id = :org"
                    "   AND COALESCE(task_id, attributed_task_id) = :task_id"
                    " ORDER BY created_at ASC, id ASC"
                ),
                {"org": ctx.organization_id, "task_id": task_id},
            )
        )
        .mappings()
        .all()
    )
    usage_rows = (
        (
            await ctx.session.execute(
                text(
                    "SELECT id, submission_id, execution_id, agent_id, provider,"
                    "       model_used, model_profile, input_tokens, output_tokens,"
                    "       reasoning_tokens, cost_usd, estimated_cost_usd, cost_basis,"
                    "       accounting_status, routing_reason, status, latency_ms,"
                    "       created_at"
                    " FROM model_usage"
                    " WHERE organization_id = :org AND task_id = :task_id"
                    " ORDER BY created_at ASC, id ASC"
                ),
                {"org": ctx.organization_id, "task_id": task_id},
            )
        )
        .mappings()
        .all()
    )

    campaign_id = (task_input or {}).get("physical_call_campaign")
    campaign_ceiling = None
    if isinstance(campaign_id, str) and campaign_id.strip():
        campaign_ceiling = await ctx.session.scalar(
            text(
                "SELECT max_physical_calls FROM campaign_ceilings"
                " WHERE organization_id = :org AND campaign_id = :campaign"
            ),
            {"org": ctx.organization_id, "campaign": campaign_id.strip()},
        )
    receipt = _admission_receipt(
        rows=[_ledger_json(row) for row in rows],
        usage_rows=[_usage_json(row) for row in usage_rows],
        task_input=task_input,
        campaign_ceiling=int(campaign_ceiling) if campaign_ceiling is not None else None,
    )
    receipt["task_id"] = task_id
    return receipt


@router.post("/budgets/release-hold")
async def release_budget_hold(
    body: ReleaseBudgetHoldRequest,
    request: Request,
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Release one held budget submission as a privileged human.

    The ledger has always accepted an actor string; this is the boundary that
    makes that string trustworthy. The actor comes from the authenticated
    principal (not the body), the action is audited, and the optional expected
    amounts prevent an operator from releasing a hold different from the one
    their reconciliation view showed.
    """
    ctx.require_admin()
    payload = body.model_dump(mode="json")
    key = idem_key(request)
    if key is None or len(key) > 128:
        raise ValidationError("Idempotency-Key of 1-128 characters is required")
    # Serialize same-key retries until release, audit and replay receipt all
    # commit. A lost HTTP response is then replayable without another release.
    await ctx.session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": f"budget_release:{ctx.organization_id}:{key}"},
    )
    replayed = await check_idempotency(
        ctx, key=key, operation=f"budget_release:{ctx.organization_id}", payload=payload
    )
    if replayed is not None:
        return {**replayed["response"], "idempotent_replay": True}

    ledger = BudgetAdmissionLedger(
        session=ctx.session,
        organization_id=ctx.organization_id,
        task_id=body.task_id,
        actor_id=str(ctx.actor.id) if ctx.actor.id else None,
    )
    hold = await ledger.lookup_hold(body.submission_id)
    if hold is None:
        raise PreconditionError(
            "no open hold exists for this submission",
            resource_type="budget_hold",
            resource_id=body.submission_id,
            details={"task_id": body.task_id, "submission_id": body.submission_id},
        )
    if body.expected_tokens is not None and body.expected_tokens != hold.tokens:
        raise PreconditionError(
            "the hold's token amount changed since it was displayed",
            resource_type="budget_hold",
            resource_id=body.submission_id,
            details={"expected_tokens": body.expected_tokens, "actual_tokens": hold.tokens},
        )
    if body.expected_cost_usd is not None and Money(body.expected_cost_usd) != hold.cost_usd:
        raise PreconditionError(
            "the hold's cost changed since it was displayed",
            resource_type="budget_hold",
            resource_id=body.submission_id,
            details={
                "expected_cost_usd": str(body.expected_cost_usd),
                "actual_cost_usd": str(hold.cost_usd),
            },
        )

    released = await ledger.release(
        admission=Admission(
            submission_id=hold.submission_id,
            reservation=Reservation(
                tokens=hold.tokens,
                cost_usd=hold.cost_usd,
                input_upper_bound=hold.tokens,
                output_upper_bound=0,
                basis=f"operator reconciliation of {hold.model_used or 'unknown model'}",
            ),
        ),
        actor=str(ctx.actor.id) if ctx.actor.id else ctx.actor.kind.value,
        reason=body.reason,
        transaction_session=ctx.session,
    )
    response = {
        "submission_id": hold.submission_id,
        "task_id": body.task_id,
        "released": released,
        "tokens": hold.tokens,
        "cost_usd": str(hold.cost_usd),
        "actor": str(ctx.actor.id) if ctx.actor.id else ctx.actor.kind.value,
        "reason": body.reason,
    }
    await AuditService(ctx.session, ctx.organization_id).record(
        actor=ctx.actor,
        action="budget.hold.release",
        resource_type="budget_hold",
        resource_id=hold.submission_id,
        task_id=body.task_id,
        context={
            "released": released,
            "tokens": hold.tokens,
            "cost_usd": str(hold.cost_usd),
            "reason": body.reason,
        },
    )
    await store_idempotency(
        ctx,
        key=key,
        operation=f"budget_release:{ctx.organization_id}",
        payload=payload,
        resource_id=hold.submission_id,
        response=response,
    )
    return response


@router.post("/tools/invoke")
async def invoke_tool(
    body: InvokeToolRequest, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Invoke a tool through the same gateway an agent uses.

    A human caller gets no privilege an agent does not have, and the default is
    simulation: a side-effecting tool has to be asked for explicitly.
    """
    from ai_orchestrator.domain.policy import RuleBasedPolicyEngine, default_policy_set
    from ai_orchestrator.tools.builtin import build_default_tools
    from ai_orchestrator.tools.gateway import ToolGateway

    gateway = ToolGateway(
        build_default_tools(),
        policy_engine=RuleBasedPolicyEngine(default_policy_set().rules),
    )
    try:
        run_mode = RunMode(body.run_mode)
    except ValueError as exc:
        msg = f"run_mode must be 'live' or 'simulation', got {body.run_mode!r}"
        raise ValidationError(msg, details={"field": "run_mode"}) from exc

    invocation = await gateway.invoke(
        actor=ctx.actor,
        tool_name=body.tool_name,
        arguments=body.arguments,
        organization_id=ctx.organization_id,
        task_id=body.task_id,
        execution_id=str(ExecutionId.create()),
        autonomy_level=AutonomyLevel(
            (ctx.actor.is_privileged_human and "l4_bounded_autonomous") or "l3_human_approval"
        ),
        run_mode=run_mode,
    )
    bump("tool_invocations_total")
    if not invocation.gate.allowed:
        bump("tool_denials_total")
    return {
        "tool_name": invocation.tool_name,
        "allowed": invocation.gate.allowed,
        "gate": invocation.gate.to_dict(),
        "result": invocation.result.to_dict() if invocation.result else None,
        "duration_ms": invocation.duration_ms,
        "arguments_hash": invocation.arguments_hash,
    }


@router.post("/memory")
async def write_memory(
    body: WriteMemoryRequest, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Write a memory item. Chunked and embedded on the way in."""
    from ai_orchestrator.domain.enums import MemoryTier

    try:
        tier = MemoryTier(body.tier)
    except ValueError as exc:
        msg = f"unknown memory tier: {body.tier}"
        raise ValidationError(msg, details={"tier": body.tier}) from exc

    require_body_tenant(body.model_dump(), ctx)
    service = MemoryService(ctx.session, ctx.organization_id, embedder=HashEmbedder())
    result = await service.write(
        content=body.content,
        tier=tier,
        kind=body.kind,
        title=body.title,
        classification=DataClassification(body.classification),
        source_type=body.source_type,
        source_ref=body.source_ref,
        confidence=body.confidence,
        created_by=str(ctx.actor.id),
    )
    bump("memory_writes_total")
    return {
        "item_id": result.item_id,
        "chunk_count": result.chunk_count,
        "embedded": result.embedded,
    }


@router.post("/memory/search")
async def search_memory(
    body: SearchMemoryRequest, ctx: ApiContext = Depends(get_context)
) -> dict[str, Any]:
    """Semantic search, scoped.

    The scope is the caller's organization and nothing wider. An operator cannot
    widen it, and a memory with no owner is organisation-wide by design — which
    is why this endpoint returns provenance alongside the text: a fact and an
    agent's own summary must be distinguishable to the reader.
    """
    from ai_orchestrator.domain.contracts import MemoryScope

    require_body_tenant(body.model_dump(), ctx)
    scope = MemoryScope(
        organization_id=OrganizationId(ctx.organization_id),
        max_classification=DataClassification(body.max_classification),
        max_results=body.max_results,
    )
    service = MemoryService(ctx.session, ctx.organization_id, embedder=HashEmbedder())
    results = await service.search(body.query, scope)
    return {
        "query": body.query,
        "results": [
            {
                "item_id": r.item_id,
                "content": r.content,
                "score": round(r.score, 4),
                "tier": r.tier.value,
                "classification": r.classification.value,
                **r.to_citation(),
            }
            for r in results
        ],
        "count": len(results),
    }


@router.get("/memory/stats")
async def memory_stats(ctx: ApiContext = Depends(get_context)) -> dict[str, Any]:
    service = MemoryService(ctx.session, ctx.organization_id, embedder=HashEmbedder())
    return {"by_tier": await service.stats()}


__all__ = ["router"]
