import asyncio
import json

import httpx
import pytest

from app import config, sources


def test_scoring_ranks_relevant_jobs_and_drops_others():
    good = {"title": "Senior Product Designer", "description": "Figma user research", "location": "Remote", "remote": 1}
    bad = {"title": "Backend Engineer", "description": "Go", "location": "", "remote": 0}
    assert sources.score_job(good, ["Product Designer"], ["Figma", "User Research"], [], True) >= 90
    assert sources.score_job(bad, ["Product Designer"], ["Figma"], [], True) == 0


def test_blocked_sites_and_ats_detection():
    assert sources.is_blocked("https://www.indeed.com/jobs?q=x")
    assert sources.is_blocked("linkedin.com/jobs")
    assert not sources.is_blocked("https://company.com/careers")
    assert sources.detect_ats("https://boards.greenhouse.io/stripe") == ("greenhouse", "stripe")
    assert sources.detect_ats("jobs.lever.co/acme/123") == ("lever", "acme")
    assert sources.detect_ats("https://jobs.ashbyhq.com/linear") == ("ashby", "linear")


CAREERS = """<nav><a href="/">Home</a></nav><ul>
<li><a href="/jobs/101-product-designer">Product Designer - Lagos</a></li>
<li><a href="/jobs/102-backend-engineer">Backend Engineer (Remote)</a></li>
<li><a href="/privacy">Privacy policy for candidates</a></li><li><a href="/jobs/">View all</a></li></ul>"""
LD = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Senior Product Designer",'
      '"description":"<p>Figma and research</p>","hiringOrganization":{"name":"FinCo"},'
      '"jobLocation":{"address":{"addressLocality":"Lagos"}}}</script>')
RSS = "<rss><channel><item><title><![CDATA[Product Designer]]></title><link>http://x/1</link></item></channel></rss>"


@pytest.mark.parametrize("name,body,titles", [
    ("careers.html", CAREERS, ["Product Designer", "Backend Engineer (Remote)"]),
    ("ld.html", LD, ["Senior Product Designer"]),
    ("feed.xml", RSS, ["Product Designer"]),
])
def test_custom_url_page_types(site, name, body, titles):
    (site["dir"] / name).write_text(body)

    async def go():
        async with httpx.AsyncClient() as c:
            return await sources.custom_url(c, f"{site['url']}/{name}")
    assert [j["title"] for j in asyncio.run(go())] == titles


def test_custom_url_refuses_blocked_site():
    async def go():
        async with httpx.AsyncClient() as c:
            await sources.custom_url(c, "https://www.linkedin.com/jobs/search")
    with pytest.raises(sources.Skipped):
        asyncio.run(go())


def _mock(handler, monkeypatch):
    class M(httpx.AsyncClient):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)
    monkeypatch.setattr(sources.httpx, "AsyncClient", M)


PROFILE = {"roles": ["Product Designer"], "skills": ["Figma"], "locations": ["Lagos"], "remote_ok": True}


def test_jooble_engine(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "JOOBLE_API_KEY", "K")
    def h(req):
        if "jooble" in str(req.url):
            assert json.loads(req.content)["keywords"] == "Product Designer"
            return httpx.Response(200, json={"jobs": [{"id": 1, "title": "Product Designer", "location": "Lagos",
                                                       "snippet": "Figma", "link": "https://j/1", "company": "Acme"}]})
        return httpx.Response(404)
    _mock(h, monkeypatch)
    jobs, rep = asyncio.run(sources.fetch_all({**PROFILE, "search_engine": "jooble"}))
    assert rep["jooble"] == "1 fetched" and "serpapi" not in rep
    assert [j["source"] for j in jobs if j["source"] == "jooble"] == ["jooble"]


def test_serpapi_engine_prefers_employer_link_and_throttles(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "SERPAPI_KEY", "S")
    calls = []
    def h(req):
        if "serpapi" in str(req.url):
            calls.append(1)
            return httpx.Response(200, json={"jobs_results": [{
                "title": "Product Designer", "company_name": "FinCo", "location": "Lagos", "job_id": "a",
                "description": "Figma", "apply_options": [{"link": "https://www.linkedin.com/jobs/view/1"},
                                                          {"link": "https://finco.com/careers/42"}]}]})
        return httpx.Response(404)
    _mock(h, monkeypatch)
    jobs, rep = asyncio.run(sources.fetch_all({**PROFILE, "search_engine": "serpapi"}))
    assert [j["apply_url"] for j in jobs if j["source"] == "serpapi"] == ["https://finco.com/careers/42"]
    _, rep2 = asyncio.run(sources.fetch_all({**PROFILE, "search_engine": "serpapi"}))
    assert rep2["serpapi"].startswith("skipped") and len(calls) == 1  # second run must not spend quota


def test_missing_key_is_skipped_not_crashed(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "JOOBLE_API_KEY", "")
    _mock(lambda r: httpx.Response(404), monkeypatch)
    _, rep = asyncio.run(sources.fetch_all({**PROFILE, "search_engine": "jooble"}))
    assert rep["jooble"].startswith("skipped")
