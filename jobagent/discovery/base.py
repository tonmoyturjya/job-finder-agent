"""Common job model + HTTP + text helpers."""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import asdict, dataclass, field

import httpx

USER_AGENT = "jobagent/0.2 (personal job search)"


@dataclass
class Job:
    source: str
    source_id: str
    title: str
    company: str
    location: str
    url: str
    description: str
    posted: str = ""
    salary_text: str = ""
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str = ""
    salary_period: str = ""  # year | month | hour
    work_mode: str = ""  # remote | hybrid | onsite | ""
    tags: list[str] = field(default_factory=list)
    ats: str = ""  # greenhouse | lever | ashby
    apply_url: str = ""

    @property
    def id(self) -> str:
        key = f"{self.source}:{self.source_id}" if self.source_id else self.url
        return hashlib.sha1(key.encode()).hexdigest()[:16]

    def to_dict(self) -> dict:
        return {**asdict(self), "id": self.id}


def strip_html(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def get_json(url: str, params: dict | None = None, timeout: float = 25.0):
    with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as c:
        r = c.get(url, params=params)
        r.raise_for_status()
        return r.json()
