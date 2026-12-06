"""Accounts for the web app: email + password, or sign-in with Google, GitHub or LinkedIn.

- Passwords are hashed with scrypt (salted); sessions are random tokens in an HttpOnly cookie.
- Social sign-in uses the standard OAuth 2.0 authorization-code flow. A provider shows up as
  available once its client id and secret are in .env (see .env.example).
- Each user gets a private workspace folder: HOME/users/<user id>/."""
from __future__ import annotations

import hashlib
import os
import hmac
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from dotenv import dotenv_values

from jobagent import config

SESSION_COOKIE = "ja_session"
SESSION_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def env(name: str) -> str:
    """Read a setting, re-reading .env so keys added while the app runs work without a restart."""
    path = config.ROOT / ".env"
    value = dotenv_values(path).get(name) if path.exists() else None
    return (value or os.getenv(name, "")).strip()


@dataclass(frozen=True)
class Provider:
    key: str
    label: str
    authorize_url: str
    token_url: str
    userinfo_url: str
    scope: str

    @property
    def client_id(self) -> str:
        return env(f"{self.key.upper()}_CLIENT_ID")

    @property
    def client_secret(self) -> str:
        return env(f"{self.key.upper()}_CLIENT_SECRET")

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.client_secret)


PROVIDERS = {
    "google": Provider("google", "Google", "https://accounts.google.com/o/oauth2/v2/auth",
                       "https://oauth2.googleapis.com/token", "https://openidconnect.googleapis.com/v1/userinfo",
                       "openid email profile"),
    "github": Provider("github", "GitHub", "https://github.com/login/oauth/authorize",
                       "https://github.com/login/oauth/access_token", "https://api.github.com/user", "read:user user:email"),
    "linkedin": Provider("linkedin", "LinkedIn", "https://www.linkedin.com/oauth/v2/authorization",
                         "https://www.linkedin.com/oauth/v2/accessToken", "https://api.linkedin.com/v2/userinfo",
                         "openid profile email"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT, password_hash TEXT, providers TEXT DEFAULT '',
  avatar TEXT DEFAULT '', is_admin INTEGER DEFAULT 0, created_at TEXT, last_login TEXT
);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires TEXT NOT NULL);
"""


class AuthError(Exception):
    pass


def email_allowed(email: str) -> bool:
    """JOBAGENT_ALLOWED_EMAILS (comma-separated emails or @domains) limits who can create an account."""
    rules = [r.strip().lower() for r in os.getenv("JOBAGENT_ALLOWED_EMAILS", "").split(",") if r.strip()]
    email = email.strip().lower()
    return not rules or any(email == r or (r.startswith("@") and email.endswith(r)) for r in rules)


class Throttle:
    """At most `limit` failed logins per key (email or IP) in `window` seconds."""
    def __init__(self, limit: int = 8, window: int = 900):
        self.limit, self.window, self.fails = limit, window, {}

    def check(self, *keys: str) -> None:
        now = _now().timestamp()
        for k in keys:
            recent = [t for t in self.fails.get(k, []) if now - t < self.window]
            self.fails[k] = recent
            if len(recent) >= self.limit:
                raise AuthError("Too many attempts. Wait 15 minutes and try again.")

    def fail(self, *keys: str) -> None:
        for k in keys:
            self.fails.setdefault(k, []).append(_now().timestamp())


THROTTLE = Throttle()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------- passwords ----------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    try:
        _, salt, digest = (stored or "").split("$")
    except ValueError:
        return False
    test = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
    return hmac.compare_digest(test.hex(), digest)


# ---------------- store ----------------
class Users:
    def __init__(self, path: Path | None = None):
        self.path = path or config.HOME / "users.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    def get(self, user_id: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return dict(row) if row else None

    def all(self) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM users")]

    def by_email(self, email: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
        return dict(row) if row else None

    def _create(self, email: str, name: str, password_hash: str | None, provider: str, avatar: str = "") -> dict:
        with self._lock, self._conn() as c:
            first = c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
            uid = secrets.token_hex(8)
            c.execute("INSERT INTO users (id, email, name, password_hash, providers, avatar, is_admin, created_at) "
                      "VALUES (?,?,?,?,?,?,?,?)",
                      (uid, email.strip().lower(), name.strip(), password_hash, provider, avatar, int(first), _now().isoformat()))
        return self.get(uid)

    def sign_up(self, email: str, password: str, name: str) -> dict:
        email = (email or "").strip().lower()
        if not EMAIL_RE.match(email):
            raise AuthError("Enter a valid email address.")
        if len(password or "") < 8:
            raise AuthError("Use a password of at least 8 characters.")
        if not (name or "").strip():
            raise AuthError("Enter your name.")
        if not email_allowed(email):
            raise AuthError("Sign-ups on this Job Agent are invite-only. Ask the owner to add your email.")
        existing = self.by_email(email)
        if existing:
            if existing["password_hash"]:
                raise AuthError("An account with this email already exists. Log in instead.")
            raise AuthError(f"This email signs in with {existing['providers'].split(',')[0].title()}. Use that button.")
        return self._create(email, name, hash_password(password), "email")

    def log_in(self, email: str, password: str) -> dict:
        user = self.by_email(email or "")
        if not user or not check_password(password or "", user["password_hash"]):
            raise AuthError("Wrong email or password.")
        return user

    def from_oauth(self, provider: str, email: str, name: str, avatar: str) -> dict:
        """Sign in or create the account for a verified email from a social provider."""
        user = self.by_email(email)
        if not user:
            if not email_allowed(email):
                raise AuthError("Sign-ups on this Job Agent are invite-only")
            return self._create(email, name or email.split("@")[0], None, provider, avatar)
        providers = set(filter(None, user["providers"].split(","))) | {provider}
        with self._conn() as c:
            c.execute("UPDATE users SET providers=?, avatar=COALESCE(NULLIF(avatar,''), ?) WHERE id=?",
                      (",".join(sorted(providers)), avatar, user["id"]))
        return self.get(user["id"])

    # ----- sessions -----
    def new_session(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._conn() as c:
            c.execute("INSERT INTO sessions VALUES (?,?,?)",
                      (token, user_id, (_now() + timedelta(days=SESSION_DAYS)).isoformat()))
            c.execute("UPDATE users SET last_login=? WHERE id=?", (_now().isoformat(), user_id))
            c.execute("DELETE FROM sessions WHERE expires < ?", (_now().isoformat(),))
        return token

    def session_user(self, token: str | None) -> dict | None:
        if not token:
            return None
        with self._conn() as c:
            row = c.execute("SELECT user_id, expires FROM sessions WHERE token=?", (token,)).fetchone()
        if not row or row["expires"] < _now().isoformat():
            return None
        return self.get(row["user_id"])

    def end_session(self, token: str | None) -> None:
        if token:
            with self._conn() as c:
                c.execute("DELETE FROM sessions WHERE token=?", (token,))


def workspace(user: dict) -> Path:
    path = config.HOME / "users" / user["id"]
    path.mkdir(parents=True, exist_ok=True)
    return path


def public(user: dict) -> dict:
    return {"id": user["id"], "email": user["email"], "name": user["name"], "avatar": user["avatar"],
            "providers": [p for p in user["providers"].split(",") if p], "is_admin": bool(user["is_admin"])}


# ---------------- Clerk (social sign-in without your own Google/GitHub/LinkedIn apps) ----------------
CLERK_STRATEGY = {"google": "oauth_google", "github": "oauth_github", "linkedin": "oauth_linkedin_oidc"}


def clerk_keys() -> tuple[str, str]:
    return env("CLERK_PUBLISHABLE_KEY"), env("CLERK_SECRET_KEY")


def clerk_frontend_api(publishable_key: str) -> str:
    """pk_test_<base64 of 'name.clerk.accounts.dev$'> -> 'name.clerk.accounts.dev'."""
    import base64
    try:
        encoded = publishable_key.split("_", 2)[2]
        return base64.b64decode(encoded + "=" * (-len(encoded) % 4)).decode().rstrip("$")
    except (IndexError, ValueError, UnicodeDecodeError):
        return ""


def clerk_enabled() -> bool:
    pk, sk = clerk_keys()
    return bool(pk.startswith("pk_") and sk.startswith("sk_") and clerk_frontend_api(pk))


def clerk_profile(token: str) -> tuple[str, str, str, str]:
    """Verify a Clerk session token, then return (verified email, name, avatar, provider key)."""
    import jwt
    pk, sk = clerk_keys()
    fapi = clerk_frontend_api(pk)
    try:
        key = jwt.PyJWKClient(f"https://{fapi}/.well-known/jwks.json").get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], leeway=10, options={"require": ["exp", "sub"]})
    except jwt.PyJWTError as exc:
        raise AuthError("Sign-in couldn't be verified. Try again.") from exc
    with httpx.Client(timeout=20) as http:
        r = http.get(f"https://api.clerk.com/v1/users/{claims['sub']}", headers={"Authorization": f"Bearer {sk}"})
    if r.status_code != 200:
        raise AuthError("Couldn't load your account from the sign-in service.")
    u = r.json()
    primary = next((e for e in u.get("email_addresses", []) if e.get("id") == u.get("primary_email_address_id")), {})
    if (primary.get("verification") or {}).get("status") != "verified":
        raise AuthError("Your email isn't verified.")
    provider = next((a.get("provider", "") for a in u.get("external_accounts", [])), "")
    key_name = next((k for k, v in CLERK_STRATEGY.items() if v == provider or provider.endswith(k)), "google")
    name = " ".join(filter(None, [u.get("first_name"), u.get("last_name")]))
    return primary.get("email_address", ""), name, u.get("image_url", ""), key_name


# ---------------- OAuth 2.0 ----------------
def authorize_url(p: Provider, redirect_uri: str, state: str) -> str:
    params = {"client_id": p.client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": p.scope,
              "state": state}
    if p.key == "google":
        params["prompt"] = "select_account"
    return f"{p.authorize_url}?{urlencode(params)}"


def oauth_profile(p: Provider, code: str, redirect_uri: str) -> tuple[str, str, str]:
    """Exchange the code, then return (verified email, name, avatar url)."""
    with httpx.Client(timeout=20, headers={"Accept": "application/json"}) as http:
        tok = http.post(p.token_url, data={"client_id": p.client_id, "client_secret": p.client_secret, "code": code,
                                           "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
        if tok.status_code != 200 or "access_token" not in tok.json():
            raise AuthError(f"{p.label} sign-in failed while exchanging the code.")
        auth = {"Authorization": f"Bearer {tok.json()['access_token']}"}
        info = http.get(p.userinfo_url, headers=auth).json()
        if p.key == "github":
            emails = http.get("https://api.github.com/user/emails", headers=auth).json()
            email = next((e["email"] for e in emails if isinstance(e, dict) and e.get("primary") and e.get("verified")), "")
            return email, info.get("name") or info.get("login", ""), info.get("avatar_url", "")
    if info.get("email_verified") in (False, "false"):
        raise AuthError(f"Your {p.label} email isn't verified.")
    return info.get("email", ""), info.get("name", ""), info.get("picture", "")
