"""Candidate profile + preferences. Experience bullets and skills are the ONLY facts
documents may use."""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

WorkMode = Literal["remote", "hybrid", "onsite"]


class Contact(BaseModel):
    first_name: str
    last_name: str
    email: str
    phone: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    linkedin: str = ""
    github: str = ""
    website: str = ""


class Bullet(BaseModel):
    id: str = ""
    text: str


class Experience(BaseModel):
    id: str = ""
    title: str
    company: str
    location: str = ""
    start: str = ""
    end: str = "Present"
    bullets: list[Bullet]


class Education(BaseModel):
    degree: str
    school: str
    year: str = ""
    details: list[str] = []


class LocationPref(BaseModel):
    place: str = Field(description="City, region or country, e.g. 'New York' or 'United States'")
    modes: list[WorkMode] = ["remote", "hybrid", "onsite"]


class SalaryPref(BaseModel):
    minimum: int | None = Field(default=None, description="Lowest acceptable, in `period` units")
    target: int | None = None
    currency: str = "USD"
    period: Literal["year", "month", "hour"] = "year"


class Companies(BaseModel):
    greenhouse: list[str] = []
    lever: list[str] = []
    ashby: list[str] = []


class Preferences(BaseModel):
    target_roles: list[str]
    locations: list[LocationPref] = []
    remote_anywhere: bool = True
    salary: SalaryPref = SalaryPref()
    sectors: list[str] = []
    sectors_strict: bool = False
    exclude_companies: list[str] = []
    exclude_keywords: list[str] = []
    min_match_score: int = 70
    notice_period: str = ""
    companies: Companies = Companies()


class WorkAuth(BaseModel):
    authorized_countries: list[str] = []
    needs_sponsorship: bool = False
    notes: str = ""


class EEO(BaseModel):
    gender: str = "Decline to self-identify"
    race: str = "Decline to self-identify"
    hispanic_latino: str = "Decline to self-identify"
    veteran: str = "I don't wish to answer"
    disability: str = "I don't wish to answer"


class Profile(BaseModel):
    contact: Contact
    headline: str
    summary: str
    years_experience: float = 0
    seniority: str = "mid"
    skills: list[str]
    keywords: list[str] = Field(default=[], description="Search keywords parsed from the CV: titles, domains, tools")
    experience: list[Experience]
    projects: list[Experience] = []
    education: list[Education] = []
    certifications: list[str] = []
    achievements: list[str] = []
    work_auth: WorkAuth = WorkAuth()
    preferences: Preferences
    eeo: EEO = EEO()

    @property
    def full_name(self) -> str:
        return f"{self.contact.first_name} {self.contact.last_name}".strip()

    def bullet_index(self) -> dict[str, tuple[Experience, Bullet]]:
        return {b.id: (e, b) for e in self.experience + self.projects for b in e.bullets}

    def normalise_ids(self) -> "Profile":
        for prefix, items in (("e", self.experience), ("p", self.projects)):
            for i, exp in enumerate(items, 1):
                exp.id = f"{prefix}{i}"
                for j, b in enumerate(exp.bullets, 1):
                    b.id = f"{exp.id}b{j}"
        return self


class Answer(BaseModel):
    question: str
    answer: str


def norm_q(q: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", q.lower())).strip()


class AnswerBank(BaseModel):
    answers: list[Answer] = []

    def lookup(self, question: str) -> str | None:
        key = norm_q(question)
        return next((a.answer for a in self.answers if norm_q(a.question) == key), None)

    def add(self, question: str, answer: str) -> None:
        key = norm_q(question)
        self.answers = [a for a in self.answers if norm_q(a.question) != key] + [Answer(question=question, answer=answer)]
