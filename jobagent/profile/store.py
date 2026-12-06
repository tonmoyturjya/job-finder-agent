from __future__ import annotations

from pathlib import Path

import yaml

from jobagent import config
from jobagent.profile.models import AnswerBank, Profile


def load_profile(path: Path | None = None) -> Profile:
    path = path or config.profile_path()
    if not path.exists():
        raise FileNotFoundError(f"No profile at {path}. Run: python -m jobagent init --cv <your CV>")
    return Profile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def save_profile(profile: Profile, path: Path | None = None) -> Path:
    path = path or config.profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(profile.model_dump(), sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def load_answers(path: Path | None = None) -> AnswerBank:
    path = path or config.answers_path()
    if not path.exists():
        return AnswerBank()
    return AnswerBank.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def save_answers(bank: AnswerBank, path: Path | None = None) -> None:
    path = path or config.answers_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(bank.model_dump(), sort_keys=False, allow_unicode=True), encoding="utf-8")
