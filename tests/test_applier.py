"""Runs the real browser engine against a local mock application form (no network, no real AI)."""
import asyncio
import json

import pytest

from app import applier, config, cv

FORM = (__import__("pathlib").Path(__file__).parent / "fixtures" / "form.html").read_text()
PROFILE = {"first_name": "Ada", "last_name": "Obi", "full_name": "Ada Obi", "email": "ada@example.com",
           "phone": "+2348000000000"}
JOB = {"title": "Senior Product Designer", "company": "Acme", "description": "Design.", "url": "", "apply_url": ""}


def fake_ai(system, user, tool_name, schema, max_tokens=0):
    """Stands in for Claude: answers only what the profile supports, null otherwise."""
    out = []
    for f in json.loads(user.split("FORM FIELDS:\n", 1)[1]):
        l = f["label"].lower()
        a = ("Yes" if "authorized" in l else "No" if "sponsor" in l else "I design onboarding." if "why" in l
             else "Decline to self-identify" if "gender" in l else True if "privacy" in l else None)
        out.append({"jid": f["jid"], "answer": a, "why_unknown": "not in profile"})
    return {"answers": out}


@pytest.fixture()
def run(site, tmp_path, monkeypatch):
    monkeypatch.setattr(applier.llm, "structured", fake_ai)
    monkeypatch.setattr(config, "HEADLESS", True)
    resume = tmp_path / "cv.pdf"
    cv.render_pdf({"name": "Ada Obi", "experience": []}, resume)

    def go(extra="", dry=False):
        monkeypatch.setattr(config, "DRY_RUN", dry)
        (site["dir"] / "form.html").write_text(FORM.replace("__EXTRA__", extra))
        job = {**JOB, "apply_url": site["url"] + "/form.html"}
        return asyncio.run(applier.apply(job, PROFILE, {"name": "Ada Obi"}, {"resume": resume, "cover": None},
                                         tmp_path / "shot.png"))
    return go


def test_fills_and_submits_everything(run, site):
    r = run()
    assert r.status == "submitted", r.detail
    p = site["posts"][0]
    assert p["email"] == "ada@example.com" and p["first_name"] == "Ada"
    assert p["resume"].startswith("FILE:") and p["wa"] == "Yes" and p["spons"] == "n"
    assert p["gender"] == "Decline to self-identify" and p["consent"] == "on"


def test_dry_run_fills_but_never_submits(run, site):
    r = run(dry=True)
    assert r.status == "dry_run" and site["posts"] == []


def test_stops_instead_of_guessing_required_answers(run, site):
    r = run('<div class="field"><label for="s">Expected salary (USD) *</label><input id="s" name="salary" required></div>')
    assert r.status == "needs_manual" and "salary" in r.detail.lower()
    assert site["posts"] == []
