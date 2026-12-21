"""Exercise served recovery forms with explicit synthetic API fixtures.

No database writes or inference. This proves the real UI renders, retains drafts,
submits the expected contract and refreshes after correction/supplement. It does
not prove controller execution; integration/live acceptance must cover that.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
from urllib.parse import urlparse

from playwright.async_api import async_playwright

ROOT = "tsk_browser_recovery_fixture"


def report():
    line = {"material_id": "PIPE", "supplier_id": "VENDOR", "quantity": 2, "unit_price": 50}
    return {
        "id": ROOT,
        "kind": "procurement",
        "title": "Synthetic recovery UI fixture",
        "status": "blocked",
        "mode": "live",
        "synthetic": True,
        "completed": 2,
        "total": 4,
        "sources": [],
        "control": {},
        "evidence": {"real_model_calls": 0, "fake_model_calls": 0, "events": 0, "audits": 0},
        "stages": [
            {
                "key": "po",
                "id": "po",
                "title": "PO",
                "status": "completed",
                "output": {"lines": [line]},
            },
            {
                "key": "delivery",
                "id": "delivery",
                "title": "Delivery",
                "status": "completed",
                "output": {"grn": [{**line}], "invoice": [{**line, "unit_price": 70}]},
            },
            {
                "key": "three_way_match",
                "id": "match",
                "title": "Match",
                "status": "waiting_for_input",
                "output": {},
            },
            {"key": "close", "id": "close", "title": "Close", "status": "assigned", "output": {}},
        ],
        "correction": {
            "stage_key": "delivery",
            "version": "a" * 64,
            "match": {
                "invoice_hash": "original",
                "conclusion": "not_matched",
                "reason": "Invoice price differs",
                "discrepancies": [
                    {
                        "material_id": "PIPE",
                        "field": "unit_price",
                        "document": "invoice",
                        "expected": 50,
                        "actual": 70,
                    }
                ],
            },
        },
    }


async def run(args):
    errors, requests = [], []
    state = report()
    async with async_playwright() as pw:
        launch = {"args": ["--no-sandbox"]}
        if args.chromium:
            launch["executable_path"] = args.chromium
        browser = await pw.chromium.launch(**launch)
        page = await browser.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def fixture(route):
            path = urlparse(route.request.url).path
            if path.endswith("/console/context"):
                return await route.fulfill(json={"can_administer": True, "can_approve": True})
            if path.endswith("/workflows/" + ROOT):
                return await route.fulfill(json=state)
            if path.endswith(("/corrections", "/supplements")):
                requests.append({"path": path, "body": route.request.post_data_json})
                pending = state.get("correction") or state.get("requested_input")
                if requests[-1]["body"].get("expected_version") != pending["version"]:
                    return await route.fulfill(
                        status=409, json={"error": {"message": "Stale recovery form; refresh"}}
                    )
                state.pop("correction", None)
                state.pop("requested_input", None)
                state["status"] = "completed"
                for stage in state["stages"]:
                    stage["status"] = "completed"
                return await route.fulfill(json={"id": ROOT, "recorded": True})
            await route.continue_()

        await page.route("**/api/v1/**", fixture)
        url = f"{args.base}/api/v1/ui?org={args.org}#/processes/workflows/{ROOT}"
        try:
            await page.goto(url, wait_until="domcontentloaded")
            correction = page.locator("#workflow-correction")
            await correction.wait_for(state="visible")
            assert await page.locator("#workflow-run").is_disabled()
            assert await correction.locator('[name="invoice_price_0"]').input_value() == "70"
            await correction.locator('[name="invoice_price_0"]').fill("50")
            await correction.locator('[name="reason"]').fill("Corrected from verified invoice")
            await page.locator("#workflow-refresh").click()
            await page.wait_for_timeout(250)
            assert (
                await page.locator('#workflow-correction [name="invoice_price_0"]').input_value()
                == "50"
            )
            # Another operator changed the evidence while this tab was open.
            state["correction"]["version"] = "c" * 64
            await page.locator('#workflow-correction button[type="submit"]').click()
            await page.locator("#workflow-correction .form-result.error").wait_for()
            assert requests[-1]["body"]["expected_version"] == "a" * 64
            await page.locator("#workflow-refresh").click()
            await page.wait_for_function(
                "document.querySelector('#workflow-correction').dataset.draftScope === "
                "'correction:' + 'c'.repeat(64)"
            )
            # A draft tied to the old evidence version must not overwrite new evidence.
            assert (
                await page.locator('#workflow-correction [name="invoice_price_0"]').input_value()
                == "70"
            )
            await page.locator('#workflow-correction [name="invoice_price_0"]').fill("50")
            await page.locator('#workflow-correction [name="reason"]').fill(
                "Corrected from verified invoice"
            )
            await page.locator('#workflow-correction button[type="submit"]').click()
            await page.wait_for_function("!document.getElementById('workflow-correction')")
            body = requests[-1]["body"]
            assert body["evidence"]["invoice_lines"] == [
                {"supplier_id": "VENDOR", "material_id": "PIPE", "quantity": 2, "unit_price": 50}
            ]
            assert body["evidence"]["synthetic"] is True
            assert body["expected_version"] == "c" * 64
            assert body["reason"] == "Corrected from verified invoice"
            state = copy.deepcopy(report())
            state.pop("correction")
            state["requested_input"] = {
                "stage_key": "rfq",
                "version": "b" * 64,
                "question": "What pressure rating?",
                "missing": ["Pressure rating"],
                "reason": "Needed for compatibility",
            }
            await page.reload(wait_until="domcontentloaded")
            supplement = page.locator("#workflow-supplement")
            await supplement.wait_for(state="visible")
            assert await page.locator("#workflow-run").is_disabled()
            await supplement.locator('[name="answer"]').fill("PN20, from approved specification")
            await supplement.locator('[name="reason"]').fill("Engineering confirmation")
            await page.locator("#workflow-refresh").click()
            await page.wait_for_timeout(250)
            assert (
                await page.locator('#workflow-supplement [name="answer"]').input_value()
                == "PN20, from approved specification"
            )
            await page.locator('#workflow-supplement button[type="submit"]').click()
            await page.wait_for_function("!document.getElementById('workflow-supplement')")
            assert requests[-1]["body"] == {
                "stage_key": "rfq",
                "expected_version": "b" * 64,
                "answer": "PN20, from approved specification",
                "reason": "Engineering confirmation",
            }
            assert not errors, errors
            return {
                "status": "PASS",
                "evidence_kind": "browser_with_mock_api",
                "database_writes": 0,
                "inference": 0,
                "submissions": requests,
            }
        finally:
            await browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--org", required=True)
    parser.add_argument("--chromium")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
