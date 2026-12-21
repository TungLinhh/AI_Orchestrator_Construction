"""Crash/restart at the three durable-admission windows, in separate processes.

The in-process tests prove the state machine's transitions. This file proves the
same states survive a process death and that a restarted process cannot turn a
receipt back into permission to POST, cannot re-grant spent budget, and cannot
hide a ledger commit whose business transaction rolled back.

The child uses the real HTTP provider against a parent-owned loopback server.
The parent records received POSTs and SIGKILLs the owned child at explicit
barriers. Fresh replay/verify processes inspect committed database state, while
the same server independently proves that replay sends no duplicate request.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text

from ai_orchestrator.api.app import create_app
from ai_orchestrator.application.budget_admission import BudgetAdmissionLedger
from ai_orchestrator.config.settings import reset_settings_cache
from ai_orchestrator.domain.budget import Money
from ai_orchestrator.persistence.repositories.task import TaskRepository
from ai_orchestrator.persistence.sources import SourceArtifact

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "tests" / "integration" / "restart_probe.py"


def _run(command: str, org: str, task: str, submission: str, *extra: str) -> dict:
    process = subprocess.run(
        [sys.executable, str(PROBE), command, org, task, submission, *extra],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert process.returncode == 0, (
        f"restart probe {command} failed\nstdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    )
    return json.loads(process.stdout.strip().splitlines()[-1])


def _crash(command: str, org: str, task: str, submission: str, tmp_path: Path) -> dict:
    """Observe real loopback HTTP independently, then SIGKILL our own child."""
    received = threading.Event()
    release_response = threading.Event()
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append({"path": self.path, "body": json.loads(body)})
            received.set()
            if command == "post-no-settle":
                release_response.wait(90)
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "synthetic"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10},
                }
            ).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except BrokenPipeError, ConnectionResetError:
                pass  # Expected when parent killed the client before response.

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f"http://127.0.0.1:{server.server_port}/v1"
    marker = tmp_path / f"{command}.barrier.json"
    with (
        (tmp_path / f"{command}.stdout").open("w+") as stdout,
        (tmp_path / f"{command}.stderr").open("w+") as stderr,
    ):
        child = subprocess.Popen(
            [sys.executable, str(PROBE), command, org, task, submission, endpoint, str(marker)],
            cwd=ROOT,
            stdout=stdout,
            stderr=stderr,
        )
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                reached = received.is_set() if command == "post-no-settle" else marker.exists()
                if reached or child.poll() is not None:
                    break
                time.sleep(0.02)
            stdout.flush()
            stderr.flush()
            reached = received.is_set() if command == "post-no-settle" else marker.exists()
            stderr.seek(0)
            assert reached and child.poll() is None, stderr.read()
            barrier = None if not marker.exists() else json.loads(marker.read_text())
            if barrier is not None:
                assert barrier["pid"] == child.pid
            child.send_signal(signal.SIGKILL)
            assert child.wait(timeout=10) == -signal.SIGKILL
            replay = _run("replay", org, task, submission, endpoint, str(marker))
            expected_rejection = (
                "SubmissionClosed" if command == "settle-rollback" else "SubmissionAlreadyAdmitted"
            )
            assert replay["replay"] == expected_rejection
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            release_response.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    expected = 0 if command == "reserve" else 1
    assert len(requests) == expected
    for request in requests:
        assert request["path"] == "/v1/chat/completions"
        assert request["body"]["model"] == "probe-model"
    receipt = {
        "child_pid": child.pid,
        "signal": "SIGKILL",
        "physical_posts": requests,
        "barrier": barrier,
        "restart_gateway_replay": replay,
        "endpoint": endpoint,
    }
    (tmp_path / f"{command}.receipt.json").write_text(json.dumps(receipt, indent=2))
    return receipt


async def _create_task(db, org: str, title: str) -> str:
    async with db.tenant_session(org) as session:
        repository = TaskRepository(session, org)
        task = await repository.create(
            title=title,
            goal=f"{title}: prove the hold survives a process boundary.",
            budget_limit_tokens=100_000,
        )
        ledger = BudgetAdmissionLedger(session=session, organization_id=org, task_id=task.id)
        await ledger.ensure_budget(max_tokens=100_000, max_cost_usd=Money("5"))
        return task.id


@pytest_asyncio.fixture
async def api_client(tenant, monkeypatch):
    monkeypatch.setenv("AO_API_AUTH_DISABLED", "true")
    reset_settings_cache()
    app = create_app()
    app.state.db = tenant.db
    headers = {"x-organization-id": tenant.organization_id}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://restart.test",
        headers=headers,
    ) as client:
        yield client
    reset_settings_cache()


async def test_crash_after_reserve_before_post_leaves_an_auditable_hold(
    tenant, db, api_client, tmp_path
) -> None:
    task = await _create_task(db, tenant.organization_id, "Crash before POST")
    submission = "restart_before_post"
    crashed = _crash("reserve", tenant.organization_id, task, submission, tmp_path)
    verified = _run("verify", tenant.organization_id, task, submission)

    assert verified["hold"]["submission_id"] == submission
    assert crashed["physical_posts"] == []
    assert verified["hold"]["tokens"] > 0
    assert verified["snapshot"]["reserved_tokens"] == verified["hold"]["tokens"]
    assert verified["snapshot"]["held_count"] == 1
    assert verified["snapshot"]["counter_mismatch"] is False
    assert verified["readmit"] == "SubmissionAlreadyAdmitted"
    assert verified["model_usage_rows"] == 0
    assert submission in verified["stale_submissions"]
    assert [row["entry_type"] for row in verified["ledger"]] == ["reserve"]

    summary = (await api_client.get(f"/api/v1/model/usage?task_id={task}")).json()["summary"]
    assert summary["pending"]["holds"] == 1
    assert summary["pending"]["tokens"] == verified["hold"]["tokens"]
    assert summary["invariant"]["ok"] is True
    assert summary["completeness"] == "partial"


async def test_crash_after_post_before_settlement_keeps_the_hold_and_a_send_receipt(
    tenant, db, tmp_path
) -> None:
    task = await _create_task(db, tenant.organization_id, "Crash after POST")
    submission = "restart_after_post"
    sent = _crash("post-no-settle", tenant.organization_id, task, submission, tmp_path)
    verified = _run("verify", tenant.organization_id, task, submission)

    assert len(sent["physical_posts"]) == 1
    assert verified["hold"] is not None
    assert verified["snapshot"]["held_count"] == 1
    assert verified["readmit"] == "SubmissionAlreadyAdmitted"
    assert verified["model_usage_rows"] == 0
    assert submission in verified["stale_submissions"]
    assert [row["entry_type"] for row in verified["ledger"]] == ["reserve"]


async def test_crash_after_settlement_before_business_commit_is_not_re_granted(
    tenant, db, api_client, tmp_path
) -> None:
    task = await _create_task(db, tenant.organization_id, "Crash after settlement")
    submission = "restart_after_settlement"
    settled = _crash("settle-rollback", tenant.organization_id, task, submission, tmp_path)
    verified = _run("verify", tenant.organization_id, task, submission)

    assert settled["barrier"]["stage"] == "durable_settlement_before_business_commit"
    assert verified["snapshot"]["spent_tokens"] == 10
    assert verified["snapshot"]["reserved_tokens"] == 0
    assert verified["snapshot"]["held_count"] == 0
    assert verified["snapshot"]["committed_count"] == 1
    assert verified["snapshot"]["counter_mismatch"] is False
    assert verified["readmit"] == "SubmissionClosed"
    # The business transaction rolled back, so the usage row is absent while the
    # ledger's committed cost remains: an orphan that must be visible.
    assert verified["model_usage_rows"] == 0
    assert [row["entry_type"] for row in verified["ledger"]] == ["reserve", "commit"]
    assert verified["stale_submissions"] == []

    summary = (await api_client.get(f"/api/v1/model/usage?task_id={task}")).json()["summary"]
    assert summary["orphan_commits"] == 1
    assert summary["completeness"] == "partial"

    async with db.tenant_session(tenant.organization_id) as session:
        budget = (
            await session.execute(
                text(
                    "SELECT spent_tokens, reserved_tokens FROM budgets"
                    " WHERE organization_id = :org AND scope_id = :task"
                ),
                {"org": tenant.organization_id, "task": task},
            )
        ).one()
        artifacts = list(
            (
                await session.execute(
                    select(SourceArtifact).where(
                        SourceArtifact.organization_id == tenant.organization_id,
                        SourceArtifact.task_id == task,
                    )
                )
            ).scalars()
        )
    # Restart did not reset spend, and no business artifact was published.
    assert budget.spent_tokens == 10
    assert budget.reserved_tokens == 0
    assert artifacts == []
