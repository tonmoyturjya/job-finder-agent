"""Answer an application form from the stored profile.

Order: standard contact fields -> your approved answer bank -> Claude (must cite a profile fact,
give a confidence and a category). High-stakes questions are only auto-answered from explicit
profile fields; anything else needs your approval."""
from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from jobagent import llm
from jobagent.discovery.base import Job
from jobagent.profile.models import AnswerBank, Profile

HIGH_STAKES = re.compile(
    r"authori[sz]ed|sponsor|visa|citizen|clearance|salary|compensation|pay expectation|criminal|convict|felony|"
    r"background check|drug|relocat|non-compete|gender|race|ethnic|hispanic|veteran|disab|sexual orientation|"
    r"certify|attest|signature|age\b|18 years",
    re.I,
)
EXPLICIT_SOURCES = ("work_auth", "preferences.salary", "preferences.notice_period", "eeo", "answer_bank", "contact")


class FormField(BaseModel):
    id: str
    kind: str
    label: str
    required: bool = False
    options: list[str] = []


class FieldAnswer(BaseModel):
    field_id: str
    value: str = Field(description="Answer, or exact option label(s); separate several checkbox options with ' || '. Empty if unknown.")
    confidence: Literal["high", "medium", "low"]
    category: Literal["contact", "eligibility", "salary", "demographic", "experience", "motivation", "consent", "logistics", "other"]
    source: str = Field(description="Profile path or fact used, e.g. 'work_auth.needs_sponsorship', 'experience e1b2', 'answer_bank', or 'none'")


class FieldAnswers(BaseModel):
    answers: list[FieldAnswer]


STANDARD = [
    (r"\bfirst\s*name|given\s*name", lambda p: p.contact.first_name),
    (r"\blast\s*name|surname|family\s*name", lambda p: p.contact.last_name),
    (r"^\s*(full\s*|legal\s*)?name$", lambda p: p.full_name),
    (r"e-?mail", lambda p: p.contact.email),
    (r"phone|mobile", lambda p: p.contact.phone),
    (r"linkedin", lambda p: p.contact.linkedin),
    (r"github", lambda p: p.contact.github),
    (r"website|portfolio|personal\s*site", lambda p: p.contact.website or p.contact.github),
    (r"^\s*(current\s*)?(location|city)\b", lambda p: ", ".join(x for x in (p.contact.city, p.contact.state, p.contact.country) if x)),
    (r"current\s*(company|employer)", lambda p: p.experience[0].company if p.experience else ""),
    (r"current\s*(title|role|position)", lambda p: p.experience[0].title if p.experience else ""),
]


def standard_answer(f: FormField, profile: Profile, docs: dict) -> str | None:
    label = f.label.lower()
    if f.kind == "file":
        if "cover" in label:
            return str(docs["cover_letter"])
        if re.search(r"resume|cv\b|curriculum", label):
            return str(docs["resume"])
        return None
    if f.kind in {"text", "combobox"} and len(label) < 60:
        for pattern, fn in STANDARD:
            if re.search(pattern, label):
                return fn(profile) or None
    if f.kind == "textarea" and re.search(r"cover\s*letter", label):
        return docs.get("cover_text")
    return None


SYSTEM = """You fill job application forms for a candidate using ONLY their profile and approved answer bank.
- `source` must name the profile field or fact used. If the profile doesn't answer it: empty value, confidence "low", source "none".
- Eligibility (work authorization, sponsorship, visa, clearance): strictly from work_auth.
- Demographic/EEO: use the eeo values; pick the matching option or the decline option.
- Salary: preferences.salary (state the target, or minimum if no target, with currency). Notice/start date: preferences.notice_period.
- Never guess yes/no legal or eligibility questions (criminal history, clearance, age, non-compete...): leave empty if not in profile.
- select/radio/checkbox values must be copied exactly from the options.
- "How did you hear about us": "Company careers page" or the closest option.
- Free-text motivation questions: 2-4 sentences grounded in the profile and the job; confidence "medium".
- Consent to privacy notice / data processing: check it (category consent, confidence high). Marketing opt-ins: leave empty."""


def ai_answers(fields: list[FormField], profile: Profile, bank: AnswerBank, job: Job) -> dict[str, FieldAnswer]:
    if not fields:
        return {}
    facts = profile.model_dump(exclude={"experience", "projects"})
    facts["experience"] = [{"id": e.id, "title": e.title, "company": e.company, "dates": f"{e.start}-{e.end}",
                            "bullets": [f"{b.id}: {b.text}" for b in e.bullets]} for e in profile.experience]
    user = (f"<profile>\n{json.dumps(facts, ensure_ascii=False)}\n</profile>\n<answer_bank>\n{bank.model_dump_json()}\n</answer_bank>\n"
            f"<job>{job.title} at {job.company} ({job.location})\n{job.description[:2000]}</job>\n"
            f"<fields>\n{json.dumps([f.model_dump() for f in fields], ensure_ascii=False)}\n</fields>")
    res = llm.structured(FieldAnswers, SYSTEM, user, effort="medium")
    valid = {f.id for f in fields}
    return {a.field_id: a for a in res.answers if a.field_id in valid}


class Plan(BaseModel):
    values: dict[str, str] = {}
    sources: dict[str, str] = {}
    flagged: list[tuple[str, str]] = []  # (field_id, reason)


def plan_answers(fields: list[FormField], profile: Profile, bank: AnswerBank, job: Job, docs: dict,
                 trust_written: bool = False) -> Plan:
    """trust_written: submit Claude's free-text answers (e.g. "Why this company?") without asking you.
    High-stakes questions (eligibility, salary, demographics) still need an explicit profile source."""
    plan = Plan()
    rest = []
    for f in fields:
        if (v := standard_answer(f, profile, docs)) is not None:
            plan.values[f.id], plan.sources[f.id] = v, "contact/documents"
        elif (v := bank.lookup(f.label)) is not None:
            plan.values[f.id], plan.sources[f.id] = v, "answer_bank"
        elif f.kind == "file":
            if f.required:
                plan.flagged.append((f.id, "required upload the profile can't provide"))
        else:
            rest.append(f)
    answers = ai_answers(rest, profile, bank, job)
    for f in rest:
        a = answers.get(f.id)
        if not a or not a.value or a.confidence == "low":
            if f.required:
                plan.flagged.append((f.id, "no answer in your profile"))
            continue
        plan.values[f.id], plan.sources[f.id] = a.value, a.source
        explicit = a.source.startswith(EXPLICIT_SOURCES)
        if (HIGH_STAKES.search(f.label) or a.category in {"eligibility", "salary", "demographic"}) and not explicit:
            plan.flagged.append((f.id, f"high-stakes answer not from an explicit profile field: '{a.value[:60]}'"))
        elif a.confidence == "medium" and f.required and not trust_written:
            plan.flagged.append((f.id, f"please check: '{a.value[:80]}'"))
    return plan
