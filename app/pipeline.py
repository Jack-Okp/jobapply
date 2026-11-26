"""One-click pipeline: tailor CV for the job -> render files -> auto-apply -> record result."""
import asyncio
import re
from datetime import datetime, timedelta
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer

from . import applier, config, cv as cvmod, db, llm, sources

_apply_lock = asyncio.Lock()  # one browser session at a time


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40]


def _update_app(app_id: int, **kw):
    kw["updated_at"] = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cols = ", ".join(f"{k} = ?" for k in kw)
    with db.connect() as c:
        c.execute(f"UPDATE applications SET {cols} WHERE id = ?", (*kw.values(), app_id))


def _cover_letter_pdf(text: str, name: str, path: Path):
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=22 * mm, rightMargin=22 * mm,
                            topMargin=22 * mm, bottomMargin=20 * mm, title=f"{name} cover letter")
    st = ParagraphStyle("c", fontName="Helvetica", fontSize=10.5, leading=15)
    story = []
    for para in text.split("\n\n"):
        story += [Paragraph(para.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br/>"), st), Spacer(1, 8)]
    doc.build(story)


def _cover_letter_text(cv: dict, job: dict) -> str:
    return llm.text(
        "Write a concise cover letter (170-230 words) for this candidate and job. Use only facts from the CV. "
        "No placeholders, no invented achievements. Plain paragraphs, no heading, end with the candidate's name.",
        f"JOB: {job['title']} at {job['company']}\n{job['description'][:3000]}\n\nCV:\n{llm.dumps(cv)}",
        max_tokens=700)


def tailor_for_job(job: dict, profile: dict) -> tuple[dict, Path, Path]:
    base = profile.get("base_cv")
    if not base:
        raise RuntimeError("Upload your CV in Setup first.")
    tailored = cvmod.tailor_cv(base, profile.get("extra_info", ""), job)
    stem = f"{_slug(profile.get('full_name') or base.get('name', 'cv'))}-{_slug(job['company'])}-{_slug(job['title'])}"
    pdf, docx = config.OUTPUT_DIR / f"{stem}.pdf", config.OUTPUT_DIR / f"{stem}.docx"
    cvmod.render_pdf(tailored, pdf)
    cvmod.render_docx(tailored, docx)
    return tailored, pdf, docx


async def run_application(app_id: int):
    with db.connect() as c:
        app = dict(c.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone())
        job = dict(c.execute("SELECT * FROM jobs WHERE id = ?", (app["job_id"],)).fetchone())
    profile = db.get_profile()

    try:
        _update_app(app_id, status="tailoring", detail="Reading the full job description...")
        full = await sources.enrich_description(job)
        if full and full != job.get("description"):
            job["description"] = full
            with db.connect() as c:
                c.execute("UPDATE jobs SET description = ? WHERE id = ?", (full[:12000], job["id"]))
        _update_app(app_id, status="tailoring", detail="Rewriting your CV for this role...")
        tailored, pdf, docx = await asyncio.to_thread(tailor_for_job, job, profile)
        _update_app(app_id, cv_path=pdf.name, status="applying", detail="Opening the application form...")

        files = {"resume": pdf}
        async with _apply_lock:
            # cover letter file is only generated if the form turns out to ask for one
            files["cover"] = None
            cover = config.OUTPUT_DIR / (pdf.stem + "-cover.pdf")
            try:
                text = await asyncio.to_thread(_cover_letter_text, tailored, job)
                await asyncio.to_thread(_cover_letter_pdf, text, tailored.get("name", ""), cover)
                files["cover"] = cover
            except Exception:
                pass
            res = await applier.apply(job, profile, tailored, files,
                                      config.SHOT_DIR / f"app_{app_id}.png")

        _update_app(app_id, status=res.status, detail=res.detail, screenshot=res.screenshot)
        if res.status in ("submitted", "dry_run"):
            with db.connect() as c:
                c.execute("UPDATE jobs SET status = 'applied' WHERE id = ?", (job["id"],))
    except Exception as e:
        _update_app(app_id, status="failed", detail=f"{type(e).__name__}: {str(e)[:300]}")


async def refresh_jobs() -> dict:
    profile = db.get_profile()
    if not profile.get("roles"):
        return {"error": "Add at least one role in Setup first."}
    jobs, report = await sources.fetch_all(profile)
    added = 0
    with db.connect() as c:
        for j in jobs:
            cur = c.execute(
                "INSERT OR IGNORE INTO jobs (uid, source, title, company, location, remote, url, apply_url, "
                "description, posted_at, score) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (j["uid"], j["source"], j["title"], j["company"], j["location"], j["remote"], j["url"],
                 j["apply_url"], j["description"], j["posted_at"], j["score"]))
            added += cur.rowcount
            if cur.rowcount == 0:
                c.execute("UPDATE jobs SET score = ? WHERE uid = ? AND status = 'new'", (j["score"], j["uid"]))
    db.set_meta("last_refresh", datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"))
    return {"fetched": len(jobs), "new": added, "sources": report}


async def daily_loop():
    """Runs forever inside the server: refreshes jobs once a day."""
    while True:
        now = datetime.now()
        nxt = now.replace(hour=config.DAILY_REFRESH_HOUR, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep(max(60, (nxt - now).total_seconds()))
        try:
            await refresh_jobs()
        except Exception:
            pass
