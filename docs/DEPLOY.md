# Hosting JobApply

JobApply needs a **long-running server**, a **real browser (Chromium)** and a **persistent disk**. That rules out
Vercel/Netlify-style serverless hosting. Use Docker on any of: a VPS (Hetzner, DigitalOcean, Contabo...), Railway,
Fly.io, or Render (paid plan, for the disk).

> The Docker image has **not been built or run by its author** (no Docker daemon was available). The app was
> verified by running it with the same command and environment the container uses, but expect to fix small things
> on the first build and please report them.

## 1. Quick start (any machine with Docker)

```bash
git clone https://github.com/Jack-Okp/jobapply.git && cd jobapply
cp .env.example .env
# edit .env: APP_PASSWORD, ANTHROPIC_API_KEY, and JOOBLE_API_KEY or SERPAPI_KEY
docker compose up -d --build
```

Open `http://localhost:8000` and sign in with `APP_PASSWORD`.

## 2. Settings (environment variables)

| Variable | Required | Meaning |
|---|---|---|
| `APP_PASSWORD` | **Yes when hosted** (8+ chars) | Login password. The server refuses to start without it. |
| `ANTHROPIC_API_KEY` | Yes | CV parsing, tailoring, AI match re-ranking, form answers. |
| `JOOBLE_API_KEY` / `SERPAPI_KEY` | One of them | Search engines. Switch in Setup. |
| `DRY_RUN` | No (default `1`) | `1` fills forms but does not press submit. Set `0` when you trust it. |
| `MAX_APPLICATIONS_PER_DAY` | No (25) | Safety cap. |
| `AI_MATCH_MAX` | No (24) | Jobs Claude re-ranks per search (cost control). |
| `DAILY_REFRESH_HOUR` | No (7) | Hour of the automatic daily search. |
| `HOST_PORT` | No (8000) | Port on the host (compose). |

Keys are only ever set here, never in the web UI.

## 3. HTTPS (do this before exposing it)

The login cookie and your CV should travel over HTTPS. Put a reverse proxy in front, for example Caddy:

```
jobs.example.com {
    reverse_proxy localhost:8000
}
```

Platforms like Railway, Fly.io and Render provide HTTPS for you.

## 4. Data and backups

Everything (database, CVs, tailored CVs, screenshots) lives in the `/data` volume. Back it up:

```bash
docker run --rm -v jobapply_jobapply-data:/data -v "$PWD":/backup alpine tar czf /backup/jobapply-data.tgz -C /data .
```

## 5. Platform notes

- **Render:** `render.yaml` is an untested blueprint. Persistent disks require a paid instance.
- **Railway / Fly.io:** deploy the Dockerfile, mount a volume at `/data`, set the variables above, health check `/healthz`.
- Run **one** instance only. Background searches and applications run inside the process and use SQLite.

## 6. Limits to know about

- Single user, single password. Not a multi-tenant service.
- Searching and applying use your own API quotas (Jooble ~100/day, SerpApi 250/month, Anthropic credit).
- Auto-apply works on ordinary web forms. Sites that need accounts or CAPTCHAs end up in "Needs you".
- Keep **review before submit** on until you have watched several real applications go through.
