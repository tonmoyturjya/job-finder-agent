"""tailored -> queued -> applied | needs_review | failed | skipped, with full audit trail.

Modes
  preview : fill the form, screenshot it, never submit (dry run)
  review  : fill, then you check the browser and approve each submission (default)
  auto    : submit only when nothing is flagged and no CAPTCHA appears; otherwise falls back to
            review (interactive) or needs_review + alert (unattended)
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol

from jobagent import config
from jobagent.apply.answers import plan_answers
from jobagent.apply.filler import FormFiller, read_value
from jobagent.apply.guardrails import RateLimiter, alert
from jobagent.discovery.base import Job
from jobagent.documents import render, tailor
from jobagent.profile.models import AnswerBank, Profile
from jobagent.profile.store import save_answers
from jobagent.tracking.db import DB, now

SUPPORTED_ATS = {"greenhouse", "lever", "ashby"}


@dataclass
class Decision:
    choice: str  # submit (agent clicks Submit) | self (you submitted in the browser) | skip | later
    save_answers: bool = False


class Reviewer(Protocol):
    """Where human approval comes from: the terminal, or the GUI."""
    interactive: bool

    def review(self, job: Job, flagged: list[str], screenshot: Path) -> Decision: ...

    def wait(self, job: Job, message: str) -> None: ...


class TerminalReviewer:
    def __init__(self):
        self.interactive = sys.stdin.isatty()

    def review(self, job, flagged, screenshot):
        print("   Check the form in the browser window and fix anything flagged.")
        input("   Press Enter when it looks right (don't click Submit yet)... ")
        choice = input("   [a] submit it for me  [s] I'll submit it myself  [k] skip this job  [l] later: ").strip().lower()
        save = bool(flagged) and input("   Save your answers to flagged questions for future forms? [y/N] ").strip().lower() == "y"
        return Decision({"a": "submit", "s": "self", "k": "skip"}.get(choice, "later"), save)

    def wait(self, job, message):
        input(f"   {message} Press Enter... ")


def job_folder(job: Job) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", f"{job.company}-{job.title}")[:70].strip("-")
    return config.apps_dir() / f"{date.today().isoformat()}_{slug}_{job.id[:6]}"


# ---------- tailoring ----------
def tailor_job(db: DB, profile: Profile, job_id: str, formats=("pdf", "docx", "md", "tex"), log=print) -> dict:
    job = db.job(job_id)
    folder = job_folder(job)
    docs, fixes = tailor.generate(profile, job)
    files = render.write_all(profile, docs, job, folder, formats)
    (folder / "tailored.json").write_text(docs.model_dump_json(indent=2), encoding="utf-8")
    (folder / "job.json").write_text(json.dumps(job.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    for f in fixes:
        log(f"      fact check: {f}")
    db.save_application(job_id, folder=folder, resume_path=files["resume"], cover_letter_path=files["cover_letter"])
    db.set_status(job_id, "tailored", f"{len(fixes)} fact-check fixes", fixes=fixes,
                  files={k: str(v) for k, v in files.items() if k != "cover_text"})
    return files


def load_docs(db: DB, job_id: str) -> dict:
    app = db.application(job_id)
    folder = Path(app["folder"])
    tailored = json.loads((folder / "tailored.json").read_text())
    return {"resume": app["resume_path"], "cover_letter": app["cover_letter_path"], "cover_text": tailored["cover_letter"],
            "folder": folder}


# ---------- manual apply kit ----------
def write_kit(job: Job, profile: Profile, docs: dict) -> Path:
    c, w, s = profile.contact, profile.work_auth, profile.preferences.salary
    lines = [f"# Apply kit: {job.title} at {job.company}", "", f"Apply here: {job.url}", "",
             f"Resume: {Path(docs['resume']).name}", f"Cover letter: {Path(docs['cover_letter']).name}", "",
             "## Quick answers", f"- Name: {profile.full_name}", f"- Email: {c.email}", f"- Phone: {c.phone}",
             f"- LinkedIn: {c.linkedin}", f"- Authorized to work in: {', '.join(w.authorized_countries) or '-'}",
             f"- Needs sponsorship: {'Yes' if w.needs_sponsorship else 'No'}",
             f"- Salary expectation: {s.target or s.minimum or '-'} {s.currency}/{s.period}",
             f"- Notice period: {profile.preferences.notice_period or '-'}", "", "## Cover letter", "", docs["cover_text"]]
    path = Path(docs["folder"]) / "apply_kit.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------- applying ----------
def apply_job(db: DB, page, profile: Profile, bank: AnswerBank, job_id: str, mode: str, limiter: RateLimiter,
              reviewer: "Reviewer | None" = None, log=print, trust_written: bool = False) -> str:
    reviewer = reviewer or TerminalReviewer()
    job = db.job(job_id)
    docs = load_docs(db, job_id)
    folder: Path = docs["folder"]

    if job.ats not in SUPPORTED_ATS:
        kit = write_kit(job, profile, docs)
        db.set_status(job_id, "needs_review", f"manual site: apply kit at {kit}", kit=str(kit))
        return "needs_review"

    if mode != "preview" and (why := limiter.blocked(job.company)):
        db.log(job_id, "rate_limited", reason=why)
        log(f"   held back: {why}")
        return "tailored"

    db.set_status(job_id, "queued", f"{mode} run")
    filler = FormFiller(page, job.ats)
    filler.open(job.apply_url)
    if filler.left_ats():
        kit = write_kit(job, profile, docs)
        db.set_status(job_id, "needs_review", f"redirected to company site {page.url}; apply kit at {kit}")
        return "needs_review"
    if filler.login_wall():
        alert("Login required", f"{job.company}: {job.title}")
        db.set_status(job_id, "needs_review", "application page asks for a login/2FA")
        return "needs_review"
    fields = filler.fields()
    if not fields:
        db.set_status(job_id, "needs_review", "no application form found")
        return "needs_review"

    plan = plan_answers(fields, profile, bank, job, docs, trust_written)
    by_id = {f.id: f for f in fields}
    flagged = dict(plan.flagged)
    filled = 0
    for f in fields:
        if f.id in plan.values:
            if filler.fill(f, plan.values[f.id]):
                filled += 1
            elif f.required:
                flagged[f.id] = f"could not fill with '{plan.values[f.id][:60]}'"
    page.screenshot(path=str(folder / "form_filled.png"), full_page=True)
    record = [{"label": f.label, "kind": f.kind, "required": f.required, "value": plan.values.get(f.id, ""),
               "source": plan.sources.get(f.id, ""), "flag": flagged.get(f.id, "")} for f in fields]
    (folder / "answers.json").write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    challenge = filler.challenge_visible()
    db.log(job_id, "form_filled", filled=filled, fields=len(fields), flagged=list(flagged.values()), captcha=challenge)
    log(f"   filled {filled}/{len(fields)} fields")
    for fid, why in flagged.items():
        log(f"   ! {by_id[fid].label[:80]}: {why}")

    if mode == "preview":
        db.set_status(job_id, "tailored", "preview: form filled, not submitted", screenshot=str(folder / "form_filled.png"))
        return "tailored"

    def submitted(how: str) -> str:
        page.screenshot(path=str(folder / "confirmation.png"), full_page=True)
        db.save_application(job_id, mode=mode, submitted_at=now(), confirmation=folder / "confirmation.png", notes=how)
        db.set_status(job_id, "applied", how)
        limiter.record()
        return "applied"

    if challenge:
        alert("CAPTCHA", f"{job.company}: complete it in the browser")
    if mode == "auto" and not flagged and not challenge:
        limiter.wait_turn(log)
        outcome = filler.submit()
        if outcome == "applied":
            return submitted("auto-submitted")
        db.log(job_id, "submit_unconfirmed", outcome=outcome)
        alert("Check application", f"{job.company}: submission not confirmed ({outcome})")
    if mode == "auto" and not reviewer.interactive:
        db.set_status(job_id, "needs_review", "; ".join(flagged.values()) or "needs a human (CAPTCHA/unconfirmed)")
        return "needs_review"

    # ----- human approval checkpoint -----
    db.log(job_id, "awaiting_review", flagged=list(flagged.values()))
    decision = reviewer.review(job, [f"{by_id[fid].label}: {why}" for fid, why in flagged.items()], folder / "form_filled.png")
    db.log(job_id, "review_decision", choice=decision.choice, save_answers=decision.save_answers)
    if decision.save_answers and decision.choice != "self":
        new = {by_id[fid].label: v for fid in flagged if by_id[fid].kind != "file" and (v := read_value(page, by_id[fid]))}
        if new:
            for q, a in new.items():
                bank.add(q, a)
            save_answers(bank)
            db.log(job_id, "answers_saved", questions=list(new))
    if decision.choice == "submit":
        limiter.wait_turn(log)
        if filler.submit() == "applied":
            return submitted("submitted after review")
        reviewer.wait(job, "The submission wasn't confirmed. Finish it in the browser (e.g. a CAPTCHA), then continue.")
        if filler.confirmed():
            return submitted("submitted after review")
        db.set_status(job_id, "needs_review", "submit not confirmed")
        return "needs_review"
    if decision.choice == "self":
        reviewer.wait(job, "Click Submit in the browser, then continue.")
        return submitted("submitted by you" + ("" if filler.confirmed() else " (confirmation not detected)"))
    if decision.choice == "skip":
        db.set_status(job_id, "skipped", "skipped at review")
        return "skipped"
    db.set_status(job_id, "tailored", "postponed at review")
    return "tailored"
