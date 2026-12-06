"""Paths and settings. Everything personal lives in workspace/ (git-ignored)."""
from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

HOME = Path(os.getenv("JOBAGENT_HOME", ROOT / "workspace"))
SECRETS = HOME / "secrets.env"  # the API key saved from the web app (kept on the data volume when hosted)
load_dotenv(SECRETS)
MODEL = os.getenv("JOBAGENT_MODEL", "claude-opus-5-5")

# In the multi-user web app each signed-in user gets their own folder under HOME/users/<id>.
_home: ContextVar[Path | None] = ContextVar("jobagent_home", default=None)


def home() -> Path:
    """The active workspace: the signed-in user's folder in the web app, else HOME."""
    return _home.get() or HOME


@contextmanager
def use_home(path: Path):
    token = _home.set(Path(path))
    try:
        yield
    finally:
        _home.reset(token)


def profile_path() -> Path:
    return home() / "profile.yaml"


def answers_path() -> Path:
    return home() / "answers.yaml"


def db_path() -> Path:
    return home() / "jobagent.db"


def apps_dir() -> Path:
    return home() / "applications"


def has_api_key() -> bool:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    return bool(key) and key != "your-key-here"
