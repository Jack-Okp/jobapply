# JobApply

[![CI](https://github.com/Jack-Okp/jobapply/actions/workflows/ci.yml/badge.svg)](https://github.com/Jack-Okp/jobapply/actions/workflows/ci.yml)

One-click job applications. It finds jobs for your roles every day, rewrites your CV for the specific job
(without inventing anything), fills in the application form and submits it.

![Jobs feed with match scores and one-click Apply](docs/screenshots/jobs.png)

*Screenshots use fictional demo data.*

## How it works

1. **Setup:** add the roles you want, upload your CV, add extra facts that are not on your CV, and fill in the
   details forms always ask for (work authorization, notice period, salary...).
2. **Jobs:** press **Search now** (it also searches every morning while the server runs). Each source reports live
   progress, and every job gets a match score with a "Why 96%?" breakdown.
3. **Review & apply:** one click rewrites your CV and cover letter for that job. Nothing is sent yet: you read the
   tailored CV, edit it, preview the PDF and press **Approve & submit**. Then it fills in the form and submits.

![Jobs feed with match scores and live search](docs/screenshots/jobs.png)

*Screenshots use fictional demo data.*

### Review before submit

![Review dialog: edit the tailored CV, preview the PDF, approve](docs/screenshots/review.png)

The review step shows what changed against your original CV (reworded vs original). You can edit the headline,
summary, skills and bullet points. Names, employers, titles, dates and education are locked, and a skill you add that
is not in your CV or extra info is flagged. Turn the step off in Setup for true one-click applying.

### Advanced matching

Two stages. Stage 1 is instant and explainable: title (38%), skills (27%), seniority (15%), location (12%),
freshness (8%), plus hard filters for words you exclude and companies you avoid. Stage 2: Claude reads your top jobs
against your CV and returns strengths, gaps and deal-breakers (final = 35% stage 1 + 65% AI; a deal-breaker caps the
score at 40). Filter by score, source, search, remote and sort order.

### Manual search

**Search now** runs a search on demand with live per-source progress and usage counters (Jooble daily, SerpApi
monthly). A one-off search lets you try another role or location without changing your profile. A manual click
bypasses SerpApi's cool-down but never its monthly cap.

![Applications with status, review button and tailored CV links](docs/screenshots/applications.png)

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

## Host it with Docker

```bash
cp .env.example .env     # set APP_PASSWORD, ANTHROPIC_API_KEY and a search key
docker compose up -d --build
```

Hosted mode **requires a login password** (otherwise anyone with the link could read your CV and apply in your
name) and refuses to start without one. See [docs/DEPLOY.md](docs/DEPLOY.md) for HTTPS, backups and platform notes.
The image has not been built by the author (no Docker daemon was available), so report any first-build problems.

## Search engines (Setup → "Search engine")

![Setup page with the search engine switch](docs/screenshots/setup.png)

Pick **Jooble** (default) or **SerpApi / Google Jobs** and switch any time. Setup shows whether each key was found.

- **Jooble:** each country site issues its own key; a key from jooble.org returns US listings only. Request a key
  from your country's Jooble site. If Jooble says your key uses another domain, set `JOOBLE_API_URL` in `.env`.
- **SerpApi:** one search per role, at most one run per `SERPAPI_MIN_HOURS` (default 20h) to protect the free
  250/month quota. When a listing has several apply links it picks the employer's own site over
  LinkedIn/Indeed/Glassdoor, since only those can be auto-filled.

The free feeds (Remotive, Arbeitnow, RemoteOK), company boards and your own websites are checked in addition to the chosen engine.

## Add any website (Setup, "custom URLs")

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

The tests run offline (65). They cover the CV truthfulness guard, matching, manual search, both search engines (mocked
API responses), the review flow, login and rate limiting, the real UI in headless Chromium, and the form filler
against a local mock application form. GitHub Actions runs the same
tests on every push (`.github/workflows/ci.yml`).

## Project layout

| Path | What it does |
|---|---|
| `app/sources.py` | job sources, search engines, relevance scoring |
| `app/cv.py` | parse, tailor (with truthfulness guard) and render the CV as PDF and DOCX |
| `app/applier.py` | Playwright form filler |
| `app/matching.py` | two-stage job matching |
| `app/pipeline.py` | search, review and apply flows, daily refresh |
| `app/auth.py` | password login for hosted mode |
| `app/main.py` | API |
| `static/index.html` | UI |
| `tests/` | offline tests |
