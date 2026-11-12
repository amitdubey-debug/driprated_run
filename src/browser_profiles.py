"""
browser_profiles.py
-------------------
Manages persistent browser profiles (directories) so each simulated
identity retains cookies, localStorage, and history across runs —
exactly like a real user who revisits the site.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)


# Realistic desktop viewports (weight-ordered by real-world usage share)
_VIEWPORTS = [
    {"width": 1920, "height": 1080},
    {"width": 1440, "height": 900},
    {"width": 1536, "height": 864},
    {"width": 1366, "height": 768},
    {"width": 1280, "height": 720},
    {"width": 1600, "height": 900},
]

_LOCALES = ["en-US", "en-US", "en-US", "en-GB", "en-CA", "en-AU"]

_TIMEZONES = [
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Toronto",
    "Europe/London",
]


class BrowserProfiles:
    """Creates, lists, and selects browser profiles for Playwright contexts."""

    def __init__(self, profiles_dir: str) -> None:
        self.root = Path(profiles_dir)
        self.root.mkdir(parents=True, exist_ok=True)

    # ── Profile directory management ──────────────────────────────────────

    def get_or_create(self, profile_id: str) -> Path:
        path = self.root / profile_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def create_new(self) -> str:
        uid = hashlib.md5(os.urandom(16)).hexdigest()[:10]
        profile_id = f"profile_{uid}"
        self.get_or_create(profile_id)
        logger.debug("Created new browser profile: %s", profile_id)
        return profile_id

    def list_all(self) -> list[str]:
        return [p.name for p in self.root.iterdir() if p.is_dir()]

    def pick_random(self) -> str:
        """Return a random existing profile, creating one if none exist."""
        existing = self.list_all()
        if existing:
            chosen = random.choice(existing)
            logger.debug("Reusing profile: %s", chosen)
            return chosen
        return self.create_new()

    def profile_path(self, profile_id: str) -> Path:
        return self.root / profile_id

    # ── Context fingerprint ───────────────────────────────────────────────

    def get_fingerprint(self, profile_id: str) -> Dict:
        """
        Load or generate a stable fingerprint for this profile.
        Stored as JSON inside the profile dir so the same identity
        is reused every time this profile runs.
        """
        fp_file = self.profile_path(profile_id) / "fingerprint.json"
        if fp_file.exists():
            with fp_file.open() as f:
                return json.load(f)

        fp = {
            "viewport": random.choice(_VIEWPORTS),
            "locale": random.choice(_LOCALES),
            "timezone": random.choice(_TIMEZONES),
            "hardware_concurrency": random.choice([4, 6, 8, 12, 16]),
            "device_memory": random.choice([4, 8, 16]),
            "color_depth": 24,
        }
        with fp_file.open("w") as f:
            json.dump(fp, f, indent=2)
        logger.debug("Generated fingerprint for %s: %s", profile_id, fp)
        return fp

    def get_user_agent(self, profile_id: str) -> Optional[str]:
        """
        Return no override so Chrome exposes its real, internally consistent UA.

        Older versions persisted synthetic user agents in each profile. Those
        files are intentionally ignored: overriding a Chrome 155+ process with
        an obsolete UA produces a browser/version mismatch.
        """
        return None
