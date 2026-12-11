"""Browser-based application engine (Playwright).

Flow for each job:
 1. open the apply page, dismiss cookie banners, find the real application form
 2. read every field (label, type, options, required)
 3. fill the basics from the profile, ask Claude to answer the rest from the CV/profile only
 4. upload the tailored CV (and a cover letter if the form asks for a file)
 5. click Next / Submit, then confirm success from the page

It refuses to guess. If a required answer is unknown, a CAPTCHA blocks it, or a login is
needed, it stops and reports `needs_manual` with the reason and a screenshot.
"""
import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path

from playwright.async_api import async_playwright, Page, Frame

from . import config, llm

EXTRACT_JS = r"""
() => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && r.width > 0 && r.height > 0; };
  const labelOf = el => {
    let t = '';
    if (el.id) { try { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t = l.innerText; } catch (e) {} }
    if (!t) { const l = el.closest('label'); if (l) t = l.innerText; }
    if (!t && el.getAttribute('aria-label')) t = el.getAttribute('aria-label');
    if (!t && el.getAttribute('aria-labelledby')) t = el.getAttribute('aria-labelledby').split(' ').map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
    if (!t) { const c = el.closest('fieldset, .field, .form-group, [class*=question], [class*=field], li, div');
      if (c) { const l = c.querySelector('legend, label, [class*=label]'); if (l) t = l.innerText; } }
    if (!t) t = el.placeholder || el.name || '';
    return clean(t).slice(0, 300);
  };
  const groupLabel = el => { const fs = el.closest('fieldset'); if (fs) { const lg = fs.querySelector('legend'); if (lg) return clean(lg.innerText); }
    const c = el.closest('[class*=question], [class*=field], .form-group, li, div'); if (c) { const l = c.querySelector('legend, label, [class*=label]'); if (l) return clean(l.innerText); }
    return labelOf(el); };
  let n = window.__ja_n || 0;
  const tag = el => { if (!el.dataset.ja) el.dataset.ja = 'ja' + (n++); return el.dataset.ja; };
  const out = []; const radios = {};
  document.querySelectorAll('input, textarea, select').forEach(el => {
    const type = (el.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type) || el.disabled) return;
    if (type !== 'file' && !vis(el)) return;
    const label = labelOf(el);
    const required = el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$|\(required\)/i.test(label);
    if (type === 'radio') {
      const key = el.name || label; if (!radios[key]) { radios[key] = { jid: tag(el), kind: 'radio', label: groupLabel(el), required, options: [], filled: false }; out.push(radios[key]); }
      radios[key].options.push({ jid: tag(el), label: labelOf(el) }); if (el.checked) radios[key].filled = true; if (required) radios[key].required = true; return;
    }
    const f = { jid: tag(el), label, name: el.name || '', required, type };
    if (el.tagName === 'SELECT') { f.kind = 'select'; f.options = [...el.options].filter(o => o.value !== '').map(o => clean(o.text)); f.filled = el.value !== ''; }
    else if (el.tagName === 'TEXTAREA') { f.kind = 'textarea'; f.filled = el.value.trim() !== ''; }
    else if (type === 'file') { f.kind = 'file'; f.filled = el.files && el.files.length > 0; }
    else if (type === 'checkbox') { f.kind = 'checkbox'; f.filled = el.checked; }
    else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete')) { f.kind = 'combobox'; f.filled = el.value.trim() !== ''; }
    else { f.kind = 'text'; f.filled = el.value.trim() !== ''; f.value = el.value; }
    out.push(f);
  });
  window.__ja_n = n; return out;
}
"""

SUCCESS_RE = re.compile(
    r"thank you for (applying|your application)|application (has been |was )?(received|submitted|sent)|"
    r"successfully (submitted|applied)|we(?:'ve| have) received your application|your application (is|has been)|"
    r"application complete", re.I)
SUBMIT_RE = re.compile(r"^\s*(submit( application)?|send application|complete application|finish|apply( now)?)\s*$", re.I)
NEXT_RE = re.compile(r"^\s*(next|continue|save (and|&) continue|proceed)\b", re.I)
CONSENT_RE = re.compile(r"agree|consent|privacy|terms|acknowledge|gdpr|certify|confirm that", re.I)
DECLINE_RE = re.compile(r"decline|prefer not|do not wish|don't wish|not to (say|answer|disclose)|rather not", re.I)

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "jid": {"type": "string"},
                    "answer": {"type": ["string", "boolean", "null"],
                               "description": "Exact option text for select/radio, true/false for checkbox, null if unknown"},
                    "why_unknown": {"type": "string"},
                },
                "required": ["jid", "answer"],
            },
        }
    },
    "required": ["answers"],
}

ANSWER_SYSTEM = """You complete a job application form for a real candidate.
Use ONLY facts found in the candidate profile or tailored CV. Never invent facts, numbers, dates, employers,
visa status, salary, or qualifications. If a required fact is not available, return answer=null and say why.

Rules:
- select / radio / combobox: answer with the exact text of one of the listed options when options are given.
- checkbox: true/false. Consent / privacy / terms acknowledgements: true.
- Demographic / EEO / diversity / disability / veteran questions: choose the "decline / prefer not to say" option
  unless the profile explicitly states a preference.
- "How did you hear about us": "Company careers page" or the closest listed option.
- Free-text motivation / cover letter / "why us" questions: 90-160 words, specific to this job and company, first
  person, built only from real CV facts, no clichés, no placeholders.
- Salary, notice period, sponsorship, work authorization, relocation: use the profile; if absent, null.
- Do not answer file upload fields."""


@dataclass
class Result:
    status: str  # submitted | dry_run | needs_manual | failed
    detail: str = ""
    screenshot: str = ""
    missing: list = field(default_factory=list)


def basic_answer(f: dict, p: dict):
    """Deterministic answers for the common fields (no LLM, no guessing)."""
    label = f"{f.get('label', '')} {f.get('name', '')}".lower()
    t = f.get("type", "")
    if f["kind"] not in ("text", "textarea", "combobox"):
        return None
    if t == "email" or re.search(r"e-?mail", label):
        return p.get("email")
    if t == "tel" or re.search(r"phone|mobile|telephone", label):
        return p.get("phone")
    if re.search(r"first\s*name|given name|forename", label):
        return p.get("first_name")
    if re.search(r"last\s*name|surname|family name", label):
        return p.get("last_name")
    if re.fullmatch(r"\W*(full\s*)?name\W*\*?", f.get("label", "").lower()) or "full name" in label:
        return p.get("full_name")
    if "linkedin" in label:
        return p.get("linkedin")
    if "github" in label:
        return p.get("github")
    if re.search(r"portfolio|website|personal site|url", label) and "linkedin" not in label:
        return p.get("website")
    if re.fullmatch(r"\W*(current )?(city|location)\W*\*?", f.get("label", "").lower()):
        return p.get("location")
    return None


async def _dismiss_cookies(page: Page):
    for name in (r"accept all|accept cookies|allow all|i agree|got it|accept", ):
        try:
            btn = page.get_by_role("button", name=re.compile(name, re.I)).first
            if await btn.is_visible(timeout=800):
                await btn.click(timeout=1500)
        except Exception:
            pass


async def _best_frame(page: Page) -> tuple[Frame, list]:
    best, best_fields = page.main_frame, []
    for fr in page.frames:
        try:
            fields = await fr.evaluate(EXTRACT_JS)
        except Exception:
            continue
        if len(fields) > len(best_fields):
            best, best_fields = fr, fields
    return best, best_fields


async def _captcha_present(page: Page) -> bool:
    return await page.locator(
        "iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[src*='turnstile'], .g-recaptcha, .h-captcha"
    ).count() > 0


async def _set_field(fr: Frame, f: dict, answer, files: dict):
    loc = fr.locator(f'[data-ja="{f["jid"]}"]')
    k = f["kind"]
    if k == "file":
        label = f.get("label", "").lower()
        path = files["cover"] if ("cover" in label and files.get("cover")) else files["resume"]
        await loc.set_input_files(str(path))
    elif k in ("text", "textarea"):
        await loc.fill(str(answer), timeout=5000)
    elif k == "select":
        opts = f.get("options", [])
        pick = _closest(str(answer), opts)
        if pick is None:
            raise ValueError(f"no matching option for {answer!r}")
        await loc.select_option(label=pick, timeout=5000)
    elif k == "radio":
        pick = _closest(str(answer), [o["label"] for o in f["options"]])
        if pick is None:
            raise ValueError(f"no matching option for {answer!r}")
        opt = next(o for o in f["options"] if o["label"] == pick)
        await fr.locator(f'[data-ja="{opt["jid"]}"]').check(force=True, timeout=5000)
    elif k == "checkbox":
        if answer is True or str(answer).lower() == "true":
            await loc.check(force=True, timeout=5000)
    elif k == "combobox":
        await loc.click(timeout=5000)
        await loc.fill("")
        await loc.type(str(answer), delay=30)
        await asyncio.sleep(0.6)
        opt = fr.get_by_role("option").first
        if await opt.count():
            await opt.click(timeout=3000)
        else:
            await loc.press("Enter")


def _closest(answer: str, options: list[str]):
    a = re.sub(r"\W+", " ", answer.lower()).strip()
    best, score = None, 0
    for o in options:
        ol = re.sub(r"\W+", " ", o.lower()).strip()
        if ol == a:
            return o
        s = 0
        if a and (a in ol or ol in a):
            s = len(set(a.split()) & set(ol.split())) + 1
        if s > score:
            best, score = o, s
    return best


async def _fill_page(fr: Frame, fields: list, profile: dict, cv: dict, job: dict, files: dict) -> list[str]:
    """Fills the visible step. Returns a list of missing required items."""
    answers: dict[str, object] = {}
    pending = []
    for f in fields:
        if f.get("filled") and f["kind"] != "file":
            continue
        if f["kind"] == "file":
            answers[f["jid"]] = True
            continue
        a = basic_answer(f, profile)
        if a:
            answers[f["jid"]] = a
        else:
            pending.append(f)

    why_unknown: dict[str, str] = {}
    if pending:
        slim = [{k: v for k, v in f.items() if k in ("jid", "label", "kind", "required", "options", "type")} for f in pending]
        for f in slim:
            if f["kind"] == "radio":
                f["options"] = [o["label"] for o in f["options"]]
        res = llm.structured(
            ANSWER_SYSTEM,
            f"JOB: {job['title']} at {job['company']}\n\nJOB DESCRIPTION (excerpt):\n{job['description'][:2500]}\n\n"
            f"CANDIDATE PROFILE:\n{llm.dumps({k: v for k, v in profile.items() if k not in ('cv_text', 'base_cv')})}\n\n"
            f"TAILORED CV:\n{llm.dumps(cv)}\n\n"
            f"APPROVED COVER LETTER (use it verbatim for any cover-letter text field):\n{job.get('cover_letter') or '(none)'}\n\n"
            f"FORM FIELDS:\n{llm.dumps(slim)}",
            "submit_answers", ANSWER_SCHEMA, max_tokens=4000)
        for a in res["answers"]:
            if a.get("answer") not in (None, ""):
                answers[a["jid"]] = a["answer"]
            else:
                why_unknown[a["jid"]] = a.get("why_unknown", "")

    missing = []
    for f in fields:
        if f.get("filled") and f["kind"] != "file":
            continue
        ans = answers.get(f["jid"])
        if ans is None:
            if f["kind"] == "checkbox" and CONSENT_RE.search(f.get("label", "")):
                ans = True
            elif f["kind"] in ("select", "radio") and DECLINE_RE.search(" ".join(
                    [f.get("label", "")] + [o if isinstance(o, str) else o["label"] for o in f.get("options", [])])):
                opts = [o if isinstance(o, str) else o["label"] for o in f["options"]]
                ans = next((o for o in opts if DECLINE_RE.search(o)), None)
        if ans is None:
            if f.get("required"):
                missing.append(f"{f['label'] or f['jid']}" + (f" ({why_unknown[f['jid']]})" if why_unknown.get(f['jid']) else ""))
            continue
        try:
            await _set_field(fr, f, ans, files)
        except Exception as e:
            if f.get("required"):
                missing.append(f"{f['label']} (could not fill: {str(e)[:80]})")
    return missing


async def _find_button(fr: Frame, pattern: re.Pattern):
    for role in ("button", "link"):
        for i in range(await fr.get_by_role(role, name=pattern).count()):
            b = fr.get_by_role(role, name=pattern).nth(i)
            try:
                if await b.is_visible():
                    return b
            except Exception:
                continue
    loc = fr.locator("input[type=submit]")
    if await loc.count():
        return loc.first
    return None


async def apply(job: dict, profile: dict, cv: dict, files: dict, shot_path: Path) -> Result:
    url = job.get("apply_url") or job["url"]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=config.HEADLESS, args=config.BROWSER_ARGS)
        ctx = await browser.new_context(viewport={"width": 1280, "height": 1600}, locale="en-US")
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(2)
            await _dismiss_cookies(page)

            fr, fields = await _best_frame(page)

            # Job description page with an "Apply" button that opens the form
            if len([f for f in fields if f["kind"] != "checkbox"]) < 3:
                btn = await _find_button(fr, re.compile(r"^\s*apply", re.I))
                if btn:
                    before = len(ctx.pages)
                    await btn.click(timeout=5000)
                    await asyncio.sleep(3)
                    if len(ctx.pages) > before:
                        page = ctx.pages[-1]
                        await page.wait_for_load_state("domcontentloaded")
                    fr, fields = await _best_frame(page)

            if await page.locator("input[type=password]").count() and len(fields) < 5:
                return await _stop(page, shot_path, "needs_manual", "This site requires an account/login before applying.")
            if len(fields) < 3:
                return await _stop(page, shot_path, "needs_manual", "Could not find an application form on this page.")

            all_missing: list[str] = []
            for _step in range(6):
                missing = await _fill_page(fr, fields, profile, cv, job, files)
                all_missing += missing
                if missing:
                    return await _stop(page, shot_path, "needs_manual",
                                       "I need your input for: " + "; ".join(missing), missing)

                submit = await _find_button(fr, SUBMIT_RE)
                nxt = await _find_button(fr, NEXT_RE)

                if submit and not (nxt and not await _is_final(fr)):
                    if config.DRY_RUN:
                        cap = " A CAPTCHA is present; you will need to solve it." if await _captcha_present(page) else ""
                        return await _stop(page, shot_path, "dry_run",
                                           "Form fully filled. DRY_RUN is on, so it was not submitted." + cap)
                    await submit.click(timeout=8000)
                    await asyncio.sleep(4)
                    return await _verify_submission(page, fr, shot_path)
                if nxt:
                    await nxt.click(timeout=8000)
                    await asyncio.sleep(2.5)
                    fr, fields = await _best_frame(page)
                    continue
                return await _stop(page, shot_path, "needs_manual", "Could not find a Submit or Next button.")
            return await _stop(page, shot_path, "needs_manual", "Form has more steps than expected.")
        except Exception as e:
            try:
                return await _stop(page, shot_path, "failed", f"{type(e).__name__}: {str(e)[:200]}")
            except Exception:
                return Result("failed", f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            await browser.close()


async def _is_final(fr: Frame) -> bool:
    sub = await _find_button(fr, re.compile(r"submit|send application", re.I))
    return sub is not None


async def _verify_submission(page: Page, fr: Frame, shot_path: Path) -> Result:
    try:
        body = await page.inner_text("body", timeout=5000)
    except Exception:
        body = ""
    if SUCCESS_RE.search(body):
        return await _stop(page, shot_path, "submitted", "Application submitted (confirmation text found).")
    errors = await page.locator("[aria-invalid='true'], .error, .field-error, [class*=error]").all_inner_texts()
    errors = [e.strip() for e in errors if e.strip()][:5]
    if errors:
        return await _stop(page, shot_path, "needs_manual", "Site rejected the form: " + "; ".join(errors))
    if await _captcha_present(page):
        return await _stop(page, shot_path, "needs_manual", "A CAPTCHA blocked automatic submission. Solve it and submit.")
    return await _stop(page, shot_path, "needs_manual",
                       "Clicked submit but no confirmation was detected. Check the screenshot before assuming it went through.")


async def _stop(page: Page, shot_path: Path, status: str, detail: str, missing=None) -> Result:
    shot = ""
    try:
        await page.screenshot(path=str(shot_path), full_page=True)
        shot = shot_path.name
    except Exception:
        pass
    return Result(status, detail, shot, missing or [])
