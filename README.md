# JobApply

One-click job applications: finds jobs for your roles every day, rewrites your CV for the specific job
(without inventing anything), fills in the application form and submits it.

## Run it
```bash
pip install -r requirements.txt
playwright install chromium
cp .env.example .env        # add ANTHROPIC_API_KEY
python -m uvicorn app.main:app --port 8000
```
Open http://localhost:8000 then:
1. **Setup**: add roles, upload CV, add extra info, fill the details forms always ask for, Save.
2. **Jobs** -> "Find new jobs now" (also runs automatically every morning while the server is running).
3. Click **Apply** on a job. Watch it in **Applications**: Tailoring CV -> Applying -> Submitted.

## Start in test mode
`DRY_RUN=1` (default) tailors the CV and fills the form but does NOT press submit, so you can inspect
the tailored CV and screenshot first. Set `DRY_RUN=0` in `.env` when you trust it.
Set `HEADLESS=0` to watch the browser (needs a desktop).

## What is real and what has limits
- **Job sources**: Remotive, Arbeitnow, RemoteOK, Adzuna (free key, optional) plus company boards on
  Greenhouse / Lever / Ashby that you add in Setup. LinkedIn, Indeed and Glassdoor are NOT scraped:
  their terms forbid it and they block bots. "The entire internet" is not possible; this covers open feeds.
- **Remotive** terms: max ~4 fetches/day, credit the source (the app links back). Enforced in code.
- **CV tailoring** never changes employers, titles, dates, education, and drops any skill not in your CV
  or extra info (enforced in code, not just prompted).
- **Auto-apply** works on ordinary web forms. It stops and tells you what is needed when: a login/account
  is required, a CAPTCHA appears, or a required answer (salary, visa...) is not in your profile.
  It never guesses facts. Always check "Applications" for status; "Needs you" opens the screenshot.
- Many sites (Workday, LinkedIn Easy Apply, etc.) require accounts and will land in "Needs you".

## Search engines (Setup -> "Search engine")
Pick **Jooble** (default, free ~100 searches/day) or **SerpApi / Google Jobs** (free plan 250 searches/month) and
switch any time. Put the keys in `.env` (`JOOBLE_API_KEY`, `SERPAPI_KEY`); Setup shows whether each key was found.
- Jooble: each country site issues its own key; a key from jooble.org returns US listings only. Request a key from
  your country's Jooble site. If Jooble says your key uses another domain, set `JOOBLE_API_URL` in `.env`.
- SerpApi: one search per role, at most one run per `SERPAPI_MIN_HOURS` (default 20h) to protect the 250/month quota.
  When a listing has several apply links it picks the employer's own site over LinkedIn/Indeed/Glassdoor, since only
  those can be auto-filled.
The free feeds (Remotive etc.), company boards and your own websites are checked in addition to the chosen engine.

## Add any website (Setup -> section 5)
Paste a careers page, company jobs page, RSS feed or a job-board listing page, press **Test it** to see how many
listings were found, then **Add**. Works with Greenhouse/Lever/Ashby links, RSS/Atom, pages with schema.org
JobPosting data, and ordinary pages (job links are detected; JavaScript pages are rendered in a headless browser).
Only public pages, no logins. LinkedIn, Indeed and Glassdoor URLs are refused on purpose.

## Files
- `app/sources.py` job feeds + relevance score  - `app/cv.py` parse / tailor / render PDF+DOCX
- `app/applier.py` Playwright form filler        - `app/pipeline.py` one-click flow + daily refresh
- `app/main.py` API                              - `static/index.html` UI
