"""Job matching in two stages.

Stage 1 (free, instant, explainable): every job gets a 0-100 score built from five weighted factors:
  title fit 38% . skills 27% . seniority 15% . location/remote 12% . freshness 8%
plus hard filters (excluded keywords, avoided companies). The factor breakdown is stored so the UI can
show *why* a job scored what it did.

Stage 2 (Claude, optional): the best candidates are re-read against your CV. Claude returns a fit score,
concrete strengths, gaps and deal-breakers (e.g. "requires 10+ years"). Final score = 35% stage 1 + 65% stage 2,
capped at 40 when a deal-breaker is found.
"""
import json
import re
from datetime import datetime, timezone

from . import llm

WEIGHTS = {"title": 0.38, "skills": 0.27, "seniority": 0.15, "location": 0.12, "freshness": 0.08}

# ----------------------------------------------------------------- vocabulary

_ALIAS_GROUPS = [
    ["javascript", "js", "ecmascript"], ["typescript", "ts"], ["node.js", "nodejs", "node js", "node"],
    ["react", "reactjs", "react.js"], ["vue", "vuejs", "vue.js"], ["angular", "angularjs"],
    ["python", "py"], ["golang", "go lang"], ["c#", "csharp", "c sharp"], [".net", "dotnet", "asp.net"],
    ["postgresql", "postgres", "psql"], ["mongodb", "mongo"], ["mysql"], ["sql", "structured query language"],
    ["kubernetes", "k8s"], ["docker", "containers", "containerization"], ["aws", "amazon web services"],
    ["gcp", "google cloud", "google cloud platform"], ["azure", "microsoft azure"],
    ["ci/cd", "cicd", "continuous integration", "continuous delivery", "continuous deployment"],
    ["machine learning", "ml"], ["artificial intelligence", "ai"], ["natural language processing", "nlp"],
    ["user experience", "ux"], ["user interface", "ui"], ["ux research", "user research", "usability testing",
                                                          "usability research", "user testing"],
    ["figma"], ["sketch"], ["adobe xd", "xd"], ["prototyping", "prototypes", "wireframing", "wireframes"],
    ["design systems", "design system"], ["product management", "product manager"],
    ["project management", "project manager"], ["agile", "scrum", "kanban"],
    ["search engine optimization", "seo"], ["search engine marketing", "sem"], ["social media", "social media marketing"],
    ["customer relationship management", "crm"], ["salesforce", "sfdc"], ["hubspot"],
    ["business intelligence", "bi"], ["power bi", "powerbi"], ["tableau"], ["excel", "microsoft excel", "spreadsheets"],
    ["data analysis", "data analytics", "analytics"], ["data science", "data scientist"],
    ["rest api", "rest apis", "restful", "api", "apis"], ["graphql"], ["git", "github", "gitlab", "version control"],
    ["quickbooks"], ["financial modeling", "financial modelling"], ["accounting", "bookkeeping"],
    ["customer success", "customer support", "customer service"], ["b2b"], ["saas"], ["fintech", "financial technology"],
    ["copywriting", "copywriter", "content writing"], ["content marketing", "content strategy"],
    ["stakeholder management", "stakeholder engagement"], ["a/b testing", "ab testing", "experimentation"],
]
_CANON: dict[str, str] = {}
_VARIANTS: dict[str, list[str]] = {}
for _g in _ALIAS_GROUPS:
    for _v in _g:
        _CANON[_v] = _g[0]
    _VARIANTS[_g[0]] = _g

# Words that mean the same thing in a job title (applied to both the role you typed and the job title)
_TITLE_SYN = {"developer": "engineer", "programmer": "engineer", "swe": "engineer", "dev": "engineer",
              "sde": "engineer", "designer": "designer", "analyst": "analyst", "associate": "specialist",
              "coordinator": "specialist", "executive": "specialist", "consultant": "specialist",
              "frontend": "front", "backend": "back", "fullstack": "full", "ux": "ux", "ui": "ui"}
_TITLE_NOISE = {"and", "or", "the", "a", "an", "of", "for", "to", "in", "at", "with", "remote", "hybrid", "onsite",
                "i", "ii", "iii", "iv", "temporary", "contract", "full", "time", "part", "new", "urgent", "hiring",
                "m", "f", "d", "w", "x", "mf", "fm"}

# (level number, label, title regex) - first match wins, checked from most to least senior
LEVELS = [
    (6, "executive", r"\b(chief|cxo|ceo|cto|cfo|coo|cmo|vp|vice president|president|svp|evp)\b"),
    (5, "director", r"\b(director|head of|general manager|gm)\b"),
    (4, "lead", r"\b(lead|principal|staff|architect|supervisor|team lead)\b"),
    (3, "senior", r"\b(senior|sr\.?|snr|expert|experienced)\b"),
    (1, "junior", r"\b(junior|jr\.?|entry[- ]level|graduate|trainee|apprentice|associate)\b"),
    (0, "intern", r"\b(intern|internship|student|placement|volunteer)\b"),
]
LEVEL_NAMES = {0: "intern", 1: "junior", 2: "mid", 3: "senior", 4: "lead", 5: "director", 6: "executive"}
TARGET_LEVELS = {"junior": 1, "mid": 2, "senior": 3, "lead": 4, "director": 5}


# ------------------------------------------------------------------ helpers

def canon(term: str) -> str:
    t = re.sub(r"\s+", " ", (term or "").strip().lower())
    return _CANON.get(t, t)


def _term_regex(variants: list[str]) -> re.Pattern:
    alts = "|".join(re.escape(v) for v in sorted(set(variants), key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9+#.]){'(?:' + alts + ')'}(?![a-z0-9+#])", re.I)


def _ordered_tokens(s: str) -> list[str]:
    out = []
    for t in re.findall(r"[a-z0-9+#]+", (s or "").lower()):
        if t in _TITLE_NOISE or len(t) < 2:
            continue
        t = _TITLE_SYN.get(t, t)
        if len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


def title_tokens(s: str) -> set[str]:
    return set(_ordered_tokens(s))


_LEVEL_WORDS = {"senior", "sr", "snr", "junior", "jr", "lead", "principal", "staff", "head", "chief", "intern",
                "internship", "graduate", "trainee", "entry", "level", "associate"}


def role_tokens(s: str) -> set[str]:
    """Tokens that describe the *kind* of work (seniority words removed)."""
    return {t for t in title_tokens(s) if t not in _LEVEL_WORDS}


def role_head(role: str) -> str:
    """The noun that says what the job *is* (designer, engineer, manager...): the last meaningful word."""
    toks = [t for t in _ordered_tokens(role) if t not in _LEVEL_WORDS]
    return toks[-1] if toks else ""


def job_level(title: str) -> int | None:
    t = (title or "").lower()
    for lvl, _name, rx in LEVELS:
        if re.search(rx, t):
            return lvl
    return None


def years_from_cv(cv: dict | None) -> float | None:
    """Rough years of experience: earliest start year to latest end year (or now)."""
    if not cv:
        return None
    now_y = datetime.now(timezone.utc).year
    starts, ends = [], []
    for e in cv.get("experience", []) or []:
        s = re.findall(r"(?:19|20)\d{2}", str(e.get("start", "")))
        en = re.findall(r"(?:19|20)\d{2}", str(e.get("end", "")))
        if s:
            starts.append(int(s[0]))
        if en:
            ends.append(int(en[-1]))
        elif s and re.search(r"present|current|now|date", str(e.get("end", "")), re.I):
            ends.append(now_y)
    if not starts:
        return None
    return float(max(0, (max(ends) if ends else now_y) - min(starts)))


def level_from_years(y: float | None) -> int:
    if y is None:
        return 2
    if y < 2:
        return 1
    if y < 5:
        return 2
    if y < 9:
        return 3
    return 4


def parse_age_days(posted) -> float | None:
    """Accepts ISO dates, unix seconds/milliseconds, and phrases like '3 days ago' / '30+ days ago'."""
    if posted in (None, "", 0):
        return None
    s = str(posted).strip().lower()
    m = re.match(r"(\d+)\+?\s*(hour|day|week|month)s?\s*ago", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return n * {"hour": 1 / 24, "day": 1, "week": 7, "month": 30}[unit]
    if s in ("just posted", "today", "new"):
        return 0.0
    if s == "yesterday":
        return 1.0
    try:
        if re.fullmatch(r"\d{9,13}", s):
            v = int(s)
            ts = v / 1000 if v > 10_000_000_000 else v
            dt = datetime.fromtimestamp(ts, timezone.utc)
        else:
            dt = datetime.fromisoformat(s.replace("z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400)
    except Exception:
        return None


# ---------------------------------------------------------------- candidate

def build_candidate(profile: dict, extra_roles: list[str] | None = None) -> dict:
    """Everything stage 1 needs, derived once per scoring run."""
    cv = profile.get("base_cv") or {}
    roles = [r.strip() for r in (profile.get("roles") or []) if r and r.strip()]
    for r in extra_roles or []:
        if r and r.strip() and r.strip() not in roles:
            roles.append(r.strip())

    raw_skills = list(profile.get("skills") or []) + list(cv.get("skills") or [])
    seen, skills = set(), []
    for s in raw_skills:
        c = canon(str(s))
        if c and c not in seen and len(c) <= 60:
            seen.add(c)
            skills.append(c)
    skill_rx = {c: _term_regex(_VARIANTS.get(c, [c])) for c in skills}

    years = None
    try:
        years = float(re.findall(r"\d+(?:\.\d+)?", str(profile.get("years_experience", "")))[0])
    except (IndexError, ValueError):
        years = years_from_cv(cv)
    target = (profile.get("target_level") or "auto").lower()
    level = TARGET_LEVELS.get(target, level_from_years(years))

    def clean_list(v):
        if isinstance(v, str):
            v = v.split(",")
        return [x.strip().lower() for x in (v or []) if x and x.strip()]

    return {
        "roles": roles, "role_tokens": [role_tokens(r) for r in roles], "role_heads": [role_head(r) for r in roles], "role_phrases": [r.lower() for r in roles],
        "skills": skills, "skill_rx": skill_rx, "years": years, "level": level,
        "locations": [l.strip().lower() for l in (profile.get("locations") or []) if l and l.strip()
                      and l.strip().lower() != "remote"],
        "remote_ok": bool(profile.get("remote_ok", True)),
        "exclude": clean_list(profile.get("exclude_keywords")),
        "avoid": clean_list(profile.get("avoid_companies")),
    }


# ------------------------------------------------------------------ stage 1

def _title_fit(job_title: str, cand: dict) -> tuple[float, str]:
    jt = role_tokens(job_title)
    low = (job_title or "").lower()
    best, best_role = 0.0, ""
    for role, rtoks, phrase, head in zip(cand["roles"], cand["role_tokens"], cand["role_phrases"], cand["role_heads"]):
        if not rtoks:
            continue
        if phrase in low:
            sim = 1.0
        else:
            inter = rtoks & jt
            if not inter:
                continue
            recall = len(inter) / len(rtoks)
            precision = len(inter) / max(len(jt), 1)
            sim = recall * (0.7 + 0.3 * precision)
            if head and head not in jt:   # e.g. "Product Marketing Manager" for a Product Designer: only "product" is shared
                sim *= 0.5
        if sim > best:
            best, best_role = sim, role
    return best, best_role


def _skills_fit(text: str, title: str, cand: dict) -> tuple[float, list[str]]:
    if not cand["skills"]:
        return 0.5, []
    low_title = (title or "").lower()
    matched, weight = [], 0.0
    for s, rx in cand["skill_rx"].items():
        hits = rx.findall(text)
        if hits:
            matched.append(s)
            weight += 1.0 + (0.5 if len(hits) > 1 else 0) + (1.0 if rx.search(low_title) else 0)
    expected = min(8.0, max(3.0, 0.4 * len(cand["skills"])))
    return min(1.0, weight / (expected * 1.25)), matched


def _seniority_fit(title: str, cand: dict) -> tuple[float, str]:
    jl = job_level(title)
    if jl is None:
        return 0.8, "not stated"
    diff = jl - cand["level"]
    table = {0: 1.0, 1: 0.65, -1: 0.65}
    score = table.get(diff, 0.25 if abs(diff) == 2 else 0.0)
    if diff < 0 and cand["level"] <= 2:
        score = max(score, 0.5)  # an early-career candidate is rarely hurt by a lower-level role
    return score, LEVEL_NAMES.get(jl, "")


def _location_fit(job: dict, cand: dict) -> float:
    loc = (job.get("location") or "").lower()
    remote = bool(job.get("remote")) or "remote" in loc
    if remote and cand["remote_ok"]:
        return 1.0
    if cand["locations"]:
        if any(l in loc or any(part and part in loc for part in re.split(r"[ ,]+", l) if len(part) > 3)
               for l in cand["locations"]):
            return 1.0
        return 0.3 if remote else (0.15 if loc else 0.45)
    return 0.7 if (loc or remote) else 0.6


def _freshness(posted) -> float:
    d = parse_age_days(posted)
    if d is None:
        return 0.5
    return 1.0 if d <= 3 else 0.85 if d <= 7 else 0.65 if d <= 14 else 0.4 if d <= 30 else 0.2


def heuristic(job: dict, cand: dict) -> tuple[float, dict]:
    """Returns (0-100 score, breakdown). Score 0 with breakdown['blocked'] when a hard filter hits."""
    title = job.get("title") or ""
    desc = (job.get("description") or "")[:6000]
    hay = f"{title}\n{job.get('company', '')}\n{desc}".lower()

    for kw in cand["exclude"]:
        if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", hay):
            return 0.0, {"blocked": f"contains excluded keyword “{kw}”"}
    comp = (job.get("company") or "").lower()
    for c in cand["avoid"]:
        if c and c in comp:
            return 0.0, {"blocked": f"company “{job.get('company')}” is on your avoid list"}

    tfit, trole = _title_fit(title, cand)
    if tfit == 0:
        return 0.0, {"title": 0.0, "note": "title unrelated to your roles"}
    sfit, matched = _skills_fit(f"{title}\n{desc}".lower(), title, cand)
    lfit, jlabel = _seniority_fit(title, cand)
    locfit = _location_fit(job, cand)
    fresh = _freshness(job.get("posted_at"))
    parts = {"title": tfit, "skills": sfit, "seniority": lfit, "location": locfit, "freshness": fresh}
    score = 100 * sum(WEIGHTS[k] * v for k, v in parts.items())
    if tfit < 0.34:                       # skills alone must not surface an unrelated role
        score = min(score, 40.0)
    if lfit == 0.0:                        # far-off seniority is almost never worth applying to
        score = min(score, 55.0)
    return round(min(score, 100.0), 1), {
        **{k: round(v, 2) for k, v in parts.items()},
        "matched_skills": matched[:12], "matched_role": trole,
        "job_level": jlabel, "your_level": LEVEL_NAMES.get(cand["level"], ""),
    }


def combine(heur: float | None, ai: float | None, deal_breaker: bool = False) -> float:
    if heur is None:
        heur = 0.0
    if ai is None:
        return round(heur, 1)
    score = 0.35 * heur + 0.65 * ai
    if deal_breaker:
        score = min(score, 40.0)
    return round(score, 1)


# ------------------------------------------------------------------ stage 2

AI_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "fit": {"type": "integer", "description": "0-100"},
            "verdict": {"type": "string", "description": "one sentence, max 140 chars"},
            "strengths": {"type": "array", "items": {"type": "string"}, "description": "up to 3, each citing a real CV fact"},
            "gaps": {"type": "array", "items": {"type": "string"}, "description": "up to 3 requirements the CV does not show"},
            "deal_breaker": {"type": "string", "description": "a hard requirement the candidate clearly fails, else empty"},
        },
        "required": ["id", "fit", "verdict", "strengths", "gaps", "deal_breaker"],
    }}},
    "required": ["results"],
}

AI_SYSTEM = """You are a precise recruiter judging how well each job fits ONE candidate.
Use only the facts in the candidate summary and the job text. Never invent experience.
Judge: relevance of the work, required skills the CV actually shows, seniority/years, hard requirements
(degree, certification, language, location or work authorization, years of experience).
Calibration: 85-100 strong fit, 65-84 good fit with minor gaps, 45-64 partial fit, below 45 weak.
Strengths must cite concrete CV facts. Gaps are requirements the CV does not show.
Set deal_breaker only for a hard requirement the candidate clearly fails (e.g. "requires 10+ years, CV shows 3");
otherwise an empty string. Be concise."""


def candidate_summary(profile: dict, cand: dict) -> dict:
    cv = profile.get("base_cv") or {}
    roles = []
    for e in (cv.get("experience") or [])[:4]:
        roles.append({"title": e.get("title"), "company": e.get("company"), "start": e.get("start"),
                      "end": e.get("end"), "highlights": (e.get("bullets") or [])[:2]})
    return {
        "target_roles": cand["roles"], "headline": cv.get("headline"), "summary": (cv.get("summary") or "")[:500],
        "years_experience": cand["years"], "level": LEVEL_NAMES.get(cand["level"]),
        "skills": cand["skills"][:30], "recent_roles": roles, "education": cv.get("education"),
        "certifications": cv.get("certifications"), "preferred_locations": cand["locations"],
        "open_to_remote": cand["remote_ok"], "extra_info": (profile.get("extra_info") or "")[:1200],
        "work_authorization": profile.get("work_authorization"),
    }


def ai_rank(jobs: list[dict], profile: dict, cand: dict, batch: int = 8) -> dict[int, dict]:
    """jobs: dicts with id,title,company,location,description. Returns {job_id: ai_result}. Raises on API failure."""
    summary = json.dumps(candidate_summary(profile, cand), ensure_ascii=False)
    out: dict[int, dict] = {}
    for i in range(0, len(jobs), batch):
        chunk = jobs[i:i + batch]
        payload = [{"id": j["id"], "title": j["title"], "company": j.get("company"), "location": j.get("location"),
                    "description": (j.get("description") or "")[:1800]} for j in chunk]
        res = llm.structured(AI_SYSTEM, f"CANDIDATE:\n{summary}\n\nJOBS:\n{json.dumps(payload, ensure_ascii=False)}",
                             "submit_ratings", AI_SCHEMA, max_tokens=3000)
        wanted = {j["id"] for j in chunk}
        for r in res.get("results", []):
            if r.get("id") in wanted:
                r["fit"] = max(0, min(100, int(r.get("fit", 0))))
                r["strengths"] = [str(x)[:160] for x in (r.get("strengths") or [])][:3]
                r["gaps"] = [str(x)[:160] for x in (r.get("gaps") or [])][:3]
                r["verdict"] = str(r.get("verdict", ""))[:200]
                r["deal_breaker"] = str(r.get("deal_breaker", ""))[:200]
                out[r["id"]] = r
    return out
