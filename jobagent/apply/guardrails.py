"""Rate limits, cooldowns and alerts for the application runner."""
from __future__ import annotations

import random
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from jobagent.tracking.db import DB


@dataclass
class Limits:
    max_per_run: int = 5
    daily_cap: int = 10
    min_gap_seconds: int = 90  # between submissions (random jitter added)
    company_cooldown_days: int = 30


class RateLimiter:
    def __init__(self, db: DB, limits: Limits):
        self.db, self.limits, self.this_run = db, limits, 0

    def blocked(self, company: str) -> str | None:
        """Reason this submission must wait, or None."""
        L = self.limits
        if self.this_run >= L.max_per_run:
            return f"run limit reached ({L.max_per_run})"
        day = datetime.now(timezone.utc) - timedelta(days=1)
        if self.db.submissions_since(day) >= L.daily_cap:
            return f"daily cap reached ({L.daily_cap} in 24h)"
        if self.db.applied_to_company_since(company, L.company_cooldown_days):
            return f"already applied to {company} in the last {L.company_cooldown_days} days"
        return None

    def wait_turn(self, log=print) -> None:
        last = self.db.last_submission()
        if not last:
            return
        gap = self.limits.min_gap_seconds + random.randint(0, self.limits.min_gap_seconds // 2)
        remaining = gap - (datetime.now(timezone.utc) - last).total_seconds()
        if remaining > 0:
            log(f"   rate limit: waiting {int(remaining)}s before the next submission")
            time.sleep(remaining)

    def record(self) -> None:
        self.this_run += 1


def alert(title: str, message: str) -> None:
    """Terminal bell + macOS notification, for CAPTCHAs, logins and questions that need you."""
    print(f"\a   >>> {title}: {message}")
    if sys.platform == "darwin":
        safe = lambda s: s.replace('"', "'")[:200]
        subprocess.run(["osascript", "-e", f'display notification "{safe(message)}" with title "{safe(title)}"'],
                       capture_output=True, check=False)
