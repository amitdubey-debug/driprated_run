"""
orchestrator.py
---------------
Top-level controller. Initialises all subsystems, runs the requested
number of sessions (sequentially or with limited concurrency), and
reports a summary of results.

Multi-page mode (run_multi_page)
---------------------------------
Loads pages from config/pages_config.py and spawns sessions for every
enabled page in parallel.  Each page's sessions_per_batch controls how
many concurrent sessions it gets per loop iteration.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import List, Optional, Type

from config.settings import Settings
from src.browser_profiles import BrowserProfiles
from src.ip_rotation import IPRotationManager
from src.session_manager import SessionManager, SessionResult

logger = logging.getLogger(__name__)


def _load_task(task_name: str) -> Type:
    """Dynamically import the task class for the given task name."""
    task_registry = {
        "driprated": "tasks.driprated_task.DripRatedTask",
        "luggage":   "tasks.luggage_task.LuggageTask",
    }
    dotpath = task_registry.get(task_name)
    if dotpath is None:
        raise ValueError(
            f"Unknown task '{task_name}'. "
            f"Available: {list(task_registry.keys())}"
        )
    module_path, class_name = dotpath.rsplit(".", 1)
    import importlib
    mod = importlib.import_module(module_path)
    return getattr(mod, class_name)


class Orchestrator:
    """
    Wires together settings → profiles → IP rotation → session manager
    and runs N sessions, optionally with limited concurrency.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.profiles = BrowserProfiles(settings.profiles_dir)
        self.ip_manager = IPRotationManager(settings)

    async def run(
        self,
        task_name: str = "driprated",
        num_sessions: int = 1,
        headless: Optional[bool] = None,
    ) -> List[SessionResult]:
        # Allow CLI override of headless setting
        if headless is not None:
            self.settings.headless = headless

        task_cls = _load_task(task_name)
        logger.info(
            "Orchestrator starting | task=%s | sessions=%d | concurrency=%d",
            task_name, num_sessions, self.settings.max_concurrent_sessions,
        )

        await self.ip_manager.initialize()

        manager = SessionManager(
            settings=self.settings,
            profiles=self.profiles,
            ip_manager=self.ip_manager,
            task_cls=task_cls,
        )

        results: List[SessionResult] = []
        semaphore = asyncio.Semaphore(self.settings.max_concurrent_sessions)

        async def _run_one(idx: int) -> SessionResult:
            session_id = f"{task_name}_{idx:03d}_{uuid.uuid4().hex[:6]}"
            async with semaphore:
                return await manager.run_session(session_id)

        tasks = [_run_one(i + 1) for i in range(num_sessions)]
        results = await asyncio.gather(*tasks, return_exceptions=False)

        self._print_summary(results)
        return results

    async def run_multi_page(
        self,
        page_names: Optional[List[str]] = None,
        headless: Optional[bool] = None,
    ) -> List[SessionResult]:
        """
        Spawn parallel sessions for every enabled page in pages_config.PAGES.

        page_names  — list of page names to run (e.g. ['luggage', 'kitchen']).
                      None (default) = all enabled pages.
        """
        from config.pages_config import PAGES, resolve_page_names
        from tasks.affiliate_click_task import AffiliateClickTask

        if headless is not None:
            self.settings.headless = headless
        await self.ip_manager.initialize()

        # Filter to requested + enabled pages
        if page_names:
            page_names = resolve_page_names(page_names)
        enabled = [p for p in PAGES if p.enabled]
        if page_names:
            known_names = {p.name for p in PAGES}
            unknown_names = sorted(set(page_names) - known_names)
            if unknown_names:
                raise ValueError(
                    f"Unknown page(s): {', '.join(unknown_names)}. "
                    f"Available: {', '.join(sorted(known_names))}"
                )
            enabled = [p for p in enabled if p.name in page_names]

        invalid_batches = [p.name for p in enabled if p.sessions_per_batch < 1]
        if invalid_batches:
            raise ValueError(
                "sessions_per_batch must be at least 1 for: "
                + ", ".join(invalid_batches)
            )

        if not enabled:
            logger.warning(
                "run_multi_page: no enabled pages match %s — check pages_config.py",
                page_names,
            )
            return []

        total_sessions = sum(p.sessions_per_batch for p in enabled)
        logger.info(
            "Multi-page mode | pages=%s | sessions_this_batch=%d",
            [p.name for p in enabled],
            total_sessions,
        )

        # Build (manager, session_id) pairs interleaved by page so each page
        # starts early even when total sessions exceed concurrency.
        page_managers: dict[str, SessionManager] = {}
        for page_config in enabled:
            # Lambda factory captures page_config by value via default arg.
            # param names must match what session_manager passes as kwargs:
            # task_cls(page=..., browser=..., settings=...)
            task_factory = (
                lambda page, browser, settings, _pc=page_config: AffiliateClickTask(page, browser, settings, _pc)
            )
            page_managers[page_config.name] = SessionManager(
                settings=self.settings,
                profiles=self.profiles,
                ip_manager=self.ip_manager,
                task_cls=task_factory,
            )

        session_pairs = []
        rounds = max(p.sessions_per_batch for p in enabled)
        for i in range(rounds):
            for page_config in enabled:
                if i >= page_config.sessions_per_batch:
                    continue
                sid = f"{page_config.name}_{i + 1:02d}_{uuid.uuid4().hex[:6]}"
                session_pairs.append((page_managers[page_config.name], sid))

        # Apply global concurrency cap while preserving per-page batch composition.
        semaphore = asyncio.Semaphore(self.settings.max_concurrent_sessions)

        async def _run_one(manager: SessionManager, sid: str) -> SessionResult:
            async with semaphore:
                return await manager.run_session(sid)

        results = await asyncio.gather(
            *[_run_one(m, s) for m, s in session_pairs],
            return_exceptions=False,
        )

        self._print_summary(results)
        return results

    # ── Reporting ─────────────────────────────────────────────────────────────

    @staticmethod
    def _print_summary(results: List[SessionResult]) -> None:
        total = len(results)
        ok = sum(1 for r in results if r.success)
        fail = total - ok
        avg_dur = sum(r.duration_sec for r in results) / total if total else 0
        total_clicks = sum(r.attempted_clicks for r in results)
        confirmed_clicks = sum(r.confirmed_clicks for r in results)
        failed_clicks = sum(r.failed_clicks for r in results)
        captcha_seen = sum(r.captcha_seen for r in results)
        captcha_solved = sum(r.captcha_solved for r in results)

        logger.info("=" * 55)
        logger.info(
            "SUMMARY: %d sessions | %d ok | %d failed | avg %.1f s | clicks=%d confirmed=%d failed=%d",
            total, ok, fail, avg_dur, total_clicks, confirmed_clicks, failed_clicks,
        )
        if captcha_seen:
            logger.info("CAPTCHA: seen=%d solved=%d", captcha_seen, captcha_solved)
        for r in results:
            status = "OK   " if r.success else "FAIL "
            logger.info(
                "  %s %s | profile=%-18s | proxy=%s%s",
                status,
                r.session_id,
                r.profile_id,
                r.proxy_server,
                f" | err={r.error}" if r.error else "",
            )
        logger.info("=" * 55)
