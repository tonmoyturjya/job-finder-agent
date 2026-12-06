"""General job APIs (allowed, keyless or free-key): Remotive, Arbeitnow, Adzuna."""
from __future__ import annotations

import os

from jobagent.discovery.base import Job, get_json, strip_html


def parse_remotive(data: dict) -> list[Job]:
    return [
        Job(
            source="remotive", source_id=str(j.get("id")), title=j.get("title", ""), company=j.get("company_name", ""),
            location=j.get("candidate_required_location") or "Remote", url=j.get("url", ""),
            description=strip_html(j.get("description", "")), posted=(j.get("publication_date") or "")[:10],
            salary_text=j.get("salary") or "", work_mode="remote", tags=list(j.get("tags") or []),
        )
        for j in data.get("jobs", [])
    ]


def remotive(query: str, location: str = "", limit: int = 30) -> list[Job]:
    return parse_remotive(get_json("https://remotive.com/api/remote-jobs", {"search": query, "limit": limit}))[:limit]


def parse_arbeitnow(data: dict) -> list[Job]:
    return [
        Job(
            source="arbeitnow", source_id=j.get("slug", ""), title=j.get("title", ""), company=j.get("company_name", ""),
            location=j.get("location") or "", url=j.get("url", ""), description=strip_html(j.get("description", "")),
            work_mode="remote" if j.get("remote") else "", tags=list(j.get("tags") or []),
        )
        for j in data.get("data", [])
    ]


def arbeitnow(query: str, location: str = "", limit: int = 30, pages: int = 3) -> list[Job]:
    words = [w for w in query.lower().split() if len(w) > 2]
    out: list[Job] = []
    for page in range(1, pages + 1):
        data = get_json("https://www.arbeitnow.com/api/job-board-api", {"page": page})
        for j in parse_arbeitnow(data):
            hay = f"{j.title} {' '.join(j.tags)}".lower()
            if all(w in hay for w in words[:2]):
                out.append(j)
        if len(out) >= limit or not data.get("data"):
            break
    return out[:limit]


def parse_adzuna(data: dict) -> list[Job]:
    out = []
    for j in data.get("results", []):
        out.append(Job(
            source="adzuna", source_id=str(j.get("id")), title=strip_html(j.get("title", "")),
            company=(j.get("company") or {}).get("display_name", ""),
            location=(j.get("location") or {}).get("display_name", ""), url=j.get("redirect_url", ""),
            description=strip_html(j.get("description", "")), posted=(j.get("created") or "")[:10],
            salary_min=j.get("salary_min"), salary_max=j.get("salary_max"),
            salary_period="year" if j.get("salary_min") else "",
        ))
    return out


def adzuna(query: str, location: str = "", limit: int = 30) -> list[Job]:
    params = {"app_id": os.environ["ADZUNA_APP_ID"], "app_key": os.environ["ADZUNA_APP_KEY"], "what": query,
              "results_per_page": min(limit, 50), "content-type": "application/json"}
    if location:
        params["where"] = location
    country = os.getenv("ADZUNA_COUNTRY", "us")
    return parse_adzuna(get_json(f"https://api.adzuna.com/v1/api/jobs/{country}/search/1", params))[:limit]


def enabled() -> dict:
    srcs = {"remotive": remotive, "arbeitnow": arbeitnow}
    if os.getenv("ADZUNA_APP_ID") and os.getenv("ADZUNA_APP_KEY"):
        srcs["adzuna"] = adzuna
    return srcs
