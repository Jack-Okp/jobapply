"""The two long-running flows.

APPLY  prepare (read posting, tailor CV, draft cover letter)  ->  [review by you]  ->  submit (fill form, send)
SEARCH query every source, score, save, re-score old jobs, let Claude re-rank the best ones.
"""
import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer

from . import applier, config, cv as cvmod, db, llm, matching, sources

_apply_lock = asyncio.Lock()   # one browser session at a time
_search_lock = asyncio.Lock()
ACTIVE = ("queued", "tailoring", "applying")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40]


def _update_app(app_id: int, **kw):
    kw["updated_at"] = db.now()
    cols = ", ".join(f"{k} = ?" for k in kw)
    with db.connect() as c:
        c.execute(f"UPDATE applications SET {cols} WHERE id = ?", (*kw.values(), app_id))


def _load(app_id: int):
    with db.connect() as c:
        app = c.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        if not app:
            raise LookupError("Application not found")
        job = c.execute("SELECT * FROM jobs WHERE id = ?", (app["job_id"],)).fetchone()
    return dict(app), dict(job)


# =============================================================== APPLY FLOW

class ApplyError(Exception):
    pass


def create_application(job_id: int, review: bool) -> tuple[int, bool]:
    """Returns (application_id, already_open). Enforces the daily safety cap."""
    with db.connect() as c:
        if not c.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
            raise ApplyError("Job not found")
        open_app = c.execute("SELECT id FROM applications WHERE job_id=? AND status IN "
                             "('queued','tailoring','awaiting_review','applying') ORDER BY id DESC", (job_id,)).fetchone()
        if open_app:
            return open_app["id"], True
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        n = c.execute("SELECT COUNT(*) FROM applications WHERE substr(created_at,1,10)=? "
                      "AND status NOT IN ('cancelled','failed')", (today,)).fetchone()[0]
        if n >= config.MAX_APPLICATIONS_PER_DAY:
            raise ApplyError(f"Daily safety limit reached ({config.MAX_APPLICATIONS_PER_DAY} applications today). "
                             "Raise MAX_APPLICATIONS_PER_DAY in .env if this is intended.")
        cur = c.execute("INSERT INTO applications (job_id, status, detail, review_required) VALUES (?, 'queued', 'Queued', ?)",
                        (job_id, 1 if review else 0))
        return cur.lastrowid, False


def _cover_letter_text(cv: dict, job: dict) -> str:
    return llm.text(
        "Write a concise cover letter (170-230 words) for this candidate and job. Use only facts from the CV. "
        "No placeholders, no invented achievements. Plain paragraphs, no heading, end with the candidate's name.",
        f"JOB: {job['title']} at {job['company']}\n{job['description'][:3000]}\n\nCV:\n{llm.dumps(cv)}",
        max_tokens=700)


def _cover_letter_pdf(text: str, name: str, path: Path):
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=22 * mm, rightMargin=22 * mm,
                            topMargin=22 * mm, bottomMargin=20 * mm, title=f"{name} cover letter")
    cvmod._setup_font()
    font = "CV" if cvmod._UNICODE_FONT else "Helvetica"
    st = ParagraphStyle("c", fontName=font, fontSize=10.5, leading=15)
    story = []
    for para in text.split("\n\n"):
        story += [Paragraph(cvmod._esc(para).replace("\n", "<br/>"), st), Spacer(1, 8)]
    doc.build(story)


def render_cv_files(cv: dict, stem: str) -> tuple[Path, Path]:
    pdf, docx = config.OUTPUT_DIR / f"{stem}.pdf", config.OUTPUT_DIR / f"{stem}.docx"
    cvmod.render_pdf(cv, pdf)
    cvmod.render_docx(cv, docx)
    return pdf, docx


async def prepare_application(app_id: int):
    """Step 1: read the posting, tailor the CV, draft the cover letter. Then wait for review, or carry on."""
    app, job = _load(app_id)
    profile = db.get_profile()
    try:
        _update_app(app_id, status="tailoring", detail="Reading the full job description...")
        full = await sources.enrich_description(job)
        if full and full != job.get("description"):
            job["description"] = full
            with db.connect() as c:
                c.execute("UPDATE jobs SET description = ? WHERE id = ?", (full[:12000], job["id"]))

        base = profile.get("base_cv")
        if not base:
            raise RuntimeError("Upload your CV in Setup first.")
        _update_app(app_id, detail="Rewriting your CV for this role...")
        tailored = await asyncio.to_thread(cvmod.tailor_cv, base, profile.get("extra_info", ""), job)

        _update_app(app_id, detail="Writing a cover letter...")
        try:
            letter = await asyncio.to_thread(_cover_letter_text, tailored, job)
        except Exception:
            letter = ""

        stem = f"{_slug(profile.get('full_name') or base.get('name', 'cv'))}-{_slug(job['company'])}-{_slug(job['title'])}-{app_id}"
        pdf, _ = await asyncio.to_thread(render_cv_files, tailored, stem)
        review = {"cv": tailored, "cover_letter": letter, "pdf": pdf.name, "stem": stem}
        _update_app(app_id, cv_path=pdf.name, review_json=json.dumps(review))

        if app["review_required"]:
            _update_app(app_id, status="awaiting_review",
                        detail="Your tailored CV is ready. Review it, then approve to submit.")
            return
        await submit_application(app_id)
    except Exception as e:
        _update_app(app_id, status="failed", detail=f"{type(e).__name__}: {str(e)[:300]}")


async def submit_application(app_id: int):
    """Step 2: open the form, fill it with the approved CV / cover letter, submit."""
    app, job = _load(app_id)
    profile = db.get_profile()
    try:
        review = json.loads(app["review_json"] or "{}")
        if not review.get("cv"):
            raise RuntimeError("Nothing to submit: the tailored CV is missing.")
        _update_app(app_id, status="applying", detail="Opening the application form...")
        cv = review["cv"]
        pdf, _ = await asyncio.to_thread(render_cv_files, cv, review["stem"])   # always the approved version
        files = {"resume": pdf, "cover": None}
        letter = (review.get("cover_letter") or "").strip()
        if letter:
            cover = config.OUTPUT_DIR / f"{review['stem']}-cover.pdf"
            await asyncio.to_thread(_cover_letter_pdf, letter, cv.get("name", ""), cover)
            files["cover"] = cover
        job["cover_letter"] = letter
        async with _apply_lock:
            res = await applier.apply(job, profile, cv, files, config.SHOT_DIR / f"app_{app_id}.png")
        _update_app(app_id, status=res.status, detail=res.detail, screenshot=res.screenshot)
        if res.status in ("submitted", "dry_run"):
            with db.connect() as c:
                c.execute("UPDATE jobs SET status = 'applied' WHERE id = ?", (job["id"],))
    except Exception as e:
        _update_app(app_id, status="failed", detail=f"{type(e).__name__}: {str(e)[:300]}")


def get_review(app_id: int) -> dict:
    app, job = _load(app_id)
    review = json.loads(app["review_json"] or "{}")
    if not review.get("cv"):
        raise ApplyError("No tailored CV yet for this application.")
    profile = db.get_profile()
    base = profile.get("base_cv") or {}
    _, unverified = cvmod.apply_user_edits(review["cv"], {}, base, profile.get("extra_info", ""))
    return {
        "id": app_id, "status": app["status"], "dry_run": config.DRY_RUN,
        "job": {"title": job["title"], "company": job["company"], "url": job["url"], "location": job["location"]},
        "cv": review["cv"], "cover_letter": review.get("cover_letter", ""), "pdf": review["pdf"],
        "reworded": cvmod.reworded_flags(review["cv"], base),
        "original_skills": base.get("skills", []), "unverified_skills": unverified,
    }


def save_review_edits(app_id: int, edits: dict) -> dict:
    app, _ = _load(app_id)
    if app["status"] != "awaiting_review":
        raise ApplyError("This application is not waiting for review.")
    review = json.loads(app["review_json"])
    profile = db.get_profile()
    cv, unverified = cvmod.apply_user_edits(review["cv"], edits, profile.get("base_cv") or {}, profile.get("extra_info", ""))
    review["cv"] = cv
    if "cover_letter" in edits:
        review["cover_letter"] = str(edits["cover_letter"] or "")[:5000]
    render_cv_files(cv, review["stem"])
    _update_app(app_id, review_json=json.dumps(review))
    return {"pdf": review["pdf"], "unverified_skills": unverified,
            "reworded": cvmod.reworded_flags(cv, profile.get("base_cv") or {})}


def cancel_application(app_id: int):
    app, _ = _load(app_id)
    if app["status"] != "awaiting_review":
        raise ApplyError("Only an application waiting for review can be cancelled.")
    _update_app(app_id, status="cancelled", detail="Cancelled during review. Nothing was sent.")


# ============================================================== SEARCH FLOW

SEARCH: dict = {"running": False, "trigger": None, "query": None, "started": None, "finished": None,
                "sources": {}, "result": None}


def search_state() -> dict:
    return {**SEARCH, "sources": dict(SEARCH["sources"]), "usage": sources.usage(),
            "last_refresh": db.get_meta("last_refresh")}


def _save_jobs(jobs: list[dict]) -> int:
    added = 0
    with db.connect() as c:
        for j in jobs:
            cur = c.execute(
                "INSERT OR IGNORE INTO jobs (uid, source, title, company, location, remote, url, apply_url, description, "
                "posted_at, score, heur_score, match_json, query_tag) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (j["uid"], j["source"], j["title"], j["company"], j["location"], j["remote"], j["url"], j["apply_url"],
                 j["description"], j["posted_at"], j["score"], j["heur_score"], j["match_json"], j.get("query_tag", "")))
            added += cur.rowcount
    return added


def rescore_jobs(profile: dict) -> int:
    """Re-run stage 1 on every saved, not-yet-handled job (roles, skills or preferences may have changed)."""
    cands: dict[str, dict] = {}
    n = 0
    with db.connect() as c:
        rows = c.execute("SELECT id, title, company, location, remote, posted_at, description, query_tag, ai_score, match_json "
                         "FROM jobs WHERE status='new' LIMIT 6000").fetchall()
        updates = []
        for r in rows:
            tag = r["query_tag"] or ""
            cand = cands.get(tag) or cands.setdefault(tag, matching.build_candidate(profile, [tag] if tag else None))
            heur, breakdown = matching.heuristic(dict(r), cand)
            try:
                mj = json.loads(r["match_json"] or "{}")
            except ValueError:
                mj = {}
            ai = mj.get("ai")
            deal = bool(ai and ai.get("deal_breaker"))
            mj["breakdown"] = breakdown
            final = 0.0 if breakdown.get("blocked") else matching.combine(heur, r["ai_score"], deal)
            updates.append((heur, final, json.dumps(mj), r["id"]))
        c.executemany("UPDATE jobs SET heur_score=?, score=?, match_json=? WHERE id=?", updates)
        n = len(updates)
    return n


def _store_ai(results: dict[int, dict]):
    with db.connect() as c:
        for jid, r in results.items():
            row = c.execute("SELECT heur_score, match_json FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row:
                continue
            try:
                mj = json.loads(row["match_json"] or "{}")
            except ValueError:
                mj = {}
            mj["ai"] = {k: r[k] for k in ("fit", "verdict", "strengths", "gaps", "deal_breaker")}
            final = matching.combine(row["heur_score"], r["fit"], bool(r["deal_breaker"]))
            c.execute("UPDATE jobs SET ai_score=?, score=?, match_json=? WHERE id=?", (r["fit"], final, json.dumps(mj), jid))


def ai_rank_pending(profile: dict, limit: int) -> int:
    """Claude re-ranks the best not-yet-analysed jobs. Returns how many were analysed."""
    if not config.ANTHROPIC_API_KEY or limit <= 0:
        return 0
    with db.connect() as c:
        rows = c.execute("SELECT id, title, company, location, description FROM jobs WHERE status='new' "
                         "AND ai_score IS NULL AND COALESCE(heur_score,0) >= 50 ORDER BY heur_score DESC LIMIT ?",
                         (limit,)).fetchall()
    if not rows:
        return 0
    cand = matching.build_candidate(profile)
    results = matching.ai_rank([dict(r) for r in rows], profile, cand)
    _store_ai(results)
    return len(results)


def analyze_job(job_id: int) -> dict:
    """On demand: Claude analyses one job, whatever its stage 1 score."""
    if not config.ANTHROPIC_API_KEY:
        raise ApplyError("ANTHROPIC_API_KEY is not set on the server.")
    profile = db.get_profile()
    with db.connect() as c:
        row = c.execute("SELECT id, title, company, location, description FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise ApplyError("Job not found")
    res = matching.ai_rank([dict(row)], profile, matching.build_candidate(profile))
    if job_id not in res:
        raise ApplyError("The AI returned no analysis for this job. Try again.")
    _store_ai(res)
    return res[job_id]


async def _search_body(query, location, trigger) -> dict:
    profile = db.get_profile()
    query = (query or "").strip() or None
    if not query and not profile.get("roles"):
        return {"error": "Add at least one role in Setup, or type a role in the search box."}
    p = dict(profile)
    if trigger == "manual":
        p["_force"] = True                       # an explicit click may use SerpApi even inside its cool-down
    if query:
        p.update(roles=[query], _query_tag=query)
        if location and location.strip():
            p["locations"] = [location.strip()]

    def progress(name, status):
        SEARCH["sources"][name] = status

    jobs, report = await sources.fetch_all(p, on_progress=progress)
    new = await asyncio.to_thread(_save_jobs, jobs)
    rescored = await asyncio.to_thread(rescore_jobs, profile)

    ai_n, ai_note = 0, ""
    if profile.get("ai_matching", True) and config.ANTHROPIC_API_KEY:
        SEARCH["sources"]["AI matching"] = "running"
        try:
            ai_n = await asyncio.to_thread(ai_rank_pending, profile, config.AI_MATCH_MAX)
            SEARCH["sources"]["AI matching"] = f"{ai_n} jobs analysed"
        except Exception as e:
            ai_note = f"{type(e).__name__}: {str(e)[:120]}"
            SEARCH["sources"]["AI matching"] = f"error: {ai_note}"
    db.set_meta("last_refresh", db.now() + " UTC")
    return {"fetched": len(jobs), "new": new, "rescored": rescored, "ai_analysed": ai_n,
            "sources": report, "ai_error": ai_note, "query": query}


async def run_search(query: str | None = None, location: str | None = None, trigger: str = "manual") -> dict:
    """Runs one full search. Safe to call while one is running (returns the current state in that case)."""
    if _search_lock.locked():
        return search_state()
    async with _search_lock:
        SEARCH.update(running=True, trigger=trigger, query=query or None, started=db.now(), finished=None,
                      sources={}, result=None)
        try:
            result = await _search_body(query, location, trigger)
        except Exception as e:
            result = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        SEARCH.update(running=False, finished=db.now(), result=result)
    return search_state()


async def refresh_jobs() -> dict:
    """Compatibility helper: run a search and return its result."""
    await run_search(trigger="manual")
    return SEARCH["result"] or {}


async def daily_loop():
    """Automatic search once a day while the server is running (can be turned off in Setup)."""
    while True:
        now = datetime.now()
        nxt = now.replace(hour=config.DAILY_REFRESH_HOUR, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep(max(60, (nxt - now).total_seconds()))
        try:
            if db.get_profile().get("auto_search", True):
                await run_search(trigger="auto")
        except Exception:
            pass
