"""Review-before-submit, tested end to end: real API, real browser engine, local mock application form."""
import time

import pdfplumber
import pytest
from fastapi.testclient import TestClient

from app import applier, config, db, pipeline
from app.main import app
from test_applier import FORM, fake_ai

BASE_CV = {
    "name": "Ada Obi", "contact": {"email": "ada@example.com", "phone": "+2348000000000"}, "skills": ["Figma", "User Research"],
    "experience": [{"title": "Product Designer", "company": "Acme", "start": "2021", "end": "Present",
                    "bullets": ["Designed onboarding flow", "Ran weekly usability tests"]}],
    "education": [{"degree": "BSc Design", "school": "UNILAG", "year": "2018"}], "certifications": [],
}
TAILORED = {**BASE_CV, "summary": "Designer focused on onboarding.", "skills": ["User Research", "Figma"],
            "experience": [{**BASE_CV["experience"][0],
                            "bullets": ["Redesigned onboarding flow, matching the job's activation goals", "Ran weekly usability tests"]}]}


@pytest.fixture()
def api(tmp_db, site, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "HEADLESS", True)
    monkeypatch.setattr(config, "APP_PASSWORD", "")
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(config, "SHOT_DIR", tmp_path / "shots")
    config.OUTPUT_DIR.mkdir()
    config.SHOT_DIR.mkdir()
    monkeypatch.setattr(applier.llm, "structured", fake_ai)
    monkeypatch.setattr(pipeline.cvmod, "tailor_cv", lambda base, extra, job: __import__("copy").deepcopy(TAILORED))
    monkeypatch.setattr(pipeline, "_cover_letter_text", lambda cv, job: "Dear team,\n\nOriginal letter.\n\nAda Obi")
    (site["dir"] / "form.html").write_text(FORM.replace("__EXTRA__", ""))
    tmp_db.save_profile({"base_cv": BASE_CV, "first_name": "Ada", "last_name": "Obi", "full_name": "Ada Obi",
                         "email": "ada@example.com", "phone": "+2348000000000", "roles": ["Product Designer"]})
    with TestClient(app) as client:
        client.site, client.db = site, tmp_db
        yield client


def add_job(api, n=1):
    with api.db.connect() as c:
        url = api.site["url"] + "/form.html"
        cur = c.execute("INSERT INTO jobs (uid, source, title, company, location, url, apply_url, description, score) "
                        "VALUES (?, 'test', 'Senior Product Designer', 'Acme', 'Lagos', ?, ?, ?, 90)",
                        (f"t{n}-{time.time()}", url, url, "Design onboarding flows. " * 30))
        return cur.lastrowid


def wait_for(api, app_id, wanted, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        row = next(a for a in api.get("/api/applications").json() if a["id"] == app_id)
        if row["status"] in wanted:
            return row
        time.sleep(0.3)
    raise AssertionError(f"timed out; last status {row['status']}: {row['detail']}")


def test_nothing_is_sent_until_you_approve(api):
    job = add_job(api)
    r = api.post(f"/api/jobs/{job}/apply").json()
    assert r["review"] is True                                      # review is the default
    row = wait_for(api, r["application_id"], {"awaiting_review", "failed"})
    assert row["status"] == "awaiting_review", row["detail"]
    time.sleep(1)
    assert api.site["posts"] == []                                  # nothing submitted while waiting

    rev = api.get(f"/api/applications/{r['application_id']}/review").json()
    assert rev["cv"]["summary"].startswith("Designer focused")
    assert rev["reworded"] == [[True, False]]                       # first bullet was rewritten, second untouched
    assert api.get(f"/api/files/cv/{rev['pdf']}").status_code == 200
    assert api.get(f"/api/files/cv/{rev['pdf']}").headers["content-type"] == "application/pdf"


def test_edit_preview_approve_submits_the_edited_cv(api):
    job = add_job(api)
    app_id = api.post(f"/api/jobs/{job}/apply").json()["application_id"]
    wait_for(api, app_id, {"awaiting_review"})

    edits = {"summary": "MY EDITED SUMMARY", "skills": ["Figma", "Kubernetes"],
             "experience": [{"bullets": ["Edited bullet one", "", "Edited bullet two"]}],
             "cover_letter": "Edited cover letter.",
             "name": "Mallory", "contact": {"email": "evil@x.com"}}      # identity fields must be ignored
    saved = api.put(f"/api/applications/{app_id}/review", json=edits).json()
    assert saved["unverified_skills"] == ["Kubernetes"]              # not in the CV: the person is warned
    rev = api.get(f"/api/applications/{app_id}/review").json()
    assert rev["cv"]["name"] == "Ada Obi" and rev["cv"]["contact"]["email"] == "ada@example.com"
    assert rev["cv"]["experience"][0]["bullets"] == ["Edited bullet one", "Edited bullet two"]
    assert rev["cv"]["experience"][0]["company"] == "Acme" and rev["cv"]["experience"][0]["start"] == "2021"
    assert api.site["posts"] == []                                   # saving is not sending

    assert api.post(f"/api/applications/{app_id}/approve").json() == {"ok": True}
    row = wait_for(api, app_id, {"submitted", "dry_run", "needs_manual", "failed"})
    assert row["status"] == "submitted", row["detail"]
    assert len(api.site["posts"]) == 1 and api.site["posts"][0]["resume"].startswith("FILE:")
    text = pdfplumber.open(config.OUTPUT_DIR / row["cv_path"]).pages[0].extract_text()
    assert "MY EDITED SUMMARY" in text and "Edited bullet two" in text and "Mallory" not in text
    with api.db.connect() as c:
        assert c.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()[0] == "applied"


def test_cancel_sends_nothing_and_keeps_the_job(api):
    job = add_job(api)
    app_id = api.post(f"/api/jobs/{job}/apply").json()["application_id"]
    wait_for(api, app_id, {"awaiting_review"})
    assert api.post(f"/api/applications/{app_id}/cancel").json() == {"ok": True}
    assert wait_for(api, app_id, {"cancelled"})["status"] == "cancelled"
    assert api.site["posts"] == []
    with api.db.connect() as c:
        assert c.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()[0] == "new"
    assert api.post(f"/api/applications/{app_id}/approve").status_code == 409     # too late to approve


def test_one_click_mode_skips_review(api):
    job = add_job(api)
    app_id = api.post(f"/api/jobs/{job}/apply", json={"review": False}).json()["application_id"]
    assert wait_for(api, app_id, {"submitted", "failed", "needs_manual"})["status"] == "submitted"


def test_setting_controls_the_default(api):
    api.post("/api/profile", json={"review_before_submit": False})
    job = add_job(api)
    r = api.post(f"/api/jobs/{job}/apply").json()
    assert r["review"] is False
    wait_for(api, r["application_id"], {"submitted", "failed", "needs_manual"})


def test_applying_twice_reuses_the_open_review(api):
    job = add_job(api)
    first = api.post(f"/api/jobs/{job}/apply").json()
    wait_for(api, first["application_id"], {"awaiting_review"})
    again = api.post(f"/api/jobs/{job}/apply").json()
    assert again["application_id"] == first["application_id"] and again["already_running"] is True


def test_daily_safety_cap(api, monkeypatch):
    monkeypatch.setattr(config, "MAX_APPLICATIONS_PER_DAY", 1)
    a = api.post(f"/api/jobs/{add_job(api, 1)}/apply").json()
    wait_for(api, a["application_id"], {"awaiting_review"})
    r = api.post(f"/api/jobs/{add_job(api, 2)}/apply")
    assert r.status_code == 429 and "safety limit" in r.json()["detail"]


def test_review_endpoints_reject_wrong_state_and_unknown_ids(api):
    assert api.get("/api/applications/9999/review").status_code == 404
    assert api.put("/api/applications/9999/review", json={}).status_code == 404
    job = add_job(api)
    app_id = api.post(f"/api/jobs/{job}/apply", json={"review": False}).json()["application_id"]
    wait_for(api, app_id, {"submitted", "failed", "needs_manual"})
    assert api.put(f"/api/applications/{app_id}/review", json={"summary": "x"}).status_code == 409


def test_apply_needs_a_cv_and_a_key(api, monkeypatch):
    job = add_job(api)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    assert api.post(f"/api/jobs/{job}/apply").status_code == 400
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "x")
    api.db.update_profile({"base_cv": None})
    assert api.post(f"/api/jobs/{job}/apply").status_code == 400
