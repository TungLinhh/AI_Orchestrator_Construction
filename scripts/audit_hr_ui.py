"""Read-only HR browser audit; never starts models or changes business data.

A visible existing artifact is historical evidence, never a fresh live acceptance.
An optional token file is private input and is never copied into the receipt.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright


def authenticated_human(context: dict) -> bool:
    """Development identities cannot certify authenticated human decisions."""
    actor = context.get("actor_id", "")
    return bool(actor) and context.get("actor_kind") == "human" and not actor.startswith("dev:")


async def audit(args: argparse.Namespace) -> dict:
    if urlparse(args.base).hostname not in {"localhost", "127.0.0.1"}:
        raise ValueError("Only local API origins are supported")
    args.output.mkdir(parents=True, exist_ok=False)
    receipt = {
        "kind": "read_only_hr_ui_audit",
        "fresh_execution": False,
        "model_calls": 0,
        "mutations": [],
        "page_errors": [],
        "routes": [],
        "historical_workflows": [],
    }
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(executable_path=args.chromium, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": 1440, "height": 1000})
        if args.token_file:
            token = args.token_file.read_text().strip()
            await page.add_init_script(
                "sessionStorage.setItem('ao_token', " + json.dumps(token) + ");"
            )
        page.on("pageerror", lambda error: receipt["page_errors"].append(str(error)))

        async def prevent_mutation(route):
            request = route.request
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                receipt["mutations"].append({"method": request.method, "url": request.url})
                await route.abort()
            else:
                await route.continue_()

        await page.route("**/api/v1/**", prevent_mutation)
        try:
            url = f"{args.base}/api/v1/ui?org={args.org}"
            await page.goto(url, wait_until="domcontentloaded")
            headers = {"x-organization-id": args.org}
            if args.token_file:
                headers["Authorization"] = "Bearer " + args.token_file.read_text().strip()
            response = await page.request.get(
                args.base + "/api/v1/console/context", headers=headers
            )
            if response.status != 200:
                raise RuntimeError(f"Console identity unavailable: HTTP {response.status}")
            context = await response.json()
            receipt["identity"] = {
                key: context.get(key)
                for key in ("actor_id", "actor_kind", "can_administer", "can_approve")
            }
            receipt["authenticated_human"] = authenticated_human(context)
            response = await page.request.get(
                args.base + "/api/v1/workflows?limit=100", headers=headers
            )
            if response.status != 200:
                raise RuntimeError(f"Workflow list unavailable: HTTP {response.status}")
            workflows = [
                item
                for item in (await response.json()).get("items", [])
                if item.get("kind") == "mep_hiring"
            ]
            routes = ["#/give", "#/processes/workflows"]
            selected = next((item for item in workflows if item["status"] == "completed"), None)
            if selected:
                routes.append("#/processes/workflows/" + selected["id"])
                response = await page.request.get(
                    args.base + "/api/v1/workflows/" + selected["id"], headers=headers
                )
                detail = await response.json()
                receipt["historical_workflows"].append(
                    {
                        "id": detail.get("id"),
                        "status": detail.get("status"),
                        "synthetic": detail.get("synthetic"),
                        "mode": detail.get("mode"),
                        "completed": detail.get("completed"),
                        "total": detail.get("total"),
                        "summary_sha256": hashlib.sha256(
                            json.dumps(detail.get("summary"), sort_keys=True).encode()
                        ).hexdigest(),
                    }
                )
            for index, fragment in enumerate(routes):
                await page.goto(url + fragment, wait_until="domcontentloaded")
                await page.wait_for_timeout(2000)
                text = await page.locator("body").inner_text()
                path = args.output / f"route-{index}.png"
                await page.screenshot(path=str(path), full_page=True)
                receipt["routes"].append(
                    {
                        "route": fragment,
                        "screenshot": str(path),
                        "text_length": len(text),
                        "has_login_form": await page.locator('input[type="password"]').is_visible(),
                    }
                )
            receipt["browser_passed"] = not receipt["page_errors"] and not receipt["mutations"]
            receipt["live_acceptance_passed"] = False
            receipt["limitations"] = [
                "Read-only observation does not execute or grade a new task",
                "Historical synthetic artifacts do not prove real business completion",
            ]
            if not receipt["authenticated_human"]:
                receipt["limitations"].append(
                    "Development no-auth identity cannot certify human approvals"
                )
        finally:
            await browser.close()
            (args.output / "receipt.json").write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2)
            )
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8100")
    parser.add_argument("--org", required=True)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--token-file", type=Path)
    result = asyncio.run(audit(parser.parse_args()))
    print(
        json.dumps(
            {
                key: result.get(key)
                for key in (
                    "browser_passed",
                    "authenticated_human",
                    "live_acceptance_passed",
                    "limitations",
                )
            }
        )
    )
    raise SystemExit(0 if result.get("browser_passed") else 1)
