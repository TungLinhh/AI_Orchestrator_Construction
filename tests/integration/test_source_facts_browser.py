"""Browser proof of the source draft reload and confirm-without-edit branch."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

from ai_orchestrator.domain.ids import new_ulid
from ai_orchestrator.persistence.models import Task, User
from ai_orchestrator.security.auth import hash_password, issue_access_token
from tests.integration.test_source_facts_api import _create_rfq

pytestmark = pytest.mark.integration
CHROMIUM = Path("/home/vutun/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome")
CHROMIUM_AVAILABLE = CHROMIUM.exists()
PASSWORD = "synthetic-source-browser-2026"


async def _browser_user(tenant) -> tuple[str, dict[str, str]]:
    user_id = "usr_" + new_ulid()
    email = "source-browser@example.test"
    tenant.session.add(
        User(
            id=user_id,
            organization_id=tenant.organization_id,
            email=email,
            display_name="Synthetic source editor",
            role="admin",
            is_privileged=True,
            is_org_admin=True,
            password_hash=hash_password(PASSWORD),
        )
    )
    await tenant.commit()
    token = issue_access_token(
        user_id=user_id,
        organization_id=tenant.organization_id,
        role="admin",
        is_org_admin=True,
        is_privileged=True,
        token_version=1,
    )
    headers = {
        "Authorization": "Bearer " + token,
        "x-organization-id": tenant.organization_id,
        "Content-Type": "application/json",
    }
    return email, headers


async def test_draft_survives_reload_and_an_unchanged_draft_can_be_confirmed(client, tenant):
    if not CHROMIUM_AVAILABLE:
        pytest.skip("Real Chromium executable unavailable")
    email, headers = await _browser_user(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    stored = await tenant.session.get(Task, task_id)
    stored.status = "waiting_for_input"
    stored.last_error = "Cần xác nhận số lượng trước khi tiếp tục."
    stored.output = {"request_input": {"question": "Cần xác nhận số lượng."}}
    await tenant.commit()

    async with async_playwright() as driver:
        browser = await driver.chromium.launch(executable_path=str(CHROMIUM), args=["--no-sandbox"])
        page = await browser.new_page()

        async def through_real_app(route):
            request = route.request
            parsed = urlsplit(request.url)
            if "stream" in parsed.path or parsed.path.endswith("/events"):
                await route.abort()
                return
            response = await client.request(
                request.method,
                parsed.path + ("?" + parsed.query if parsed.query else ""),
                headers={
                    key: value
                    for key, value in request.headers.items()
                    if key not in {"host", "content-length"}
                },
                content=request.post_data_buffer,
            )
            await route.fulfill(
                status=response.status_code,
                body=response.content,
                headers={
                    key: value
                    for key, value in response.headers.items()
                    if key not in {"content-length", "content-encoding"}
                },
            )

        await page.route("http://control-plane.test/**", through_real_app)
        try:
            await page.goto(
                "http://control-plane.test/api/v1/ui?org="
                + tenant.organization_id
                + "#/give/"
                + task_id,
                wait_until="domcontentloaded",
            )
            await page.locator("#loginEmail").wait_for(state="visible", timeout=15000)
            await page.locator("#loginEmail").fill(email)
            await page.locator("#loginPassword").fill(PASSWORD)
            await page.locator("#loginSubmit").click()
            await page.locator("#loginDialog").wait_for(state="hidden")

            await page.locator("#sourceFactsCard").wait_for(state="visible", timeout=15000)
            body_text = await page.locator("body").inner_text()
            assert "Cần xác nhận số lượng trước khi tiếp tục." in body_text
            assert "v1" in await page.locator("#sourceFactsMeta").inner_text()
            assert "chưa xác nhận" not in await page.locator("#sourceFactsMeta").inner_text()
            await page.locator("#sf-quantity").fill("37")
            await page.locator("#sourceFactsReason").fill(
                "Khách hàng xác nhận lại số lượng trước khi chạy."
            )
            async with page.expect_navigation(wait_until="domcontentloaded"):
                await page.locator("#sourceFactsDraft").click()

            await page.locator("#sourceFactsCard").wait_for(state="visible", timeout=15000)
            assert "chưa xác nhận" in await page.locator("#sourceFactsMeta").inner_text()
            assert await page.locator("#sf-quantity").input_value() == "37"

            # Reload happened through the real page. Confirm the unchanged
            # draft; an empty patch is what makes this branch possible.
            await page.locator("#sourceFactsReason").fill(
                "Xác nhận nguyên bản nháp vừa tải lại sau khi kiểm tra."
            )
            async with page.expect_navigation(wait_until="domcontentloaded"):
                await page.locator("#sourceFactsConfirm").click()

            await page.locator("#sourceFactsCard").wait_for(state="visible", timeout=15000)
            assert "đã xác nhận" in await page.locator("#sourceFactsMeta").inner_text()
            assert await page.locator("#sf-quantity").input_value() == "37"
        finally:
            await browser.close()

    await tenant.commit()
    async with tenant.db.tenant_session(tenant.organization_id) as session:
        fresh = await session.get(Task, task_id)
    assert fresh is not None
    assert fresh.status == "assigned"
    assert fresh.output == {}
    assert fresh.input["source_facts"]["facts"]["quantity"] == 37
    assert fresh.input["source_facts"]["confirmed"] is True


async def test_revision_from_the_browser_keeps_the_old_artifact_and_lineage(client, tenant):
    if not CHROMIUM_AVAILABLE:
        pytest.skip("Real Chromium executable unavailable")
    email, headers = await _browser_user(tenant)
    task_id = await _create_rfq(client, tenant, headers)
    original = await tenant.session.get(Task, task_id)
    assert original is not None
    old_sha = original.input["source_facts"]["sha256"]
    original.status = "completed"
    original.output = {"rfq_email": "bản gốc bất biến"}
    original.last_error = None
    await tenant.commit()

    async with async_playwright() as driver:
        browser = await driver.chromium.launch(executable_path=str(CHROMIUM), args=["--no-sandbox"])
        page = await browser.new_page()

        async def through_real_app(route):
            request = route.request
            parsed = urlsplit(request.url)
            if "stream" in parsed.path or parsed.path.endswith("/events"):
                await route.abort()
                return
            response = await client.request(
                request.method,
                parsed.path + ("?" + parsed.query if parsed.query else ""),
                headers={
                    key: value
                    for key, value in request.headers.items()
                    if key not in {"host", "content-length"}
                },
                content=request.post_data_buffer,
            )
            await route.fulfill(
                status=response.status_code,
                body=response.content,
                headers={
                    key: value
                    for key, value in response.headers.items()
                    if key not in {"content-length", "content-encoding"}
                },
            )

        await page.route("http://control-plane.test/**", through_real_app)
        try:
            await page.goto(
                "http://control-plane.test/api/v1/ui?org="
                + tenant.organization_id
                + "#/give/"
                + task_id,
                wait_until="domcontentloaded",
            )
            await page.locator("#loginEmail").wait_for(state="visible", timeout=15000)
            await page.locator("#loginEmail").fill(email)
            await page.locator("#loginPassword").fill(PASSWORD)
            await page.locator("#loginSubmit").click()
            await page.locator("#loginDialog").wait_for(state="hidden")

            await page.locator("#sourceFactsCard").wait_for(state="visible", timeout=15000)
            assert "đã xác nhận" in await page.locator("#sourceFactsMeta").inner_text()
            assert await page.locator("#sourceFactsRevise").is_visible()
            await page.locator("#sf-quantity").fill("38")
            await page.locator("#sourceFactsReason").fill(
                "Số lượng thay đổi sau khi hoàn tất; tạo phiên bản mới, giữ bản cũ."
            )
            async with page.expect_response(
                lambda response: (
                    response.url.endswith(f"/tasks/{task_id}/source-fact-revisions")
                    and response.request.method == "POST"
                )
            ) as revision_response:
                await page.locator("#sourceFactsRevise").click()
            response = await revision_response.value
            assert response.status == 201, await response.text()
            revision = await response.json()
            assert revision["id"] != task_id
            await page.wait_for_function(
                "id => location.hash === '#/give/' + id", arg=revision["id"], timeout=15000
            )
            await page.locator("#sourceFactsCard").wait_for(state="visible", timeout=15000)
            assert await page.locator("#sf-quantity").input_value() == "38"
            assert "v2" in await page.locator("#sourceFactsMeta").inner_text()
        finally:
            await browser.close()

    async with tenant.db.tenant_session(tenant.organization_id) as session:
        fresh = await session.get(Task, revision["id"])
        old = await session.get(Task, task_id)
    assert fresh is not None and old is not None
    assert old.status == "completed"
    assert old.output == {"rfq_email": "bản gốc bất biến"}
    assert old.input["source_facts"]["sha256"] == old_sha
    assert fresh.input["source_facts"]["revision"] == 2
    assert fresh.input["source_facts"]["facts"]["quantity"] == 38
    assert fresh.input["source_facts"]["previous_sha256"] == old_sha
    assert fresh.input["source_fact_revision"]["previous_task_id"] == task_id
