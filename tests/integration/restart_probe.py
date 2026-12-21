"""Child process for real loopback HTTP crash/restart fault injection.

The parent integration test supplies a localhost endpoint and barrier-file path,
then SIGKILLs this owned child at a proven durable/network boundary. The replay
and verify commands run in fresh OS processes against persisted database state.
No external provider is contacted and no production algorithm is replaced.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sys
from typing import Any

from sqlalchemy import text

from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.domain.budget import ModelPricing, Money
from ai_orchestrator.domain.ids import make_id
from ai_orchestrator.models.gateway import ModelCandidate, ModelRequest
from ai_orchestrator.persistence.session import Database


def _candidate() -> ModelCandidate:
    return ModelCandidate(
        provider="probe",
        model="probe-model",
        max_input_tokens=1_000,
        pricing=ModelPricing(input_per_mtok=Money("0"), output_per_mtok=Money("0")),
    )


def _request() -> ModelRequest:
    return ModelRequest(profile="primary", prompt="restart probe payload")


def _usage_sql() -> str:
    return (
        "INSERT INTO model_usage"
        " (id, organization_id, task_id, model_profile, provider, model_used,"
        " input_tokens, output_tokens, cost_usd, cost_basis, accounting_status, status)"
        " VALUES (:id, :org, :task, 'primary', 'probe', 'probe-model',"
        " 10, 0, 0, 'estimated', 'verified', 'ok')"
    )


async def crash_window(
    org: str, task: str, submission: str, mode: str, endpoint: str, marker: str
) -> None:
    """Pause only after the real operation; parent kills this owned process."""
    from pathlib import Path

    from ai_orchestrator.models.gateway import ModelGateway, ModelProfile
    from ai_orchestrator.models.providers import OpenAICompatibleProvider

    async def barrier(stage: str) -> None:
        await asyncio.to_thread(
            Path(marker).write_text, json.dumps({"stage": stage, "pid": os.getpid()})
        )
        await asyncio.Event().wait()

    class ObservedLedger(BudgetAdmissionLedger):
        async def admit(self, **kwargs):
            kwargs["submission_id"] = submission
            result = await super().admit(**kwargs)
            if mode == "reserve":
                await barrier("durable_admission_before_post")
            return result

        async def settle(self, **kwargs):
            result = await super().settle(**kwargs)
            if mode == "settle-rollback":
                await session.execute(
                    text(_usage_sql()), {"id": make_id("mus"), "org": org, "task": task}
                )
                await barrier("durable_settlement_before_business_commit")
            return result

    db = Database.from_settings()
    try:
        async with db.tenant_session(org) as session:
            ledger = ObservedLedger(session=session, organization_id=org, task_id=task)
            await ledger.ensure_budget(max_tokens=100_000, max_cost_usd=Money("5"))
            provider = OpenAICompatibleProvider(
                "probe", api_key="local-synthetic", base_url=endpoint, timeout_s=120, max_retries=0
            )
            gateway = ModelGateway(
                providers={"probe": provider},
                profiles={
                    "primary": ModelProfile(
                        name="primary",
                        candidates=(_candidate(),),
                        requires_tools=False,
                        requires_structured_output=False,
                        max_retries=0,
                    )
                },
            )
            request = _request()
            request.admission_ledger = ledger
            if mode == "replay":
                try:
                    await gateway.complete(request)
                except Exception as exc:
                    if type(exc).__name__ not in {"SubmissionAlreadyAdmitted", "SubmissionClosed"}:
                        raise
                    print(json.dumps({"replay": type(exc).__name__}))
                    return
                raise AssertionError("Restart replay unexpectedly reached provider")
            await gateway.complete(request)
            raise AssertionError("Crash window did not block")
    finally:
        await db.dispose()


async def verify(org: str, task: str, submission: str) -> dict[str, Any]:
    db = Database.from_settings()
    try:
        async with db.tenant_session(org) as session:
            ledger = BudgetAdmissionLedger(session=session, organization_id=org, task_id=task)
            await ledger.ensure_budget(max_tokens=100_000, max_cost_usd=Money("5"))
            hold = await ledger.lookup_hold(submission)
            snapshot = await ledger.snapshot()
            stale = await ledger.reconcile_stale(dt.timedelta(0))
            ledger_rows = (
                (
                    await session.execute(
                        text(
                            "SELECT entry_type, tokens, cost_usd,"
                            "       execution_id, attributed_execution_id, note"
                            " FROM budget_ledger"
                            " WHERE organization_id = :org AND attributed_task_id = :task"
                            "   AND submission_id = :submission"
                            " ORDER BY created_at, id"
                        ),
                        {"org": org, "task": task, "submission": submission},
                    )
                )
                .mappings()
                .all()
            )
            usage = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM model_usage"
                        " WHERE organization_id = :org AND task_id = :task"
                    ),
                    {"org": org, "task": task},
                )
            ).scalar_one()
            readmit: str
            try:
                await ledger.admit(
                    candidate=_candidate(), request=_request(), submission_id=submission
                )
            except Exception as exc:  # the expected refusal is the evidence
                readmit = type(exc).__name__
            else:
                readmit = "ADMITTED"
        return {
            "hold": None
            if hold is None
            else {
                "submission_id": hold.submission_id,
                "tokens": hold.tokens,
                "cost_usd": str(hold.cost_usd),
                "retained": hold.retained,
                "execution_id": hold.execution_id,
            },
            "snapshot": {
                "reserved_tokens": snapshot.reserved_tokens,
                "spent_tokens": snapshot.spent_tokens,
                "held_count": snapshot.held_count,
                "committed_count": snapshot.committed_count,
                "late_settlement_count": snapshot.late_settlement_count,
                "counter_mismatch": snapshot.counter_mismatch,
            },
            "ledger": [
                {
                    "entry_type": row["entry_type"],
                    "tokens": row["tokens"],
                    "cost_usd": str(row["cost_usd"]),
                    "execution_id": row["execution_id"],
                    "attributed_execution_id": row["attributed_execution_id"],
                    "note": row["note"],
                }
                for row in ledger_rows
            ],
            "model_usage_rows": int(usage),
            "stale_submissions": [item.submission_id for item in stale],
            "readmit": readmit,
        }
    finally:
        await db.dispose()


def main(argv: list[str]) -> int:
    command, org, task, submission = argv[1:5]
    if command != "verify":
        asyncio.run(crash_window(org, task, submission, command, argv[5], argv[6]))
        return 0 if command == "replay" else 1
    result = asyncio.run(verify(org, task, submission))
    print(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
