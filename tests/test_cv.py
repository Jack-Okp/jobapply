from app import cv

BASE = {
    "name": "Ada Obi", "contact": {"email": "ada@x.com"}, "skills": ["Figma", "User Research"],
    "experience": [
        {"title": "Product Designer", "company": "Acme", "start": "2021", "end": "Present", "bullets": ["Designed onboarding"]},
        {"title": "Junior Designer", "company": "Beta", "start": "2019", "end": "2021", "bullets": ["Built UI kits"]},
    ],
    "education": [{"degree": "BSc Design", "school": "UNILAG", "year": "2018"}], "certifications": [],
}


def test_guard_blocks_invented_content():
    """A misbehaving model invents a skill, a job, new dates and a degree. None may survive."""
    bad = {
        "name": "Ada Obi", "skills": ["Figma", "Kubernetes", "User Research"],
        "experience": [
            {"title": "Product Designer", "company": "Acme", "start": "2015", "end": "Present", "bullets": ["Led onboarding"]},
            {"title": "CTO", "company": "FakeCo", "bullets": ["Ran everything"]},
        ],
        "education": [{"degree": "PhD", "school": "MIT"}],
    }
    out = cv.enforce_truthfulness(BASE, bad, "")
    assert out["skills"] == ["Figma", "User Research"]
    assert [e["company"] for e in out["experience"]] == ["Acme", "Beta"]  # fake dropped, real one restored
    assert out["experience"][0]["start"] == "2021"                       # dates restored
    assert out["education"][0]["school"] == "UNILAG"


def test_guard_allows_skills_from_extra_info():
    out = cv.enforce_truthfulness(BASE, {"name": "x", "skills": ["French"], "experience": []}, "Fluent in French.")
    assert "French" in out["skills"]


def test_pdf_text_is_clean_and_keeps_accents(tmp_path):
    import pdfplumber
    c = {"name": "Ọlá Adéyẹmi", "contact": {"email": "a@x.com"}, "summary": "Café", "skills": ["Figma"],
         "experience": [{"title": "Designer", "company": "Acme", "bullets": ["Led onboarding"]}],
         "education": [], "certifications": []}
    cv._UNICODE_FONT = None
    cv.render_pdf(c, tmp_path / "a.pdf")
    cv.render_docx(c, tmp_path / "a.docx")
    text = pdfplumber.open(tmp_path / "a.pdf").pages[0].extract_text()
    assert "(cid:" not in text and "Led onboarding" in text
