"""Two-stage scoring: a free rule score for everything, then Claude for the shortlist."""
from __future__ import annotations

import difflib
import json
import re

from pydantic import BaseModel, Field

from jobagent import llm
from jobagent.discovery.base import Job
from jobagent.profile.models import Profile

DESC_CHARS = 3000


def skill_hits(skills: list[str], text: str) -> list[str]:
    low = text.lower()
    return [s for s in skills if re.search(rf"(?<![a-z0-9]){re.escape(s.lower())}(?![a-z0-9])", low)]


def rule_score(job: Job, profile: Profile) -> int:
    """0-100: 60% skill coverage of the posting, 40% title similarity to the best target role."""
    hits = skill_hits(profile.skills, f"{job.title} {' '.join(job.tags)} {job.description}")
    coverage = min(1.0, len(hits) / max(3, min(10, len(profile.skills) // 2)))
    title_sim = max((difflib.SequenceMatcher(None, job.title.lower(), r.lower()).ratio()
                     for r in profile.preferences.target_roles), default=0)
    return round(100 * (0.6 * coverage + 0.4 * title_sim))


class JobScore(BaseModel):
    job_id: str
    score: int = Field(description="0-100 overall fit")
    sector: str = Field(description="Industry/sector of the employer, e.g. 'Fintech', 'Healthcare'")
    matched_skills: list[str]
    missing_skills: list[str] = Field(description="Important requirements the candidate lacks")
    reason: str = Field(description="One sentence explaining the score")


class ScoreBatch(BaseModel):
    scores: list[JobScore]


SYSTEM = """You are an experienced recruiter scoring candidate-job fit.
Score 0-100: 90+ near-perfect, 75-89 strong, 60-74 plausible stretch, <60 weak.
Weigh: must-have skills and transferable experience, seniority/years fit, domain/sector relevance to the
candidate's experience and education, and the candidate's target roles and sectors. Be strict and consistent
across jobs. Return exactly one score per job_id."""


def llm_scores(profile: Profile, jobs: list[Job], batch: int = 10, log=print) -> dict[str, JobScore]:
    facts = profile.model_dump(include={"headline", "summary", "years_experience", "seniority", "skills", "keywords",
                                        "education", "certifications"})
    facts["experience"] = [{"title": e.title, "company": e.company, "dates": f"{e.start}-{e.end}",
                            "bullets": [b.text for b in e.bullets]} for e in profile.experience]
    facts["target_roles"] = profile.preferences.target_roles
    facts["target_sectors"] = profile.preferences.sectors
    out: dict[str, JobScore] = {}
    for i in range(0, len(jobs), batch):
        chunk = jobs[i:i + batch]
        log(f"   AI scoring {i + 1}-{i + len(chunk)} of {len(jobs)}")
        payload = [{"job_id": j.id, "title": j.title, "company": j.company, "location": j.location,
                    "work_mode": j.work_mode, "description": j.description[:DESC_CHARS]} for j in chunk]
        res = llm.structured(ScoreBatch, SYSTEM,
                             f"<candidate>\n{json.dumps(facts, ensure_ascii=False)}\n</candidate>\n"
                             f"<jobs>\n{json.dumps(payload, ensure_ascii=False)}\n</jobs>", effort="low")
        ids = {j.id for j in chunk}
        for s in res.scores:
            if s.job_id in ids:
                s.score = max(0, min(100, s.score))
                out[s.job_id] = s
    return out
