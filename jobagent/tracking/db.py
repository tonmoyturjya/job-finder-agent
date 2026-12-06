"""SQLite tracking store: jobs, matches, applications (status machine) and an append-only audit log."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jobagent import config
from jobagent.discovery.base import Job

STATUSES = ("discovered", "matched", "tailored", "queued", "applied", "needs_review", "skipped", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, source TEXT, source_id TEXT, title TEXT, company TEXT, location TEXT,
  work_mode TEXT, salary_min REAL, salary_max REAL, salary_currency TEXT, salary_period TEXT,
  url TEXT, apply_url TEXT, ats TEXT, posted TEXT, description TEXT, tags TEXT,
  status TEXT NOT NULL DEFAULT 'discovered', status_note TEXT DEFAULT '',
  discovered_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS matches (
  job_id TEXT PRIMARY KEY REFERENCES jobs(id), score INTEGER, rule_score INTEGER, llm_score INTEGER,
  sector TEXT, matched_skills TEXT, missing_skills TEXT, reason TEXT, filter_notes TEXT, scored_at TEXT
);
CREATE TABLE IF NOT EXISTS applications (
  job_id TEXT PRIMARY KEY REFERENCES jobs(id), folder TEXT, resume_path TEXT, cover_letter_path TEXT,
  mode TEXT, submitted_at TEXT, confirmation TEXT, notes TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, job_id TEXT, event TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path | None = None):
        self.path = path or config.db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    # ----- audit log -----
    def log(self, job_id: str | None, event: str, **detail) -> None:
        self.conn.execute("INSERT INTO events (ts, job_id, event, detail) VALUES (?,?,?,?)",
                          (now(), job_id, event, json.dumps(detail, default=str)))
        self.conn.commit()

    def events(self, job_id: str | None = None) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM events", ()
        if job_id:
            q, args = q + " WHERE job_id=?", (job_id,)
        return list(self.conn.execute(q + " ORDER BY id", args))

    # ----- jobs -----
    def add_job(self, job: Job) -> bool:
        """Insert if new; returns True when new."""
        d = job.to_dict()
        d["tags"] = json.dumps(d["tags"])
        cols = ["id", "source", "source_id", "title", "company", "location", "work_mode", "salary_min", "salary_max",
                "salary_currency", "salary_period", "url", "apply_url", "ats", "posted", "description", "tags"]
        cur = self.conn.execute(
            f"INSERT OR IGNORE INTO jobs ({','.join(cols)}, discovered_at, updated_at) VALUES ({','.join('?' * len(cols))},?,?)",
            [d[c] for c in cols] + [now(), now()],
        )
        self.conn.commit()
        if cur.rowcount:
            self.log(job.id, "discovered", source=job.source, url=job.url)
        return bool(cur.rowcount)

    def job(self, job_id: str) -> Job:
        r = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row_to_job(r)

    def jobs(self, *statuses: str) -> list[sqlite3.Row]:
        if statuses:
            return list(self.conn.execute(
                f"SELECT * FROM jobs WHERE status IN ({','.join('?' * len(statuses))}) ORDER BY discovered_at", statuses))
        return list(self.conn.execute("SELECT * FROM jobs ORDER BY discovered_at"))

    def set_status(self, job_id: str, status: str, note: str = "", **detail) -> None:
        assert status in STATUSES, status
        self.conn.execute("UPDATE jobs SET status=?, status_note=?, updated_at=? WHERE id=?", (status, note, now(), job_id))
        self.conn.commit()
        self.log(job_id, f"status:{status}", note=note, **detail)

    # ----- matches -----
    def save_match(self, job_id: str, score: int, rule_score: int, llm_score: int | None, sector: str,
                   matched: list[str], missing: list[str], reason: str, filter_notes: list[str]) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO matches VALUES (?,?,?,?,?,?,?,?,?,?)",
            (job_id, score, rule_score, llm_score, sector, json.dumps(matched), json.dumps(missing), reason,
             json.dumps(filter_notes), now()),
        )
        self.conn.commit()

    def match(self, job_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM matches WHERE job_id=?", (job_id,)).fetchone()

    def ranked(self, *statuses: str, min_score: int = 0) -> list[sqlite3.Row]:
        st = statuses or ("matched",)
        return list(self.conn.execute(
            f"SELECT j.*, m.score, m.sector, m.reason, m.matched_skills, m.missing_skills FROM jobs j JOIN matches m ON m.job_id=j.id "
            f"WHERE j.status IN ({','.join('?' * len(st))}) AND m.score >= ? ORDER BY m.score DESC", (*st, min_score)))

    # ----- applications -----
    def save_application(self, job_id: str, **fields) -> None:
        existing = self.conn.execute("SELECT * FROM applications WHERE job_id=?", (job_id,)).fetchone()
        data = dict(existing) if existing else {"job_id": job_id}
        data.update({k: str(v) for k, v in fields.items()})
        cols = ["job_id", "folder", "resume_path", "cover_letter_path", "mode", "submitted_at", "confirmation", "notes"]
        self.conn.execute(f"INSERT OR REPLACE INTO applications ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                          [data.get(c) for c in cols])
        self.conn.commit()

    def application(self, job_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM applications WHERE job_id=?", (job_id,)).fetchone()

    # ----- guardrail queries -----
    def submissions_since(self, since: datetime) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM applications WHERE submitted_at >= ?", (since.isoformat(timespec="seconds"),)).fetchone()[0]

    def last_submission(self) -> datetime | None:
        r = self.conn.execute("SELECT MAX(submitted_at) FROM applications WHERE submitted_at IS NOT NULL AND submitted_at != ''").fetchone()[0]
        return datetime.fromisoformat(r) if r else None

    def applied_to_company_since(self, company: str, days: int) -> bool:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        return self.conn.execute(
            "SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id=a.job_id WHERE lower(j.company)=lower(?) AND a.submitted_at >= ?",
            (company, since)).fetchone()[0] > 0

    def counts(self) -> dict[str, int]:
        return {r[0]: r[1] for r in self.conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")}


def row_to_job(r: sqlite3.Row) -> Job:
    fields = {k: r[k] for k in ("source", "source_id", "title", "company", "location", "url", "description", "posted",
                                "salary_min", "salary_max", "salary_currency", "salary_period", "work_mode", "ats", "apply_url")}
    return Job(**{k: (v if v is not None or k.startswith("salary_m") else "") for k, v in fields.items()},
               tags=json.loads(r["tags"] or "[]"))


def open_db(path: Path | None = None) -> DB:
    return DB(path)


def with_db(fn):
    def wrapper(*a, **kw):
        with closing(DB()) as db:
            return fn(db, *a, **kw)
    return wrapper
