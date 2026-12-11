import asyncio
import json
import re
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import auth, config, cv as cvmod, db, pipeline, sources

STATIC = config.BASE_DIR / "static"
_tasks: set[asyncio.Task] = set()


def _spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


@asynccontextmanager
async def lifespan(_: FastAPI):
    if config.HOSTED and len(config.APP_PASSWORD) < 8:
        raise RuntimeError("Hosted mode needs APP_PASSWORD (at least 8 characters). Without it anyone with the link "
                           "could read your CV and apply in your name. Set it and restart.")
    db.init()
    with db.connect() as c:   # anything mid-flight when the server stopped can never finish
        c.execute("UPDATE applications SET status='failed', detail='Interrupted by a server restart. Press Apply again.' "
                  "WHERE status IN ('queued','tailoring','applying')")
    loop_task = _spawn(pipeline.daily_loop())
    yield
    loop_task.cancel()
    for t in list(_tasks):
        t.cancel()


app = FastAPI(title="JobApply", lifespan=lifespan)


# -------------------------------------------------------------- security gate

@app.middleware("http")
async def gate(request: Request, call_next):
    path = request.url.path
    if config.APP_PASSWORD and path not in auth.OPEN_PATHS and not auth.valid_token(request.cookies.get(auth.COOKIE)):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Please log in."}, status_code=401)
        return RedirectResponse("/login")
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if path.startswith("/api/") and "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login")
def login_page():
    return FileResponse(STATIC / "login.html")


class LoginIn(BaseModel):
    password: str = ""


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.post("/api/login")
def login(body: LoginIn, request: Request):
    ip = _client_ip(request)
    wait = auth.limiter.wait_seconds(ip)
    if wait:
        return JSONResponse({"detail": f"Too many attempts. Try again in {wait // 60 + 1} minutes."},
                            status_code=429, headers={"Retry-After": str(wait)})
    if not auth.check_password(body.password):
        auth.limiter.fail(ip)
        return JSONResponse({"detail": "Wrong password."}, status_code=401)
    auth.limiter.reset(ip)
    secure = (config.COOKIE_SECURE == "1" or
              (config.COOKIE_SECURE == "auto" and request.url.scheme == "https"))
    resp = JSONResponse({"ok": True})
    resp.set_cookie(auth.COOKIE, auth.make_token(), max_age=config.SESSION_DAYS * 86400, httponly=True,
                    samesite="lax", secure=secure, path="/")
    return resp


@app.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.get("/api/me")
def me(request: Request):
    return {"auth_required": bool(config.APP_PASSWORD),
            "logged_in": (not config.APP_PASSWORD) or auth.valid_token(request.cookies.get(auth.COOKIE))}


# ------------------------------------------------------------------ profile

PROFILE_FIELDS = {
    "roles", "locations", "remote_ok", "custom_urls", "search_engine", "skills", "company_boards", "extra_info",
    "full_name", "first_name", "last_name", "email", "phone", "location", "linkedin", "github", "website",
    "work_authorization", "requires_sponsorship", "notice_period", "salary_expectation",
    "willing_to_relocate", "years_experience", "earliest_start", "pronouns",
    # matching / behaviour
    "target_level", "exclude_keywords", "avoid_companies", "ai_matching", "auto_search", "review_before_submit",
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
    p["usage"] = sources.usage()
    for k, default in (("review_before_submit", True), ("auto_search", True), ("ai_matching", True), ("target_level", "auto")):
        p.setdefault(k, default)
    p["dry_run"] = config.DRY_RUN
    p["hosted"] = config.HOSTED
    p["last_refresh"] = db.get_meta("last_refresh")
    return p


@app.post("/api/profile")
async def set_profile(body: ProfileIn):
    patch = {k: v for k, v in body.model_dump().items() if k in PROFILE_FIELDS}
    if patch.get("full_name") and not patch.get("first_name"):
        parts = patch["full_name"].split()
        patch["first_name"], patch["last_name"] = parts[0], " ".join(parts[1:])
    db.update_profile(patch)
    # roles / skills / preferences may have changed: refresh every saved job's score in the background
    _spawn(asyncio.to_thread(pipeline.rescore_jobs, db.get_profile()))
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
    _spawn(asyncio.to_thread(pipeline.rescore_jobs, p))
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


class UrlIn(BaseModel):
    url: str


@app.post("/api/test-source")
async def test_source(body: UrlIn):
    """Lets the user check a URL before saving it: how many jobs were found and a sample."""
    import httpx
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


# ------------------------------------------------------------------- search

class SearchIn(BaseModel):
    query: str = ""
    location: str = ""


@app.post("/api/search")
async def start_search(body: SearchIn | None = None):
    """Manual search. Returns at once; poll /api/search/status for live progress."""
    if pipeline.SEARCH["running"]:
        return {**pipeline.search_state(), "already_running": True}
    q = ((body.query if body else "") or "").strip()[:120]
    loc = ((body.location if body else "") or "").strip()[:120]
    pipeline.SEARCH.update(running=True, trigger="manual", query=q or None, started=db.now(), finished=None,
                           sources={}, result=None)
    _spawn(pipeline.run_search(q or None, loc or None, trigger="manual"))
    return pipeline.search_state()


@app.post("/api/refresh")
async def refresh_alias():          # kept so older pages keep working
    return await start_search(None)


@app.get("/api/search/status")
def search_status():
    return pipeline.search_state()


# --------------------------------------------------------------------- jobs

def _job_row(r) -> dict:
    d = dict(r)
    try:
        d["match"] = json.loads(d.pop("match_json") or "{}")
    except ValueError:
        d["match"] = {}
    return d


@app.get("/api/jobs")
def list_jobs(status: str = "new", min_score: float = 35, limit: int = 200, remote: bool = False,
              source: str = "", q: str = "", tag: str | None = None, sort: str = "score"):
    where, params = ["j.status = ?", "j.score >= ?"], [status, min_score]
    if remote:
        where.append("j.remote = 1")
    if source:
        where.append("j.source LIKE ?")
        params.append(source + "%")
    if q:
        where.append("(j.title LIKE ? OR j.company LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if tag is not None:
        where.append("j.query_tag = ?")
        params.append(tag)
    order = "j.id DESC" if sort == "newest" else "j.score DESC, j.id DESC"
    with db.connect() as c:
        rows = c.execute(
            "SELECT j.id, j.title, j.company, j.location, j.remote, j.url, j.source, j.score, j.heur_score, j.ai_score, "
            "j.match_json, j.posted_at, j.found_at, j.query_tag, substr(j.description,1,420) AS snippet, "
            "(SELECT status FROM applications a WHERE a.job_id=j.id ORDER BY a.id DESC LIMIT 1) AS app_status, "
            "(SELECT id FROM applications a WHERE a.job_id=j.id ORDER BY a.id DESC LIMIT 1) AS app_id "
            f"FROM jobs j WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?", (*params, limit)).fetchall()
    return [_job_row(r) for r in rows]


@app.get("/api/jobs/facets")
def job_facets():
    with db.connect() as c:
        srcs = [r[0].split(":")[0] for r in c.execute("SELECT DISTINCT source FROM jobs WHERE status='new'")]
        tags = [r[0] for r in c.execute("SELECT DISTINCT query_tag FROM jobs WHERE status='new' AND query_tag != ''")]
        total = c.execute("SELECT COUNT(*) FROM jobs WHERE status='new'").fetchone()[0]
        shown = c.execute("SELECT COUNT(*) FROM jobs WHERE status='new' AND score >= 35").fetchone()[0]
    return {"sources": sorted(set(srcs)), "tags": sorted(tags), "total": total, "shown": shown}


@app.post("/api/jobs/{job_id}/dismiss")
def dismiss(job_id: int):
    with db.connect() as c:
        c.execute("UPDATE jobs SET status='dismissed' WHERE id=?", (job_id,))
    return {"ok": True}


@app.post("/api/jobs/{job_id}/analyze")
async def analyze(job_id: int):
    """Ask Claude how well this job fits you (strengths, gaps, deal-breakers)."""
    try:
        res = await asyncio.to_thread(pipeline.analyze_job, job_id)
    except pipeline.ApplyError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"AI analysis failed: {type(e).__name__}: {str(e)[:150]}")
    with db.connect() as c:
        row = c.execute("SELECT score, ai_score, heur_score, match_json FROM jobs WHERE id=?", (job_id,)).fetchone()
    return {"score": row["score"], "ai_score": row["ai_score"], "heur_score": row["heur_score"],
            "match": json.loads(row["match_json"] or "{}")}


class ApplyIn(BaseModel):
    review: bool | None = None   # None = use the "Review before submitting" setting


@app.post("/api/jobs/{job_id}/apply")
async def apply_one(job_id: int, body: ApplyIn | None = None):
    p = db.get_profile()
    if not p.get("base_cv"):
        raise HTTPException(400, "Upload your CV in Setup first.")
    if not config.ANTHROPIC_API_KEY:
        raise HTTPException(400, "ANTHROPIC_API_KEY is not set on the server.")
    review = body.review if (body and body.review is not None) else bool(p.get("review_before_submit", True))
    try:
        app_id, existing = pipeline.create_application(job_id, review)
    except pipeline.ApplyError as e:
        raise HTTPException(429 if "limit" in str(e).lower() else 404, str(e))
    if not existing:
        _spawn(pipeline.prepare_application(app_id))
    return {"application_id": app_id, "already_running": existing, "review": review}


# ------------------------------------------------------------- applications

@app.get("/api/applications")
def list_applications():
    with db.connect() as c:
        rows = c.execute(
            "SELECT a.id, a.job_id, a.status, a.detail, a.cv_path, a.screenshot, a.created_at, a.updated_at, "
            "a.review_required, j.title, j.company, j.url FROM applications a JOIN jobs j ON j.id=a.job_id "
            "ORDER BY a.id DESC LIMIT 300").fetchall()
    return [dict(r) for r in rows]


@app.get("/api/applications/{app_id}/review")
def review_get(app_id: int):
    try:
        return pipeline.get_review(app_id)
    except LookupError:
        raise HTTPException(404, "Application not found")
    except pipeline.ApplyError as e:
        raise HTTPException(409, str(e))


class EditsIn(BaseModel):
    model_config = {"extra": "allow"}


def _edits(body: EditsIn) -> dict:
    return {k: v for k, v in body.model_dump().items() if k in ("headline", "summary", "skills", "experience", "cover_letter")}


@app.put("/api/applications/{app_id}/review")
async def review_save(app_id: int, body: EditsIn):
    """Save edits and re-render the PDF so the preview matches what will be sent."""
    try:
        return await asyncio.to_thread(pipeline.save_review_edits, app_id, _edits(body))
    except LookupError:
        raise HTTPException(404, "Application not found")
    except pipeline.ApplyError as e:
        raise HTTPException(409, str(e))


@app.post("/api/applications/{app_id}/approve")
async def review_approve(app_id: int, body: EditsIn | None = None):
    """Approve the (optionally edited) CV: this is the moment the application is actually sent."""
    try:
        if body is not None and _edits(body):
            await asyncio.to_thread(pipeline.save_review_edits, app_id, _edits(body))
        elif (await asyncio.to_thread(pipeline._load, app_id))[0]["status"] != "awaiting_review":
            raise pipeline.ApplyError("This application is not waiting for review.")
    except LookupError:
        raise HTTPException(404, "Application not found")
    except pipeline.ApplyError as e:
        raise HTTPException(409, str(e))
    pipeline._update_app(app_id, status="applying", detail="Approved. Opening the application form...")
    _spawn(pipeline.submit_application(app_id))
    return {"ok": True}


@app.post("/api/applications/{app_id}/cancel")
def review_cancel(app_id: int):
    try:
        pipeline.cancel_application(app_id)
    except LookupError:
        raise HTTPException(404, "Application not found")
    except pipeline.ApplyError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.get("/api/files/{kind}/{name}")
def get_file(kind: str, name: str):
    base = {"cv": config.OUTPUT_DIR, "shot": config.SHOT_DIR}.get(kind)
    if base is None or "/" in name or ".." in name:
        raise HTTPException(404)
    path = base / name
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, headers={"Cache-Control": "no-store"})


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
