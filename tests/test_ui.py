"""Browser tests: the real server and real UI, driven like a person would. Sources, AI and the employer's form are local fakes."""
import copy
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from app import applier, config, matching, pipeline, sources
from app.main import app
from test_applier import FORM, fake_ai
from test_review import BASE_CV, TAILORED


@pytest.fixture()
def live(tmp_db, site, tmp_path, monkeypatch):
    form_url = site["url"] + "/form.html"
    (site["dir"] / "form.html").write_text(FORM.replace("__EXTRA__", ""))
    JOBS = {"Product Designer": [
        {"id": 1, "title": "Senior Product Designer", "location": "Lagos", "snippet": "Figma and user research for fintech",
         "link": form_url, "company": "FinCo", "updated": ""},
        {"id": 2, "title": "UX Designer", "location": "Lagos", "snippet": "Wireframes and prototyping", "link": "https://j/2",
         "company": "Acme", "updated": ""}],
        "Data Analyst": [{"id": 4, "title": "Data Analyst", "location": "Abuja", "snippet": "SQL dashboards", "link": "https://j/4",
                          "company": "DataCo", "updated": ""}]}

    def handler(req):
        if "jooble" in str(req.url):
            return httpx.Response(200, json={"jobs": JOBS.get(json.loads(req.content)["keywords"], [])})
        return httpx.Response(404)

    class M(httpx.AsyncClient):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)

    def fake_match(system, user, tool, schema, max_tokens=0):
        return {"results": [{"id": j["id"], "fit": 91, "verdict": "Strong fit for your onboarding work.",
                             "strengths": ["Designed onboarding at Acme"], "gaps": ["No fintech experience"], "deal_breaker": ""}
                            for j in json.loads(user.split("JOBS:\n")[1])]}

    monkeypatch.setattr(sources.httpx, "AsyncClient", M)
    monkeypatch.setattr(config, "JOOBLE_API_KEY", "K")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "HEADLESS", True)
    monkeypatch.setattr(config, "APP_PASSWORD", "")
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(config, "SHOT_DIR", tmp_path / "shots")
    config.OUTPUT_DIR.mkdir()
    config.SHOT_DIR.mkdir()
    # matching and the form filler share one llm module, so use a single fake that routes by what is asked
    monkeypatch.setattr(matching.llm, "structured",
                        lambda system, user, tool, schema, max_tokens=0:
                        fake_ai(system, user, tool, schema) if "FORM FIELDS:" in user else fake_match(system, user, tool, schema))
    monkeypatch.setattr(pipeline.cvmod, "tailor_cv", lambda b, e, j: copy.deepcopy(TAILORED))
    monkeypatch.setattr(pipeline, "_cover_letter_text", lambda cv, job: "Dear team,\n\nOriginal letter.\n\nAda Obi")
    tmp_db.save_profile({"base_cv": BASE_CV, "roles": ["Product Designer"], "skills": ["Figma", "User Research"],
                         "locations": ["Lagos"], "remote_ok": True, "search_engine": "jooble", "years_experience": "5",
                         "first_name": "Ada", "last_name": "Obi", "full_name": "Ada Obi", "email": "ada@example.com",
                         "phone": "+2348000000000"})
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True); t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    yield {"url": f"http://127.0.0.1:{port}", "site": site}
    server.should_exit = True
    t.join(timeout=10)


@pytest.fixture()
def page(live):
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_context(viewport={"width": 1280, "height": 900}).new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("console", lambda m: errors.append(m.text) if m.type == "error" and "401" not in m.text and "Failed to load resource" not in m.text else None)
        pg.on("dialog", lambda d: d.accept())
        pg.errors = errors
        yield pg
        b.close()


def test_manual_search_shows_progress_scores_and_explanations(live, page):
    page.goto(live["url"])
    expect(page.locator("#jobs")).to_contain_text("No jobs yet")
    page.click("#searchNow")
    expect(page.locator("#progSummary")).to_contain_text("Done", timeout=20000)
    expect(page.locator("#progList")).to_contain_text("jooble")
    expect(page.locator("#progList")).to_contain_text("AI matching")
    cards = page.locator(".job")
    expect(cards).to_have_count(2)
    expect(cards.first.locator("h3")).to_contain_text("Senior Product Designer")   # best match first
    expect(cards.first.locator(".score")).to_contain_text("AI-checked")
    cards.first.locator("details.why summary").click()
    expect(cards.first).to_contain_text("Designed onboarding at Acme")             # AI strengths
    expect(cards.first).to_contain_text("No fintech experience")                   # AI gaps
    expect(cards.first.locator(".bars")).to_be_visible()                          # factor breakdown
    assert page.errors == []


def test_filters_and_one_off_search(live, page):
    page.goto(live["url"])
    page.click("#searchNow")
    expect(page.locator(".job")).to_have_count(2, timeout=20000)
    page.fill("#fText", "UX")
    expect(page.locator(".job")).to_have_count(1)
    page.fill("#fText", "")
    expect(page.locator(".job")).to_have_count(2)
    page.select_option("#fMin", "75")
    expect(page.locator(".job")).to_have_count(1)                                  # only the strong match
    page.select_option("#fMin", "35")

    page.click("details.adhoc summary")
    page.fill("#qRole", "Data Analyst"); page.fill("#qLoc", "Abuja")
    page.click("#searchOne")
    expect(page.locator("#progSummary")).to_contain_text("Done", timeout=20000)
    expect(page.locator("#jobs")).to_contain_text("Data Analyst")
    expect(page.locator("#jobs")).to_contain_text("search: Data Analyst")
    page.select_option("#fTag", "Data Analyst")
    expect(page.locator(".job")).to_have_count(1)
    assert page.errors == []


def test_search_button_is_disabled_while_running_and_explains_failures(live, page):
    page.goto(live["url"])
    page.click("#searchNow")
    expect(page.locator("#searchNow")).to_be_disabled()
    expect(page.locator("#progSummary")).to_contain_text("Done", timeout=20000)
    expect(page.locator("#searchNow")).to_be_enabled()
    expect(page.locator("#progList")).to_contain_text("remotive")                  # unreachable sources are listed, not hidden


def test_review_edit_and_approve_in_the_browser(live, page):
    site = live["site"]
    page.goto(live["url"])
    page.click("#searchNow")
    expect(page.locator(".job")).to_have_count(2, timeout=20000)
    card = page.locator(".job", has_text="Senior Product Designer")
    expect(card.locator("button.btn").first).to_have_text("Review & apply")
    card.locator("button.btn").first.click()

    page.click("nav button[data-tab=apps]")
    row = page.locator("#appRows tr").first
    expect(row).to_contain_text("Waiting for your review", timeout=60000)
    expect(page.locator("#appDot")).to_have_text("1")                              # attention badge
    assert site["posts"] == []                                                    # nothing sent yet

    row.get_by_role("button", name="Review & submit").click()
    dlg = page.locator("#rvDlg")
    expect(dlg).to_be_visible()
    expect(dlg).to_contain_text("Nothing has been sent yet")
    expect(dlg.locator(".tag.ai")).to_have_count(1)                                # one reworded bullet is flagged
    page.fill("#rvSummary", "SUMMARY WRITTEN BY ME")
    page.fill("#rvSkills", "Figma, Kubernetes")
    page.click("#rvSave")
    expect(page.locator("#rvMsg")).to_contain_text("Saved")
    expect(page.locator("#rvSkillWarn")).to_contain_text("Kubernetes")             # unverified skill warning
    assert site["posts"] == []                                                    # saving is not sending

    page.click("#rvApprove")
    expect(page.locator("#appRows tr").first).to_contain_text("Submitted", timeout=60000)
    assert len(site["posts"]) == 1
    assert page.errors == []


def test_cancel_in_the_browser_sends_nothing(live, page):
    site = live["site"]
    page.goto(live["url"])
    page.click("#searchNow")
    expect(page.locator(".job")).to_have_count(2, timeout=20000)
    page.locator(".job", has_text="Senior Product Designer").locator("button.btn").first.click()
    page.click("nav button[data-tab=apps]")
    expect(page.locator("#appRows tr").first).to_contain_text("Waiting for your review", timeout=60000)
    page.get_by_role("button", name="Review & submit").click()
    page.click("#rvCancel")
    expect(page.locator("#appRows tr").first).to_contain_text("Cancelled")
    assert site["posts"] == []


def test_setup_saves_and_reloads(live, page):
    page.goto(live["url"])
    page.click("nav button[data-tab=setup]")
    page.check("input[name=engine][value=serpapi]")
    page.fill("#roleIn", "UX Researcher"); page.press("#roleIn", "Enter")
    page.fill("#exclude_keywords", "unpaid, commission")
    page.select_option("#target_level", "senior")
    page.uncheck("#review_before_submit")
    page.click("#saveProfile")
    expect(page.locator("#saveMsg")).to_contain_text("Saved")
    page.reload()
    page.click("nav button[data-tab=setup]")
    assert page.is_checked("input[name=engine][value=serpapi]")
    assert page.input_value("#exclude_keywords") == "unpaid, commission"
    assert page.input_value("#target_level") == "senior"
    assert not page.is_checked("#review_before_submit")
    expect(page.locator("#roleChips")).to_contain_text("UX Researcher")
    page.click("nav button[data-tab=jobs]")
    page.click("#searchNow")                                                       # serpapi has no key in this test
    expect(page.locator("#progList")).to_contain_text("SERPAPI_KEY", timeout=20000)
    assert page.errors == []


def test_login_page_flow(live, page, monkeypatch):
    from app import auth
    monkeypatch.setattr(config, "APP_PASSWORD", "correct horse battery")
    monkeypatch.setattr(auth, "limiter", auth.RateLimiter())
    page.goto(live["url"])
    expect(page).to_have_url(live["url"] + "/login")
    page.fill("#pw", "wrong"); page.click("#go")
    expect(page.locator("#err")).to_contain_text("Wrong password")
    page.fill("#pw", "correct horse battery"); page.click("#go")
    expect(page).to_have_url(live["url"] + "/")
    expect(page.locator("#logout")).to_be_visible()
    page.click("#logout")
    expect(page).to_have_url(live["url"] + "/login")
