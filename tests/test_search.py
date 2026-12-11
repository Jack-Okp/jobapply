import asyncio
import json
import time

import httpx
import pytest

from app import config, db, matching, pipeline, sources

PROFILE = {"roles": ["Product Designer"], "skills": ["Figma", "UX research"], "locations": ["Lagos"], "remote_ok": True,
           "search_engine": "jooble", "years_experience": "5"}

JOBS = {
    "Product Designer": [
        {"id": 1, "title": "Senior Product Designer", "location": "Lagos", "snippet": "Figma and user research", "link": "https://j/1", "company": "FinCo", "updated": ""},
        {"id": 2, "title": "Product Designer", "location": "Lagos", "snippet": "Figma", "link": "https://j/2", "company": "Acme", "updated": ""},
        {"id": 3, "title": "Head Chef", "location": "Lagos", "snippet": "cooking", "link": "https://j/3", "company": "Diner", "updated": ""},
    ],
    "Data Analyst": [
        {"id": 4, "title": "Data Analyst", "location": "Abuja", "snippet": "SQL and Excel dashboards", "link": "https://j/4", "company": "DataCo", "updated": ""},
    ],
}


@pytest.fixture()
def env(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "JOOBLE_API_KEY", "K")
    monkeypatch.setattr(config, "SERPAPI_KEY", "S")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    tmp_db.save_profile(dict(PROFILE))
    calls = {"jooble": [], "serpapi": 0}

    def handler(req):
        u = str(req.url)
        if "jooble" in u:
            kw = json.loads(req.content)["keywords"]
            calls["jooble"].append(kw)
            return httpx.Response(200, json={"jobs": JOBS.get(kw, [])})
        if "serpapi" in u:
            calls["serpapi"] += 1
            return httpx.Response(200, json={"jobs_results": [{"title": "Product Designer", "company_name": "S", "location": "Lagos",
                                                               "job_id": f"s{calls['serpapi']}", "description": "Figma",
                                                               "apply_options": [{"link": "https://s.co/1"}]}]})
        return httpx.Response(404)

    class M(httpx.AsyncClient):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)
    monkeypatch.setattr(sources.httpx, "AsyncClient", M)
    return calls


def jobs_in_db():
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM jobs ORDER BY id")]


def test_manual_search_saves_scores_and_reports_progress(env):
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert state["running"] is False and state["result"]["new"] == 2     # the chef is dropped as irrelevant
    rows = jobs_in_db()
    assert {r["title"] for r in rows} == {"Senior Product Designer", "Product Designer"}
    assert all(r["heur_score"] > 40 and r["score"] == r["heur_score"] for r in rows)
    assert json.loads(rows[0]["match_json"])["breakdown"]["matched_skills"]
    assert state["sources"]["jooble"] == "3 fetched"
    assert state["sources"]["remotive"].startswith("error")               # failures are reported, not hidden
    assert "AI matching" not in state["sources"]                           # no API key -> stage 2 skipped


def test_search_twice_does_not_duplicate(env):
    asyncio.run(pipeline.run_search(trigger="manual"))
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert state["result"]["new"] == 0 and len(jobs_in_db()) == 2


def test_search_without_roles_explains_itself(env, tmp_db):
    tmp_db.save_profile({"roles": []})
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert "Add at least one role" in state["result"]["error"]


def test_ai_reranking_updates_scores_and_caps_deal_breakers(env, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "x")

    def fake(system, user, tool, schema, max_tokens=0):
        out = []
        for j in json.loads(user.split("JOBS:\n")[1]):
            bad = j["title"] == "Product Designer"
            out.append({"id": j["id"], "fit": 95 if not bad else 90, "verdict": "ok", "strengths": ["Figma"],
                        "gaps": [], "deal_breaker": "needs 10+ years" if bad else ""})
        return {"results": out}
    monkeypatch.setattr(matching.llm, "structured", fake)
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert state["result"]["ai_analysed"] == 2
    by = {r["title"]: r for r in jobs_in_db()}
    assert by["Senior Product Designer"]["ai_score"] == 95 and by["Senior Product Designer"]["score"] > 85
    assert by["Product Designer"]["score"] <= 40                            # deal-breaker caps the score
    ai = json.loads(by["Product Designer"]["match_json"])["ai"]
    assert ai["deal_breaker"] == "needs 10+ years" and ai["strengths"] == ["Figma"]


def test_ai_budget_is_respected(env, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(config, "AI_MATCH_MAX", 1)
    seen = []

    def fake(system, user, tool, schema, max_tokens=0):
        ids = [j["id"] for j in json.loads(user.split("JOBS:\n")[1])]
        seen.extend(ids)
        return {"results": [{"id": i, "fit": 80, "verdict": "", "strengths": [], "gaps": [], "deal_breaker": ""} for i in ids]}
    monkeypatch.setattr(matching.llm, "structured", fake)
    asyncio.run(pipeline.run_search(trigger="manual"))
    assert len(seen) == 1


def test_ai_failure_does_not_break_the_search(env, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(matching.llm, "structured", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("quota exceeded")))
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert state["result"]["new"] == 2 and "quota exceeded" in state["result"]["ai_error"]


def test_one_off_search_finds_other_roles_and_keeps_them(env):
    asyncio.run(pipeline.run_search(trigger="manual"))
    state = asyncio.run(pipeline.run_search(query="Data Analyst", location="Abuja", trigger="manual"))
    assert env["jooble"][-1] == "Data Analyst" and state["query"] == "Data Analyst"
    analyst = next(r for r in jobs_in_db() if r["title"] == "Data Analyst")
    assert analyst["query_tag"] == "Data Analyst" and analyst["score"] >= 35
    # a later normal search re-scores everything with the saved roles: the one-off result must survive it
    asyncio.run(pipeline.run_search(trigger="manual"))
    analyst = next(r for r in jobs_in_db() if r["title"] == "Data Analyst")
    assert analyst["score"] >= 35


def test_rescoring_follows_profile_changes(env, tmp_db):
    asyncio.run(pipeline.run_search(trigger="manual"))
    before = {r["title"]: r["score"] for r in jobs_in_db()}
    tmp_db.update_profile({"exclude_keywords": "senior"})
    pipeline.rescore_jobs(tmp_db.get_profile())
    after = {r["title"]: r["score"] for r in jobs_in_db()}
    assert after["Senior Product Designer"] == 0 and after["Product Designer"] == before["Product Designer"]


def test_serpapi_cooldown_is_bypassed_only_by_a_manual_click(env, tmp_db):
    tmp_db.update_profile({"search_engine": "serpapi"})
    tmp_db.set_meta("serpapi_last", str(time.time()))                         # searched a moment ago
    auto = asyncio.run(pipeline.run_search(trigger="auto"))
    assert auto["sources"]["serpapi"].startswith("skipped") and env["serpapi"] == 0
    manual = asyncio.run(pipeline.run_search(trigger="manual"))
    assert manual["sources"]["serpapi"] == "1 fetched" and env["serpapi"] == 1
    assert sources.usage()["serpapi"]["used"] == 1


def test_serpapi_monthly_cap_is_never_exceeded(env, tmp_db, monkeypatch):
    tmp_db.update_profile({"search_engine": "serpapi"})
    skey, _ = tmp_db.usage_keys()
    tmp_db.set_meta(skey, str(config.SERPAPI_MONTHLY_LIMIT))
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert "monthly limit" in state["sources"]["serpapi"] and env["serpapi"] == 0


def test_jooble_daily_cap(env, tmp_db):
    _, jkey = tmp_db.usage_keys()
    tmp_db.set_meta(jkey, str(config.JOOBLE_DAILY_LIMIT))
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert "daily limit" in state["sources"]["jooble"] and env["jooble"] == []


def test_missing_search_key_is_explained(env, monkeypatch):
    monkeypatch.setattr(config, "JOOBLE_API_KEY", "")
    state = asyncio.run(pipeline.run_search(trigger="manual"))
    assert "JOOBLE_API_KEY" in state["sources"]["jooble"]
