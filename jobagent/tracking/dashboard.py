"""Static HTML dashboard of the pipeline (workspace/dashboard.html). No server needed."""
from __future__ import annotations

import json
from html import escape as e
from pathlib import Path

from jobagent import config
from jobagent.tracking.db import STATUSES, DB

CSS = """
:root{--bg:#fafaf9;--fg:#1c1917;--muted:#78716c;--line:#e7e5e4;--card:#fff;--accent:#4f46e5}
@media (prefers-color-scheme:dark){:root{--bg:#1c1917;--fg:#f5f5f4;--muted:#a8a29e;--line:#44403c;--card:#292524;--accent:#a5b4fc}}
body{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif}
main{max-width:1100px;margin:auto}h1{font-size:22px;font-weight:600}
.tiles{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0}.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 14px}
.tile b{display:block;font-size:20px}.tile span{color:var(--muted);font-size:12px}
input{width:100%;max-width:360px;padding:8px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg)}
.wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;margin-top:12px;background:var(--card)}
th,td{text-align:left;padding:8px;border-bottom:1px solid var(--line);vertical-align:top}th{font-size:12px;color:var(--muted);font-weight:500}
.st{font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid var(--line);white-space:nowrap}a{color:var(--accent)}
.muted{color:var(--muted);font-size:12px}
"""


def build(db: DB, path: Path | None = None) -> Path:
    path = path or config.home() / "dashboard.html"
    counts = db.counts()
    rows = db.conn.execute(
        "SELECT j.*, m.score, m.sector, m.reason, a.folder, a.submitted_at FROM jobs j LEFT JOIN matches m ON m.job_id=j.id "
        "LEFT JOIN applications a ON a.job_id=j.id ORDER BY (j.status='applied') DESC, m.score DESC").fetchall()
    tiles = "".join(f'<div class="tile"><b>{counts.get(s, 0)}</b><span>{s.replace("_", " ")}</span></div>' for s in STATUSES)
    trs = []
    for r in rows:
        sal = ""
        if r["salary_max"]:
            sal = f"{r['salary_currency'] or ''} {r['salary_min'] or 0:,.0f}–{r['salary_max']:,.0f}/{r['salary_period'] or 'yr'}"
        folder = f'<br><a href="{e(Path(r["folder"]).as_uri())}">documents</a>' if r["folder"] else ""
        trs.append(
            f"<tr><td><span class='st'>{e(r['status'])}</span></td><td>{r['score'] if r['score'] is not None else ''}</td>"
            f"<td><a href='{e(r['url'] or '')}'>{e(r['title'])}</a><br><span class='muted'>{e(r['company'])} · {e(r['location'] or '')} · {e(r['work_mode'] or '')}</span></td>"
            f"<td>{e(r['sector'] or '')}<br><span class='muted'>{e(sal)}</span></td>"
            f"<td>{e(r['reason'] or '')}<br><span class='muted'>{e(r['status_note'] or '')}</span>{folder}</td></tr>")
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Job pipeline</title><style>{CSS}</style></head><body><main>
<h1>Job pipeline</h1><div class="tiles">{tiles}</div>
<input id="q" placeholder="Filter by status, company, title, sector..." oninput="f()">
<div class="wrap"><table><thead><tr><th>Status</th><th>Score</th><th>Role</th><th>Sector / salary</th><th>Why / notes</th></tr></thead>
<tbody id="t">{''.join(trs)}</tbody></table></div></main>
<script>function f(){{const q=document.getElementById('q').value.toLowerCase();for(const tr of document.querySelectorAll('#t tr'))tr.style.display=tr.innerText.toLowerCase().includes(q)?'':'none'}}</script>
</body></html>"""
    path.write_text(html, encoding="utf-8")
    return path


def export_audit(db: DB, path: Path) -> Path:
    import csv

    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "job_id", "company", "title", "event", "detail"])
        for ev in db.conn.execute("SELECT e.*, j.company, j.title FROM events e LEFT JOIN jobs j ON j.id=e.job_id ORDER BY e.id"):
            w.writerow([ev["ts"], ev["job_id"], ev["company"], ev["title"], ev["event"], ev["detail"]])
    return path
