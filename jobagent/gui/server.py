"""Job Agent web app: accounts (email, Google, GitHub, LinkedIn), onboarding, and the job pipeline.

FastAPI on 127.0.0.1 plus one HTML page. Every signed-in user has a private workspace folder
(HOME/users/<id>/) holding their profile, job database and generated documents. Long jobs
(reading the CV, finding jobs, tailoring, applying) run one at a time per user in a background
thread; the page polls /api/state for progress and for review requests."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
from contextlib import asynccontextmanager, closing
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from jobagent import config, llm
from jobagent.apply.runner import Decision
from jobagent.discovery.base import Job
from jobagent.gui import auth
from jobagent.tracking.db import DB

STATIC = Path(__file__).parent / "static"
DEFAULT_SETTINGS = {"mode": "auto", "limit": 5, "top_k": 30, "daily_cap": 10, "min_gap": 90, "cooldown_days": 30,
                    "onboarded": False, "autopilot": True, "every_hours": 12, "ai_answers": True, "auto_only": True,
                    "last_autopilot": 0}
BOOL_SETTINGS = {"onboarded", "autopilot", "ai_answers", "auto_only"}
CV_TYPES = {".pdf", ".docx", ".md", ".txt", ".json", ".jpg", ".jpeg", ".png", ".webp"}
MAX_UPLOAD = 20 * 1024 * 1024
# Company career boards searched when you haven't picked your own (all public Greenhouse/Lever/Ashby boards).
DEFAULT_COMPANIES = {
    "greenhouse": ["airbnb", "asana", "coinbase", "discord", "dropbox", "duolingo", "figma", "instacart", "lyft",
                   "pinterest", "reddit", "robinhood"],
    "lever": ["palantir", "spotify"],
    "ashby": ["linear", "notion", "openai", "ramp"],
}


# ---------------- background tasks ----------------
class Task:
    def __init__(self, home: Path, reviewer: "GUIReviewer"):
        self.home, self.reviewer = home, reviewer
        self.lock = threading.Lock()
        self.name = ""
        self.status = "idle"  # idle | running | done | error
        self.lines: list[str] = []
        self.started = self.finished = 0.0

    def log(self, msg: str) -> None:
        for line in str(msg).splitlines() or [""]:
            self.lines.append(f"{datetime.now():%H:%M:%S}  {line}")
        del self.lines[:-400]

    def start(self, name: str, fn) -> None:
        with self.lock:
            if self.status == "running":
                raise HTTPException(409, f"Busy: {self.name}")
            self.name, self.status, self.lines, self.started, self.finished = name, "running", [], time.time(), 0.0

        def run():
            try:
                with config.use_home(self.home):
                    fn(self.log)
                self.status = "done"
                self.log("Finished.")
            except llm.LLMError as exc:
                self.status = "error"
                self.log(f"Error: {exc}")
            except Exception as exc:
                self.status = "error"
                self.log(f"Error: {type(exc).__name__}: {exc}")
                traceback.print_exc()
            finally:
                self.finished = time.time()
                self.reviewer.clear()

        threading.Thread(target=run, daemon=True).start()

    def state(self) -> dict:
        return {"name": self.name, "status": self.status, "log": self.lines[-120:],
                "elapsed": round((self.finished or time.time()) - self.started) if self.started else 0}


class GUIReviewer:
    """Human approval checkpoints answered from the page instead of the terminal."""
    interactive = True

    def __init__(self):
        self.pending: dict | None = None
        self._event = threading.Event()
        self._answer: dict = {}

    def _ask(self, payload: dict) -> dict:
        self._event.clear()
        self.pending = payload
        self._event.wait()
        self.pending = None
        return self._answer

    def review(self, job: Job, flagged: list[str], screenshot: Path) -> Decision:
        a = self._ask({"kind": "review", "job_id": job.id, "title": job.title, "company": job.company, "url": job.apply_url,
                       "flagged": flagged, "screenshot": file_url(screenshot)})
        return Decision(a.get("choice", "later"), bool(a.get("save")))

    def wait(self, job: Job, message: str) -> None:
        self._ask({"kind": "wait", "job_id": job.id, "title": job.title, "company": job.company, "message": message})

    def answer(self, data: dict) -> None:
        if not self.pending:
            raise HTTPException(400, "Nothing is waiting for a decision.")
        self._answer = data
        self._event.set()

    def clear(self) -> None:
        if self.pending:
            self._answer = {"choice": "later"}
            self._event.set()


class Unattended:
    """Auto mode never waits for you: anything that needs a person goes to "Needs you" instead."""
    interactive = False

    def review(self, job, flagged, screenshot):
        return Decision("later")

    def wait(self, job, message):
        return None


class Runtime:
    """One user's background task and approval channel."""
    def __init__(self, home: Path):
        self.reviewer = GUIReviewer()
        self.task = Task(home, self.reviewer)


RUNTIMES: dict[str, Runtime] = {}
USERS: auth.Users | None = None


def users() -> auth.Users:
    global USERS
    if USERS is None or USERS.path != config.HOME / "users.db":
        USERS = auth.Users()
    return USERS


def runtime_for(uid: str, home: Path) -> Runtime:
    if uid not in RUNTIMES or RUNTIMES[uid].task.home != home:
        RUNTIMES[uid] = Runtime(home)
    return RUNTIMES[uid]


def runtime(request: Request) -> Runtime:
    return runtime_for(request.state.user["id"], config.home())


def due_runs(now: float | None = None) -> list[str]:
    """Start scheduled auto-pilot runs for every user whose next run is due. Returns the user ids started."""
    now = now or time.time()
    started = []
    if not llm.available():
        return started
    for user in users().all():
        home = auth.workspace(user)
        with config.use_home(home):
            s = settings()
            if not (s["onboarded"] and s["autopilot"] and config.profile_path().exists()):
                continue
            if now - s["last_autopilot"] < s["every_hours"] * 3600:
                continue
            rt = runtime_for(user["id"], home)
            if rt.task.status == "running":
                continue
            autopilot_run(rt, reason=f"Scheduled run (every {s['every_hours']} h).")
            started.append(user["id"])
    return started


def scheduler_loop(interval: int = 300) -> None:
    while True:
        try:
            due_runs()
        except Exception:
            traceback.print_exc()
        time.sleep(interval)


# ---------------- helpers ----------------
def file_url(path) -> str | None:
    if not path:
        return None
    try:
        rel = Path(path).resolve().relative_to(config.home().resolve())
    except ValueError:
        return None
    return f"/files/{rel.as_posix()}"


def settings() -> dict:
    p = config.home() / "settings.json"
    s = dict(DEFAULT_SETTINGS)
    if p.exists():
        s.update(json.loads(p.read_text()))
    return s


def profile_or_none():
    from jobagent.profile.store import load_profile
    try:
        return load_profile()
    except FileNotFoundError:
        return None


def salary_text(r) -> str:
    if not r["salary_max"]:
        return ""
    lo, hi, per = r["salary_min"] or r["salary_max"], r["salary_max"], r["salary_period"] or "year"
    fmt = (lambda v: f"{v / 1000:.0f}k") if per == "year" else (lambda v: f"{v:,.0f}")
    rng = fmt(hi) if lo == hi else f"{fmt(lo)}–{fmt(hi)}"
    return f"{r['salary_currency'] or ''} {rng}/{ {'year': 'yr', 'hour': 'hr', 'month': 'mo'}.get(per, per)}".strip()


# ---------------- pipeline steps run in the task thread ----------------
def step_find(log, top_k: int):
    from jobagent.discovery.aggregate import discover
    from jobagent.matching.engine import run_matching
    profile = profile_or_none()
    with closing(DB()) as db:
        log("Searching job boards and company career pages ...")
        jobs = discover(profile, log=log)
        new = sum(db.add_job(j) for j in jobs)
        log(f"{len(jobs)} listings, {new} new. Matching against your profile ...")
        s = run_matching(db, profile, top_k=top_k, log=log)
        log(f"Matched {s['matched']} jobs (filtered out {s['filtered_out']}, below your score threshold {s['below_threshold']}).")


def step_tailor(log, job_ids: list[str], db: DB | None = None):
    from jobagent.apply.runner import tailor_job
    profile = profile_or_none()
    own = db is None
    db = db or DB()
    try:
        for jid in job_ids:
            row = db.conn.execute("SELECT title, company, status FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row:
                continue
            log(f"Writing a tailored resume + cover letter for {row['title']} at {row['company']} ...")
            tailor_job(db, profile, jid, log=log)
    finally:
        if own:
            db.close()


def step_apply(log, job_ids: list[str], mode: str, reviewer: GUIReviewer):
    from playwright.sync_api import sync_playwright

    from jobagent.apply.guardrails import Limits, RateLimiter
    from jobagent.apply.runner import SUPPORTED_ATS, apply_job
    from jobagent.profile.store import load_answers
    s = settings()
    profile, bank = profile_or_none(), load_answers()
    if mode == "auto":
        reviewer = Unattended()
    with closing(DB()) as db:
        need_docs = [j for j in job_ids if not db.application(j)]
        if need_docs:
            step_tailor(log, need_docs, db)
        limiter = RateLimiter(db, Limits(max_per_run=len(job_ids), daily_cap=s["daily_cap"], min_gap_seconds=s["min_gap"],
                                         company_cooldown_days=s["cooldown_days"]))
        rows = [db.conn.execute("SELECT * FROM jobs WHERE id=?", (j,)).fetchone() for j in job_ids]
        rows = [r for r in rows if r and r["status"] in ("tailored", "queued", "needs_review")]
        pw = browser = page = None
        if any(r["ats"] in SUPPORTED_ATS for r in rows):
            pw = sync_playwright().start()
            browser = pw.chromium.launch(headless=(mode != "review" or os.getenv("JOBAGENT_HEADLESS") == "1"))
            page = browser.new_page()
        try:
            for r in rows:
                log(f"Applying ({mode}) to {r['title']} at {r['company']} ...")
                try:
                    result = apply_job(db, page, profile, bank, r["id"], mode, limiter, reviewer=reviewer, log=log,
                                       trust_written=bool(s.get("ai_answers")))
                except llm.LLMError as exc:
                    db.set_status(r["id"], "failed", str(exc))
                    result = "failed"
                except Exception as exc:
                    db.set_status(r["id"], "failed", f"{type(exc).__name__}: {str(exc)[:200]}")
                    result = "failed"
                log(f"  -> {result.replace('_', ' ')}")
        finally:
            if browser:
                browser.close()
            if pw:
                pw.stop()


# ---------------- app ----------------
@asynccontextmanager
async def lifespan(_app):
    if os.getenv("JOBAGENT_SCHEDULER", "1") != "0":
        threading.Thread(target=scheduler_loop, daemon=True).start()
    yield


app = FastAPI(title="Job Agent", docs_url=None, redoc_url=None, lifespan=lifespan)
PUBLIC = ("/api/auth/", "/auth/", "/healthz")


@app.get("/healthz")
def healthz():
    return {"ok": True}


def allowed_hosts() -> set[str]:
    from urllib.parse import urlparse
    hosts = {"127.0.0.1", "localhost"} | {h.strip() for h in os.getenv("JOBAGENT_ALLOWED_HOSTS", "").split(",") if h.strip()}
    if os.getenv("JOBAGENT_PUBLIC_URL"):
        hosts.add(urlparse(os.environ["JOBAGENT_PUBLIC_URL"]).hostname or "")
    return hosts


@app.middleware("http")
async def guard(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0]
    hosts = allowed_hosts()
    if host not in hosts and "*" not in hosts:
        return JSONResponse({"detail": "unknown host (set JOBAGENT_PUBLIC_URL)"}, status_code=403)
    if request.method not in {"GET", "HEAD"} and request.headers.get("x-jobagent") != "1":
        return JSONResponse({"detail": "missing app header"}, status_code=403)
    path = request.url.path
    if path == "/" or path.startswith(PUBLIC):
        return await call_next(request)
    user = users().session_user(request.cookies.get(auth.SESSION_COOKIE))
    if not user:
        return JSONResponse({"detail": "Please log in."}, status_code=401)
    request.state.user = user
    with config.use_home(auth.workspace(user)):
        return await call_next(request)


def signed_in(user: dict, request: Request, response=None):
    token = users().new_session(user["id"])
    response = response or JSONResponse({"ok": True, "user": auth.public(user)})
    response.set_cookie(auth.SESSION_COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https" or os.getenv("JOBAGENT_PUBLIC_URL", "").startswith("https"))
    return response


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


# ---------------- accounts ----------------
@app.get("/api/auth/providers")
def providers():
    """Each social button signs in directly (own OAuth app in .env), through Clerk, or isn't set up yet."""
    clerk = auth.clerk_enabled()
    out = [{"key": p.key, "label": p.label, "enabled": p.enabled or clerk,
            "via": "direct" if p.enabled else "clerk" if clerk else None,
            "strategy": auth.CLERK_STRATEGY[p.key]} for p in auth.PROVIDERS.values()]
    pk = auth.clerk_keys()[0]
    return {"providers": out,
            "clerk": {"publishable_key": pk, "frontend_api": auth.clerk_frontend_api(pk)} if clerk else None}


@app.post("/api/auth/clerk")
def clerk_signin(request: Request, body: dict = Body(...)):
    if not auth.clerk_enabled():
        raise HTTPException(400, "Social sign-in isn't set up on this app yet.")
    try:
        email, name, avatar, provider = auth.clerk_profile(str(body.get("token", "")))
        if not email:
            raise auth.AuthError("The sign-in didn't share an email address.")
        user = users().from_oauth(provider, email, name, avatar)
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc))
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach the sign-in service. Try again.")
    return signed_in(user, request)


@app.post("/api/auth/signup")
def signup(request: Request, body: dict = Body(...)):
    try:
        user = users().sign_up(body.get("email", ""), body.get("password", ""), body.get("name", ""))
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc))
    return signed_in(user, request)


@app.post("/api/auth/login")
def login(request: Request, body: dict = Body(...)):
    keys = ("email:" + str(body.get("email", "")).strip().lower(), "ip:" + (request.client.host if request.client else "?"))
    try:
        auth.THROTTLE.check(*keys)
        user = users().log_in(body.get("email", ""), body.get("password", ""))
    except auth.AuthError as exc:
        if "Too many" not in str(exc):
            auth.THROTTLE.fail(*keys)
        raise HTTPException(429 if "Too many" in str(exc) else 400, str(exc))
    return signed_in(user, request)


@app.post("/api/auth/logout")
def logout(request: Request):
    users().end_session(request.cookies.get(auth.SESSION_COOKIE))
    r = JSONResponse({"ok": True})
    r.delete_cookie(auth.SESSION_COOKIE)
    return r


def _redirect_uri(request: Request, key: str) -> str:
    base = os.getenv("JOBAGENT_PUBLIC_URL") or str(request.base_url).rstrip("/")
    return f"{base}/auth/{key}/callback"


@app.get("/auth/{key}/start")
def oauth_start(key: str, request: Request):
    p = auth.PROVIDERS.get(key)
    if not p:
        raise HTTPException(404)
    if not p.enabled:
        return RedirectResponse(f"/?auth_error={p.label}+sign-in+isn't+set+up+yet", status_code=303)
    state = os.urandom(16).hex()
    r = RedirectResponse(auth.authorize_url(p, _redirect_uri(request, key), state), status_code=303)
    r.set_cookie("ja_oauth", f"{key}:{state}", max_age=600, httponly=True, samesite="lax")
    return r


@app.get("/auth/{key}/callback")
def oauth_callback(key: str, request: Request, code: str = "", state: str = "", error: str = ""):
    p = auth.PROVIDERS.get(key)
    expected = request.cookies.get("ja_oauth", "")
    fail = lambda msg: RedirectResponse(f"/?auth_error={msg.replace(' ', '+')}", status_code=303)
    if not p or error or not code:
        return fail("Sign-in was cancelled")
    if expected != f"{key}:{state}":
        return fail("Sign-in expired. Try again")
    try:
        email, name, avatar = auth.oauth_profile(p, code, _redirect_uri(request, key))
    except (auth.AuthError, httpx.HTTPError) as exc:
        return fail(str(exc) if isinstance(exc, auth.AuthError) else f"Couldn't reach {p.label}")
    if not email:
        return fail(f"{p.label} didn't share a verified email")
    try:
        user = users().from_oauth(key, email, name, avatar)
    except auth.AuthError as exc:
        return fail(str(exc))
    r = signed_in(user, request, RedirectResponse("/", status_code=303))
    r.delete_cookie("ja_oauth")
    return r


@app.get("/files/{path:path}")
def files(path: str):
    home = config.home().resolve()
    full = (home / path).resolve()
    if not full.is_file() or home not in full.parents:
        raise HTTPException(404)
    return FileResponse(full)


@app.get("/api/state")
def state(request: Request):
    p = profile_or_none()
    rt = runtime(request)
    with closing(DB()) as db:
        counts = db.counts()
    return {"user": auth.public(request.state.user), "has_key": llm.available(), "engine": llm.engine(), "engine_label": llm.engine_label(), "has_profile": p is not None,
            "intake": intake(),
            "profile": {"name": p.full_name, "headline": p.headline, "roles": p.preferences.target_roles} if p else None,
            "counts": counts, "task": rt.task.state(), "pending": rt.reviewer.pending, "settings": settings()}


@app.post("/api/key")
def save_key(request: Request, body: dict = Body(...)):
    if not request.state.user["is_admin"]:
        raise HTTPException(403, "Only the app owner (the first account) can set the Claude API key.")
    key = (body.get("key") or "").strip()
    if not re.fullmatch(r"sk-ant-[\w-]{20,}", key):
        raise HTTPException(400, "That doesn't look like an Anthropic API key (it starts with sk-ant-).")
    env = config.HOME / "secrets.env"
    env.parent.mkdir(parents=True, exist_ok=True)
    text = env.read_text() if env.exists() else ""
    if re.search(r"^ANTHROPIC_API_KEY=.*$", text, flags=re.M):
        text = re.sub(r"^ANTHROPIC_API_KEY=.*$", f"ANTHROPIC_API_KEY={key}", text, flags=re.M)
    else:
        text = f"ANTHROPIC_API_KEY={key}\n" + text
    env.write_text(text)
    os.chmod(env, 0o600)
    os.environ["ANTHROPIC_API_KEY"] = key
    llm.client.cache_clear()
    return {"ok": True, "engine": llm.engine()}


# ---------------- onboarding ----------------
def intake() -> dict:
    p = config.home() / "intake.json"
    return json.loads(p.read_text()) if p.exists() else {}


def clean_list(v) -> list[str]:
    out = []
    for x in v or []:
        x = str(x).strip()
        if x and x.lower() not in {o.lower() for o in out}:
            out.append(x[:80])
    return out[:40]


def apply_intake(profile, data: dict, account: dict):
    """Merge what you told us (job wanted, location, salary) into the profile parsed from your CV."""
    from jobagent.profile.models import Companies, LocationPref
    prefs = profile.preferences
    roles = clean_list(data.get("roles"))
    if roles:
        prefs.target_roles = clean_list(roles + prefs.target_roles)[:8]
    if data.get("sectors"):
        prefs.sectors = clean_list(data["sectors"])
    modes = [m for m in data.get("work_modes") or [] if m in ("remote", "hybrid", "onsite")] or ["remote", "hybrid", "onsite"]
    places = clean_list(data.get("locations"))
    if places:
        prefs.locations = [LocationPref(place=pl, modes=modes) for pl in places]
    prefs.remote_anywhere = "remote" in modes
    if data.get("salary_min"):
        prefs.salary.minimum = int(data["salary_min"])
        prefs.salary.currency = (data.get("currency") or "USD").upper()[:3]
    if not any(prefs.companies.model_dump().values()):
        prefs.companies = Companies(**DEFAULT_COMPANIES)
    if data.get("needs_sponsorship") is not None:
        profile.work_auth.needs_sponsorship = bool(data["needs_sponsorship"])
    if data.get("authorized_countries"):
        profile.work_auth.authorized_countries = clean_list(data["authorized_countries"])
    if data.get("level"):
        profile.seniority = data["level"]
    c = profile.contact
    if not c.email:
        c.email = account["email"]
    if not (c.first_name or c.last_name) and account.get("name"):
        c.first_name, _, c.last_name = account["name"].partition(" ")
    return type(profile).model_validate(profile.model_dump())


@app.post("/api/intake")
def save_intake(request: Request, body: dict = Body(...)):
    if not clean_list(body.get("roles")):
        raise HTTPException(400, "Tell us at least one job title you're looking for.")
    if body.get("salary_min") not in (None, ""):
        try:
            body["salary_min"] = int(float(body["salary_min"]))
        except (TypeError, ValueError):
            raise HTTPException(400, "Minimum salary should be a number.")
    else:
        body["salary_min"] = None
    (config.home() / "intake.json").write_text(json.dumps(body, indent=2))
    p = profile_or_none()
    if p:
        from jobagent.profile.store import save_profile
        save_profile(apply_intake(p, body, request.state.user))
    return {"ok": True}


@app.post("/api/resume")
async def upload_resume(request: Request, file: UploadFile):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in CV_TYPES:
        raise HTTPException(400, "Upload your CV as a PDF, a photo (JPG, PNG, WEBP), DOCX or TXT.")
    data = await file.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(400, "That file is over 20 MB.")
    if not data:
        raise HTTPException(400, "That file is empty.")
    home, account = config.home(), request.state.user
    dest = home / "uploads" / f"cv{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    for old in dest.parent.glob("cv.*"):
        old.unlink()
    dest.write_bytes(data)

    def run(log):
        from jobagent.profile.ingest import ingest
        from jobagent.profile.store import save_profile
        log(f"Reading {file.filename} ...")
        if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
            log("It's a photo: reading the text from it first.")
        new = ingest(dest)
        old = profile_or_none()
        if old:  # keep preferences and answers you already set
            new.preferences, new.work_auth, new.eeo = old.preferences, old.work_auth, old.eeo
        new = apply_intake(new, intake(), account)
        save_profile(new)
        log(f"Found {len(new.skills)} skills and {len(new.keywords)} keywords across {len(new.experience)} roles.")
    runtime(request).task.start("Reading your CV", run)
    return {"ok": True}


@app.put("/api/keywords")
def put_keywords(body: dict = Body(...)):
    from jobagent.profile.store import save_profile
    p = profile_or_none()
    if not p:
        raise HTTPException(404, "Upload your CV first.")
    if "skills" in body:
        p.skills = clean_list(body["skills"])
    if "keywords" in body:
        p.keywords = clean_list(body["keywords"])
    if body.get("roles"):
        p.preferences.target_roles = clean_list(body["roles"])[:8]
    save_profile(p)
    return {"ok": True}


@app.get("/api/profile")
def get_profile():
    p = profile_or_none()
    if not p:
        raise HTTPException(404, "No profile yet. Upload your CV first.")
    return p.model_dump()


@app.put("/api/profile")
def put_profile(body: dict = Body(...)):
    from pydantic import ValidationError

    from jobagent.profile.models import Profile
    from jobagent.profile.store import save_profile
    try:
        p = Profile.model_validate(body).normalise_ids()
    except ValidationError as exc:
        raise HTTPException(400, str(exc).splitlines()[0])
    save_profile(p)
    return {"ok": True}


@app.get("/api/settings")
def get_settings():
    return settings()


def save_settings(changes: dict) -> dict:
    s = {**settings(), **changes}
    config.home().mkdir(parents=True, exist_ok=True)
    (config.home() / "settings.json").write_text(json.dumps(s, indent=2))
    return s


@app.put("/api/settings")
def put_settings(body: dict = Body(...)):
    changes = {}
    for k, v in body.items():
        if k in DEFAULT_SETTINGS and k != "last_autopilot":
            try:
                changes[k] = v if k == "mode" else bool(v) if k in BOOL_SETTINGS else int(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a number")
    if changes.get("mode", "auto") not in {"preview", "review", "auto"}:
        raise HTTPException(400, "mode must be preview, review or auto")
    if "every_hours" in changes and not 1 <= changes["every_hours"] <= 168:
        raise HTTPException(400, "Run auto-pilot every 1 to 168 hours.")
    return save_settings(changes)


@app.get("/api/jobs")
def jobs():
    with closing(DB()) as db:
        rows = db.conn.execute(
            "SELECT j.*, m.score, m.sector, m.reason, m.matched_skills, m.missing_skills, m.filter_notes, "
            "a.folder, a.resume_path, a.cover_letter_path, a.submitted_at, a.confirmation "
            "FROM jobs j LEFT JOIN matches m ON m.job_id=j.id LEFT JOIN applications a ON a.job_id=j.id "
            "WHERE j.status != 'discovered' OR m.score IS NOT NULL ORDER BY COALESCE(m.score, -1) DESC").fetchall()
    out = []
    for r in rows:
        folder = Path(r["folder"]) if r["folder"] else None
        out.append({
            "id": r["id"], "title": r["title"], "company": r["company"], "location": r["location"], "work_mode": r["work_mode"],
            "salary": salary_text(r), "ats": r["ats"], "url": r["url"], "status": r["status"], "note": r["status_note"],
            "score": r["score"], "sector": r["sector"], "reason": r["reason"],
            "matched": json.loads(r["matched_skills"] or "[]"), "missing": json.loads(r["missing_skills"] or "[]"),
            "notes": json.loads(r["filter_notes"] or "[]"), "submitted_at": r["submitted_at"],
            "resume": file_url(r["resume_path"]), "cover_letter": file_url(r["cover_letter_path"]),
            "resume_docx": file_url(Path(r["resume_path"]).with_suffix(".docx")) if r["resume_path"] else None,
            "screenshot": file_url(folder / "form_filled.png") if folder and (folder / "form_filled.png").exists() else None,
            "confirmation": file_url(r["confirmation"]) if r["confirmation"] else None,
            "kit": file_url(folder / "apply_kit.md") if folder and (folder / "apply_kit.md").exists() else None,
        })
    return out


@app.post("/api/find")
def find(request: Request, body: dict = Body(default={})):
    top_k = int(body.get("top_k") or settings()["top_k"])
    runtime(request).task.start("Finding jobs", lambda log: step_find(log, top_k))
    return {"ok": True}


@app.post("/api/tailor")
def tailor(request: Request, body: dict = Body(...)):
    ids = list(body.get("job_ids") or [])
    runtime(request).task.start("Writing tailored documents", lambda log: step_tailor(log, ids))
    return {"ok": True}


@app.post("/api/apply")
def apply(request: Request, body: dict = Body(...)):
    ids = list(body.get("job_ids") or [])
    mode = body.get("mode") or settings()["mode"]
    if mode not in {"preview", "review", "auto"}:
        raise HTTPException(400, "bad mode")
    rt = runtime(request)
    rt.task.start(f"Applying ({mode})", lambda log: step_apply(log, ids, mode, rt.reviewer))
    return {"ok": True}


def autopilot_run(rt: Runtime, overrides: dict | None = None, reason: str = "") -> None:
    """Find jobs, then write documents for and apply to the best matches. Used by the button and the schedule."""
    s = {**settings(), **{k: v for k, v in (overrides or {}).items() if v is not None}}
    mode, limit, top_k = s["mode"], int(s["limit"]), int(s["top_k"])

    def run(log):
        from jobagent.apply.runner import SUPPORTED_ATS
        if reason:
            log(reason)
        step_find(log, top_k)
        with closing(DB()) as db:
            p = profile_or_none()
            rows = db.ranked("matched", "tailored", min_score=p.preferences.min_match_score)
            if s.get("auto_only"):
                rows = [r for r in rows if r["ats"] in SUPPORTED_ATS]
            ids = [r["id"] for r in rows[:limit]]
        if not ids:
            log("No new jobs above your score threshold that can be applied to automatically. "
                "Next run will check again; widening your job titles or locations finds more.")
            return
        log(f"Applying to the top {len(ids)} matches.")
        step_apply(log, ids, mode, rt.reviewer)

    save_settings({"last_autopilot": int(time.time())})
    rt.task.start(f"Auto-pilot ({mode})", run)


@app.post("/api/autopilot")
def autopilot(request: Request, body: dict = Body(default={})):
    autopilot_run(runtime(request), body)
    return {"ok": True}


@app.post("/api/decision")
def decision(request: Request, body: dict = Body(...)):
    runtime(request).reviewer.answer(body)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/status")
def set_status(job_id: str, body: dict = Body(...)):
    status = body.get("status")
    if status not in {"skipped", "matched"}:
        raise HTTPException(400, "Only skip or restore from here.")
    with closing(DB()) as db:
        db.set_status(job_id, status, "set from the app")
    return {"ok": True}


@app.get("/api/activity")
def activity():
    with closing(DB()) as db:
        rows = db.conn.execute(
            "SELECT e.ts, e.event, e.detail, j.title, j.company FROM events e LEFT JOIN jobs j ON j.id=e.job_id "
            "WHERE e.event != 'discovered' ORDER BY e.id DESC LIMIT 150").fetchall()
    return [dict(r) for r in rows]


def serve(port: int = 8765, open_browser: bool = True, host: str = "127.0.0.1") -> None:
    import webbrowser

    import uvicorn
    port = int(os.getenv("PORT", port))
    url = os.getenv("JOBAGENT_PUBLIC_URL") or f"http://127.0.0.1:{port}"
    if open_browser and host in {"127.0.0.1", "localhost"}:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print(f"Job Agent is running at {url}  (Ctrl+C to stop)")
    uvicorn.run(app, host=host, port=port, log_level="warning", proxy_headers=True, forwarded_allow_ips="*")
