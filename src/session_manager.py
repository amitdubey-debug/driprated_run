"""
session_manager.py
------------------
Manages a single browsing session end-to-end:
  1. Pick / create a browser profile
  2. Acquire a proxy from the rotation pool
  3. Launch the browser
  4. Run the assigned task
  5. Capture screenshot on failure
  6. Tear down cleanly
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Optional

from src.browser_automation import BrowserAutomation
from src.browser_profiles import BrowserProfiles
from src.ip_rotation import IPRotationManager

logger = logging.getLogger(__name__)

_PROFILE_LOCK = asyncio.Lock()
_PROFILES_IN_USE: set[str] = set()


@dataclass
class SessionResult:
    session_id: str
    profile_id: str
    proxy_server: Optional[str]
    success: bool
    duration_sec: float
    error: Optional[str] = None
    attempted_clicks: int = 0
    confirmed_clicks: int = 0
    failed_clicks: int = 0
    captcha_seen: int = 0
    captcha_solved: int = 0


class SessionManager:
    """Runs one complete browsing session using the given task class."""

    def __init__(
        self,
        settings,
        profiles: BrowserProfiles,
        ip_manager: IPRotationManager,
        task_cls,
    ) -> None:
        self.settings = settings
        self.profiles = profiles
        self.ip_manager = ip_manager
        self.task_cls = task_cls

    async def run_session(self, session_id: str) -> SessionResult:
        start = time.time()
        profile_id: Optional[str] = None
        page = None
        task = None

        async def _acquire_profile_id() -> str:
            async with _PROFILE_LOCK:
                existing = self.profiles.list_all()
                available_existing = [p for p in existing if p not in _PROFILES_IN_USE]

                if available_existing and random.random() < 0.70:
                    chosen = random.choice(available_existing)
                else:
                    chosen = self.profiles.create_new()

                _PROFILES_IN_USE.add(chosen)
                return chosen

        async def _release_profile_id(pid: Optional[str]) -> None:
            if not pid:
                return
            async with _PROFILE_LOCK:
                _PROFILES_IN_USE.discard(pid)

        # ── Pick profile ──────────────────────────────────────────────────
        # 70 % chance reuse, 30 % create fresh → mix of returning / new users
        profile_id = await _acquire_profile_id()

        # ── Get proxy ─────────────────────────────────────────────────────
        proxy = await self.ip_manager.get_proxy()
        proxy_server = proxy["server"] if proxy else "direct"

        logger.info(
            "Session %s starting | profile=%s | proxy=%s",
            session_id, profile_id, proxy_server,
        )

        browser = BrowserAutomation(
            settings=self.settings,
            profile_id=profile_id,
            profiles=self.profiles,
            proxy=proxy,
        )

        try:
            await browser.start()
            page = await browser.new_page()

            task = self.task_cls(
                page=page,
                browser=browser,
                settings=self.settings,
            )
            hard_timeout_sec = max(60, int(getattr(self.settings, "session_hard_timeout_sec", 1800)))
            logger.info(
                "Session %s runtime guard: timeout=%ds",
                session_id,
                hard_timeout_sec,
            )
            try:
                await asyncio.wait_for(task.run(), timeout=hard_timeout_sec)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(f"Session exceeded hard timeout ({hard_timeout_sec}s)") from exc

            attempted_clicks = 0
            confirmed_clicks = 0
            failed_clicks = 0
            captcha_seen = 0
            captcha_solved = 0
            success = True
            error: Optional[str] = None

            get_metrics = getattr(task, "get_session_metrics", None)
            if callable(get_metrics):
                metrics = get_metrics() or {}
                attempted_clicks = int(metrics.get("attempted_clicks", 0))
                confirmed_clicks = int(metrics.get("confirmed_clicks", 0))
                failed_clicks = int(metrics.get("failed_clicks", 0))
                captcha_seen = int(metrics.get("captcha_seen", 0))
                captcha_solved = int(metrics.get("captcha_solved", 0))

                success = attempted_clicks > 0 and failed_clicks == 0
                if not success:
                    error = f"click failures: {failed_clicks}/{attempted_clicks}"
                    # Force proxy rotation away from IPs that produced failed/incomplete clicks.
                    if proxy:
                        await self.ip_manager.mark_failed()

            duration = time.time() - start
            logger.info(
                "Session %s completed in %.1f s | profile=%s",
                session_id, duration, profile_id,
            )
            return SessionResult(
                session_id=session_id,
                profile_id=profile_id,
                proxy_server=proxy_server,
                success=success,
                duration_sec=duration,
                error=error,
                attempted_clicks=attempted_clicks,
                confirmed_clicks=confirmed_clicks,
                failed_clicks=failed_clicks,
                captcha_seen=captcha_seen,
                captcha_solved=captcha_solved,
            )

        except asyncio.CancelledError:
            if task is not None:
                try:
                    on_cancelled = getattr(task, "on_session_cancelled", None)
                    if callable(on_cancelled):
                        on_cancelled(proxy_server)
                except Exception as hook_exc:
                    logger.warning("Session %s cancellation summary failed: %s", session_id, hook_exc)
            raise

        except Exception as exc:
            duration = time.time() - start
            attempted_clicks = 0
            confirmed_clicks = 0
            failed_clicks = 0
            captcha_seen = 0
            captcha_solved = 0
            logger.error(
                "Session %s failed after %.1f s: %s",
                session_id, duration, exc, exc_info=True,
            )
            # Give task a chance to flush partial click stats to shared reporting.
            if task is not None:
                try:
                    on_error = getattr(task, "on_session_error", None)
                    if callable(on_error):
                        on_error(str(exc), proxy_server)
                except Exception as hook_exc:
                    logger.debug("Session %s on_session_error hook failed: %s", session_id, hook_exc)
                try:
                    get_metrics = getattr(task, "get_session_metrics", None)
                    if callable(get_metrics):
                        metrics = get_metrics() or {}
                        attempted_clicks = int(metrics.get("attempted_clicks", 0))
                        confirmed_clicks = int(metrics.get("confirmed_clicks", 0))
                        failed_clicks = int(metrics.get("failed_clicks", 0))
                        captcha_seen = int(metrics.get("captcha_seen", 0))
                        captcha_solved = int(metrics.get("captcha_solved", 0))
                except Exception as metrics_exc:
                    logger.debug("Session %s metrics hook failed: %s", session_id, metrics_exc)
            # Mark proxy as failed so it may be rotated away
            if proxy:
                await self.ip_manager.mark_failed()
            # Save screenshot for post-mortem
            if page is not None:
                try:
                    await browser.screenshot(page, f"error_{session_id}")
                except Exception:
                    pass
            return SessionResult(
                session_id=session_id,
                profile_id=profile_id,
                proxy_server=proxy_server,
                success=False,
                duration_sec=duration,
                error=str(exc),
                attempted_clicks=attempted_clicks,
                confirmed_clicks=confirmed_clicks,
                failed_clicks=failed_clicks,
                captcha_seen=captcha_seen,
                captcha_solved=captcha_solved,
            )

        finally:
            await browser.stop()
            await _release_profile_id(profile_id)
