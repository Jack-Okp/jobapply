import asyncio
import re
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, cv as cvmod, db, pipeline

STATIC = config.BASE_DIR / "static"
_tasks: set[asyncio.Task] = set()


def _spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    # Anything left "in progress" from a previous run can never finish; mark it.
    with db.connect() as c:
        c.execute("UPDATE applications SET status='failed', detail='Interrupted by a server restart.' "
                  "WHERE status IN ('queued','tailoring','applying')")
    _spawn(pipeline.daily_loop())
    yield


app = FastAPI(title="JobApply", lifespan=lifespan)


# ------------------------------------------------------------------ profile

PROFILE_FIELDS = {
    "roles", "locations", "remote_ok", "custom_urls", "search_engine", "skills", "company_boards", "extra_info",
    "full_name", "first_name", "last_name", "email", "phone", "location", "linkedin", "github", "website",
    "work_authorization", "requires_sponsorship", "notice_period", "salary_expectation",
    "willing_to_relocate", "years_experience", "earliest_start", "pronouns",
}


class ProfileIn(BaseModel):
    model_config = {"extra": "allow"}


@app.get("/api/profile")
def get_profile():
    p = db.get_profile()
    p["has_cv"] = bool(p.get("base_cv"))
    p.pop("base_cv", None)
    p["ai_configured"] = bool(config.ANTHROPIC_API_KEY)
    p["search_engine"] = p.get("search_engine") or "jooble"
    p["engine_keys"] = {"jooble": bool(config.JOOBLE_API_KEY), "serpapi": bool(config.SERPAPI_KEY)}
    p["dry_run"] = config.DRY_RUN
    p["last_refresh"] = db.get_meta("last_refresh")
    return p


@app.post("/api/profile")
def set_profile(body: ProfileIn):
    patch = {k: v for k, v in body.model_dump().items() if k in PROFILE_FIELDS}
    if "full_name" in patch and patch["full_name"] and not patch.get("first_name"):
        parts = patch["full_name"].split()
        patch["first_name"], patch["last_name"] = parts[0], " ".join(parts[1:])
    db.update_profile(patch)
    return {"ok": True}


def _save_upload(f: UploadFile) -> Path:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", f.filename or "upload")
    dest = config.UPLOAD_DIR / name
    with dest.open("wb") as out:
        shutil.copyfileobj(f.file, out)
    return dest


@app.post("/api/cv")
async def upload_cv(file: UploadFile = File(...)):
    dest = _save_upload(file)
    try:
        raw = await asyncio.to_thread(cvmod.extract_text, dest)
        if len(raw) < 100:
            raise HTTPException(400, "Could not read text from that file. If it is a scanned image, upload a text-based PDF or DOCX.")
        parsed = await asyncio.to_thread(cvmod.parse_cv, raw)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}")
    p = db.get_profile()
    p["base_cv"] = parsed
    c = parsed.get("contact", {})
    links = c.get("links") or []
    defaults = {
        "full_name": parsed.get("name", ""),
        "first_name": (parsed.get("name", "").split() or [""])[0],
        "last_name": " ".join(parsed.get("name", "").split()[1:]),
        "email": c.get("email", ""), "phone": c.get("phone", ""), "location": c.get("location", ""),
        "linkedin": next((l for l in links if "linkedin" in l.lower()), ""),
        "github": next((l for l in links if "github" in l.lower()), ""),
        "website": next((l for l in links if not re.search("linkedin|github", l, re.I)), ""),
    }
    for k, v in defaults.items():
        if not p.get(k):
            p[k] = v
    if not p.get("skills"):
        p["skills"] = parsed.get("skills", [])[:25]
    db.save_profile(p)
    return {"ok": True, "name": parsed.get("name"), "roles_found": len(parsed.get("experience", [])),
            "skills_found": len(parsed.get("skills", []))}


@app.post("/api/extra")
async def upload_extra(file: UploadFile = File(...)):
    """Extra info that is not on the CV (reference letter, achievements doc, project notes...)."""
    dest = _save_upload(file)
    try:
        text = await asyncio.to_thread(cvmod.extract_text, dest)
    except Exception as e:
        raise HTTPException(400, str(e))
    p = db.get_profile()
    p["extra_info"] = ((p.get("extra_info") or "") + f"\n\n--- {file.filename} ---\n{text[:15000]}").strip()
    db.save_profile(p)
    return {"ok": True, "chars": len(text)}


# --------------------------------------------------------------------- jobs

class UrlIn(BaseModel):
    url: str


@app.post("/api/test-source")
async def test_source(body: UrlIn):
    """Lets the user check a URL before saving it: how many jobs were found and a sample."""
    import httpx
    from . import sources
    if sources.is_blocked(body.url):
        return {"ok": False, "message": "LinkedIn, Indeed and Glassdoor forbid automated access, so they can't be added "
                                        "as a URL. Use their job-alert emails instead (see the README)."}
    try:
        async with httpx.AsyncClient(headers=sources.UA, timeout=sources.TIMEOUT, follow_redirects=True) as c:
            jobs = await sources.custom_url(c, body.url)
    except Exception as e:
        return {"ok": False, "message": f"Could not read that page: {type(e).__name__}: {str(e)[:150]}"}
    if not jobs:
        return {"ok": False, "message": "No job listings found on that page. Try the page that lists all openings."}
    return {"ok": True, "count": len(jobs), "sample": [{"title": j["title"], "url": j["url"]} for j in jobs[:5]]}


@app.post("/api/refresh")
async def refresh():
    return await pipeline.refresh_jobs()


@app.get("/api/jobs")
def list_jobs(status: str = "new", min_score: float = 35, limit: int = 200):
    with db.connect() as c:
        rows = c.execute(
            "SELECT j.id, j.title, j.company, j.location, j.remote, j.url, j.source, j.score, j.posted_at, j.status, "
            "substr(j.description,1,400) AS snippet, "
            "(SELECT status FROM applications a WHERE a.job_id=j.id ORDER BY a.id DESC LIMIT 1) AS app_status "
            "FROM jobs j WHERE j.status = ? AND j.score >= ? ORDER BY j.score DESC, j.id DESC LIMIT ?",
            (status, min_score, limit)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/jobs/{job_id}/dismiss")
def dismiss(job_id: int):
    with db.connect() as c:
        c.execute("UPDATE jobs SET status='dismissed' WHERE id=?", (job_id,))
    return {"ok": True}


@app.post("/api/jobs/{job_id}/apply")
async def apply_one(job_id: int):
    p = db.get_profile()
    if not p.get("base_cv"):
        raise HTTPException(400, "Upload your CV in Setup first.")
    if not config.ANTHROPIC_API_KEY:
        raise HTTPException(400, "ANTHROPIC_API_KEY is not set on the server.")
    with db.connect() as c:
        if not c.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
            raise HTTPException(404, "Job not found")
        running = c.execute("SELECT id FROM applications WHERE job_id=? AND status IN ('queued','tailoring','applying')",
                            (job_id,)).fetchone()
        if running:
            return {"application_id": running["id"], "already_running": True}
        cur = c.execute("INSERT INTO applications (job_id, status, detail) VALUES (?, 'queued', 'Queued')", (job_id,))
        app_id = cur.lastrowid
    _spawn(pipeline.run_application(app_id))
    return {"application_id": app_id}


@app.get("/api/applications")
def list_applications():
    with db.connect() as c:
        rows = c.execute(
            "SELECT a.id, a.job_id, a.status, a.detail, a.cv_path, a.screenshot, a.created_at, a.updated_at, "
            "j.title, j.company, j.url FROM applications a JOIN jobs j ON j.id=a.job_id ORDER BY a.id DESC LIMIT 300"
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/files/{kind}/{name}")
def get_file(kind: str, name: str):
    base = {"cv": config.OUTPUT_DIR, "shot": config.SHOT_DIR}.get(kind)
    if base is None or "/" in name or ".." in name:
        raise HTTPException(404)
    path = base / name
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
