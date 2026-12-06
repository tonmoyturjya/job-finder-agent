"""Tailored resume + cover letter for one job, built only from stored facts, then fact-checked."""
from __future__ import annotations

import json
import re

from pydantic import BaseModel, Field

from jobagent import llm
from jobagent.discovery.base import Job
from jobagent.profile.models import Profile


class TailoredBullet(BaseModel):
    source_id: str = Field(description="id of the master bullet this rewrites")
    text: str


class TailoredSection(BaseModel):
    experience_id: str
    bullets: list[TailoredBullet]


class ApplicationDocs(BaseModel):
    headline: str = Field(description="Resume headline aimed at this role, true to the candidate")
    summary: str = Field(description="2-3 sentence professional summary for this role")
    skills: list[str] = Field(description="From the profile only; job-relevant first, matching the posting's wording when it's the same skill")
    experience: list[TailoredSection]
    projects: list[TailoredSection] = []
    keywords_covered: list[str] = Field(description="Key requirements from the posting that the resume now evidences")
    needs_cover_letter: bool = Field(description="True if the posting asks for one or it would clearly help")
    cover_letter: str = Field(description="Body only, 3 short paragraphs separated by blank lines; no greeting or sign-off")


SYSTEM = """You write tailored, ATS-friendly resumes and cover letters. Hard rules:
- Use ONLY facts in the candidate profile. Never invent employers, titles, dates, numbers, tools, degrees or achievements.
- Each bullet must cite the source_id of the master bullet it rewrites. Reword to foreground what this job values and
  mirror the posting's terminology where it truthfully applies. Keep every number exactly; add no new numbers.
- Skills must come from the profile's skill list.
- Include every experience entry (never hide a job); pick and order its 2-5 most relevant bullets.
- Include projects only if relevant.
- Cover letter: specific to this company and role (refer to what the posting says about the team/product/mission),
  connect 2-3 concrete experiences to the requirements, plain confident tone, no clichés, no placeholders."""


def generate(profile: Profile, job: Job) -> tuple[ApplicationDocs, list[str]]:
    facts = profile.model_dump(include={"headline", "summary", "years_experience", "skills", "experience", "projects",
                                        "education", "certifications", "achievements"})
    user = (f"<profile>\n{json.dumps(facts, ensure_ascii=False)}\n</profile>\n"
            f"<job>\nTitle: {job.title}\nCompany: {job.company}\nLocation: {job.location} ({job.work_mode})\n\n"
            f"{job.description[:8000]}\n</job>")
    docs = llm.structured(ApplicationDocs, SYSTEM, user, effort="medium")
    fixes = fact_check(profile, docs)
    if llm.engine() == "ollama":
        fixes += keep_original_wording(profile, docs)
    docs.cover_letter = clean_letter(docs.cover_letter, profile)
    if not docs.summary.strip():
        docs.summary = profile.summary
    if not docs.headline.strip():
        docs.headline = profile.headline
    return docs, fixes


def keep_original_wording(profile: Profile, docs: ApplicationDocs) -> list[str]:
    """Small local models tend to pad bullets with claims that aren't in the CV. With the free engine the
    resume keeps your bullets word for word; the model only chooses and orders them."""
    index = profile.bullet_index()
    changed = 0
    for sec in docs.experience + docs.projects:
        for b in sec.bullets:
            original = index[b.source_id][1].text
            if b.text != original:
                b.text, changed = original, changed + 1
    return [f"kept your original wording in {changed} bullets"] if changed else []


GREETING_RE = re.compile(r"^\s*(dear|hello|hi|to whom)\b[^\n]*\n+", re.I)
SIGNOFF_RE = re.compile(r"\n+\s*(sincerely|best regards|kind regards|regards|thank you|best),?\s*(\n.*)?$", re.I | re.S)


def clean_letter(text: str, profile: Profile) -> str:
    """The renderer adds the greeting and sign-off, so strip any the model wrote."""
    text = GREETING_RE.sub("", text.strip())
    text = SIGNOFF_RE.sub("", text).strip()
    return text


NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")


def fact_check(profile: Profile, docs: ApplicationDocs) -> list[str]:
    """Repair in place: unknown sections/bullets dropped, new numbers reverted, missing jobs restored,
    unknown skills removed. Returns what was fixed."""
    fixes: list[str] = []
    index = profile.bullet_index()
    ids = {e.id for e in profile.experience + profile.projects}
    for sections in (docs.experience, docs.projects):
        for sec in list(sections):
            if sec.experience_id not in ids:
                sections.remove(sec)
                fixes.append(f"dropped unknown section {sec.experience_id}")
                continue
            kept = []
            for b in sec.bullets:
                src = index.get(b.source_id)
                if not src or src[0].id != sec.experience_id:
                    fixes.append(f"removed bullet with unknown source {b.source_id!r}")
                    continue
                if set(NUM_RE.findall(b.text)) - set(NUM_RE.findall(src[1].text)):
                    fixes.append(f"{b.source_id}: added numbers, reverted to original")
                    b.text = src[1].text
                kept.append(b)
            sec.bullets = kept
    shown = {s.experience_id for s in docs.experience}
    for e in profile.experience:
        if e.id not in shown:
            docs.experience.append(TailoredSection(experience_id=e.id, bullets=[
                TailoredBullet(source_id=b.id, text=b.text) for b in e.bullets[:3]]))
            fixes.append(f"restored hidden job {e.title} at {e.company}")
    order = {e.id: i for i, e in enumerate(profile.experience)}
    docs.experience.sort(key=lambda s: order.get(s.experience_id, 99))
    allowed = {s.lower(): s for s in profile.skills}
    bad = [s for s in docs.skills if s.lower() not in allowed]
    if bad:
        fixes.append(f"removed skills not in profile: {bad}")
    docs.skills = [allowed[s.lower()] for s in docs.skills if s.lower() in allowed] or profile.skills
    return fixes
