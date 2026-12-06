import json
from pathlib import Path

import pytest
import yaml

from jobagent import config
from jobagent.apply import answers as answers_mod
from jobagent.apply.answers import FieldAnswer, FormField, plan_answers, standard_answer
from jobagent.apply.guardrails import Limits, RateLimiter
from jobagent.discovery.aggregate import dedupe, detect_ats, normalise, parse_salary
from jobagent.discovery.ats_boards import parse_ashby, parse_greenhouse, parse_lever
from jobagent.discovery.base import Job
from jobagent.documents import render
from jobagent.documents.tailor import ApplicationDocs, fact_check
from jobagent.matching.filters import apply_filters, role_aligned
from jobagent.matching.scoring import rule_score
from jobagent.profile.models import AnswerBank, Profile
from jobagent.tracking.db import DB, now

ROOT = Path(__file__).parents[1]
FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def profile():
    return Profile.model_validate(yaml.safe_load((ROOT / "samples/profile.example.yaml").read_text()))


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def job(**kw):
    base = dict(source="t", source_id="1", title="Data Analyst", company="Acme", location="New York, NY",
                url="https://x/1", description="SQL Python Tableau dashboards", work_mode="hybrid")
    return Job(**{**base, **kw})


def load(name):
    return json.loads((FIX / name).read_text())


# ---------- discovery ----------
@pytest.mark.parametrize("text,expected", [
    ("$120k - $150k", (120000, 150000, "USD", "year")),
    ("Pay: $85,000-$100,000 a year", (85000, 100000, "USD", "year")),
    ("USD 45/hr", (45, 45, "USD", "hour")),
    ("€60,000 per year", (60000, 60000, "EUR", "year")),
    ("5 - 10 years of experience", (None, None, "", "")),
])
def test_parse_salary(text, expected):
    assert parse_salary(text) == expected


def test_ats_parsers_and_detection():
    [gh] = parse_greenhouse("acme", load("greenhouse_board.json"))
    assert gh.apply_url.endswith("/acme/jobs/123") and gh.description == "SQL & Tableau"
    [lv] = parse_lever("beta", load("lever_board.json"))
    assert lv.ats == "lever" and lv.apply_url.endswith("/apply")
    [ab] = parse_ashby("gamma", load("ashby_board.json"))
    assert ab.work_mode == "remote"
    j = detect_ats(job(url="https://jobs.lever.co/beta/2a55d6c9-c564-443a-be3e-a3851db5a93b"))
    assert j.ats == "lever"


def test_normalise_and_dedupe():
    j = normalise(job(work_mode="", location="Remote - US", description="Salary: $90,000 - $110,000 per year"))
    assert (j.salary_min, j.salary_max, j.work_mode) == (90000, 110000, "remote")
    a, b = job(), job(source_id="2", url="https://x/1/")
    assert len(dedupe([a, b])) == 1


# ---------- matching ----------
def test_role_alignment():
    assert role_aligned("Senior Data Analyst, Growth", ["Data Analyst"])
    assert not role_aligned("Account Executive", ["Data Analyst"])


def test_hard_filters(profile):
    prefs = profile.preferences
    assert apply_filters(job(), prefs).passed
    low = apply_filters(job(salary_min=50000, salary_max=60000, salary_period="year", salary_currency="USD"), prefs)
    assert not low.passed and "below your minimum" in low.reasons[0]
    hourly = apply_filters(job(salary_min=50, salary_max=60, salary_period="hour", salary_currency="USD"), prefs)
    assert hourly.passed  # 60/hr = 124,800/yr
    far = apply_filters(job(location="Austin, TX", work_mode="onsite"), prefs)
    assert not far.passed
    assert apply_filters(job(location="Anywhere", work_mode="remote"), prefs).passed
    assert not apply_filters(job(description="unpaid internship"), prefs).passed
    assert "salary not listed" in apply_filters(job(), prefs).notes


def test_rule_score_orders_jobs(profile):
    good = rule_score(job(description="SQL, Python, Tableau, dbt, Snowflake, Airflow"), profile)
    bad = rule_score(job(title="Nurse", description="patient care"), profile)
    assert good > bad


# ---------- documents ----------
def make_docs():
    return ApplicationDocs(
        headline="Data Analyst", summary="Analyst.", skills=["SQL", "Kubernetes", "tableau"],
        experience=[{"experience_id": "e1", "bullets": [
            {"source_id": "e1b1", "text": "Built dashboards for 400 warehouses; cut late shipments 12%."},
            {"source_id": "e1b2", "text": "Automated reporting with Python & Airflow_{x}."},
            {"source_id": "nope", "text": "Led 9 people."}]},
            {"experience_id": "e9", "bullets": []}],
        keywords_covered=[], needs_cover_letter=True, cover_letter="Para one.\n\nPara two.")


def test_fact_check(profile):
    d = make_docs()
    fixes = fact_check(profile, d)
    assert d.experience[0].bullets[0].text == profile.bullet_index()["e1b1"][1].text
    assert [b.source_id for b in d.experience[0].bullets] == ["e1b1", "e1b2"]
    assert [s.experience_id for s in d.experience] == ["e1", "e2"]
    assert d.skills == ["SQL", "Tableau"] and len(fixes) == 5


def test_render_all_formats(profile, tmp_path):
    d = make_docs()
    fact_check(profile, d)
    files = render.write_all(profile, d, job(), tmp_path)
    for k in ("resume_pdf", "resume_docx", "resume_md", "resume_tex", "cover_pdf", "cover_docx"):
        assert Path(files[k]).stat().st_size > 0, k
    assert Path(files["resume_pdf"]).read_bytes().startswith(b"%PDF")
    tex = Path(files["resume_tex"]).read_text()
    assert r"\&" in tex and r"\_\{x\}" in tex


# ---------- tracking + guardrails ----------
def test_db_status_and_audit(db):
    j = job()
    assert db.add_job(j) and not db.add_job(j)
    db.set_status(j.id, "matched", "score 80")
    assert db.counts() == {"matched": 1}
    assert [e["event"] for e in db.events(j.id)] == ["discovered", "status:matched"]
    with pytest.raises(AssertionError):
        db.set_status(j.id, "bogus")
    assert db.job(j.id).title == "Data Analyst"


def test_rate_limits(db):
    j = job()
    db.add_job(j)
    lim = RateLimiter(db, Limits(max_per_run=2, daily_cap=1, company_cooldown_days=30))
    assert lim.blocked("Acme") is None
    db.save_application(j.id, submitted_at=now())
    assert "daily cap" in lim.blocked("Other")
    lim.limits.daily_cap = 5
    assert "already applied to acme" in lim.blocked("acme")


# ---------- answers ----------
def test_standard_answers(profile):
    docs = {"resume": "/r.pdf", "cover_letter": "/c.pdf", "cover_text": "hi"}
    f = lambda label, kind="text": FormField(id="x", kind=kind, label=label)
    assert standard_answer(f("First Name"), profile, docs) == "Alex"
    assert standard_answer(f("Attach (resume)", "file"), profile, docs) == "/r.pdf"
    assert standard_answer(f("Current company"), profile, docs) == "Northwind Logistics"


def test_high_stakes_answers_need_explicit_source(profile, monkeypatch):
    fields = [FormField(id="a", kind="select", label="Are you authorized to work in the US?", required=True, options=["Yes", "No"]),
              FormField(id="b", kind="text", label="Do you have a security clearance?", required=True),
              FormField(id="c", kind="text", label="Desired salary", required=True)]
    monkeypatch.setattr(answers_mod, "ai_answers", lambda *a: {
        "a": FieldAnswer(field_id="a", value="Yes", confidence="high", category="eligibility", source="work_auth.authorized_countries"),
        "b": FieldAnswer(field_id="b", value="No", confidence="high", category="eligibility", source="guess"),
        "c": FieldAnswer(field_id="c", value="100000 USD", confidence="high", category="salary", source="preferences.salary.target")})
    plan = plan_answers(fields, profile, AnswerBank(), job(), {"resume": "r", "cover_letter": "c"})
    assert [fid for fid, _ in plan.flagged] == ["b"]


def test_trusting_written_answers_keeps_high_stakes_strict(profile, monkeypatch):
    fields = [FormField(id="w", kind="textarea", label="Why do you want to work here?", required=True),
              FormField(id="v", kind="text", label="Are you a protected veteran?", required=True)]
    monkeypatch.setattr(answers_mod, "ai_answers", lambda *a: {
        "w": FieldAnswer(field_id="w", value="Your logistics data work matches mine.", confidence="medium", category="motivation", source="experience"),
        "v": FieldAnswer(field_id="v", value="No", confidence="medium", category="demographic", source="guess")})
    docs = {"resume": "r", "cover_letter": "c"}
    assert {fid for fid, _ in plan_answers(fields, profile, AnswerBank(), job(), docs).flagged} == {"w", "v"}
    trusted = plan_answers(fields, profile, AnswerBank(), job(), docs, trust_written=True)
    assert [fid for fid, _ in trusted.flagged] == ["v"] and trusted.values["w"].startswith("Your logistics")


# ---------- browser (local page only, never a real site) ----------
def test_fill_local_form(profile, tmp_path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    from jobagent.apply.filler import FormFiller

    def fake(fields, profile, bank, job):
        out = {}
        for f in fields:
            if "authorized" in f.label:
                out[f.id] = FieldAnswer(field_id=f.id, value="Yes", confidence="high", category="eligibility", source="work_auth.authorized_countries")
            elif "sponsorship" in f.label:
                out[f.id] = FieldAnswer(field_id=f.id, value="No", confidence="high", category="eligibility", source="work_auth.needs_sponsorship")
            else:
                out[f.id] = FieldAnswer(field_id=f.id, value="", confidence="low", category="other", source="none")
        return out

    monkeypatch.setattr(answers_mod, "ai_answers", fake)
    resume = tmp_path / "r.pdf"
    resume.write_bytes(b"%PDF-1.4")
    with pw_mod.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        filler = FormFiller(page, "local")
        filler.open((FIX / "apply_form.html").as_uri())
        fields = filler.fields()
        plan = plan_answers(fields, profile, AnswerBank(), job(), {"resume": str(resume), "cover_letter": str(resume), "cover_text": ""})
        for f in fields:
            if f.id in plan.values:
                assert filler.fill(f, plan.values[f.id]), f.label
        assert page.input_value("#fn") == "Alex" and page.is_checked('input[name="spons"][value="n"]')
        labels = {f.id: f.label for f in fields}
        assert [labels[i] for i, _ in plan.flagged] == ["Do you hold an active security clearance?"]
        page.fill("#clearance", "No")
        assert filler.submit(timeout_ms=5000) == "applied"
        browser.close()


# ---------- free engine (Ollama + on-device OCR) ----------
def test_engine_choice(monkeypatch):
    from jobagent import llm
    monkeypatch.delenv("JOBAGENT_ENGINE", raising=False)
    monkeypatch.delenv("JOBAGENT_LOCAL_MODEL", raising=False)
    monkeypatch.setattr(config, "has_api_key", lambda: False)
    monkeypatch.setattr(llm, "ollama_models", lambda: ["gpt-oss:120b", "qwen2.5:3b", "qwen2.5:7b"])
    assert llm.engine() == "ollama" and llm.local_model() == "qwen2.5:7b"
    monkeypatch.setattr(config, "has_api_key", lambda: True)
    assert llm.engine() == "claude"
    monkeypatch.setenv("JOBAGENT_ENGINE", "ollama")
    assert llm.engine() == "ollama"
    monkeypatch.setattr(llm, "ollama_models", lambda: [])
    monkeypatch.delenv("JOBAGENT_ENGINE")
    monkeypatch.setattr(config, "has_api_key", lambda: False)
    assert llm.engine() == ""
    with pytest.raises(llm.LLMError, match="Ollama"):
        llm.structured(FieldAnswer, "s", "u")


def test_ollama_structured_retries_bad_json(monkeypatch):
    from jobagent import llm
    monkeypatch.setattr(llm, "engine", lambda: "ollama")
    monkeypatch.setattr(llm, "local_model", lambda: "qwen2.5:3b")
    replies = iter(['{"broken": ', '{"field_id": "a", "value": "Yes", "confidence": "high", "category": "eligibility", "source": "work_auth"}'])
    sent = []

    class R:
        status_code = 200
        def __init__(self, c): self.c = c
        def json(self): return {"message": {"content": self.c}}

    monkeypatch.setattr(llm.httpx, "post", lambda url, json, timeout: (sent.append(json), R(next(replies)))[1])
    out = llm.structured(FieldAnswer, "sys", "question")
    assert out.value == "Yes" and len(sent) == 2 and sent[0]["format"]["title"] == "FieldAnswer"


def test_photo_text_via_free_ocr():
    pytest.importorskip("rapidocr_onnxruntime")
    import base64, io
    from PIL import Image, ImageDraw, ImageFont
    from jobagent import llm
    img = Image.new("RGB", (700, 160), "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 30)
    except OSError:
        font = ImageFont.load_default(size=30)
    d.text((20, 20), "Jordan Lee", fill="black", font=font)
    d.text((20, 90), "Skills: SQL, Excel", fill="black", font=font)
    buf = io.BytesIO(); img.save(buf, "PNG")
    text = llm.to_text([{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                     "data": base64.b64encode(buf.getvalue()).decode()}}])
    assert "Jordan Lee" in text and "SQL" in text and text.index("Jordan") < text.index("SQL")


def test_free_engine_keeps_bullets_verbatim(profile, monkeypatch):
    from jobagent import llm
    from jobagent.documents import tailor as tailor_mod
    first = profile.experience[0].bullets[0]
    padded = tailor_mod.ApplicationDocs.model_validate({
        "headline": "", "summary": "", "skills": profile.skills[:3], "keywords_covered": [], "projects": [],
        "experience": [{"experience_id": profile.experience[0].id,
                        "bullets": [{"source_id": first.id, "text": first.text + ", aligning with the company's mission."}]}],
        "needs_cover_letter": True, "cover_letter": "Dear Hiring Manager,\n\nI'd love to join.\n\nSincerely,\nAlex"})
    monkeypatch.setattr(llm, "structured", lambda *a, **k: padded)
    monkeypatch.setattr(llm, "engine", lambda: "ollama")
    docs, fixes = tailor_mod.generate(profile, job())
    assert docs.experience[0].bullets[0].text == first.text and any("original wording" in f for f in fixes)
    assert docs.cover_letter == "I'd love to join." and docs.summary == profile.summary
