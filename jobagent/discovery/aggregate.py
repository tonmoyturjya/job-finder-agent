"""Normalise (salary, work mode, ATS link) and deduplicate listings from every source."""
from __future__ import annotations

import re

from jobagent.discovery import ats_boards, boards
from jobagent.discovery.base import Job
from jobagent.profile.models import Profile

LEVER_RE = re.compile(r"jobs\.lever\.co/([\w.-]+)/([0-9a-f-]{36})")
ASHBY_RE = re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})")
GH_RE = re.compile(r"greenhouse\.io/([\w-]+)/jobs/(\d+)")

CURRENCY = {"$": "USD", "€": "EUR", "£": "GBP", "usd": "USD", "eur": "EUR", "gbp": "GBP", "cad": "CAD", "aud": "AUD", "inr": "INR"}
SALARY_RE = re.compile(
    r"(?P<cur>[$€£]|\b(?:USD|EUR|GBP|CAD|AUD|INR)\b)\s?(?P<lo>\d[\d,.]*)\s?(?P<lok>[kK])?"
    r"(?:\s*(?:-|–|—|to)\s*(?P=cur)?\s?(?P<hi>\d[\d,.]*)\s?(?P<hik>[kK])?)?"
    r"(?:\s*(?:/|per|an|a)\s*(?P<per>year|yr|annum|hour|hr|month|mo))?",
    re.I,
)


def _num(s: str, k: str | None) -> float:
    v = float(s.replace(",", ""))
    return v * 1000 if k else v


def parse_salary(text: str) -> tuple[float | None, float | None, str, str]:
    """Return (min, max, currency, period) from free text like '$120k - $150k' or '€60,000 per year'."""
    for m in SALARY_RE.finditer(text or ""):
        try:
            lo = _num(m["lo"], m["lok"])
            hi = _num(m["hi"], m["hik"] or m["lok"]) if m["hi"] else lo
        except ValueError:
            continue
        per = (m["per"] or "").lower()
        period = "hour" if per in {"hour", "hr"} else "month" if per in {"month", "mo"} else ""
        if not period:
            period = "hour" if hi < 500 else "month" if hi < 15000 else "year"
        if period == "year" and hi < 10000:  # "$5 - $10" style noise
            continue
        return lo, max(lo, hi), CURRENCY.get(m["cur"].lower(), "USD"), period
    return None, None, "", ""


def infer_work_mode(job: Job) -> str:
    if job.work_mode:
        return job.work_mode
    hay = f"{job.title} {job.location}".lower()
    head = job.description[:1500].lower()
    if "hybrid" in hay or "hybrid" in head:
        return "hybrid"
    if "remote" in hay or re.search(r"\b(fully|100%) remote\b|\bremote[- ]first\b", head):
        return "remote"
    return "onsite" if job.location else ""


def detect_ats(job: Job) -> Job:
    if job.ats:
        return job
    if m := LEVER_RE.search(job.url):
        job.ats, job.apply_url = "lever", f"https://jobs.lever.co/{m[1]}/{m[2]}/apply"
    elif m := ASHBY_RE.search(job.url):
        job.ats, job.apply_url = "ashby", f"https://jobs.ashbyhq.com/{m[1]}/{m[2]}/application"
    elif m := GH_RE.search(job.url):
        job.ats, job.apply_url = "greenhouse", f"https://job-boards.greenhouse.io/{m[1]}/jobs/{m[2]}"
    return job


def normalise(job: Job) -> Job:
    if job.salary_min is None:
        lo, hi, cur, per = parse_salary(job.salary_text) if job.salary_text else (None, None, "", "")
        if lo is None:
            lo, hi, cur, per = parse_salary(job.description)
        job.salary_min, job.salary_max = lo, hi
        job.salary_currency = job.salary_currency or cur
        job.salary_period = job.salary_period or per
    job.work_mode = infer_work_mode(job)
    return detect_ats(job)


def dedupe(jobs: list[Job]) -> list[Job]:
    seen: set = set()
    out = []
    for j in jobs:
        keys = {j.url.split("?")[0].rstrip("/").lower(),
                (j.company.strip().lower(), re.sub(r"\W+", " ", j.title.lower()).strip(), j.location.lower()[:20])}
        if keys & seen:
            continue
        seen |= keys
        out.append(j)
    return out


def discover(profile: Profile, log=print) -> list[Job]:
    prefs = profile.preferences
    jobs: list[Job] = []
    for ats, names in prefs.companies.model_dump().items():
        for name in names:
            try:
                found = ats_boards.fetch(ats, name)
                log(f"   {ats}/{name}: {len(found)} open roles")
                jobs += found
            except Exception as exc:
                log(f"   {ats}/{name}: failed ({exc})")
    place = prefs.locations[0].place if prefs.locations else ""
    for role in prefs.target_roles[:5]:
        for name, fn in boards.enabled().items():
            try:
                found = fn(role, place)
                log(f"   {name} '{role}': {len(found)}")
                jobs += found
            except Exception as exc:
                log(f"   {name} '{role}': failed ({exc})")
    return dedupe([normalise(j) for j in jobs])
