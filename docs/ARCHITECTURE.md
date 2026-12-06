# Job Finder & Application Agent: architecture

## 1. Services

| Service | Package | Responsibility |
|---|---|---|
| Profile & ingestion | `jobagent/profile/` | Parse a base CV (PDF, DOCX, Markdown, TXT, JSON) into a structured profile; store preferences (roles, locations + work modes, salary, sectors, work authorization) in `workspace/profile.yaml`. |
| Discovery & aggregation | `jobagent/discovery/` | Pull listings from job APIs (Remotive, Arbeitnow, Adzuna) and public ATS boards (Greenhouse, Lever, Ashby); normalise salary, work mode and ATS; deduplicate. |
| Matching & ranking | `jobagent/matching/` | Hard filters (exclusions, role, location/work mode, salary, sector), a cheap rule score (skills + title), then Claude semantic scoring on the shortlist. |
| Documents | `jobagent/documents/` | Tailored resume + cover letter per job from stored facts only, fact-checked, exported to DOCX, PDF, Markdown and LaTeX. |
| Application runner | `jobagent/apply/` | Playwright fills ATS forms, answers questions from the profile, applies guardrails (preview mode, approval checkpoints, rate limits, CAPTCHA/login alerts), submits. |
| Tracking | `jobagent/tracking/` | SQLite: jobs, matches, applications (status machine), append-only audit events; HTML dashboard. |
| LLM layer | `jobagent/llm.py` | One place for Claude calls: structured outputs (Pydantic), refusal handling, server-side fallbacks. |

## 2. Folder structure

```
jobagent/
  cli.py            init | discover | match | tailor | apply | run | status | dashboard | audit
  config.py         paths (workspace/), model, env loading
  llm.py            structured-output helper
  profile/          models.py  ingest.py  store.py
  discovery/        base.py  boards.py  ats_boards.py  aggregate.py
  matching/         filters.py  scoring.py  engine.py
  documents/        tailor.py  render.py
  apply/            filler.py  answers.py  guardrails.py  runner.py
  tracking/         db.py  dashboard.py
workspace/          (git-ignored) profile.yaml  answers.yaml  jobagent.db  applications/  dashboard.html
tests/
```

## 3. Status machine

`discovered → (skipped | matched) → tailored → queued → applied | needs_review | failed | skipped`

- `skipped` from matching = failed a hard filter or scored below threshold (reason stored).
- `needs_review` = the runner stopped for a human: CAPTCHA, login/2FA, unanswerable required question, unconfirmed submission.
- Every transition writes an `events` row (timestamp, job, event, JSON detail). Submitted applications also keep, in `workspace/applications/<job>/`: the resume and cover letter that were sent, `answers.json` (every field, value and its source), and screenshots of the filled form and confirmation page.

## 4. Key design choices and trade-offs

- **Python + Playwright.** Playwright handles modern React forms (Greenhouse, Ashby), file uploads and waiting better than Selenium, with one install for Chromium.
- **APIs before scraping.** Public JSON endpoints (ATS boards, Remotive, Adzuna) are stable and allowed. HTML scraping of LinkedIn/Indeed/Glassdoor breaks often and violates their terms, so they are not used.
- **Hybrid matching.** Hard filters and a rule score are free and remove most noise; Claude scores only the shortlist (`--top-k`), which keeps cost bounded. Claude gives real semantic fit (transferable skills, seniority, sector) that keyword overlap misses. Local embeddings were rejected for the MVP because they add a large model download for less benefit than the LLM pass.
- **Structured outputs everywhere.** Every LLM step returns a validated Pydantic object, so downstream code never parses free text.
- **No fabrication by construction.** Tailoring may only select and reword bullets by id from the stored profile; a deterministic fact check reverts new numbers, drops unknown bullets/skills and restores hidden jobs.
- **SQLite.** Zero setup and plenty for one person's job search; the `tracking/db.py` functions are the only DB access, so moving to PostgreSQL later is contained.
- **PDF via ReportLab.** Pure Python, always available. DOCX via python-docx. LaTeX source is exported and compiled only if `tectonic`/`pdflatex` exists.

## 5. Compliance and safety

- Applies only through public ATS application pages (Greenhouse, Lever, Ashby) that need no account. LinkedIn, Indeed, Workday and other login-based portals get an "apply kit" for manual submission.
- Never solves or bypasses CAPTCHAs or 2FA; it alerts you and marks the job `needs_review`.
- Rate limits: max per run, daily cap, minimum gap between submissions, one application per company per cooldown window.
- Preview (dry-run) mode fills forms but never submits. Review mode needs your approval per application. Auto mode submits only when every required answer came from stored facts with high confidence.
- High-stakes questions (eligibility, sponsorship, salary, criminal history, demographics, relocation, legal attestations) are answered only from explicit profile fields; otherwise they block auto-submit.
- Personal data stays local in `workspace/` (git-ignored). Only the text needed for each step is sent to the Claude API.

## 6. Roadmap

| Phase | Goal | Contents | Status |
|---|---|---|---|
| 1. MVP | Profile → ranked jobs → tailored documents | ingestion, preferences, discovery, filters + scoring, tailoring + exports, SQLite tracking, CLI | built |
| 2. Assisted apply | Human-in-the-loop applying | Playwright runner for Greenhouse/Lever/Ashby, preview + review modes, answer bank, audit log, apply kits | built |
| 3. Supervised autonomy | Unattended runs with guardrails | auto mode, rate limits, company cooldown, alerts, scheduled runs (cron/launchd), HTML dashboard | built (scheduling: run `jobagent run` from cron) |
| 4. Scale & quality | Broader coverage, better outcomes | more ATS adapters (SmartRecruiters, Workable, Recruitee), email confirmation parsing, outcome tracking (interviews/rejections) to tune scoring, web dashboard with approve/skip buttons, PostgreSQL | next |
