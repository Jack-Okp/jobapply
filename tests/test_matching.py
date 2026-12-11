import json

import pytest

from app import matching as m

PROFILE = {"roles": ["Product Designer"], "skills": ["Figma", "UX research", "Prototyping"], "locations": ["Lagos"],
           "remote_ok": True, "years_experience": "5"}


def job(title, desc="Figma and user research", loc="Lagos, Nigeria", remote=0, posted="", company="Acme"):
    return {"title": title, "description": desc, "location": loc, "remote": remote, "posted_at": posted, "company": company}


@pytest.fixture()
def cand():
    return m.build_candidate(PROFILE)


def score(j, cand):
    return m.heuristic(j, cand)[0]


def test_candidate_level_comes_from_years_or_cv():
    assert m.LEVEL_NAMES[m.build_candidate(PROFILE)["level"]] == "senior"
    cv = {"experience": [{"start": "2025", "end": "Present"}]}   # about one year of experience
    assert m.LEVEL_NAMES[m.build_candidate({"roles": ["x"], "base_cv": cv})["level"]] == "junior"
    assert m.LEVEL_NAMES[m.build_candidate({**PROFILE, "target_level": "lead"})["level"]] == "lead"


def test_exact_role_beats_related_beats_unrelated(cand):
    exact = score(job("Senior Product Designer"), cand)
    related = score(job("UX Designer"), cand)
    unrelated = score(job("Backend Engineer", "Go and figma"), cand)
    assert exact > related > unrelated == 0


def test_head_noun_stops_false_matches(cand):
    """'Product Marketing Manager' shares only the word 'product' with 'Product Designer'."""
    assert score(job("Product Marketing Manager"), cand) < 45


def test_plain_manager_is_not_lead_level():
    assert m.job_level("Marketing Manager") is None
    assert m.job_level("Lead Designer") == 4
    assert m.job_level("Head of Design") == 5
    assert m.job_level("Junior Product Designer") == 1


def test_seniority_mismatch_lowers_score(cand):
    assert score(job("Senior Product Designer"), cand) > score(job("Junior Product Designer"), cand)


def test_skill_aliases_and_word_boundaries():
    c = m.build_candidate({"roles": ["Frontend Developer"], "skills": ["JavaScript", "Node.js", "C#"]})
    assert score(job("Frontend Developer", "We use JS and nodejs daily"), c) > score(job("Frontend Developer", "We use Java"), c)
    # 'go' must not match inside 'google'; 'c#' must not match 'c'
    c2 = m.build_candidate({"roles": ["Engineer"], "skills": ["Go"]})
    assert m.heuristic(job("Engineer", "google cloud"), c2)[1]["matched_skills"] == []


def test_location_and_remote(cand):
    lagos = m.heuristic(job("Product Designer", loc="Lagos"), cand)[1]["location"]
    berlin = m.heuristic(job("Product Designer", loc="Berlin"), cand)[1]["location"]
    remote = m.heuristic(job("Product Designer", loc="Anywhere", remote=1), cand)[1]["location"]
    assert lagos == 1.0 and remote == 1.0 and berlin < 0.3


def test_remote_only_candidate_penalises_onsite_elsewhere():
    c = m.build_candidate({**PROFILE, "remote_ok": False})
    assert m.heuristic(job("Product Designer", loc="Berlin", remote=1), c)[1]["location"] == 0.3


def test_freshness_parsing():
    assert m.parse_age_days("3 days ago") == 3
    assert m.parse_age_days("30+ days ago") == 30
    assert m.parse_age_days("2 weeks ago") == 14
    assert m.parse_age_days("1700000000000") > 100       # unix milliseconds
    assert m.parse_age_days("garbage") is None and m.parse_age_days("") is None
    assert m.heuristic(job("Product Designer", posted="1 day ago"), m.build_candidate(PROFILE))[1]["freshness"] == 1.0


def test_hard_filters():
    c = m.build_candidate({**PROFILE, "exclude_keywords": "unpaid, commission only", "avoid_companies": "ShadyCo"})
    s, b = m.heuristic(job("Product Designer", "This is an unpaid internship"), c)
    assert s == 0 and "unpaid" in b["blocked"]
    s, b = m.heuristic(job("Product Designer", company="ShadyCo Ltd"), c)
    assert s == 0 and "avoid" in b["blocked"]
    assert m.heuristic(job("Product Designer", "paid role"), c)[0] > 0


def test_years_estimated_from_cv_dates():
    cv = {"experience": [{"start": "Jan 2018", "end": "2020"}, {"start": "2020", "end": "Present"}]}
    assert m.years_from_cv(cv) >= 8


def test_combine_caps_deal_breakers():
    assert m.combine(80, None) == 80
    assert m.combine(80, 90) == 86.5
    assert m.combine(95, 95, deal_breaker=True) == 40


def test_ai_rank_batches_and_sanitises(monkeypatch, cand):
    calls = []

    def fake(system, user, tool, schema, max_tokens=0):
        calls.append(user)
        ids = [j["id"] for j in json.loads(user.split("JOBS:\n")[1])]
        return {"results": [{"id": i, "fit": 250, "verdict": "x" * 500, "strengths": list("abcdef"), "gaps": [],
                             "deal_breaker": ""} for i in ids] + [{"id": 9999, "fit": 10, "verdict": "", "strengths": [],
                                                                    "gaps": [], "deal_breaker": ""}]}
    monkeypatch.setattr(m.llm, "structured", fake)
    jobs = [{"id": i, "title": "t", "company": "c", "location": "l", "description": "d"} for i in range(1, 11)]
    out = m.ai_rank(jobs, PROFILE, cand, batch=4)
    assert len(calls) == 3 and set(out) == set(range(1, 11))   # 10 jobs in batches of 4; unknown id 9999 ignored
    assert out[1]["fit"] == 100 and len(out[1]["verdict"]) <= 200 and len(out[1]["strengths"]) == 3
