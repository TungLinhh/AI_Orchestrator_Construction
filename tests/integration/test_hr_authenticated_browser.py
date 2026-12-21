"""Chromium -> real ASGI routes -> isolated test tenant, without external inference.

This proves login and user task/workflow assignment, not real-model artifact quality.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

from ai_orchestrator.domain.ids import new_ulid
from ai_orchestrator.persistence.models import Organization, User
from ai_orchestrator.security.auth import hash_password
from ai_orchestrator.seed import seed

pytestmark = pytest.mark.integration
CHROMIUM = Path("/home/vutun/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome")
CHROMIUM_AVAILABLE = CHROMIUM.exists()


async def test_human_browser_assigns_hr_and_creates_sop(client, tenant, tmp_path):
    if not CHROMIUM_AVAILABLE:
        pytest.skip("Real Chromium executable unavailable")
    organization = await tenant.session.get(Organization, tenant.organization_id)
    await seed(tenant.session, into=organization)
    email = "hr-browser@example.test"
    password = "synthetic-browser-password-2026"
    tenant.session.add(
        User(
            id="usr_" + new_ulid(),
            organization_id=tenant.organization_id,
            email=email,
            display_name="Synthetic HR operator",
            role="admin",
            is_privileged=True,
            is_org_admin=True,
            password_hash=hash_password(password),
        )
    )
    await tenant.commit()
    from scripts.seed_process_spine import seed as seed_spine

    await seed_spine(tenant.organization_id)
    requests = []
    task_payloads = []
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(executable_path=str(CHROMIUM), args=["--no-sandbox"])
        page = await browser.new_page()

        async def through_real_app(route):
            request = route.request
            parsed = urlsplit(request.url)
            if "stream" in parsed.path or parsed.path.endswith("/events"):
                await route.abort()
                return
            headers = {
                key: value
                for key, value in request.headers.items()
                if key not in {"host", "content-length"}
            }
            if request.method == "POST" and parsed.path == "/api/v1/tasks":
                task_payloads.append(request.post_data_json)
            response = await client.request(
                request.method,
                parsed.path + ("?" + parsed.query if parsed.query else ""),
                headers=headers,
                content=request.post_data_buffer,
            )
            if request.method == "POST":
                requests.append((parsed.path, response.status_code, response.json()))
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
                "http://control-plane.test/api/v1/ui?org=" + tenant.organization_id + "#/give",
                wait_until="domcontentloaded",
            )
            await page.locator("#loginEmail").wait_for(state="visible", timeout=15000)
            await page.locator("#loginEmail").fill(email)
            await page.locator("#loginPassword").fill(password)
            await page.locator("#loginSubmit").click()
            await page.locator("#loginDialog").wait_for(state="hidden")
            await page.locator("#newTaskBtn").click()
            await page.wait_for_function(
                "[...document.querySelectorAll('#agent option')]"
                ".some(option=>option.textContent.includes('HR Agent'))"
            )
            owner = await page.locator("#agent option").evaluate_all(
                "options=>options.find(option=>option.textContent.includes('HR Agent')).value"
            )
            await page.locator("#scenario").select_option("")
            await page.locator("#sourceWorkflow").select_option("")
            await page.locator("#agent").select_option(owner)
            await page.locator("#taskType").select_option("analysis")
            goal = "SYNTHETIC HR: draft an interview agenda; identify missing role requirements."
            await page.locator("#goal").fill(goal)
            await page.locator("#runBtn").click()
            await page.wait_for_function("location.hash.startsWith('#/give/')", timeout=15000)
            made = next(
                body for path, status, body in requests if path == "/api/v1/tasks" and status == 201
            )
            assert made["goal"] == goal
            assert made["owner_agent_id"] == owner
            assert not made.get("input", {}).get("source_workflow")
            await page.locator("#taskAnswerCopy").wait_for(state="visible", timeout=15000)
            await page.locator("#taskAnswerDownload").wait_for(state="visible")
            async with page.expect_download() as downloading:
                await page.locator("#taskAnswerDownload").click()
            download = await downloading.value
            assert download.suggested_filename == "task-answer.md"
            downloaded = await download.path()
            content = await asyncio.to_thread(Path(downloaded).read_text)
            assert content.strip()
            await asyncio.to_thread((tmp_path / "ordinary-answer.md").write_text, content)
            await page.screenshot(path=str(tmp_path / "ordinary-answer.png"), full_page=True)
            assert len([path for path, _, _ in requests if path == "/api/v1/tasks"]) == 1
            # Ready-to-use HR templates must select the real HR owner rather
            # than silently submit an executive coordination exercise.
            await page.goto(
                "http://control-plane.test/api/v1/ui?org=" + tenant.organization_id + "#/give",
                wait_until="domcontentloaded",
            )
            await page.locator("#newTaskBtn").click()
            for scenario_key, output_fields in (
                (
                    "hr-interview-invitation",
                    {"email_subject", "email_body", "hr_checklist", "limitations"},
                ),
                (
                    "hr-onboarding-checklist",
                    {"preboarding", "seven_day_plan", "approval_gates", "review_questions"},
                ),
            ):
                await page.locator("#scenario").select_option(scenario_key)
                assert await page.locator("#agent").input_value() == owner
                assert await page.locator("#taskType").input_value() == "analysis"
                template_goal = await page.locator("#goal").input_value()
                assert "DỮ LIỆU GIẢ LẬP" in template_goal
                assert "không gửi" in template_goal
                assert len(template_goal) > 700
                assert "giả lập" in await page.locator("#scenarioHint").inner_text()
                contract = await page.evaluate(
                    "key=>state.scenarios.find(item=>item.key===key)", scenario_key
                )
                assert contract["direct_owner"] is True
                assert contract["synthetic"] is True
                assert set(contract["expected_output_schema"]["required"]) == output_fields
            await page.locator("#scenario").select_option("hr-interview-invitation")
            async with page.expect_response(
                lambda response: (
                    response.url.endswith("/api/v1/tasks") and response.request.method == "POST"
                )
            ) as template_creation:
                await page.locator("#runBtn").click()
            template_response = await template_creation.value
            assert template_response.status == 201
            template_task = await template_response.json()
            assert template_task["owner_agent_id"] == owner
            assert template_task["task_type"] == "analysis"
            assert template_task["input"]["synthetic"] is True
            assert template_task["goal"].startswith("DỮ LIỆU GIẢ LẬP")
            assert set(task_payloads[-1]["expected_output_schema"]["required"]) == {
                "email_subject",
                "email_body",
                "hr_checklist",
                "limitations",
            }
            # A template run now stops for a person. Valid JSON is not approval:
            # the page must show the review state, the decision must be the real
            # endpoint, and approving it finalizes the exact draft without a
            # second model call.
            for _ in range(60):
                template_detail = await page.evaluate(
                    "async id=>await apiGet('/tasks/'+id)", template_task["id"]
                )
                if template_detail["status"] in {"waiting_for_approval", "failed"}:
                    break
                await asyncio.sleep(0.2)
            assert template_detail["status"] == "waiting_for_approval", template_detail.get(
                "last_error"
            )
            approval_id = await page.evaluate(
                "async id=>{const r=await apiGet('/tasks/'+id+'/approvals');"
                " if(!r.items.length) throw new Error('no pending review');"
                " if(r.items[0].action_payload.review_only!==true)"
                " throw new Error('review is not review-only');"
                " return r.items[0].id; }",
                template_task["id"],
            )
            await page.evaluate(
                "async id=>await apiPost('/approvals/'+id+'/approve',"
                " {note:'Đã đọc bản nháp trong trình duyệt và đồng ý chốt đúng nội dung này.'})",
                approval_id,
            )
            for _ in range(60):
                template_detail = await page.evaluate(
                    "async id=>await apiGet('/tasks/'+id)", template_task["id"]
                )
                if template_detail["status"] in {"completed", "failed"}:
                    break
                await asyncio.sleep(0.2)
            assert template_detail["status"] == "completed", template_detail.get("last_error")
            assert {
                "email_subject",
                "email_body",
                "hr_checklist",
                "limitations",
            } <= set(template_detail["output"])
            assert "BẢN NHÁP" in template_detail["output"]["email_subject"]
            assert "chưa được gửi" in template_detail["output"]["email_body"]
            await page.reload(wait_until="domcontentloaded")
            await page.locator("#taskTitle").wait_for(state="visible", timeout=15000)

            # The other two public templates must also reach a visible,
            # downloadable deliverable in the browser, not only in a direct
            # runtime test. The simulated marker and the draft/approval wording
            # stay visible so this cannot read as a live business approval.
            for scenario_key, owner_name, required, marker in (
                (
                    "hr-onboarding-checklist",
                    "HR Agent",
                    {"preboarding", "seven_day_plan", "approval_gates", "review_questions"},
                    "Ngày 7",
                ),
                (
                    "procurement-quote-comparison",
                    "Procurement Agent",
                    {"cost_comparison", "eligibility", "recommendation", "risks_and_approvals"},
                    "CHỜ PHÊ DUYỆT",
                ),
            ):
                await page.goto(
                    "http://control-plane.test/api/v1/ui?org=" + tenant.organization_id + "#/give",
                    wait_until="domcontentloaded",
                )
                await page.locator("#newTaskBtn").click()
                await page.locator("#scenario").select_option(scenario_key)
                template_owner = await page.locator("#agent option").evaluate_all(
                    "options=>options.find(option=>option.textContent.includes("
                    + repr(owner_name)
                    + ")).value"
                )
                await page.locator("#agent").select_option(template_owner)
                async with page.expect_response(
                    lambda response: (
                        response.url.endswith("/api/v1/tasks") and response.request.method == "POST"
                    )
                ) as created:
                    await page.locator("#runBtn").click()
                response = await created.value
                assert response.status == 201
                made = await response.json()
                for _ in range(60):
                    detail = await page.evaluate("async id=>await apiGet('/tasks/'+id)", made["id"])
                    if detail["status"] in {"waiting_for_approval", "failed"}:
                        break
                    await asyncio.sleep(0.2)
                assert detail["status"] == "waiting_for_approval", detail.get("last_error")
                approval_id = await page.evaluate(
                    "async id=>{const r=await apiGet('/tasks/'+id+'/approvals');"
                    " if(!r.items.length) throw new Error('no pending review');"
                    " return r.items[0].id; }",
                    made["id"],
                )
                await page.evaluate(
                    "async id=>await apiPost('/approvals/'+id+'/approve', {note:"
                    "'Đã đọc bản nháp trong trình duyệt và đồng ý chốt đúng nội dung này.'})",
                    approval_id,
                )
                for _ in range(60):
                    detail = await page.evaluate("async id=>await apiGet('/tasks/'+id)", made["id"])
                    if detail["status"] in {"completed", "failed"}:
                        break
                    await asyncio.sleep(0.2)
                assert detail["status"] == "completed", detail.get("last_error")
                assert required <= set(detail["output"])
                rendered = "\n".join(str(detail["output"][key]) for key in required)
                assert marker in rendered
                if scenario_key == "procurement-quote-comparison":
                    assert "chưa phát hành đơn mua" in rendered
                    assert "chưa thanh toán" in rendered
                await page.reload(wait_until="domcontentloaded")
                await page.locator("#taskAnswerDownload").wait_for(state="visible")
                async with page.expect_download() as template_download:
                    await page.locator("#taskAnswerDownload").click()
                download = await template_download.value
                downloaded_text = await asyncio.to_thread(Path(await download.path()).read_text)
                assert marker in downloaded_text

            # The SOP shortcut navigates to the genuine intake form and must
            # not create or run a recruitment campaign as a side effect.
            await page.goto(
                "http://control-plane.test/api/v1/ui?org=" + tenant.organization_id + "#/give",
                wait_until="domcontentloaded",
            )
            await page.locator("#newTaskBtn").click()
            workflows_before = len(
                [path for path, _, _ in requests if path == "/api/v1/workflows/hiring"]
            )
            await page.locator("#hrSopStart").click()
            await page.locator('#hiring-brief [name="position"]').wait_for(state="visible")
            assert (
                len([path for path, _, _ in requests if path == "/api/v1/workflows/hiring"])
                == workflows_before
            )

            form = page.locator("#hiring-brief")
            await form.locator('[name="position"]').wait_for(timeout=15000)
            await form.locator('[name="position"]').fill("SYNTHETIC HR coordinator")
            await form.locator('[name="salary_min"]').fill("12000000")
            await form.locator('[name="salary_max"]').fill("16000000")
            await form.locator('[name="start_date"]').fill("2026-12-01")
            await form.locator('[name="synthetic"]').select_option("true")
            await form.locator('[name="boss_brief"]').fill(
                "SYNTHETIC HR coordinator: prepare recruitment and interview records. "
                "Use source evidence; never claim that an external hiring action occurred."
            )
            for _ in range(4):
                await form.locator("[data-remove-rubric]").last.click()
            await form.locator('[name="rubric_label_0"]').fill("Tuyển dụng")
            await form.locator('[name="rubric_weight_0"]').fill("60")
            await form.locator('[name="rubric_label_1"]').fill("Quan hệ lao động")
            await form.locator('[name="rubric_weight_1"]').fill("40")
            await form.locator('[name="rubric_threshold"]').fill("80")
            async with page.expect_response(
                lambda response: response.url.endswith("/workflows/hiring")
            ) as creating:
                await form.locator('button[type="submit"]').click()
            created = await creating.value
            assert created.status == 201, await created.text()
            await page.wait_for_function(
                "location.hash.startsWith('#/processes/workflows/')", timeout=15000
            )
            workflow = next(
                body
                for path, status, body in requests
                if path == "/api/v1/workflows/hiring" and status == 201
            )
            assert workflow["id"]
            detail = await page.evaluate("async id=>await apiGet('/workflows/'+id)", workflow["id"])
            assert detail["completed"] == 0
            assert detail["synthetic"] is True
            rubric = detail["brief"]["rubric_spec"]
            assert [row["key"] for row in rubric] == ["criterion_0", "criterion_1"]
            assert [(row["label"], row["max_points"]) for row in rubric] == [
                ("Tuyển dụng", 60),
                ("Quan hệ lao động", 40),
            ]
            assert detail["brief"]["rubric_threshold"] == 80
            async with page.expect_download() as exporting:
                await page.locator("#workflow-download").click()
            bundle = await exporting.value
            bundle_path = await bundle.path()
            bundle_text = await asyncio.to_thread(Path(bundle_path).read_text)
            assert "SYNTHETIC HR coordinator" in bundle_text
            assert "Tuyển dụng" in bundle_text
            assert "Quan hệ lao động" in bundle_text
            assert "assigned" in bundle_text
            await asyncio.to_thread((tmp_path / "workflow-artifacts.md").write_text, bundle_text)
            await page.screenshot(path=str(tmp_path / "hr-sop-created.png"), full_page=True)
            receipt = {
                "mode": "offline_synthetic_actual_browser_asgi_test_db",
                "external_inference_calls": 0,
                "password_login": True,
                "free_task_id": made["id"],
                "free_task_owner": made["owner_agent_id"],
                "answer_downloaded": True,
                "workflow_id": workflow["id"],
                "custom_rubric_labels": ["Tuyển dụng", "Quan hệ lao động"],
                "semantic_real_model_acceptance": False,
                "workflow_completed": False,
                "hr_ready_templates_auto_owner_and_contract": True,
                "hr_ready_template_submitted": template_task["id"],
                "sop_shortcut_did_not_create_workflow": True,
            }
            await asyncio.to_thread(
                (tmp_path / "receipt.json").write_text,
                json.dumps(receipt, ensure_ascii=False, indent=2),
            )
            print("HR_BROWSER_EVIDENCE=" + str(tmp_path))
            assert not any(path.endswith("/advance") for path, _, _ in requests)
        finally:
            await browser.close()
