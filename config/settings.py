import os
from dataclasses import dataclass, field
from typing import Optional
from dotenv import load_dotenv

load_dotenv()


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    return os.getenv(key, str(default)).lower() in ("true", "1", "yes")


def _env_int_any(keys: tuple[str, ...], default: int) -> int:
    for key in keys:
        raw = os.getenv(key)
        if raw is None or raw == "":
            continue
        try:
            return int(raw)
        except ValueError:
            continue
    return default


@dataclass
class Settings:
    # ── Proxy ────────────────────────────────────────────────────────────
    proxy_mode: str = field(default_factory=lambda: _env("PROXY_MODE", "none"))
    single_proxy_url: Optional[str] = field(default_factory=lambda: _env("PROXY_URL") or None)
    proxy_list_file: str = field(default_factory=lambda: _env("PROXY_LIST_FILE", "proxies.txt"))
    proxy_wait_timeout_sec: int = field(default_factory=lambda: _env_int("PROXY_WAIT_TIMEOUT_SEC", 330))

    webshare_api_key: Optional[str] = field(default_factory=lambda: _env("WEBSHARE_API_KEY") or None)
    webshare_rotating_endpoint: str = field(
        default_factory=lambda: _env("WEBSHARE_ROTATING_ENDPOINT", "rotating-residential.webshare.io:8000")
    )
    webshare_username: Optional[str] = field(default_factory=lambda: _env("WEBSHARE_USERNAME") or None)
    webshare_password: Optional[str] = field(default_factory=lambda: _env("WEBSHARE_PASSWORD") or None)

    # ── Browser ───────────────────────────────────────────────────────────
    headless: bool = field(default_factory=lambda: _env_bool("HEADLESS", False))
    background_browser_windows: bool = field(
        default_factory=lambda: _env_bool("BACKGROUND_BROWSER_WINDOWS", False)
    )
    verification_wait_sec: int = field(default_factory=lambda: _env_int("VERIFICATION_WAIT_SEC", 20))
    browser_type: str = field(default_factory=lambda: _env("BROWSER_TYPE", "chromium"))
    browser_channel: Optional[str] = field(default_factory=lambda: _env("BROWSER_CHANNEL", "chrome") or None)
    minimum_chrome_major: int = field(default_factory=lambda: _env_int("MINIMUM_CHROME_MAJOR", 155))
    profiles_dir: str = field(default_factory=lambda: _env("PROFILES_DIR", "data/profiles"))
    screenshots_dir: str = field(default_factory=lambda: _env("SCREENSHOTS_DIR", "data/screenshots"))
    logs_dir: str = field(default_factory=lambda: _env("LOGS_DIR", "data/logs"))

    # ── Session ───────────────────────────────────────────────────────────
    session_duration_min: int = field(default_factory=lambda: _env_int("SESSION_DURATION_MIN", 600))
    session_duration_max: int = field(default_factory=lambda: _env_int("SESSION_DURATION_MAX", 1200))
    session_hard_timeout_sec: int = field(default_factory=lambda: _env_int("SESSION_HARD_TIMEOUT_SEC", 1800))
    sessions_per_proxy: int = field(default_factory=lambda: _env_int("SESSIONS_PER_PROXY", 3))

    # ── Task ──────────────────────────────────────────────────────────────
    target_url: str = field(default_factory=lambda: _env("TARGET_URL", "https://driprated.com"))
    task_name: str = field(default_factory=lambda: _env("TASK_NAME", "driprated"))
    deals_browse_min: int = field(default_factory=lambda: _env_int("DEALS_BROWSE_MIN", 2))
    deals_browse_max: int = field(default_factory=lambda: _env_int("DEALS_BROWSE_MAX", 5))

    # ── Luggage task ──────────────────────────────────────────────────────
    luggage_clicks_min: int = field(
        default_factory=lambda: _env_int_any(("CLICKS_PER_SESSION_MIN", "LUGGAGE_CLICKS_MIN"), 2)
    )
    luggage_clicks_max: int = field(
        default_factory=lambda: _env_int_any(("CLICKS_PER_SESSION_MAX", "LUGGAGE_CLICKS_MAX"), 4)
    )
    # Only click Kelkoo affiliate links (skip Rimowa, Away Travel, etc.)
    kelkoo_only: bool = field(default_factory=lambda: _env_bool("KELKOO_ONLY", False))
    # CapSolver API key for auto-solving DataDome slider challenges
    capsolver_api_key: Optional[str] = field(default_factory=lambda: _env("CAPSOLVER_API_KEY") or None)

    # ── Affiliate attribution ──────────────────────────────────────────────
    affiliate_id: str = field(
        default_factory=lambda: _env(
            "KELKOO_AFFILIATE_ID",
            "b760696e-ce68-47a8-92fa-df195c16907b",
        )
    )
    affiliate_origin_referer: str = field(
        default_factory=lambda: _env("KELKOO_ORIGIN_REFERER", "driprated")
    )
    affiliate_traffic_type: str = field(
        default_factory=lambda: _env("KELKOO_TRAFFIC_TYPE", "Programmatic")
    )
    affiliate_sub_id: str = field(
        default_factory=lambda: _env("KELKOO_PUBLISHER_SUB_ID", "238002")
    )

    # ── Loop mode ─────────────────────────────────────────────────────────
    loop_interval_min: int = field(default_factory=lambda: _env_int("LOOP_INTERVAL_MIN", 240))
    loop_interval_max: int = field(default_factory=lambda: _env_int("LOOP_INTERVAL_MAX", 420))

    # ── Runtime safety ─────────────────────────────────────────────────────
    # Stop new work if free space drops below this threshold on disk_guard_path.
    disk_min_free_gb: int = field(default_factory=lambda: _env_int("DISK_MIN_FREE_GB", 15))
    disk_guard_path: str = field(default_factory=lambda: _env("DISK_GUARD_PATH", "."))

    # ── Concurrency ───────────────────────────────────────────────────────
    max_concurrent_sessions: int = field(
        default_factory=lambda: _env_int_any(("PARALLEL_SESSIONS", "MAX_CONCURRENT_SESSIONS"), 1)
    )

    def __post_init__(self) -> None:
        # Keep user-provided numeric ranges safe for random.randint/uniform and
        # prevent zero-sized semaphores from deadlocking every session.
        self.max_concurrent_sessions = max(1, self.max_concurrent_sessions)
        self.proxy_wait_timeout_sec = max(0, self.proxy_wait_timeout_sec)
        self.verification_wait_sec = max(1, self.verification_wait_sec)
        self.minimum_chrome_major = max(1, self.minimum_chrome_major)
        self.sessions_per_proxy = max(1, self.sessions_per_proxy)
        self.session_hard_timeout_sec = max(60, self.session_hard_timeout_sec)

        self.session_duration_min = max(0, self.session_duration_min)
        self.session_duration_max = max(0, self.session_duration_max)
        if self.session_duration_min > self.session_duration_max:
            self.session_duration_min, self.session_duration_max = (
                self.session_duration_max,
                self.session_duration_min,
            )

        self.deals_browse_min = max(1, self.deals_browse_min)
        self.deals_browse_max = max(1, self.deals_browse_max)
        if self.deals_browse_min > self.deals_browse_max:
            self.deals_browse_min, self.deals_browse_max = (
                self.deals_browse_max,
                self.deals_browse_min,
            )

        self.luggage_clicks_min = max(1, self.luggage_clicks_min)
        self.luggage_clicks_max = max(1, self.luggage_clicks_max)
        if self.luggage_clicks_min > self.luggage_clicks_max:
            self.luggage_clicks_min, self.luggage_clicks_max = (
                self.luggage_clicks_max,
                self.luggage_clicks_min,
            )

        self.loop_interval_min = max(0, self.loop_interval_min)
        self.loop_interval_max = max(0, self.loop_interval_max)
        if self.loop_interval_min > self.loop_interval_max:
            self.loop_interval_min, self.loop_interval_max = (
                self.loop_interval_max,
                self.loop_interval_min,
            )

        for d in [self.profiles_dir, self.screenshots_dir, self.logs_dir]:
            os.makedirs(d, exist_ok=True)
webshare_username: Optional[str] = None
webshare_password: Optional[str] = None
webshare_sticky_endpoint: Optional[str] = None
webshare_rotating_endpoint: Optional[str] = None
capsolver_api_key: Optional[str] = None
