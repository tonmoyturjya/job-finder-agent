"""discovered -> (skipped | matched): filters, rule score, Claude score on the top-k."""
from __future__ import annotations

from jobagent.matching.filters import apply_filters
from jobagent.matching.scoring import llm_scores, rule_score, skill_hits
from jobagent.profile.models import Profile
from jobagent.tracking.db import DB, row_to_job

LLM_WEIGHT = 0.75


def run_matching(db: DB, profile: Profile, top_k: int = 30, log=print) -> dict:
    prefs = profile.preferences
    rows = db.jobs("discovered")
    passed = []
    stats = {"checked": len(rows), "filtered_out": 0, "scored": 0, "matched": 0, "below_threshold": 0}
    for r in rows:
        job = row_to_job(r)
        f = apply_filters(job, prefs)
        rs = rule_score(job, profile)
        if not f.passed:
            db.save_match(r["id"], rs, rs, None, "", skill_hits(profile.skills, job.description), [], "; ".join(f.reasons), f.reasons)
            db.set_status(r["id"], "skipped", "; ".join(f.reasons))
            stats["filtered_out"] += 1
        else:
            passed.append((rs, job, f))
    passed.sort(key=lambda t: t[0], reverse=True)
    shortlist, rest = passed[:top_k], passed[top_k:]
    log(f"   {len(rows)} new jobs: {stats['filtered_out']} failed hard filters, {len(passed)} passed; scoring top {len(shortlist)} with AI")
    for rs, job, f in rest:  # keep for a later run with a bigger top-k
        db.save_match(job.id, rs, rs, None, "", skill_hits(profile.skills, job.description), [], "not in top-k shortlist yet", f.notes)

    scores = llm_scores(profile, [j for _, j, _ in shortlist], log=log) if shortlist else {}
    for rs, job, f in shortlist:
        s = scores.get(job.id)
        if not s:
            continue
        final = round(LLM_WEIGHT * s.score + (1 - LLM_WEIGHT) * rs)
        notes = list(f.notes)
        if prefs.sectors and not any(x.lower() in s.sector.lower() or s.sector.lower() in x.lower() for x in prefs.sectors):
            notes.append(f"sector '{s.sector}' not in your target sectors")
            if prefs.sectors_strict:
                db.save_match(job.id, final, rs, s.score, s.sector, s.matched_skills, s.missing_skills, s.reason, notes)
                db.set_status(job.id, "skipped", f"sector {s.sector} not targeted")
                stats["filtered_out"] += 1
                continue
        db.save_match(job.id, final, rs, s.score, s.sector, s.matched_skills, s.missing_skills, s.reason, notes)
        stats["scored"] += 1
        if final >= prefs.min_match_score:
            db.set_status(job.id, "matched", f"score {final}")
            stats["matched"] += 1
        else:
            db.set_status(job.id, "skipped", f"score {final} < {prefs.min_match_score}")
            stats["below_threshold"] += 1
    return stats
