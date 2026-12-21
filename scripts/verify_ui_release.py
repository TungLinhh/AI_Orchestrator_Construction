"""Run browser regressions against an owned fake-provider API or explicit BASE.

Only the API process created here is stopped. Does not run inference, seed or
reset data. Requires an existing migrated local database and organization.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


async def _layout_contract(base: str, org: str, chromium: str | None) -> None:
    """Measure the two claims the Node/DOM shim cannot see.

    `verify_page.mjs` runs without a layout engine, so it cannot say where the
    sidebar toggle is on screen or that clicking an office box navigates. Both
    were previously asserted against CSS text, which went stale the moment the
    toggle moved from `position:absolute` to a bottom-pinned flex foot. Here the
    real page is measured: the toggle must sit in the bottom band of the sidebar
    and keep the same vertical anchor when collapsed and peeked; an office box
    must open its own panel with the office and its departments.
    """
    from playwright.async_api import async_playwright

    url = f"{base}/api/v1/ui?org={org}"
    async with async_playwright() as pw:
        launch = {"args": ["--no-sandbox"]}
        if chromium:
            launch["executable_path"] = chromium
        browser = await pw.chromium.launch(**launch)
        page = await browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            # The event stream keeps the network busy; `networkidle` never arrives.
            await page.goto(url, wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)

            async def toggle_rect():
                return await page.evaluate(
                    "() => { const n = document.querySelector('#sidebar .sidebar-toggle');"
                    " const s = document.querySelector('#sidebar');"
                    " if (!n || !s) return null; const r = n.getBoundingClientRect();"
                    " const b = s.getBoundingClientRect();"
                    " return {top: r.top, bottom: r.bottom, sidebarBottom: b.bottom,"
                    " width: r.width, height: r.height}; }"
                )

            expanded = await toggle_rect()
            assert expanded, "the sidebar toggle is not rendered"
            # Bottom band: the whole button sits inside the last 80px of the sidebar.
            assert expanded["sidebarBottom"] - expanded["bottom"] <= 80, expanded
            await page.locator("#sidebarToggle").click()
            await page.wait_for_timeout(500)
            collapsed = await toggle_rect()
            await page.evaluate("document.documentElement.classList.add('sidebar-peek')")
            await page.wait_for_timeout(400)
            peek = await toggle_rect()
            assert collapsed and peek, "the toggle disappeared in a sidebar state"
            for name, state in (("collapsed", collapsed), ("peek", peek)):
                assert abs(state["top"] - expanded["top"]) < 1, (
                    f"toggle moved vertically when {name}: {expanded} -> {state}"
                )
                assert abs(state["height"] - expanded["height"]) < 1, (
                    f"toggle resized when {name}: {expanded} -> {state}"
                )
            await page.evaluate("document.documentElement.classList.remove('sidebar-peek')")

            departments = await (
                await page.request.get(
                    f"{base}/api/v1/departments",
                    headers={"x-organization-id": org},
                )
            ).json()
            offices = departments.get("second_tier") or []
            assert offices, "this tenant has no office tier to click"
            office = offices[0]
            await page.goto(url + "#/departments", wait_until="domcontentloaded")
            await page.wait_for_timeout(2000)
            box = page.locator(f'#deptTree .abox[data-box-key="{office["key"]}"]')
            assert await box.count(), f"no box for office {office['key']}"
            await box.first.click()
            await page.wait_for_timeout(1200)
            assert await page.evaluate("location.hash") == f"#/dept/{office['key']}"
            title = (await page.locator("#deptTitle").text_content()) or ""
            assert office["label"] in title, title
            shown = await page.evaluate(
                "() => Array.from(document.querySelectorAll("
                "'#deptOneTree .abox[data-box-key]'))"
                ".map(n => n.getAttribute('data-box-key'))"
            )
            assert office["key"] in shown, shown
            mine = [
                d["key"]
                for d in departments["offices"]
                if d.get("parent_unit_slug") == office["key"]
            ]
            assert mine and all(key in shown for key in mine), (mine, shown)
        finally:
            await browser.close()
    print("UI_LAYOUT_PASS (real browser: office click + sidebar toggle anchor)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", required=True)
    parser.add_argument("--base", help="Reuse this API; never stop it")
    parser.add_argument("--port", type=int, default=8118)
    parser.add_argument("--chromium")
    args = parser.parse_args()
    process = None
    with tempfile.TemporaryFile(mode="w+") as log:
        try:
            base = args.base
            if not base:
                with socket.socket() as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    probe.bind(("127.0.0.1", args.port))
                base = f"http://127.0.0.1:{args.port}"
                env = {
                    **os.environ,
                    "AO_API_AUTH_DISABLED": "true",
                    "AO_MODEL_PROVIDER_DEFAULT": "fake",
                    "AO_EMBEDDING_PROVIDER_DEFAULT": "hash",
                }
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "ai_orchestrator.main:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(args.port),
                        "--log-level",
                        "warning",
                    ],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            deadline = time.monotonic() + 40
            while True:
                if process and process.poll() is not None:
                    raise RuntimeError(f"Owned API exited {process.returncode}")
                try:
                    with urllib.request.urlopen(base + "/ready", timeout=2) as response:
                        if response.status == 200:
                            break
                except urllib.error.URLError, TimeoutError:
                    pass
                if time.monotonic() >= deadline:
                    raise RuntimeError("API did not become ready within 40 seconds")
                time.sleep(0.25)
            asyncio.run(_layout_contract(base, args.org, args.chromium))
            scripts = Path(__file__).resolve().parent
            for name in (
                "procurement_intake_form_regression.py",
                "workflow_recovery_form_regression.py",
            ):
                command = [sys.executable, str(scripts / name), "--base", base, "--org", args.org]
                if args.chromium:
                    command += ["--chromium", args.chromium]
                subprocess.run(command, check=True, timeout=180)
            print("UI_RELEASE_PASS (intake browser + recovery browser/mock API; no live inference)")
        except Exception:
            if process:
                log.seek(0)
                print(log.read()[-6000:], file=sys.stderr)
            raise
        finally:
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    main()
