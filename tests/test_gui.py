import pytest
import yaml
from pathlib import Path
from fastapi.testclient import TestClient

from jobagent import config
from jobagent.discovery.base import Job
from jobagent.gui import auth
from jobagent.tracking.db import DB

H = {"X-JobAgent": "1"}
SAMPLE = Path(__file__).parents[1] / "samples/profile.example.yaml"


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    from jobagent.gui import server
    return server.app


def make_client(app, email="ada@example.com", name="Ada Lovelace"):
    c = TestClient(app, base_url="http://127.0.0.1")
    r = c.post("/api/auth/signup", json={"name": name, "email": email, "password": "correct horse"}, headers=H)
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def client(app):
    return make_client(app)


def user_home(tmp_path, client):
    return tmp_path / "users" / client.get("/api/state").json()["user"]["id"]


# ---------- accounts ----------
def test_pages_need_login(app):
    anon = TestClient(app, base_url="http://127.0.0.1")
    assert anon.get("/").status_code == 200
    assert anon.get("/api/state").status_code == 401
    assert anon.get("/files/x.pdf").status_code == 401
    assert {p["key"] for p in anon.get("/api/auth/providers").json()["providers"]} == {"google", "github", "linkedin"}


def test_signup_login_logout(app):
    c = make_client(app)
    s = c.get("/api/state").json()
    assert s["user"]["email"] == "ada@example.com" and s["user"]["is_admin"] and not s["has_profile"]
    assert c.post("/api/auth/logout", headers=H).status_code == 200
    assert c.get("/api/state").status_code == 401
    assert c.post("/api/auth/login", json={"email": "ADA@example.com", "password": "wrong pass"}, headers=H).status_code == 400
    assert c.post("/api/auth/login", json={"email": "ADA@example.com", "password": "correct horse"}, headers=H).status_code == 200
    assert c.get("/api/state").status_code == 200
    dup = TestClient(app, base_url="http://127.0.0.1").post(
        "/api/auth/signup", json={"name": "X", "email": "ada@example.com", "password": "12345678"}, headers=H)
    assert dup.status_code == 400 and "already exists" in dup.json()["detail"]
    short = TestClient(app, base_url="http://127.0.0.1").post(
        "/api/auth/signup", json={"name": "X", "email": "b@example.com", "password": "123"}, headers=H)
    assert short.status_code == 400


def test_passwords_are_hashed(tmp_path, app):
    make_client(app)
    u = auth.Users().by_email("ada@example.com")
    assert u["password_hash"].startswith("scrypt$") and "correct horse" not in u["password_hash"]
    assert auth.check_password("correct horse", u["password_hash"]) and not auth.check_password("x", u["password_hash"])


def test_oauth_links_to_existing_account(tmp_path, app):
    make_client(app)
    users = auth.Users()
    u = users.from_oauth("google", "ada@example.com", "Ada", "https://pic")
    assert u["providers"] == "email,google" and u["avatar"] == "https://pic"
    new = users.from_oauth("github", "new@example.com", "", "")
    assert new["name"] == "new" and not new["is_admin"]


def test_oauth_start_when_not_configured(app, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    anon = TestClient(app, base_url="http://127.0.0.1", follow_redirects=False)
    r = anon.get("/auth/google/start")
    assert r.status_code == 303 and "auth_error" in r.headers["location"]
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    r = anon.get("/auth/google/start")
    assert r.headers["location"].startswith("https://accounts.google.com/") and "client_id=cid" in r.headers["location"]
    assert "redirect_uri=http%3A%2F%2F127.0.0.1%2Fauth%2Fgoogle%2Fcallback" in r.headers["location"]
    bad = anon.get("/auth/google/callback?code=x&state=forged")
    assert "expired" in bad.headers["location"]


def test_users_have_separate_workspaces(tmp_path, app):
    a, b = make_client(app), make_client(app, "bob@example.com", "Bob")
    data = yaml.safe_load(SAMPLE.read_text())
    assert a.put("/api/profile", json=data, headers=H).status_code == 200
    assert a.get("/api/state").json()["has_profile"] is True
    assert b.get("/api/state").json()["has_profile"] is False
    assert b.get("/api/profile").status_code == 404
    assert b.post("/api/key", json={"key": "sk-ant-" + "x" * 30}, headers=H).status_code == 403  # not the owner


# ---------- onboarding ----------
def test_intake_merges_into_profile(tmp_path, client):
    assert client.post("/api/intake", json={"roles": []}, headers=H).status_code == 400
    data = yaml.safe_load(SAMPLE.read_text())
    data["preferences"]["companies"] = {}
    client.put("/api/profile", json=data, headers=H)
    r = client.post("/api/intake", json={"roles": ["Data Scientist", "data scientist"], "locations": ["Berlin"],
                                         "work_modes": ["hybrid"], "salary_min": "60000", "currency": "eur",
                                         "needs_sponsorship": True}, headers=H)
    assert r.status_code == 200
    p = client.get("/api/profile").json()
    prefs = p["preferences"]
    assert prefs["target_roles"][0] == "Data Scientist" and prefs["target_roles"].count("Data Scientist") == 1
    assert prefs["locations"] == [{"place": "Berlin", "modes": ["hybrid"]}] and prefs["remote_anywhere"] is False
    assert prefs["salary"]["minimum"] == 60000 and prefs["salary"]["currency"] == "EUR"
    assert prefs["companies"]["greenhouse"]  # default company boards filled in
    assert p["work_auth"]["needs_sponsorship"] is True
    assert client.get("/api/state").json()["intake"]["locations"] == ["Berlin"]


def test_keywords_update(client):
    assert client.put("/api/keywords", json={"skills": ["SQL"]}, headers=H).status_code == 404
    client.put("/api/profile", json=yaml.safe_load(SAMPLE.read_text()), headers=H)
    client.put("/api/keywords", json={"skills": ["SQL", " sql ", "dbt"], "keywords": ["Analytics"], "roles": ["BI Analyst"]},
               headers=H)
    p = client.get("/api/profile").json()
    assert p["skills"] == ["SQL", "dbt"] and p["keywords"] == ["Analytics"] and p["preferences"]["target_roles"] == ["BI Analyst"]


def test_resume_upload_rejects_bad_types(client):
    r = client.post("/api/resume", files={"file": ("cv.exe", b"MZ", "application/octet-stream")}, headers=H)
    assert r.status_code == 400 and "photo" in r.json()["detail"]


def test_photo_cv_becomes_image_block(tmp_path):
    from PIL import Image

    from jobagent.profile.ingest import cv_content
    img = tmp_path / "cv.png"
    Image.new("RGB", (40, 40), "white").save(img)
    content = cv_content(img)
    assert content[0]["type"] == "image" and content[0]["source"]["media_type"] == "image/png"
    txt = tmp_path / "cv.txt"
    txt.write_text("Jane Doe, Analyst")
    assert "Jane Doe" in cv_content(txt)


# ---------- app ----------
def test_blocks_requests_from_other_sites(client):
    assert client.post("/api/find", json={}).status_code == 403  # no app header
    other = TestClient(client.app, base_url="http://evil.example")
    assert other.get("/api/state").status_code == 403


def test_profile_roundtrip_and_jobs(tmp_path, client):
    data = yaml.safe_load(SAMPLE.read_text())
    assert client.get("/api/profile").status_code == 404
    data["preferences"]["target_roles"] = ["Data Analyst", "BI Analyst"]
    assert client.put("/api/profile", json=data, headers=H).status_code == 200
    assert client.get("/api/profile").json()["preferences"]["target_roles"][1] == "BI Analyst"
    assert client.put("/api/profile", json={**data, "contact": {}}, headers=H).status_code == 400

    db = DB(user_home(tmp_path, client) / "jobagent.db")
    j = Job(source="t", source_id="1", title="Data Analyst", company="Acme", location="NYC", url="https://x", description="",
            salary_min=90000, salary_max=110000, salary_currency="USD", salary_period="year")
    db.add_job(j)
    db.save_match(j.id, 88, 70, 90, "Fintech", ["SQL"], ["Looker"], "Strong SQL fit", [])
    db.set_status(j.id, "matched")
    db.close()
    [row] = client.get("/api/jobs").json()
    assert row["score"] == 88 and row["salary"] == "USD 90k–110k/yr" and row["matched"] == ["SQL"]
    assert client.post(f"/api/jobs/{j.id}/status", json={"status": "skipped"}, headers=H).status_code == 200
    assert client.get("/api/jobs").json()[0]["status"] == "skipped"


def test_settings_validation(client):
    s = client.put("/api/settings", json={"mode": "auto", "daily_cap": "3", "onboarded": True}, headers=H).json()
    assert s["daily_cap"] == 3 and s["onboarded"] is True
    assert client.put("/api/settings", json={"mode": "yolo"}, headers=H).status_code == 400


def test_files_are_confined_to_own_workspace(tmp_path, app):
    a, b = make_client(app), make_client(app, "bob@example.com", "Bob")
    home = user_home(tmp_path, a)
    (home / "applications").mkdir()
    (home / "applications" / "r.pdf").write_bytes(b"%PDF")
    assert a.get("/files/applications/r.pdf").status_code == 200
    assert b.get("/files/applications/r.pdf").status_code == 404
    assert a.get("/files/../../users.db").status_code == 404


def test_key_validation(client):
    assert client.post("/api/key", json={"key": "nope"}, headers=H).status_code == 400
    assert client.post("/api/decision", json={"choice": "submit"}, headers=H).status_code == 400  # nothing pending


# ---------- automatic applying ----------
def test_auto_is_the_default_and_never_waits(client):
    from jobagent.gui.server import Unattended
    s = client.get("/api/settings").json()
    assert s["mode"] == "auto" and s["autopilot"] and s["ai_answers"] and s["auto_only"]
    assert Unattended.interactive is False and Unattended().review(None, [], None).choice == "later"
    assert client.put("/api/settings", json={"every_hours": 0}, headers=H).status_code == 400
    assert client.put("/api/settings", json={"autopilot": False}, headers=H).json()["autopilot"] is False


def test_scheduler_starts_due_runs(tmp_path, app, monkeypatch):
    from jobagent.gui import server
    c = make_client(app)
    c.put("/api/profile", json=yaml.safe_load(SAMPLE.read_text()), headers=H)
    started = []
    monkeypatch.setattr(server, "autopilot_run", lambda rt, overrides=None, reason="": started.append(reason))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key-0000000000000000")
    assert server.due_runs() == []  # not onboarded yet
    c.put("/api/settings", json={"onboarded": True, "every_hours": 12}, headers=H)
    assert len(server.due_runs()) == 1 and "Scheduled" in started[0]
    with config.use_home(user_home(tmp_path, c)):
        server.save_settings({"last_autopilot": int(__import__("time").time())})
    assert server.due_runs() == []  # ran recently


# ---------- hosting ----------
def test_invite_only_signups(app, monkeypatch):
    monkeypatch.setenv("JOBAGENT_ALLOWED_EMAILS", "ada@example.com,@school.edu")
    make_client(app)
    make_client(app, "kim@school.edu", "Kim")
    r = TestClient(app, base_url="http://127.0.0.1").post(
        "/api/auth/signup", json={"name": "Eve", "email": "eve@evil.com", "password": "12345678"}, headers=H)
    assert r.status_code == 400 and "invite-only" in r.json()["detail"]
    with pytest.raises(auth.AuthError):
        auth.Users().from_oauth("google", "eve@evil.com", "Eve", "")


def test_login_throttle(app, monkeypatch):
    monkeypatch.setattr(auth, "THROTTLE", auth.Throttle(limit=3))
    make_client(app)
    anon = TestClient(app, base_url="http://127.0.0.1")
    codes = [anon.post("/api/auth/login", json={"email": "ada@example.com", "password": "nope"}, headers=H).status_code
             for _ in range(4)]
    assert codes == [400, 400, 400, 429]


def test_public_url_host_allowed(app, monkeypatch):
    monkeypatch.setenv("JOBAGENT_PUBLIC_URL", "https://jobs.example.com")
    hosted = TestClient(app, base_url="https://jobs.example.com")
    assert hosted.get("/healthz").json() == {"ok": True}
    r = hosted.post("/api/auth/signup", json={"name": "Ada", "email": "ada@example.com", "password": "correct horse"}, headers=H)
    assert r.status_code == 200 and "secure" in r.headers["set-cookie"].lower()
    assert TestClient(app, base_url="http://evil.example").get("/healthz").status_code == 403


# ---------- Clerk social sign-in ----------
PK = "pk_test_" + __import__("base64").b64encode(b"happy-fox-12.clerk.accounts.dev$").decode().rstrip("=")


def test_clerk_frontend_api_from_key():
    assert auth.clerk_frontend_api(PK) == "happy-fox-12.clerk.accounts.dev"
    assert auth.clerk_frontend_api("garbage") == ""


def test_providers_switch_to_clerk(app, monkeypatch):
    for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "CLERK_PUBLISHABLE_KEY", "CLERK_SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(auth, "env", lambda name: __import__("os").getenv(name, ""))
    anon = TestClient(app, base_url="http://127.0.0.1")
    off = anon.get("/api/auth/providers").json()
    assert off["clerk"] is None and all(p["via"] is None for p in off["providers"])
    monkeypatch.setenv("CLERK_PUBLISHABLE_KEY", PK)
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_abc")
    on = anon.get("/api/auth/providers").json()
    assert on["clerk"]["frontend_api"] == "happy-fox-12.clerk.accounts.dev"
    assert {p["key"]: p["via"] for p in on["providers"]} == {"google": "clerk", "github": "clerk", "linkedin": "clerk"}
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "sec")
    assert anon.get("/api/auth/providers").json()["providers"][0]["via"] == "direct"


def test_clerk_signin_creates_session(app, monkeypatch):
    monkeypatch.setattr(auth, "clerk_enabled", lambda: True)
    monkeypatch.setattr(auth, "clerk_profile", lambda token: ("ada@gmail.com", "Ada L", "https://pic", "google")
                        if token == "good" else (_ for _ in ()).throw(auth.AuthError("Sign-in couldn't be verified. Try again.")))
    anon = TestClient(app, base_url="http://127.0.0.1")
    assert anon.post("/api/auth/clerk", json={"token": "forged"}, headers=H).status_code == 400
    assert anon.get("/api/state").status_code == 401
    assert anon.post("/api/auth/clerk", json={"token": "good"}, headers=H).status_code == 200
    me = anon.get("/api/state").json()["user"]
    assert me["email"] == "ada@gmail.com" and me["providers"] == ["google"]


def test_clerk_rejects_bad_token_signature(monkeypatch):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    monkeypatch.setattr(auth, "clerk_keys", lambda: (PK, "sk_test_abc"))
    real, fake = rsa.generate_private_key(public_exponent=65537, key_size=2048), rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode({"sub": "user_1", "exp": 9999999999}, fake, algorithm="RS256")

    class FakeJWKS:
        def __init__(self, url):
            assert url == "https://happy-fox-12.clerk.accounts.dev/.well-known/jwks.json"

        def get_signing_key_from_jwt(self, t):
            return type("K", (), {"key": real.public_key()})()

    monkeypatch.setattr(jwt, "PyJWKClient", FakeJWKS)
    with pytest.raises(auth.AuthError):
        auth.clerk_profile(token)
