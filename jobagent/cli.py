"""python -m jobagent <command>

  init --cv FILE        build workspace/profile.yaml from your CV (then review it)
  discover              fetch listings from job APIs + your ATS company boards
  match                 hard filters + scoring  -> matched / skipped
  tailor                tailored resume + cover letter for top matches -> tailored
  apply                 fill / submit applications (--mode preview|review|auto)
  run                   discover -> match -> tailor -> apply
  status | dashboard | audit
  gui                   open the graphical app in your browser
"""
from __future__ import annotations

import argparse
import sys
from contextlib import closing

from jobagent import config
from jobagent.llm import LLMError
from jobagent.tracking.db import DB


def log(msg: str) -> None:
    print(msg, flush=True)


def cmd_init(a):
    from jobagent.profile.ingest import ingest
    from jobagent.profile.store import save_profile

    if config.profile_path().exists() and not a.force:
        sys.exit(f"{config.profile_path()} exists. Edit it, or pass --force to rebuild from the CV.")
    log(f"Reading {a.cv} ...")
    path = save_profile(ingest(a.cv))
    log(f"Profile saved: {path}")
    log("Review it now. Confirm or fill: preferences (target_roles, locations + modes, salary, sectors,")
    log("companies to watch), work_auth, notice_period and eeo. Suggested roles/sectors came from your CV.")


def _profile():
    from jobagent.profile.store import load_profile
    return load_profile()


def cmd_discover(a, db: DB):
    from jobagent.discovery.aggregate import discover

    log("Discovering jobs ...")
    jobs = discover(_profile(), log=log)
    new = sum(db.add_job(j) for j in jobs)
    log(f"   {len(jobs)} listings after dedupe, {new} new")


def cmd_match(a, db: DB):
    from jobagent.matching.engine import run_matching

    log("Matching ...")
    s = run_matching(db, _profile(), top_k=a.top_k, log=log)
    log(f"   matched {s['matched']}, below threshold {s['below_threshold']}, filtered out {s['filtered_out']}")


def cmd_tailor(a, db: DB):
    from jobagent.apply.runner import tailor_job

    profile = _profile()
    rows = db.ranked("matched", min_score=a.min_score or profile.preferences.min_match_score)[: a.limit]
    log(f"Tailoring documents for {len(rows)} jobs ...")
    for r in rows:
        log(f" - {r['title']} @ {r['company']} ({r['score']})")
        try:
            tailor_job(db, profile, r["id"], formats=a.formats.split(","), log=log)
        except LLMError as exc:
            db.set_status(r["id"], "failed", f"tailoring failed: {exc}")
            log(f"   failed: {exc}")


def cmd_apply(a, db: DB):
    from jobagent.apply.guardrails import Limits, RateLimiter
    from jobagent.apply.runner import SUPPORTED_ATS, apply_job
    from jobagent.profile.store import load_answers

    profile, bank = _profile(), load_answers()
    rows = db.ranked("tailored", "queued")[: a.limit]
    if not rows:
        log("Nothing to apply to. Run `tailor` first.")
        return
    limiter = RateLimiter(db, Limits(max_per_run=a.limit, daily_cap=a.daily_cap, min_gap_seconds=a.min_gap,
                                     company_cooldown_days=a.cooldown_days))
    need_browser = any(r["ats"] in SUPPORTED_ATS for r in rows)
    pw = browser = page = None
    if need_browser:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=a.headless or a.mode == "preview")
        page = browser.new_page()
    log(f"Applying ({a.mode} mode) to {len(rows)} jobs ...")
    try:
        for r in rows:
            log(f"\n- {r['title']} @ {r['company']} ({r['score']}, {r['ats'] or 'manual site'})")
            try:
                result = apply_job(db, page, profile, bank, r["id"], a.mode, limiter, log=log)
            except LLMError as exc:
                db.set_status(r["id"], "failed", str(exc))
                result = "failed"
            except Exception as exc:  # page crashes, timeouts
                db.set_status(r["id"], "failed", f"{type(exc).__name__}: {str(exc)[:200]}")
                result = "failed"
            log(f"  -> {result}")
    finally:
        if browser:
            browser.close()
        if pw:
            pw.stop()


def cmd_run(a, db: DB):
    cmd_discover(a, db)
    cmd_match(a, db)
    cmd_tailor(a, db)
    cmd_apply(a, db)
    cmd_dashboard(a, db)


def cmd_status(a, db: DB):
    counts = db.counts()
    log(" | ".join(f"{k}: {counts.get(k, 0)}" for k in ("discovered", "matched", "tailored", "queued", "applied", "needs_review", "skipped", "failed")))
    for r in db.ranked("matched", "tailored", "queued", "applied", "needs_review", "failed")[:30]:
        log(f"{r['status']:<13}{r['score']:>4}  {r['title'][:42]:<42} {r['company'][:18]:<18} {r['status_note'][:50]}")


def cmd_dashboard(a, db: DB):
    from jobagent.tracking.dashboard import build
    log(f"Dashboard: {build(db)}")


def cmd_audit(a, db: DB):
    from jobagent.tracking.dashboard import export_audit
    log(f"Audit log: {export_audit(db, config.home() / 'audit_log.csv')}")


def main() -> None:
    p = argparse.ArgumentParser(prog="jobagent", description="Job Finder & Application Agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--cv", required=True)
    i.add_argument("--force", action="store_true")
    for name in ("discover", "status", "dashboard", "audit"):
        sub.add_parser(name)
    g = sub.add_parser("gui", help="open the graphical app")
    g.add_argument("--port", type=int, default=8765)
    g.add_argument("--no-open", action="store_true")
    g.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to serve on a network / in a container")
    m = sub.add_parser("match")
    m.add_argument("--top-k", type=int, default=30, help="how many filtered jobs Claude scores per run")
    t = sub.add_parser("tailor")
    t.add_argument("--limit", type=int, default=5)
    t.add_argument("--min-score", type=int, default=0)
    t.add_argument("--formats", default="pdf,docx,md,tex")
    ap = sub.add_parser("apply")
    r = sub.add_parser("run")
    r.add_argument("--top-k", type=int, default=30)
    r.add_argument("--min-score", type=int, default=0)
    r.add_argument("--formats", default="pdf,docx,md,tex")
    for x in (ap, r):
        x.add_argument("--mode", choices=["preview", "review", "auto"], default="preview" if x is r else "review")
        x.add_argument("--limit", type=int, default=5)
        x.add_argument("--daily-cap", type=int, default=10)
        x.add_argument("--min-gap", type=int, default=90, help="seconds between submissions")
        x.add_argument("--cooldown-days", type=int, default=30, help="one application per company per N days")
        x.add_argument("--headless", action="store_true")
    a = p.parse_args()
    try:
        if a.cmd == "init":
            cmd_init(a)
            return
        if a.cmd == "gui":
            from jobagent.gui.server import serve
            serve(a.port, not a.no_open, a.host)
            return
        with closing(DB()) as db:
            globals()[f"cmd_{a.cmd}"](a, db)
    except (LLMError, FileNotFoundError, ValueError) as exc:
        sys.exit(f"Error: {exc}")
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
