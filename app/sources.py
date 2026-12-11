"""Job sources. Each fetcher returns a list of normalised job dicts:
{uid, source, title, company, location, remote, url, apply_url, description, posted_at}

Only sources with public, permitted APIs are used. LinkedIn / Indeed / Glassdoor are
deliberately NOT scraped: their terms forbid it and they block automation.
"""
import asyncio
import html
import json
import re
import time
from urllib.parse import urljoin, urlparse
from typing import Callable

import httpx

from . import config, db, matching

UA = {"User-Agent": "JobApplyAssistant/1.0 (personal use)"}
TIMEOUT = httpx.Timeout(25.0)


def strip_html(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


def _job(source, ext_id, title, company, location, remote, url, apply_url, desc, posted):
    return {
        "uid": f"{source}:{ext_id}",
        "source": source,
        "title": (title or "").strip(),
        "company": (company or "").strip(),
        "location": (location or "").strip(),
        "remote": 1 if remote else 0,
        "url": url,
        "apply_url": apply_url or url,
        "description": strip_html(desc)[:12000],
        "posted_at": posted or "",
    }


# ---------------------------------------------------------------- aggregators


class Skipped(Exception):
    """A source was deliberately not queried (e.g. to respect its rate limit)."""


async def remotive(client: httpx.AsyncClient, **_):
    # Remotive's terms: fetch at most ~4 times a day, >2 requests/minute is blocked, credit the source.
    # So: ONE request per refresh (all jobs, filtered locally) and at most one fetch every 6 hours.
    last = db.get_meta("remotive_last")
    if last and time.time() - float(last) < 6 * 3600:
        raise Skipped("Remotive allows about 4 fetches a day; reusing jobs already saved")
    r = await client.get("https://remotive.com/api/remote-jobs")
    r.raise_for_status()
    db.set_meta("remotive_last", str(time.time()))
    return [
        _job("remotive", j["id"], j["title"], j["company_name"], j.get("candidate_required_location"), True,
             j["url"], j["url"], j.get("description"), j.get("publication_date"))
        for j in r.json().get("jobs", [])
    ]


async def arbeitnow(client: httpx.AsyncClient, **_):
    out = []
    for page in (1, 2, 3):
        r = await client.get("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
        r.raise_for_status()
        for j in r.json().get("data", []):
            out.append(_job("arbeitnow", j["slug"], j["title"], j["company_name"], j.get("location"),
                            j.get("remote"), j["url"], j["url"], j.get("description"),
                            str(j.get("created_at", ""))))
    return out


async def remoteok(client: httpx.AsyncClient, **_):
    r = await client.get("https://remoteok.com/api")
    r.raise_for_status()
    out = []
    for j in r.json():
        if not isinstance(j, dict) or "id" not in j:
            continue
        out.append(_job("remoteok", j["id"], j.get("position"), j.get("company"),
                        j.get("location") or "Remote", True, j.get("url"), j.get("apply_url") or j.get("url"),
                        j.get("description"), j.get("date")))
    return out


async def adzuna(client: httpx.AsyncClient, roles: list[str], **_):
    if not (config.ADZUNA_APP_ID and config.ADZUNA_APP_KEY):
        return []
    out = []
    for role in roles:
        r = await client.get(
            f"https://api.adzuna.com/v1/api/jobs/{config.ADZUNA_COUNTRY}/search/1",
            params={"app_id": config.ADZUNA_APP_ID, "app_key": config.ADZUNA_APP_KEY,
                    "what": role, "results_per_page": 50, "content-type": "application/json"},
        )
        r.raise_for_status()
        for j in r.json().get("results", []):
            out.append(_job("adzuna", j["id"], j["title"], (j.get("company") or {}).get("display_name"),
                            (j.get("location") or {}).get("display_name"), False,
                            j["redirect_url"], j["redirect_url"], j.get("description"), j.get("created")))
    return out


# ---------------------------------------------------- company ATS job boards
# These expose public JSON feeds. Add company slugs in Setup -> "Company boards".


async def greenhouse(client: httpx.AsyncClient, slug: str):
    r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
    r.raise_for_status()
    return [
        _job("greenhouse", f"{slug}-{j['id']}", j["title"], slug, (j.get("location") or {}).get("name"),
             "remote" in ((j.get("location") or {}).get("name") or "").lower(),
             j["absolute_url"], j["absolute_url"], html.unescape(j.get("content", "")), j.get("updated_at"))
        for j in r.json().get("jobs", [])
    ]


async def lever(client: httpx.AsyncClient, slug: str):
    r = await client.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    r.raise_for_status()
    out = []
    for j in r.json():
        cat = j.get("categories") or {}
        loc = cat.get("location") or ""
        out.append(_job("lever", f"{slug}-{j['id']}", j["text"], slug, loc,
                        "remote" in (loc.lower() + (j.get("workplaceType") or "")),
                        j["hostedUrl"], j.get("applyUrl") or j["hostedUrl"],
                        j.get("descriptionPlain") or j.get("description"), str(j.get("createdAt", ""))))
    return out


async def ashby(client: httpx.AsyncClient, slug: str):
    r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    r.raise_for_status()
    return [
        _job("ashby", f"{slug}-{j['id']}", j["title"], slug, j.get("location"), j.get("isRemote"),
             j["jobUrl"], j.get("applyUrl") or j["jobUrl"],
             j.get("descriptionPlain") or j.get("descriptionHtml"), j.get("publishedAt"))
        for j in r.json().get("jobs", [])
    ]


ATS: dict[str, Callable] = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}


# ------------------------------------------------- user-supplied URLs (any site)
# Works on: Greenhouse/Lever/Ashby boards (uses their JSON feeds), RSS/Atom feeds, pages with
# schema.org JobPosting data, and ordinary careers pages (job links are detected, JS pages are rendered).

BLOCKED_SITES = ("linkedin.com", "indeed.com", "glassdoor.com")
JOB_HREF = re.compile(r"/(jobs?|careers?|positions?|openings?|vacanc(?:y|ies)|roles?|requisitions?|postings?)/[^/?#]+", re.I)
NOT_JOB_TEXT = re.compile(r"^(apply|learn more|read more|view all|see all|all jobs|jobs|careers|home|login|sign in|"
                          r"search|filter|next|previous|back|share|save|privacy|terms|cookie)\b", re.I)


def is_blocked(url: str) -> bool:
    host = (urlparse(url if "//" in url else "//" + url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in BLOCKED_SITES)


def detect_ats(url: str):
    u = urlparse(url if "//" in url else "//" + url)
    host, parts = (u.hostname or "").lower(), [x for x in u.path.split("/") if x]
    if ("greenhouse.io" in host) and parts:
        return "greenhouse", parts[0] if parts[0] != "embed" else None
    if host == "jobs.lever.co" and parts:
        return "lever", parts[0]
    if host == "jobs.ashbyhq.com" and parts:
        return "ashby", parts[0]
    return None, None


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _jsonld_jobs(page_html: str, base: str) -> list[dict]:
    out = []
    for m in re.finditer(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", page_html, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        for n in _walk(data):
            t = n.get("@type")
            if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                org = n.get("hiringOrganization") or {}
                loc = n.get("jobLocation") or {}
                if isinstance(loc, list):
                    loc = loc[0] if loc else {}
                addr = (loc.get("address") or {}) if isinstance(loc, dict) else {}
                place = ", ".join(x for x in [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry") if isinstance(addr.get("addressCountry"), str) else ""] if x)
                url = urljoin(base, n.get("url") or n.get("sameAs") or base)
                out.append(_job("custom", url, n.get("title"), org.get("name") if isinstance(org, dict) else str(org),
                                place, n.get("jobLocationType") == "TELECOMMUTE", url, url,
                                n.get("description"), n.get("datePosted")))
    return out


def _feed_jobs(text: str, base: str) -> list[dict]:
    out = []
    for m in re.finditer(r"<(item|entry)\b.*?</\1>", text, re.S | re.I):
        blk = m.group(0)
        title = re.search(r"<title[^>]*>(.*?)</title>", blk, re.S | re.I)
        link = re.search(r"<link[^>]*href=[\"']([^\"']+)", blk, re.I) or re.search(r"<link[^>]*>(.*?)</link>", blk, re.S | re.I)
        desc = re.search(r"<(description|summary|content)[^>]*>(.*?)</\1>", blk, re.S | re.I)
        if title and link:
            t = re.sub(r"<!\[CDATA\[|\]\]>", "", title.group(1)).strip()
            url = urljoin(base, link.group(1).strip())
            d = re.sub(r"<!\[CDATA\[|\]\]>", "", desc.group(2)) if desc else ""
            out.append(_job("custom", url, html.unescape(t), urlparse(base).hostname, "", False, url, url, html.unescape(d), ""))
    return out


def _link_jobs(page_html: str, base: str) -> list[dict]:
    out, seen = [], set()
    host = urlparse(base).hostname or ""
    for m in re.finditer(r"<a\b[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", page_html, re.S | re.I):
        href, text = urljoin(base, html.unescape(m.group(1))), strip_html(m.group(2))
        text = re.sub(r"\s+", " ", text).strip()
        if not (6 <= len(text) <= 140) or NOT_JOB_TEXT.match(text) or not JOB_HREF.search(urlparse(href).path):
            continue
        if href in seen or href.rstrip("/") == base.rstrip("/"):
            continue
        seen.add(href)
        out.append(_job("custom", href, text.split(" - ")[0].split("\n")[0][:140], host, "", "remote" in text.lower(), href, href, "", ""))
    return out


async def _render(url: str) -> str:
    """Render JavaScript-heavy pages in a headless browser (public pages only, no logins)."""
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True, args=config.BROWSER_ARGS)
        try:
            pg = await b.new_page()
            await pg.goto(url, wait_until="networkidle", timeout=40000)
            return await pg.content()
        finally:
            await b.close()


async def custom_url(client: httpx.AsyncClient, url: str):
    if "//" not in url:
        url = "https://" + url
    if is_blocked(url):
        raise Skipped("LinkedIn/Indeed/Glassdoor forbid automated access; use their email alerts instead (see README)")
    ats, slug = detect_ats(url)
    if ats and slug:
        return await ATS[ats](client, slug)
    r = await client.get(url)
    r.raise_for_status()
    body = r.text
    jobs = _feed_jobs(body, url) if re.search(r"<(rss|feed)\b", body[:2000], re.I) else []
    jobs = jobs or _jsonld_jobs(body, url) or _link_jobs(body, url)
    if not jobs:  # probably rendered by JavaScript
        try:
            body = await _render(url)
            jobs = _jsonld_jobs(body, url) or _link_jobs(body, url)
        except Exception:
            pass
    uniq = {j["uid"]: j for j in jobs}
    return list(uniq.values())[:300]


async def enrich_description(job: dict) -> str:
    """Listing pages only give titles. Before tailoring, fetch the posting itself for the real description."""
    if len(job.get("description") or "") >= 400:
        return job["description"]
    try:
        async with httpx.AsyncClient(headers=UA, timeout=TIMEOUT, follow_redirects=True) as c:
            r = await c.get(job["url"])
            page = r.text
        ld = _jsonld_jobs(page, job["url"])
        if ld and ld[0]["description"]:
            return ld[0]["description"]
        body = re.search(r"<(main|article)\b.*?</\1>", page, re.S | re.I)
        return strip_html(body.group(0) if body else page)[:8000]
    except Exception:
        return job.get("description") or ""


# ------------------------------------------------------- selectable search engines
# Active one is chosen in Setup (profile["search_engine"]): "jooble" or "serpapi".


def _search_places(profile: dict) -> list[str]:
    places = [x for x in profile.get("locations", []) if x.strip() and x.strip().lower() != "remote"]
    return places[:2] or [profile.get("location") or ""]


async def jooble(client: httpx.AsyncClient, roles: list[str], profile: dict, **_):
    if not config.JOOBLE_API_KEY:
        raise Skipped("JOOBLE_API_KEY is not set in .env")
    _, jkey = db.usage_keys()
    out = []
    for role in roles:
        for place in _search_places(profile):
            if int(db.get_meta(jkey, 0) or 0) >= config.JOOBLE_DAILY_LIMIT:
                if out:
                    return out
                raise Skipped(f"Jooble daily limit ({config.JOOBLE_DAILY_LIMIT}) reached; resets at midnight UTC")
            r = await client.post(f"{config.JOOBLE_API_URL}/{config.JOOBLE_API_KEY}",
                                  json={"keywords": role, "location": place, "page": 1, "ResultOnPage": 50})
            db.incr_meta(jkey)
            if r.status_code == 429:
                raise Skipped("Jooble daily limit reached (resets midnight UTC)")
            r.raise_for_status()
            for j in r.json().get("jobs", []):
                loc = j.get("location") or ""
                out.append(_job("jooble", j.get("id") or j.get("link"), j.get("title"), j.get("company"), loc,
                                "remote" in (loc + " " + (j.get("type") or "")).lower(),
                                j["link"], j["link"], j.get("snippet"), j.get("updated")))
    return out


async def serpapi(client: httpx.AsyncClient, roles: list[str], profile: dict, **_):
    if not config.SERPAPI_KEY:
        raise Skipped("SERPAPI_KEY is not set in .env")
    skey, _ = db.usage_keys()
    used = int(db.get_meta(skey, 0) or 0)
    if used >= config.SERPAPI_MONTHLY_LIMIT:
        raise Skipped(f"SerpApi monthly limit reached ({used}/{config.SERPAPI_MONTHLY_LIMIT}); resets next month. "
                      "Switch to Jooble in Setup.")
    last = db.get_meta("serpapi_last")
    if not profile.get("_force") and last and time.time() - float(last) < config.SERPAPI_MIN_HOURS * 3600:
        raise Skipped(f"SerpApi searched less than {config.SERPAPI_MIN_HOURS:g}h ago; automatic searches reuse saved "
                      f"jobs to protect your quota ({used}/{config.SERPAPI_MONTHLY_LIMIT} used this month). "
                      "Use the Search now button to search anyway.")
    out, ran = [], 0
    for role in roles:
        if used + ran >= config.SERPAPI_MONTHLY_LIMIT:
            break
        place = _search_places(profile)[0]
        params = {"engine": "google_jobs", "q": role, "api_key": config.SERPAPI_KEY}
        if place:
            params["location"] = place
        r = await client.get("https://serpapi.com/search.json", params=params)
        ran += 1
        db.incr_meta(skey)
        r.raise_for_status()
        data = r.json()
        if data.get("error") and "hasn't returned any results" not in data["error"]:
            raise RuntimeError(data["error"][:150])
        for j in data.get("jobs_results", []):
            opts = j.get("apply_options") or []
            # prefer a link on the employer's own site: those can be auto-filled
            direct = next((o["link"] for o in opts if not is_blocked(o.get("link", ""))), None)
            link = direct or (opts[0]["link"] if opts else j.get("share_link", ""))
            if not link:
                continue
            ext = j.get("detected_extensions") or {}
            out.append(_job("serpapi", j.get("job_id") or link, j.get("title"), j.get("company_name"),
                            j.get("location"), ext.get("work_from_home") or "remote" in (j.get("location") or "").lower(),
                            link, link, j.get("description"), ext.get("posted_at")))
    if ran:
        db.set_meta("serpapi_last", str(time.time()))
    return out


def usage() -> dict:
    skey, jkey = db.usage_keys()
    return {"serpapi": {"used": int(db.get_meta(skey, 0) or 0), "limit": config.SERPAPI_MONTHLY_LIMIT, "period": "this month"},
            "jooble": {"used": int(db.get_meta(jkey, 0) or 0), "limit": config.JOOBLE_DAILY_LIMIT, "period": "today"}}


ENGINES = {"jooble": jooble, "serpapi": serpapi}


# ---------------------------------------------------------------- scoring

def score_job(job: dict, roles: list[str], skills: list[str], locations: list[str], remote_ok: bool) -> float:
    """Convenience wrapper around the matching engine (stage 1 score only)."""
    cand = matching.build_candidate({"roles": roles, "skills": skills, "locations": locations, "remote_ok": remote_ok})
    return matching.heuristic(job, cand)[0]


# ---------------------------------------------------------------- orchestrator

MIN_KEEP = 30  # stage-1 scores below this are not stored at all


async def fetch_all(profile: dict, on_progress=None) -> tuple[list[dict], dict]:
    """Query every source concurrently. Returns (scored jobs, per-source report).
    on_progress(name, status) is called when each source starts and finishes (status: running / N fetched / ...)."""
    roles = [r for r in profile.get("roles", []) if r.strip()]
    boards = profile.get("company_boards", [])  # [{"ats": "greenhouse", "slug": "stripe"}]
    report: dict[str, str] = {}
    jobs: list[dict] = []

    def note(name, status):
        report[name] = status
        if on_progress:
            try:
                on_progress(name, status)
            except Exception:
                pass

    async def run(name, coro):
        note(name, "running")
        try:
            res = await coro
        except Skipped as e:
            note(name, f"skipped: {e}")
            return []
        except httpx.HTTPStatusError as e:
            note(name, f"error: the site answered HTTP {e.response.status_code} ({e.request.url.host})")
            return []
        except httpx.RequestError as e:
            note(name, f"error: could not reach {e.request.url.host} ({type(e).__name__})")
            return []
        except Exception as e:
            note(name, f"error: {type(e).__name__}: {str(e)[:120]}")
            return []
        note(name, f"{len(res)} fetched")
        return res

    async with httpx.AsyncClient(headers=UA, timeout=TIMEOUT, follow_redirects=True) as client:
        tasks: dict[str, object] = {
            "remotive": remotive(client),
            "arbeitnow": arbeitnow(client),
            "remoteok": remoteok(client),
            "adzuna": adzuna(client, roles=roles),
        }
        engine = profile.get("search_engine", "jooble")
        if engine in ENGINES and roles:
            tasks[engine] = ENGINES[engine](client, roles=roles, profile=profile)
        for u in profile.get("custom_urls", []):
            if u.strip():
                tasks[f"site:{(urlparse(u if '//' in u else '//' + u).hostname or u)[:40]}"] = custom_url(client, u.strip())
        for b in boards:
            fn = ATS.get(b.get("ats", ""))
            if fn and b.get("slug"):
                tasks[f"{b['ats']}:{b['slug']}"] = fn(client, b["slug"])

        for name in tasks:
            note(name, "waiting")
        batches = await asyncio.gather(*(run(n, c) for n, c in tasks.items()))
        for b in batches:
            jobs.extend(b)

    cand = matching.build_candidate(profile)
    tag = profile.get("_query_tag", "")
    keep = []
    for j in jobs:
        score, breakdown = matching.heuristic(j, cand)
        if score < MIN_KEEP:
            continue
        j["score"] = j["heur_score"] = score
        j["match_json"] = json.dumps({"breakdown": breakdown, "ai": None})
        j["query_tag"] = tag
        keep.append(j)
    return keep, report
