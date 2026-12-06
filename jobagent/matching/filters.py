"""Hard filters: cheap, deterministic, explainable. A job must pass all of them."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from jobagent.discovery.base import Job
from jobagent.profile.models import Preferences

STOP = {"and", "the", "for", "of", "senior", "junior", "sr", "jr", "lead", "staff", "principal", "i", "ii", "iii", "iv"}
PERIOD_TO_YEAR = {"year": 1, "month": 12, "hour": 2080}


@dataclass
class FilterResult:
    passed: bool = True
    reasons: list[str] = field(default_factory=list)  # why it failed
    notes: list[str] = field(default_factory=list)  # soft warnings

    def fail(self, why: str):
        self.passed = False
        self.reasons.append(why)


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z+#.]*", text.lower()) if w not in STOP and len(w) > 1}


def role_aligned(title: str, roles: list[str]) -> bool:
    """Every meaningful word of at least one target role appears in the title (handles 'Senior Data Analyst, Growth')."""
    t = words(title)
    return any(words(r) and words(r) <= t for r in roles) or any(
        len(words(r) & t) >= max(1, len(words(r)) - 1) and len(words(r)) >= 3 for r in roles)


def annual(amount: float | None, period: str) -> float | None:
    return None if amount is None else amount * PERIOD_TO_YEAR.get(period or "year", 1)


def apply_filters(job: Job, prefs: Preferences) -> FilterResult:
    r = FilterResult()
    if any(c.lower() == job.company.lower() for c in prefs.exclude_companies):
        r.fail(f"excluded company {job.company}")
    hay = f"{job.title} {job.description}".lower()
    for kw in prefs.exclude_keywords:
        if re.search(rf"\b{re.escape(kw.lower())}\b", hay):
            r.fail(f"contains excluded keyword '{kw}'")

    if not role_aligned(job.title, prefs.target_roles):
        r.fail("title doesn't match a target role")

    # location / work mode
    if job.work_mode == "remote" and prefs.remote_anywhere:
        pass
    elif prefs.locations:
        loc = job.location.lower()
        ok = False
        for lp in prefs.locations:
            place = lp.place.lower()
            place_hit = place in loc or any(p.strip() and p.strip() in loc for p in place.split(","))
            mode = job.work_mode or "onsite"
            if mode == "remote" and "remote" in lp.modes and (place_hit or not loc.strip() or "remote" in loc):
                ok = True
            elif place_hit and mode in lp.modes:
                ok = True
        if not ok:
            r.fail(f"location/work mode '{job.location} ({job.work_mode or 'unknown'})' not in preferences")
    if not job.work_mode:
        r.notes.append("work mode not stated")

    # salary
    s = prefs.salary
    if s.minimum:
        top = annual(job.salary_max, job.salary_period)
        floor = annual(s.minimum, s.period)
        if top is None:
            r.notes.append("salary not listed")
        elif job.salary_currency and job.salary_currency.upper() != s.currency.upper():
            r.notes.append(f"salary in {job.salary_currency}, not compared")
        elif top < floor:
            r.fail(f"salary up to {top:,.0f}/yr is below your minimum {floor:,.0f}/yr")
    return r
