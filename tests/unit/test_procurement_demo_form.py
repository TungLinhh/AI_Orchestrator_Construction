"""Execute the actual intake JavaScript in Chromium with labelled synthetic transport."""

import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from ai_orchestrator.application.workflow_fixtures import procurement_fixture
from ai_orchestrator.domain.procurement_intake import ProcurementIntake

CHROMIUM = Path("/home/vutun/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome")
CHROMIUM_AVAILABLE = CHROMIUM.exists()
SCRIPT = Path("src/ai_orchestrator/web/procurement-intake.js").read_text()


@pytest.mark.parametrize("revision", [False, True])
async def test_demo_fill_preserves_review_boundary_and_user_edits(revision):
    if not CHROMIUM_AVAILABLE:
        pytest.skip("Chromium executable unavailable")
    sample = procurement_fixture()
    sample.pop("delivery")
    if revision:
        for supplier in sample["suppliers"]:
            supplier["quotes"].reverse()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=str(CHROMIUM), args=["--no-sandbox"])
        try:
            page = await browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.set_content('<div id="app"></div>')
            await page.evaluate(
                """(sample) => {
                window.sample = sample; window.posts = []; window.notices = [];
                window.esc = x => String(x).replaceAll('&','&amp;')
                  .replaceAll('<','&lt;').replaceAll('"','&quot;');
                window.Management = {
                    L: (en,vi) => vi,
                    card: (title,body) => '<section><h2>'+title+'</h2>'+body+'</section>',
                    form: (id,fields,label) => '<form id="'+id+'">'+fields+
                      '<button type="submit">'+label+'</button></form>',
                    input: (name,label,value='',type='text',attrs='') =>
                      '<label>'+label+'<input name="'+name+'" value="'+esc(value)+
                      '" type="'+type+'" '+attrs+'></label>',
                    area: (name,label,value='',attrs='') => '<label>'+label+
                      '<textarea name="'+name+'" '+attrs+'>'+esc(value)+'</textarea></label>',
                    select: (name,label,options,value='') => '<label>'+label+
                      '<select name="'+name+'">'+options.map(([key,text])=>
                        '<option value="'+key+'" '+(key===value?'selected':'')+'>'+text+
                        '</option>').join('')+'</select></label>',
                    wireForm: (id,submit) => {
                      document.getElementById(id).onsubmit = event => {
                        event.preventDefault(); submit();
                      };
                    }
                };
                window.apiGet = async () => ({intake: sample, synthetic:true});
                window.apiPost = async (path,payload) => {
                  window.posts.push({path,payload});return {id:'synthetic-test'};
                };
                window.toast = text => notices.push(text); window.go = () => {};
                }""",
                json.loads(json.dumps(sample)),
            )
            await page.add_script_tag(
                content=SCRIPT + "\nwindow.IntakeUnderTest = ProcurementIntake;"
            )
            await page.evaluate(
                """(revision) => {
                document.getElementById('app').innerHTML =
                  IntakeUnderTest.panel({can_administer:true},
                    {revision, expectedHash:'a'.repeat(64)});
                IntakeUnderTest.wire({can_administer:true}, {current:()=>true}, revision ? {
                  revision:true, initial:{brief:sample, expected_hash:'a'.repeat(64)},
                  submit: draft => apiPost('/workflows/source-root/revisions', draft)
                } : {});
                document.querySelector('details').open = true;
            }""",
                revision,
            )
            if not revision:
                await page.locator("#intake-fill-demo").click()
            await page.wait_for_function(
                "document.querySelector('[name=boq_source]').value.startsWith('fixture:')"
            )
            assert await page.locator("[data-intake-material]").count() == 3
            assert await page.locator("[data-intake-supplier]").count() == 3
            assert await page.locator("[data-intake-quote]").count() == 9
            assert await page.evaluate("posts.length") == 0
            assert await page.locator('[name="synthetic"]').input_value() == "true"
            await page.locator('[name="boss_brief"]').fill(
                "User edited synthetic brief, do not overwrite this input"
            )
            if revision:
                assert await page.locator("#intake-fill-demo").is_hidden()
                await page.locator('[name="revision_reason"]').fill(
                    "Change the procurement brief for review"
                )
                # Simulate periodic refresh restoring the structured unsent draft.
                await page.evaluate("""() => {
                  const draft = document.getElementById('procurement-intake').intakeDraft();
                  document.getElementById('app').innerHTML = IntakeUnderTest.panel(
                    {can_administer:true}, {revision:true, expectedHash:'b'.repeat(64)});
                  IntakeUnderTest.wire({can_administer:true}, {current:()=>true}, {
                    revision:true, initial:draft,
                    submit: values => apiPost('/workflows/source-root/revisions', values)
                  });
                  document.querySelector('details').open = true;
                }""")
                assert await page.locator('[name="expected_hash"]').input_value() == "a" * 64
            else:
                page.once("dialog", lambda dialog: dialog.dismiss())
                await page.locator("#intake-fill-demo").click()
                assert (
                    await page.locator('[name="boss_brief"]').input_value()
                    == "User edited synthetic brief, do not overwrite this input"
                )
            await page.locator('#procurement-intake button[type="submit"]').click()
            await page.wait_for_function("posts.length === 1")
            posted = await page.evaluate("posts[0]")
            assert posted["path"] == (
                "/workflows/source-root/revisions" if revision else "/workflows/procurement"
            )
            payload = posted["payload"]["brief"] if revision else posted["payload"]
            if revision:
                assert posted["payload"]["expected_hash"] == "a" * 64
                assert posted["payload"]["reason"] == "Change the procurement brief for review"
            intake = ProcurementIntake.model_validate(payload)
            assert intake.synthetic is True
            assert intake.suppliers[-1].legal_valid is False
            assert intake.boq[-1].long_lead is True
            assert intake.suppliers[0].quotes[0].unit_price == 60000
            assert "delivery" not in payload
            assert not errors
        finally:
            await browser.close()
