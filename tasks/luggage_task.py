"""
luggage_task.py
---------------
Thin wrapper kept for backward compatibility with orchestrator task_name="luggage".
All logic now lives in tasks/affiliate_click_task.py (AffiliateClickTask).

To configure which pages run and how many sessions, edit config/pages_config.py.
"""
from __future__ import annotations

from playwright.async_api import Page

from config.pages_config import PAGES
from src.browser_automation import BrowserAutomation
from tasks.affiliate_click_task import (  # noqa: F401 — re-exported for main.py
    AffiliateClickTask,
    ALL_SESSIONS_STATS,
    _captcha_lbl,
)
from tasks.base_task import BaseTask

# Grab luggage PageConfig from the shared config
_LUGGAGE_CFG = next((p for p in PAGES if p.name == "luggage"), None)


class LuggageTask(BaseTask):
    """Delegates to AffiliateClickTask with the luggage PageConfig."""

    def __init__(self, page: Page, browser: BrowserAutomation, settings) -> None:
        super().__init__(page, browser, settings)
        if _LUGGAGE_CFG is None:
            raise RuntimeError(
                "luggage page not found in config/pages_config.py — "
                "add a PageConfig with name='luggage'"
            )
        self._delegate = AffiliateClickTask(page, browser, settings, _LUGGAGE_CFG)

    async def run(self) -> None:
        await self._delegate.run()

    def get_session_metrics(self):
        """Expose the generic task's result counters to SessionManager."""
        return self._delegate.get_session_metrics()

    def on_session_error(self, reason: str, proxy_label: str = "direct") -> None:
        on_error = getattr(self._delegate, "on_session_error", None)
        if callable(on_error):
            on_error(reason, proxy_label)

    def on_session_cancelled(self, proxy_label: str = "direct") -> None:
        self._delegate.on_session_cancelled(proxy_label)
