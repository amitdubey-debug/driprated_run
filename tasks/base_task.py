"""
base_task.py
------------
Abstract base that every task must implement.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from playwright.async_api import Page

from src.browser_automation import BrowserAutomation


class BaseTask(ABC):
    def __init__(self, page: Page, browser: BrowserAutomation, settings) -> None:
        self.page = page
        self.browser = browser
        self.settings = settings

    @abstractmethod
    async def run(self) -> None:
        """Execute the full browsing task for one session."""
