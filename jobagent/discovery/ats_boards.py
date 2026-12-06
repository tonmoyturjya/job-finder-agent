"""Public ATS job-board APIs: Greenhouse, Lever, Ashby (per company)."""
from __future__ import annotations

from jobagent.discovery.base import Job, get_json, strip_html


def parse_greenhouse(token: str, data: dict) -> list[Job]:
    return [
        Job(
            source="greenhouse", source_id=f"{token}/{j['id']}", title=j.get("title", ""),
            company=data.get("company_name") or token, location=(j.get("location") or {}).get("name", ""),
            url=j.get("absolute_url", ""), description=strip_html(j.get("content", "")),
            posted=(j.get("updated_at") or "")[:10], ats="greenhouse",
            apply_url=f"https://job-boards.greenhouse.io/{token}/jobs/{j['id']}",
        )
        for j in data.get("jobs", [])
    ]


def parse_lever(site: str, data: list) -> list[Job]:
    out = []
    for j in data:
        cats = j.get("categories") or {}
        hosted = j.get("hostedUrl", "")
        rng = j.get("salaryRange") or {}
        out.append(Job(
            source="lever", source_id=f"{site}/{j['id']}", title=j.get("text", ""), company=site,
            location=cats.get("location") or "", url=hosted,
            description=j.get("descriptionPlain") or strip_html(j.get("description", "")),
            tags=[t for t in (cats.get("team"), cats.get("commitment")) if t],
            work_mode={"remote": "remote", "hybrid": "hybrid", "on-site": "onsite"}.get((j.get("workplaceType") or "").lower(), ""),
            salary_min=rng.get("min"), salary_max=rng.get("max"), salary_currency=rng.get("currency") or "",
            salary_period={"per-year-salary": "year", "per-hour-wage": "hour", "per-month-salary": "month"}.get(rng.get("interval", ""), ""),
            ats="lever", apply_url=j.get("applyUrl") or f"{hosted}/apply",
        ))
    return out


def parse_ashby(org: str, data: dict) -> list[Job]:
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        job_url = j.get("jobUrl", "")
        wp = (j.get("workplaceType") or "").lower()
        out.append(Job(
            source="ashby", source_id=f"{org}/{j['id']}", title=j.get("title", ""), company=org,
            location=j.get("location") or "", url=job_url,
            description=j.get("descriptionPlain") or strip_html(j.get("descriptionHtml", "")),
            posted=(j.get("publishedAt") or "")[:10],
            work_mode="remote" if j.get("isRemote") or wp == "remote" else {"hybrid": "hybrid", "onsite": "onsite"}.get(wp, ""),
            salary_text=((j.get("compensation") or {}).get("compensationTierSummary") or ""),
            ats="ashby", apply_url=j.get("applyUrl") or f"{job_url}/application",
        ))
    return out


def fetch(ats: str, name: str) -> list[Job]:
    if ats == "greenhouse":
        return parse_greenhouse(name, get_json(f"https://boards-api.greenhouse.io/v1/boards/{name}/jobs", {"content": "true"}))
    if ats == "lever":
        return parse_lever(name, get_json(f"https://api.lever.co/v0/postings/{name}", {"mode": "json"}))
    if ats == "ashby":
        return parse_ashby(name, get_json(f"https://api.ashbyhq.com/posting-api/job-board/{name}", {"includeCompensation": "true"}))
    raise ValueError(f"unknown ATS {ats}")
