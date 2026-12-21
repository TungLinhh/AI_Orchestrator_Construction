"""Run one bounded RFQ acceptance through the real UI and check its content.

This is an operator tool, not a test that runs in CI. It makes real provider
calls. Start a dedicated server with the acceptance opt-in, a real model and an
explicit campaign/cap plan, then run this script once:

    AO_PROCUREMENT_RFQ_ACCEPTANCE_ENABLED=true \
    AO_PROCUREMENT_RFQ_CAMPAIGN_ID=rfq-acceptance-2026-10-20 \
    AO_PROCUREMENT_RFQ_CAMPAIGN_PHYSICAL_CALL_CAP=3 \
    AO_MODEL_PROVIDER_DEFAULT=openrouter \
    uv run -m uvicorn ai_orchestrator.main:app --port 8100 ...

The script creates exactly one task through the browser, never retries, and
records what the ledger and the provider reported. It fails if the server is on
the fake provider, if the profile has no configured real candidate, if the
campaign/cap plan is missing or larger than the operator authorised, if the task
is not complete, if any source fact drifts, if a supplier cell is filled, if the
two approval gates are inverted, or if the download disagrees with the page.

A reserve row is a budget hold written *before* a POST; it is not proof a POST
happened. The verdict therefore separates:

  * reserve      — an admission, not a network event;
  * attempted POST — unknown from the ledger alone;
  * response     — a model_usage row exists;
  * verified usage — that row's accounting status is verified.

A completed task with zero verified usage rows is a failure, not a pass.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ai_orchestrator.application.scenarios import by_key
from ai_orchestrator.domain.rfq_source import rfq_content_problems

CHROMIUM = Path("/home/vutun/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome")

#: Names that mean "no network happened". A live verdict may never be built on
#: one, however complete the artifact looks.
SCRIPTED_PROVIDERS = frozenset({"fake", "scripted", "deterministic", "local"})

#: Which secret proves a profile candidate can actually be reached. Names only;
#: the endpoint never returns a value.
PROVIDER_SECRETS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


def provider_is_scripted(provider: Any) -> bool:
    return isinstance(provider, str) and provider.strip().lower() in SCRIPTED_PROVIDERS


def provider_preflight_problems(
    *,
    provider: str | None,
    profile_name: str | None,
    profiles_payload: Mapping[str, Any] | None,
    secrets_status: Mapping[str, Any] | None,
) -> list[str]:
    """Refuse a fake server or an unusable profile before a task is created.

    The server's actual provider is the authority, not the profile catalogue:
    the catalogue always lists real candidates even when the process is running
    the scripted provider. A profile is "available" only when it exists and at
    least one non-scripted candidate has a configured credential.
    """
    problems: list[str] = []
    if not provider:
        problems.append("could not read the server's model provider before creating a task")
    elif provider_is_scripted(provider):
        problems.append(
            f"server provider {provider!r} is scripted/fake; a live acceptance PASS is "
            "impossible on it"
        )
    if not profile_name:
        problems.append("the owner agent has no model_profile")
        return problems

    items = (profiles_payload or {}).get("items") or []
    profiles = {str(item.get("name")): item for item in items if isinstance(item, Mapping)}
    profile = profiles.get(profile_name)
    if profile is None:
        problems.append(f"model profile {profile_name!r} is not available on this server")
        return problems

    candidates = [c for c in (profile.get("providers") or []) if isinstance(c, Mapping)]
    real = [c for c in candidates if not provider_is_scripted(c.get("provider"))]
    if not real:
        problems.append(
            f"model profile {profile_name!r} has no non-scripted candidate; it cannot "
            "produce a live verdict"
        )
        return problems

    configured = secrets_status or {}
    usable = []
    for candidate in real:
        secret = PROVIDER_SECRETS.get(str(candidate.get("provider", "")).lower())
        if secret is None or configured.get(secret) == "configured":
            usable.append(candidate)
    if not usable:
        names = ", ".join(sorted({str(c.get("provider")) for c in real}))
        problems.append(
            f"model profile {profile_name!r} has no candidate with a configured "
            f"credential (candidates: {names})"
        )
    return problems


def cap_plan_problems(
    *,
    authorization: Mapping[str, Any] | None,
    authorized_campaign: str | None,
    authorized_max_calls: int | None,
    task_input: Mapping[str, Any] | None = None,
) -> list[str]:
    """Require an explicit campaign/cap plan and verify the backend carries it.

    The server's live settings are the authority. An operator argument may name
    the campaign, but the backend cap must not exceed the authorisation. When a
    task exists, its durable input must match the same plan; otherwise a stale
    revision could carry an older or larger cap.
    """
    problems: list[str] = []
    auth = authorization or {}
    server_campaign = auth.get("campaign_id")
    server_campaign = str(server_campaign).strip() if server_campaign else None
    campaign_cap = auth.get("campaign_physical_call_cap")
    server_cap = auth.get("physical_call_cap")

    if authorized_campaign:
        if server_campaign and server_campaign != authorized_campaign:
            problems.append(
                f"operator campaign {authorized_campaign!r} does not match the server "
                f"campaign {server_campaign!r}"
            )
        campaign_id = authorized_campaign
    else:
        campaign_id = server_campaign
    if not campaign_id:
        problems.append(
            "no authorised campaign is configured; set a campaign id and cap on the "
            "server or pass --campaign explicitly"
        )
    if not isinstance(campaign_cap, int) or campaign_cap < 1:
        problems.append(
            "the server has no positive campaign physical-call cap; an acceptance run "
            "needs an explicit campaign envelope"
        )

    if authorized_max_calls is None:
        task_cap = server_cap
    else:
        if authorized_max_calls < 1:
            problems.append("--max-physical-calls must be at least 1")
        task_cap = authorized_max_calls
    if not isinstance(server_cap, int) or server_cap < 1:
        problems.append("the server did not expose a durable per-task physical-call cap")
    elif isinstance(task_cap, int) and server_cap > task_cap:
        problems.append(
            f"server per-task cap {server_cap} exceeds the operator authorisation {task_cap}"
        )

    if task_input is not None:
        input_cap = task_input.get("physical_call_cap")
        input_campaign = task_input.get("physical_call_campaign")
        input_campaign_cap = task_input.get("physical_campaign_call_cap")
        if input_cap != server_cap:
            problems.append(f"task cap {input_cap!r} does not match the server cap {server_cap!r}")
        if not input_campaign:
            problems.append("the task carries no campaign id")
        elif campaign_id and input_campaign != campaign_id:
            problems.append(f"task campaign {input_campaign!r} does not match {campaign_id!r}")
        if input_campaign_cap != campaign_cap:
            problems.append(
                f"task campaign cap {input_campaign_cap!r} does not match the server "
                f"campaign cap {campaign_cap!r}"
            )
    return problems


def summarize_usage(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Turn `/model/usage` into the fields a verdict is allowed to read."""
    payload = payload or {}
    items = [item for item in (payload.get("items") or []) if isinstance(item, Mapping)]
    summary = payload.get("summary") or {}
    verified = summary.get("verified") or {}
    return {
        "rows": len(items),
        "verified_calls": int(verified.get("calls") or 0),
        "unknown_calls": int(summary.get("unknown_calls") or 0),
        "quarantined_calls": int(summary.get("quarantined_calls") or 0),
        "providers": sorted({str(item.get("provider")) for item in items if item.get("provider")}),
        "routing_reasons": sorted(
            {str(item.get("routing_reason")) for item in items if item.get("routing_reason")}
        ),
        "accounting_statuses": sorted(
            {str(item.get("accounting_status") or "unknown") for item in items}
        ),
    }


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def acceptance_verdict(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Decide whether the evidence supports a live PASS.

    Pure on purpose: the operator script and the offline tests call the same
    function, so a fake provider, zero calls, a missing usage row, a timeout or
    an unresolved reserve cannot be argued into a pass by the surrounding code.
    """
    problems: list[str] = []
    warnings: list[str] = []

    preflight = evidence.get("provider_preflight") or {}
    problems.extend(str(p) for p in (preflight.get("problems") or []))

    provider = evidence.get("provider")
    if provider_is_scripted(provider):
        problems.append(
            f"server provider {provider!r} is scripted/fake; this cannot be a live PASS"
        )

    exception = evidence.get("exception")
    if exception:
        problems.append(f"harness exception: {exception}")

    if evidence.get("timed_out"):
        problems.append("the task did not reach a terminal status within the timeout")
    if evidence.get("canceled_by_harness"):
        warnings.append("the harness canceled the task after the timeout")

    status = evidence.get("final_status") or evidence.get("task_status")
    if status != "completed":
        problems.append(f"RFQ did not complete: {status!r}")

    if evidence.get("page_errors"):
        problems.append("the browser reported an unhandled error")
    content_problems = evidence.get("content_problems") or []
    problems.extend(str(p) for p in content_problems)

    usage = evidence.get("usage") or {}
    admission = evidence.get("admission") or {}
    if not admission:
        problems.append("no admission receipt was collected; reserve/commit/usage is unresolved")
    else:
        summary = admission.get("summary") or {}
        unresolved = int(summary.get("unresolved_reserves") or 0)
        retained_open = int(summary.get("retained_open_reserves") or 0)
        commits_without_usage = int(summary.get("commits_without_usage") or 0)
        if unresolved > 0:
            problems.append(
                f"{unresolved} reservation(s) are still open; a reserve is not proof a "
                "POST happened and must be reconciled before a PASS"
            )
        if retained_open > 0:
            problems.append(
                f"{retained_open} retained reservation(s) have no verified usage; unknown "
                "usage cannot be counted as a live call"
            )
        if commits_without_usage > 0:
            problems.append(
                f"{commits_without_usage} committed submission(s) have no model_usage row; "
                "the response is missing"
            )
        if int(summary.get("resolved_reserves") or 0) <= 0:
            problems.append("no admitted submission was resolved by a commit or release")
        releases = int(summary.get("release_count") or 0)
        if releases > 0:
            warnings.append(
                f"{releases} reservation(s) were released without verified usage; "
                "the ledger cannot prove whether a POST happened for them"
            )
        if int(summary.get("usage_without_reserve") or 0) > 0:
            problems.append(
                f"{summary['usage_without_reserve']} verified usage row(s) have no "
                "admission reserve; the call was not accounted for"
            )
        if any(provider_is_scripted(p) for p in (summary.get("providers") or [])):
            problems.append("at least one usage row came from a scripted/fake provider")

        task_cap = (evidence.get("task_limits") or {}).get("physical_call_cap")
        reserved = int(summary.get("reserve_count") or 0)
        if isinstance(task_cap, int) and reserved > task_cap:
            problems.append(
                f"{reserved} admitted submissions exceeded the durable task cap {task_cap}"
            )
        campaign_ceiling = (admission.get("task_limits") or {}).get("campaign_ceiling")
        if isinstance(campaign_ceiling, int) and reserved > campaign_ceiling:
            problems.append(
                f"{reserved} admitted submissions exceeded the durable campaign ceiling "
                f"{campaign_ceiling}"
            )
        authorised = evidence.get("authorized_max_physical_calls")
        if isinstance(authorised, int) and reserved > authorised:
            problems.append(
                f"{reserved} admitted submissions exceeded the operator authorisation {authorised}"
            )

    if int(usage.get("verified_calls") or 0) <= 0:
        problems.append(
            "no verified provider usage rows; zero POST/usage is a failure, not a live PASS"
        )
    if int(usage.get("unknown_calls") or 0) > 0:
        problems.append(
            f"{usage['unknown_calls']} model call(s) have unknown accounting; a live PASS "
            "requires verified usage"
        )
    if int(usage.get("quarantined_calls") or 0) > 0:
        problems.append(
            f"{usage['quarantined_calls']} model call(s) have quarantined usage; the "
            "provider response was not trusted"
        )

    fallbacks = [
        reason
        for reason in (usage.get("routing_reasons") or [])
        if str(reason) not in {"", "primary"}
    ]
    if fallbacks:
        warnings.append(
            "fallback/retry routing engaged: " + ", ".join(sorted(set(map(str, fallbacks))))
        )
    scripted_usage_providers = [
        p for p in (usage.get("providers") or []) if provider_is_scripted(p)
    ]
    if scripted_usage_providers:
        problems.append(
            "usage includes a scripted provider: " + ", ".join(scripted_usage_providers)
        )

    return {
        "passed": not problems,
        "problems": _dedupe(problems),
        "warnings": _dedupe(warnings),
    }


def apply_verdict(receipt: dict[str, Any]) -> dict[str, Any]:
    verdict = acceptance_verdict(receipt)
    receipt["verdict"] = verdict
    receipt["passed"] = verdict["passed"]
    return verdict


def write_receipt(out: Path, receipt: Mapping[str, Any]) -> None:
    """Write the receipt on every path, including a failure before login."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )


def _ui_expectations(snapshot: Mapping[str, Any]) -> dict[str, str]:
    """Expected UI/download fragments from the task's own snapshot.

    Never from the catalogue literal: the server may have applied a revision,
    and checking the stale catalogue would pass a run that displayed old facts.
    """
    facts = snapshot.get("facts") or {}
    dates = facts.get("dates") or {}
    delivery = facts.get("delivery") or {}
    return {
        "item": str(facts.get("item") or ""),
        "validity": str(dates.get("validity_minimum") or ""),
        "delivery_deadline": str(delivery.get("deadline") or ""),
        "rfq_code": str(facts.get("rfq_code") or ""),
    }


async def _api_get(page: Any, path: str) -> Any:
    return await page.evaluate("async path => await apiGet(path)", path)


async def main(args: argparse.Namespace) -> int:
    scenario = by_key("procurement-rfq-draft")
    assert scenario is not None
    args.out.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "scenario": scenario.key,
        "synthetic": True,
        "campaign": args.campaign,
        "authorized_by": args.authorized_by,
        "authorized_max_physical_calls": args.max_physical_calls,
        "provider": None,
        "provider_preflight": {"problems": []},
        "server_authorization": None,
        "owner_agent": None,
        "states": [],
        "timed_out": False,
        "canceled_by_harness": False,
        "page_errors": [],
        "content_problems": [],
        "admission": None,
        "usage": None,
        "passed": False,
    }
    page_errors: list[str] = []

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path=str(CHROMIUM), args=["--no-sandbox"]
            )
            page = await browser.new_page(viewport={"width": 1440, "height": 1200})
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            try:
                credentials = json.loads(args.credentials.read_text())
                base = args.base + "/api/v1/ui?org=" + args.org
                await page.goto(base + "#/give", wait_until="domcontentloaded")
                await page.locator("#loginEmail").fill(credentials["email"])
                await page.locator("#loginPassword").fill(credentials["password"])
                await page.locator("#loginSubmit").click()
                await page.locator("#loginDialog").wait_for(state="hidden")
                await page.locator("#newTaskBtn").click()

                options = await page.locator("#scenario option").evaluate_all(
                    "items => items.map(item => item.value)"
                )
                if scenario.key not in options:
                    raise AssertionError(
                        "RFQ is not in the catalogue. Start the server with "
                        "AO_PROCUREMENT_RFQ_ACCEPTANCE_ENABLED=true; do not expose it publicly."
                    )
                await page.locator("#scenario").select_option(scenario.key)
                goal = await page.locator("#goal").input_value()
                if goal != scenario.goal:
                    raise AssertionError("The UI brief no longer matches the source snapshot")
                owner = await page.locator("#agent").input_value()
                if (
                    not owner
                    or "Procurement Agent"
                    not in await page.locator("#agent option:checked").inner_text()
                ):
                    raise AssertionError("The RFQ must be owned by Procurement Agent")
                if await page.locator("#taskType").input_value() != "analysis":
                    raise AssertionError("The RFQ task type changed")
                receipt["actor"] = await page.evaluate(
                    "async () => (await apiGet('/console/context')).actor_id"
                )

                # ---- preflight: nothing below may create a task or call a model --
                provider = await page.evaluate("() => PROVIDER")
                receipt["provider"] = provider
                authorization_payload = await _api_get(page, "/model/admission-receipt")
                authorization = authorization_payload.get("authorization") or {}
                receipt["server_authorization"] = authorization
                agent = await _api_get(page, "/agents/" + str(owner))
                receipt["owner_agent"] = {
                    "id": owner,
                    "name": agent.get("name"),
                    "model_profile": agent.get("model_profile"),
                }
                profiles_payload = await _api_get(page, "/model-profiles")
                secrets_status = await page.evaluate(
                    "async () => await (await fetch('/system/secrets')).json()"
                )
                profile_problems = provider_preflight_problems(
                    provider=provider,
                    profile_name=agent.get("model_profile"),
                    profiles_payload=profiles_payload,
                    secrets_status=secrets_status,
                )
                plan_problems = cap_plan_problems(
                    authorization=authorization,
                    authorized_campaign=args.campaign,
                    authorized_max_calls=args.max_physical_calls,
                )
                if not (args.authorized_by or "").strip():
                    plan_problems.append(
                        "--authorized-by is required: a live run must name the person "
                        "who granted this bounded campaign"
                    )
                receipt["provider_preflight"] = {
                    "profile": agent.get("model_profile"),
                    "problems": profile_problems,
                }
                receipt["cap_plan_preflight"] = {"problems": plan_problems}
                if profile_problems or plan_problems:
                    raise AssertionError(
                        "Preflight refused before task creation: "
                        + "; ".join(profile_problems + plan_problems)
                    )

                await page.screenshot(path=str(args.out / "assignment.png"), full_page=True)

                async with page.expect_response(
                    lambda response: (
                        response.url.endswith("/api/v1/tasks") and response.request.method == "POST"
                    )
                ) as wait:
                    await page.locator("#runBtn").click()
                response = await wait.value
                if response.status != 201:
                    raise AssertionError("Task creation failed: " + (await response.text()))
                task = await response.json()
                task_id = task["id"]
                receipt["task_id"] = task_id
                receipt["task_url"] = f"{base}#/give/{task_id}"

                # The task's own confirmed snapshot is the authority for every check
                # below. The catalogue literal is only what the picker offered.
                snapshot = (task.get("input") or {}).get("source_facts")
                if not isinstance(snapshot, Mapping):
                    raise AssertionError(
                        "The server did not attach a confirmed source snapshot to the task"
                    )
                receipt["snapshot_sha256"] = snapshot.get("sha256")
                task_input = task.get("input") or {}
                receipt["task_limits"] = {
                    "physical_call_cap": task_input.get("physical_call_cap"),
                    "physical_call_campaign": task_input.get("physical_call_campaign"),
                    "physical_campaign_call_cap": task_input.get("physical_campaign_call_cap"),
                }
                task_plan_problems = cap_plan_problems(
                    authorization=authorization,
                    authorized_campaign=args.campaign,
                    authorized_max_calls=args.max_physical_calls,
                    task_input=task_input,
                )
                receipt["task_plan_problems"] = task_plan_problems
                if task_plan_problems:
                    raise AssertionError(
                        "The task's durable plan does not match the authorised plan: "
                        + "; ".join(task_plan_problems)
                    )
                # The campaign row is the authority, not the task's copied cap.
                # If an earlier run already established a lower ceiling, refuse
                # before spending a call rather than discovering it at admission.
                existing = await _api_get(page, "/model/admission-receipt?task_id=" + task_id)
                existing_ceiling = (existing.get("task_limits") or {}).get("campaign_ceiling")
                receipt["existing_campaign_ceiling"] = existing_ceiling
                authorised_campaign_cap = authorization.get("campaign_physical_call_cap")
                if (
                    isinstance(existing_ceiling, int)
                    and isinstance(authorised_campaign_cap, int)
                    and existing_ceiling != authorised_campaign_cap
                ):
                    raise AssertionError(
                        "the durable campaign ceiling "
                        f"{existing_ceiling} does not match the authorised campaign cap "
                        f"{authorised_campaign_cap}; refusing a live run"
                    )
                cap = task_input.get("physical_call_cap")
                receipt["max_physical_calls"] = cap

                deadline = time.monotonic() + args.timeout_s
                terminal = {
                    "completed",
                    "failed",
                    "waiting_for_input",
                    "canceled",
                }
                while time.monotonic() < deadline:
                    task = await _api_get(page, "/tasks/" + task_id)
                    states = receipt["states"]
                    assert isinstance(states, list)
                    if not states or states[-1] != task["status"]:
                        states.append(task["status"])
                    usage = await _api_get(page, "/model/usage?task_id=" + task_id + "&limit=200")
                    admission = await _api_get(page, "/model/admission-receipt?task_id=" + task_id)
                    receipt["usage"] = summarize_usage(usage)
                    receipt["admission"] = admission
                    admitted = int((admission.get("summary") or {}).get("reserve_count") or 0)
                    if isinstance(cap, int) and admitted > cap:
                        raise AssertionError(
                            f"{admitted} admitted submissions exceeded the durable cap {cap}"
                        )
                    if task["status"] in terminal:
                        break
                    await asyncio.sleep(2)
                else:
                    task = await _api_get(page, "/tasks/" + task_id)

                if task["status"] not in terminal:
                    receipt["timed_out"] = True
                    receipt["final_status"] = task["status"]
                    try:
                        await page.evaluate(
                            "async id => await apiPost('/tasks/' + "
                            "encodeURIComponent(id) + '/cancel', {})",
                            task_id,
                        )
                        receipt["canceled_by_harness"] = True
                    except Exception as cancel_exc:  # the timeout is the primary failure
                        receipt["cancel_error"] = str(cancel_exc)[:1000]
                    cancel_deadline = time.monotonic() + 30
                    while time.monotonic() < cancel_deadline:
                        task = await _api_get(page, "/tasks/" + task_id)
                        states = receipt["states"]
                        assert isinstance(states, list)
                        if not states or states[-1] != task["status"]:
                            states.append(task["status"])
                        if task["status"] in terminal:
                            break
                        await asyncio.sleep(1)

                receipt["final_status"] = task["status"]
                receipt["task_status"] = task["status"]
                (args.out / "task.json").write_text(
                    json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                if task["status"] != "completed":
                    raise AssertionError(
                        f"RFQ did not complete: {task['status']} {task.get('last_error') or ''}"
                    )

                usage = await _api_get(page, "/model/usage?task_id=" + task_id + "&limit=200")
                admission = await _api_get(page, "/model/admission-receipt?task_id=" + task_id)
                receipt["usage"] = summarize_usage(usage)
                receipt["admission"] = admission
                itemlist = usage.get("items") or []
                admission_summary = admission.get("summary") or {}
                # A reserve is an admission, not a POST. Keep the two counts
                # separate so a receipt reader cannot mistake a hold for a call.
                receipt["reserved_calls"] = int(admission_summary.get("reserve_count") or 0)
                receipt["usage_rows"] = len(itemlist)
                receipt["usage_summary"] = usage.get("summary")
                receipt["admission_summary"] = admission_summary

                problems = list(rfq_content_problems(task.get("output"), snapshot))
                receipt["content_problems"] = problems
                if problems:
                    raise AssertionError(
                        "RFQ content failed independent checks: " + "; ".join(problems)
                    )

                expected = _ui_expectations(snapshot)
                await page.goto(f"{base}#/give/{task_id}", wait_until="domcontentloaded")
                await page.locator("#taskAnswerDownload").wait_for(state="visible")
                form = page.locator(".rfq-form")
                await form.wait_for(state="visible")
                form_text = await form.inner_text()
                if expected["item"] and expected["item"] not in form_text:
                    raise AssertionError(
                        f"The visible form lost the task's item name {expected['item']!r}"
                    )
                if "Ngày hết hiệu lực báo giá" not in form_text:
                    raise AssertionError("The visible form has no quotation-expiry field")
                if not await page.locator("#taskAnswer").is_visible():
                    raise AssertionError("The answer card exists in the DOM but is not visible")
                await page.screenshot(path=str(args.out / "result.png"), full_page=True)

                async with page.expect_download() as download_wait:
                    await page.locator("#taskAnswerDownload").click()
                download = await download_wait.value
                await download.save_as(args.out / "answer.md")
                answer = (args.out / "answer.md").read_text(encoding="utf-8")
                receipt["answer_sha256"] = hashlib.sha256(answer.encode("utf-8")).hexdigest()
                if expected["item"] and expected["item"] not in answer:
                    raise AssertionError(
                        f"The downloaded form lost the task's item name {expected['item']!r}"
                    )
                if expected["validity"] and expected["validity"] not in answer:
                    raise AssertionError(
                        "The downloaded answer lost the task's validity date "
                        f"{expected['validity']}"
                    )
                if "| Nhà cung cấp |  |" not in answer:
                    raise AssertionError("The downloaded supplier cell is not blank")
                receipt["page_errors"] = page_errors
            finally:
                await browser.close()
    except Exception as exc:
        receipt["exception"] = str(exc)[:4000]
    finally:
        receipt["page_errors"] = page_errors
        apply_verdict(receipt)
        write_receipt(args.out, receipt)

    return 0 if receipt.get("passed") else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base", default="http://127.0.0.1:8100")
    parser.add_argument("--org", default="org_01m4zffad8ejxeje1p8898d65a")
    #: The operator's explicit authorisation. A campaign id must come from here
    #: or from the server's live settings, and the backend cap must fit within
    #: the authorised maximum; the script never widens a server ceiling.
    parser.add_argument("--campaign", default=None)
    parser.add_argument("--authorized-by", default=None)
    parser.add_argument("--max-physical-calls", type=int, default=None)
    parser.add_argument("--timeout-s", type=int, default=1200)
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(parse_args())))
