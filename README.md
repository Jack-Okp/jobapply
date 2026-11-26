# JobApply

[![CI](https://github.com/Jack-Okp/jobapply/actions/workflows/ci.yml/badge.svg)](https://github.com/Jack-Okp/jobapply/actions/workflows/ci.yml)

One-click job applications. It finds jobs for your roles every day, rewrites your CV for the specific job
(without inventing anything), fills in the application form and submits it.

![Jobs feed with match scores and one-click Apply](docs/screenshots/jobs.png)

*Screenshots use fictional demo data.*

## How it works

1. **Setup:** add the roles you want, upload your CV, add extra facts that are not on your CV, and fill in the
   details forms always ask for (work authorization, notice period, salary...).
2. **Jobs:** every morning (or when you press **Find new jobs now**) it searches and scores jobs against your roles and skills.
3. **Apply:** one click rewrites your CV for that job, opens the application form in a real browser, fills it in
   and submits. Progress and results show up in **Applications**.

![Applications with status, tailored CV and screenshot links](docs/screenshots/applications.png)

## Run it

```bash
pip install -r requirements.txt
playwright install chromium
cp .env.example .env        # add your keys (see below)
python -m uvicorn app.main:app --port 8000
```

Open http://localhost:8000.

**Start in test mode.** `DRY_RUN=1` (the default) tailors the CV and fills the form but does **not** press submit,
so you can check the tailored CV and the screenshot first. Set `DRY_RUN=0` in `.env` when you trust it.
Set `HEADLESS=0` to watch the browser (needs a desktop).

### Keys (`.env`, never committed)

| Key | Needed for | Where |
|---|---|---|
| `ANTHROPIC_API_KEY` | Required. Reads and rewrites your CV, answers form questions. | console.anthropic.com |
| `JOOBLE_API_KEY` | Jooble search engine (free, ~100 searches/day). | your country's Jooble API page |
| `SERPAPI_KEY` | SerpApi / Google Jobs search engine (free plan 250 searches/month). | serpapi.com |
| `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | Optional extra source. | developer.adzuna.com |

## Search engines (Setup → "Search engine")

![Setup page with the search engine switch](docs/screenshots/setup.png)

Pick **Jooble** (default) or **SerpApi / Google Jobs** and switch any time. Setup shows whether each key was found.

- **Jooble:** each country site issues its own key; a key from jooble.org returns US listings only. Request a key
  from your country's Jooble site. If Jooble says your key uses another domain, set `JOOBLE_API_URL` in `.env`.
- **SerpApi:** one search per role, at most one run per `SERPAPI_MIN_HOURS` (default 20h) to protect the free
  250/month quota. When a listing has several apply links it picks the employer's own site over
  LinkedIn/Indeed/Glassdoor, since only those can be auto-filled.

The free feeds (Remotive, Arbeitnow, RemoteOK), company boards and your own websites are checked in addition to the chosen engine.

## Add any website (Setup → section 5)

Paste a careers page, company jobs page, RSS feed or job-board listing page, press **Test it** to see how many
listings were found, then **Add**. It works with Greenhouse/Lever/Ashby links, RSS/Atom, pages with schema.org
JobPosting data, and ordinary pages (job links are detected; JavaScript pages are rendered in a headless browser).
Public pages only, no logins. LinkedIn, Indeed and Glassdoor URLs are refused on purpose.

## What is real and what has limits

- **Job sources:** Jooble, SerpApi, Remotive, Arbeitnow, RemoteOK, Adzuna (optional), Greenhouse/Lever/Ashby boards and
  your own URLs. LinkedIn, Indeed and Glassdoor are **not** scraped: their terms forbid it and they block bots.
  Use their job-alert emails or an official/licensed API instead.
- **Remotive** terms: about 4 fetches a day, credit the source. Enforced in code, and the app links back.
- **CV tailoring** never changes employers, titles, dates, education or contact details, and drops any skill that is
  not in your CV or extra info. This is enforced in code, not just in the prompt.
- **Auto-apply** works on ordinary web forms. It stops and tells you what is needed when a login or account is
  required, a CAPTCHA appears, or a required answer (salary, visa...) is not in your profile. It never guesses facts.
  "Submitted" is only reported when the page shows a confirmation message.
- Many sites (Workday, LinkedIn Easy Apply, etc.) need accounts and will land in **Needs you**.
- You are responsible for what is sent in your name and for following each site's terms. Keep `DRY_RUN=1` until
  you have reviewed real results.

## Develop and test

```bash
pip install -r requirements.txt -r requirements-dev.txt
playwright install chromium
python -m pytest -q
```

The tests run offline. They cover the CV truthfulness guard, scoring, URL parsing, both search engines (with mocked
API responses) and the real browser engine against a local mock application form. GitHub Actions runs the same
tests on every push (`.github/workflows/ci.yml`).

## Project layout

| Path | What it does |
|---|---|
| `app/sources.py` | job sources, search engines, relevance scoring |
| `app/cv.py` | parse, tailor (with truthfulness guard) and render the CV as PDF and DOCX |
| `app/applier.py` | Playwright form filler |
| `app/pipeline.py` | the one-click flow and the daily refresh |
| `app/main.py` | API |
| `static/index.html` | UI |
| `tests/` | offline tests |
