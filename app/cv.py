"""CV parsing, per-job tailoring (with a truthfulness guard) and rendering to DOCX + PDF."""
import re
import unicodedata
from pathlib import Path

import pdfplumber
from docx import Document
from docx.shared import Pt, Inches, RGBColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable

from . import llm

CV_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "headline": {"type": "string"},
        "contact": {
            "type": "object",
            "properties": {
                "email": {"type": "string"}, "phone": {"type": "string"},
                "location": {"type": "string"}, "links": {"type": "array", "items": {"type": "string"}},
            },
        },
        "summary": {"type": "string"},
        "skills": {"type": "array", "items": {"type": "string"}},
        "experience": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"}, "company": {"type": "string"},
                    "location": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "company", "bullets"],
            },
        },
        "education": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"degree": {"type": "string"}, "school": {"type": "string"}, "year": {"type": "string"}},
            },
        },
        "certifications": {"type": "array", "items": {"type": "string"}},
        "projects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "description": {"type": "string"}},
            },
        },
    },
    "required": ["name", "experience"],
}


# ------------------------------------------------------------------ reading

def extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        with pdfplumber.open(path) as pdf:
            return "\n".join((p.extract_text() or "") for p in pdf.pages).strip()
    if ext == ".docx":
        d = Document(str(path))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts).strip()
    if ext in (".txt", ".md"):
        return path.read_text(errors="ignore")
    raise ValueError("Upload your CV as PDF, DOCX or TXT")


def parse_cv(raw_text: str) -> dict:
    return llm.structured(
        system=(
            "You convert CV text into structured data. Copy facts exactly as written. "
            "Never invent, infer or embellish anything. If a field is absent, leave it empty."
        ),
        user=f"CV text:\n\n{raw_text[:30000]}",
        tool_name="submit_cv",
        schema=CV_SCHEMA,
        max_tokens=6000,
    )


# ---------------------------------------------------------------- tailoring

TAILOR_SYSTEM = """You are an expert CV writer who tailors a candidate's CV to one specific job.

YOU MAY:
- Rewrite the summary/headline to target this role.
- Reorder sections' content, experience bullets and skills so the most relevant come first.
- Reword bullets to mirror the job's terminology and keywords WHEN the candidate's real work matches.
- Drop or shorten the least relevant bullets to keep the CV to ~2 pages.
- Turn facts the candidate gave in "extra information" into bullets/skills where relevant.

YOU MUST NEVER:
- Invent or exaggerate employers, job titles, dates, degrees, certifications, tools, skills, metrics or achievements.
- Add a skill or technology that does not appear in the original CV or the extra information, even if the job requires it.
- Change company names, job titles, dates or education entries.

Write in plain, ATS-friendly language. Use strong action verbs and keep any real numbers the candidate provided."""


def tailor_cv(base_cv: dict, extra_info: str, job: dict) -> dict:
    user = (
        f"JOB TITLE: {job['title']}\nCOMPANY: {job['company']}\nLOCATION: {job['location']}\n\n"
        f"JOB DESCRIPTION:\n{job['description'][:8000]}\n\n"
        f"CANDIDATE CV (JSON, the only source of truth):\n{llm.dumps(base_cv)}\n\n"
        f"EXTRA INFORMATION FROM CANDIDATE:\n{extra_info or '(none)'}\n\n"
        "Return the tailored CV in the same structure."
    )
    tailored = llm.structured(TAILOR_SYSTEM, user, "submit_cv", CV_SCHEMA, max_tokens=6000)
    return enforce_truthfulness(base_cv, tailored, extra_info)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9+#]", "", (s or "").lower())


def enforce_truthfulness(base: dict, tailored: dict, extra_info: str) -> dict:
    """Programmatic guard: the model is not trusted to keep facts intact."""
    out = dict(tailored)

    # Identity/contact always comes from the original
    out["name"] = base.get("name", tailored.get("name", ""))
    out["contact"] = base.get("contact", tailored.get("contact", {}))
    out["education"] = base.get("education", [])
    out["certifications"] = base.get("certifications", [])

    # Experience: employers, titles and dates must match originals
    base_jobs = {(_norm(e["company"]), _norm(e["title"])): e for e in base.get("experience", [])}
    fixed = []
    for e in tailored.get("experience", []):
        orig = base_jobs.get((_norm(e.get("company", "")), _norm(e.get("title", ""))))
        if orig is None:
            continue  # model invented a role -> drop it
        fixed.append({**e, "company": orig["company"], "title": orig["title"],
                      "location": orig.get("location", ""), "start": orig.get("start", ""),
                      "end": orig.get("end", "")})
    # Make sure no real role was dropped entirely
    kept = {(_norm(e["company"]), _norm(e["title"])) for e in fixed}
    for key, orig in base_jobs.items():
        if key not in kept:
            fixed.append(orig)
    order = {k: i for i, k in enumerate(base_jobs)}
    fixed.sort(key=lambda e: order.get((_norm(e["company"]), _norm(e["title"])), 99))
    out["experience"] = fixed

    # Skills: only keep ones traceable to the CV or the extra info
    haystack = _norm(llm.dumps(base) + (extra_info or ""))
    out["skills"] = [s for s in tailored.get("skills", []) if _norm(s) and _norm(s) in haystack]
    return out


# ---------------------------------------------------------------- rendering

def render_docx(cv: dict, path: Path):
    d = Document()
    sec = d.sections[0]
    sec.left_margin = sec.right_margin = Inches(0.8)
    sec.top_margin = sec.bottom_margin = Inches(0.7)
    st = d.styles["Normal"]
    st.font.name = "Calibri"
    st.font.size = Pt(10.5)

    def heading(txt):
        p = d.add_paragraph()
        r = p.add_run(txt.upper())
        r.bold = True
        r.font.size = Pt(11.5)
        r.font.color.rgb = RGBColor(0x1F, 0x3A, 0x5F)
        p.paragraph_format.space_before = Pt(10)
        p.paragraph_format.space_after = Pt(2)

    p = d.add_paragraph()
    r = p.add_run(cv.get("name", ""))
    r.bold = True
    r.font.size = Pt(20)
    if cv.get("headline"):
        d.add_paragraph(cv["headline"]).runs[0].font.size = Pt(11.5)
    c = cv.get("contact", {})
    line = " | ".join(x for x in [c.get("email"), c.get("phone"), c.get("location"), *(c.get("links") or [])] if x)
    if line:
        d.add_paragraph(line)

    if cv.get("summary"):
        heading("Summary")
        d.add_paragraph(cv["summary"])
    if cv.get("skills"):
        heading("Skills")
        d.add_paragraph(" • ".join(cv["skills"]))
    if cv.get("experience"):
        heading("Experience")
        for e in cv["experience"]:
            p = d.add_paragraph()
            p.paragraph_format.space_after = Pt(0)
            r = p.add_run(f"{e['title']} — {e['company']}")
            r.bold = True
            dates = " – ".join(x for x in [e.get("start"), e.get("end")] if x)
            meta = " | ".join(x for x in [dates, e.get("location")] if x)
            if meta:
                d.add_paragraph(meta).runs[0].italic = True
            for b in e.get("bullets", []):
                d.add_paragraph(b, style="List Bullet")
    if cv.get("projects"):
        heading("Projects")
        for pr in cv["projects"]:
            p = d.add_paragraph()
            p.add_run(pr.get("name", "")).bold = True
            p.add_run(f" — {pr.get('description', '')}")
    if cv.get("education"):
        heading("Education")
        for ed in cv["education"]:
            d.add_paragraph(" — ".join(x for x in [ed.get("degree"), ed.get("school"), ed.get("year")] if x))
    if cv.get("certifications"):
        heading("Certifications")
        for ce in cv["certifications"]:
            d.add_paragraph(ce, style="List Bullet")
    d.save(str(path))


_FONT_SETS = [
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf"),
    ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
     "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf"),
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/ariali.ttf"),
    ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf", "/Library/Fonts/Arial Italic.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
     "/System/Library/Fonts/Supplemental/Arial Italic.ttf"),
]
_UNICODE_FONT = None


def _setup_font() -> bool:
    """Register a Unicode TTF so accents and bullets survive in the PDF and in ATS text extraction."""
    global _UNICODE_FONT
    if _UNICODE_FONT is not None:
        return _UNICODE_FONT
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for reg, bold, ital in _FONT_SETS:
        if Path(reg).exists() and Path(bold).exists() and Path(ital).exists():
            pdfmetrics.registerFont(TTFont("CV", reg))
            pdfmetrics.registerFont(TTFont("CV-B", bold))
            pdfmetrics.registerFont(TTFont("CV-I", ital))
            pdfmetrics.registerFontFamily("CV", normal="CV", bold="CV-B", italic="CV-I", boldItalic="CV-B")
            _UNICODE_FONT = True
            return True
    _UNICODE_FONT = False
    return False


_ASCII_MAP = {"\u2022": "-", "\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "..."}


def _esc(s: str) -> str:
    s = s or ""
    if not _UNICODE_FONT:  # Helvetica fallback only supports Latin-1: fold accents, then drop the rest
        for k, v in _ASCII_MAP.items():
            s = s.replace(k, v)
        s = "".join(ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch))
        s = s.encode("latin-1", "ignore").decode("latin-1")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_pdf(cv: dict, path: Path):
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm, title=f"{cv.get('name', '')} CV")
    uni = _setup_font()
    reg, bld = ("CV", "CV-B") if uni else ("Helvetica", "Helvetica-Bold")
    base = ParagraphStyle("b", fontName=reg, fontSize=10, leading=13.5)
    name = ParagraphStyle("n", parent=base, fontName=bld, fontSize=20, leading=24)
    h = ParagraphStyle("h", parent=base, fontName=bld, fontSize=11, leading=14,
                       textColor="#1F3A5F", spaceBefore=9, spaceAfter=2)
    bullet = ParagraphStyle("bl", parent=base, leftIndent=12, bulletIndent=2, bulletFontName=reg)
    dash, ndash = (" — ", " – ") if uni else (" - ", " - ")

    s = [Paragraph(_esc(cv.get("name", "")), name)]
    if cv.get("headline"):
        s.append(Paragraph(_esc(cv["headline"]), base))
    c = cv.get("contact", {})
    line = " | ".join(x for x in [c.get("email"), c.get("phone"), c.get("location"), *(c.get("links") or [])] if x)
    if line:
        s.append(Paragraph(_esc(line), base))

    def head(t):
        s.append(Paragraph(t.upper(), h))
        s.append(HRFlowable(width="100%", thickness=0.6, color="#1F3A5F", spaceAfter=3))

    if cv.get("summary"):
        head("Summary")
        s.append(Paragraph(_esc(cv["summary"]), base))
    if cv.get("skills"):
        head("Skills")
        s.append(Paragraph(_esc(", ".join(cv["skills"])), base))
    if cv.get("experience"):
        head("Experience")
        for e in cv["experience"]:
            dates = ndash.join(x for x in [e.get("start"), e.get("end")] if x)
            s.append(Paragraph(f"<b>{_esc(e['title'])}</b>{dash}{_esc(e['company'])}", base))
            meta = " | ".join(x for x in [dates, e.get("location")] if x)
            if meta:
                s.append(Paragraph(f"<i>{_esc(meta)}</i>", base))
            for b in e.get("bullets", []):
                s.append(Paragraph(_esc(b), bullet, bulletText="•" if uni else "-"))
            s.append(Spacer(1, 4))
    if cv.get("projects"):
        head("Projects")
        for pr in cv["projects"]:
            s.append(Paragraph(f"<b>{_esc(pr.get('name', ''))}</b>{dash}{_esc(pr.get('description', ''))}", base))
    if cv.get("education"):
        head("Education")
        for ed in cv["education"]:
            s.append(Paragraph(_esc(dash.join(x for x in [ed.get("degree"), ed.get("school"), ed.get("year")] if x)), base))
    if cv.get("certifications"):
        head("Certifications")
        for ce in cv["certifications"]:
            s.append(Paragraph(_esc(ce), bullet, bulletText="•" if uni else "-"))
    doc.build(s)


# ------------------------------------------------------------ user edits (review step)

def _clip(s, n: int) -> str:
    return re.sub(r"[ \t]+", " ", str(s or "")).strip()[:n]


def apply_user_edits(cv: dict, edits: dict, base_cv: dict, extra_info: str = "") -> tuple[dict, list[str]]:
    """Apply the person's own edits from the review screen.
    Editable: headline, summary, skills, and the bullets of each existing role.
    Never editable: name, contact, employers, titles, dates, education (kept from the original CV).
    Returns (new cv, skills that are not found in the CV / extra info so the UI can warn the person)."""
    import json as _json
    out = _json.loads(_json.dumps(cv))
    if "headline" in edits:
        out["headline"] = _clip(edits["headline"], 200)
    if "summary" in edits:
        out["summary"] = _clip(edits["summary"], 1200)
    if isinstance(edits.get("skills"), list):
        seen, skills = set(), []
        for s in edits["skills"]:
            s = _clip(s, 60)
            if s and _norm(s) not in seen:
                seen.add(_norm(s))
                skills.append(s)
        out["skills"] = skills[:40]
    exp = edits.get("experience")
    if isinstance(exp, list) and len(exp) == len(out.get("experience", [])):
        for role, ed in zip(out["experience"], exp):
            if isinstance(ed, dict) and isinstance(ed.get("bullets"), list):
                role["bullets"] = [b for b in (_clip(x, 500) for x in ed["bullets"]) if b][:12]
    hay = _norm(llm.dumps(base_cv) + (extra_info or ""))
    unverified = [s for s in out.get("skills", []) if _norm(s) and _norm(s) not in hay]
    return out, unverified


def reworded_flags(cv: dict, base_cv: dict) -> list[list[bool]]:
    """For every bullet of every role: True if the wording differs from the original CV."""
    originals = {_norm(b) for e in base_cv.get("experience", []) for b in e.get("bullets", [])}
    return [[_norm(b) not in originals for b in e.get("bullets", [])] for e in cv.get("experience", [])]
