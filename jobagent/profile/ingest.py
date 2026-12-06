"""Base CV (PDF / DOCX / Markdown / TXT / JSON, or a photo/scan as JPG / PNG / WEBP) -> Profile.

Facts are extracted by Claude; roles and sectors are only *suggested* from the CV and
must be confirmed by you in profile.yaml. Work authorization, salary and EEO are never
guessed."""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from jobagent import llm
from jobagent.profile.models import Contact, Education, Experience, Preferences, Profile


def read_text(path: str | Path) -> str:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"CV not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    elif suffix == ".docx":
        from docx import Document

        doc = Document(path)
        text = "\n".join(p.text for p in doc.paragraphs)
        for table in doc.tables:
            text += "\n" + "\n".join(" | ".join(c.text for c in row.cells) for row in table.rows)
    elif suffix in {".txt", ".md", ".markdown", ".json", ""}:
        text = path.read_text(encoding="utf-8", errors="ignore")
    else:
        raise ValueError(f"Unsupported CV format '{suffix}'. Use PDF, DOCX, Markdown, TXT or JSON.")
    text = text.strip()
    if not text:
        raise ValueError("No text found in the CV (is it a scanned image?).")
    return text


class CVExtract(BaseModel):
    contact: Contact
    headline: str
    summary: str
    years_experience: float
    seniority: str = Field(description="intern | entry | mid | senior | lead | executive")
    skills: list[str]
    experience: list[Experience] = Field(description="Most recent first; one bullet per achievement, copied faithfully")
    projects: list[Experience] = []
    education: list[Education] = []
    certifications: list[str] = []
    achievements: list[str] = Field(default=[], description="Awards, publications, honours not tied to one job")
    suggested_roles: list[str] = Field(description="3-6 job titles this experience and education fit")
    suggested_sectors: list[str] = Field(description="2-5 industries/sectors matching the experience and education")
    keywords: list[str] = Field(description="10-25 job-search keywords from the CV: job titles held, domains, methods, "
                                            "tools and technologies, certifications. Short phrases, no duplicates of skills")


SYSTEM = """Extract a structured candidate profile from a CV.
- Copy facts faithfully: employers, titles, dates, numbers, tools. Never invent or embellish.
- One bullet per achievement/responsibility; keep the candidate's wording, fixing only obvious typos.
- Leave fields empty when the CV doesn't say. Bullet/experience ids can be empty strings.
- suggested_roles and suggested_sectors are your suggestions from the experience and education."""


IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}
MAX_IMAGE_BYTES = 4_500_000  # API limit is 5 MB per image (base64 adds overhead the API doesn't count)


def image_block(path: Path) -> dict:
    """A photo of a CV as an image content block, downscaled if it's too big."""
    data, media = path.read_bytes(), IMAGE_TYPES[path.suffix.lower()]
    if len(data) > MAX_IMAGE_BYTES:
        from PIL import Image

        img = Image.open(io.BytesIO(data)).convert("RGB")
        img.thumbnail((2400, 2400))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        data, media = buf.getvalue(), "image/jpeg"
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": base64.b64encode(data).decode()}}


def cv_content(path: Path) -> str | list:
    """Text for text files; the file itself for photos and scanned PDFs (Claude reads them visually)."""
    suffix = path.suffix.lower()
    if suffix in IMAGE_TYPES:
        return [image_block(path), {"type": "text", "text": "This image is a photo or scan of the candidate's CV."}]
    if suffix == ".pdf":
        try:
            return f"<cv>\n{read_text(path)}\n</cv>"
        except ValueError:  # scanned PDF with no text layer
            pdf = base64.b64encode(path.read_bytes()).decode()
            return [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf}},
                    {"type": "text", "text": "This PDF is the candidate's CV."}]
    return f"<cv>\n{read_text(path)}\n</cv>"


def fill_missing_summary(data: dict) -> None:
    """If the CV had no readable headline/summary, build plain ones from facts already extracted."""
    exp, skills = data.get("experience") or [], data.get("skills") or []
    title = exp[0]["title"] if exp else (data.get("education") or [{}])[0].get("degree", "")
    if not data.get("headline") and title:
        data["headline"] = f"{title} - {', '.join(skills[:3])}" if skills else title
    if not data.get("summary") and title:
        years = data.get("years_experience") or 0
        exp_txt = f" with {years:g} years of experience" if years else ""
        data["summary"] = f"{title}{exp_txt}" + (f" in {', '.join(skills[:4])}." if skills else ".")


def clean_keywords(cv: CVExtract) -> list[str]:
    """Keywords that add something beyond the skills list (small local models tend to repeat skills)."""
    skills = {s.lower() for s in cv.skills}
    out: list[str] = []
    candidates = cv.keywords + [e.title for e in cv.experience] + [e.degree for e in cv.education] + cv.certifications
    for k in candidates:
        k = k.strip()
        if k and k.lower() not in skills and k.lower() not in {o.lower() for o in out}:
            out.append(k)
    return out[:25]


def ingest(path: str | Path) -> Profile:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"CV not found: {path}")
    if path.suffix.lower() == ".json":  # already structured?
        try:
            return Profile.model_validate(json.loads(path.read_text(encoding="utf-8"))).normalise_ids()
        except (ValidationError, json.JSONDecodeError):
            pass  # e.g. JSON Resume format: let Claude map it
    cv = llm.structured(CVExtract, SYSTEM, cv_content(path))
    data = cv.model_dump(exclude={"suggested_roles", "suggested_sectors"})
    data["keywords"] = clean_keywords(cv)
    fill_missing_summary(data)
    roles = [r for r in cv.suggested_roles if "intern" not in r.lower()] or cv.suggested_roles
    cv.suggested_roles = roles
    data["preferences"] = Preferences(target_roles=cv.suggested_roles, sectors=cv.suggested_sectors).model_dump()
    return Profile.model_validate(data).normalise_ids()
