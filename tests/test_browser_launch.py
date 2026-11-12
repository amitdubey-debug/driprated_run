"""Browser startup and cleanup checks with mocked Playwright, without traffic."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from playwright.async_api import TimeoutError as PWTimeout

from src.browser_automation import BrowserAutomation


class DirectBrowserLaunchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        settings = SimpleNamespace(browser_type="chromium", browser_channel="chrome",
                                   headless=True, minimum_chrome_major=155)
        profiles = SimpleNamespace(
            profile_path=lambda _: self.root,
            get_fingerprint=lambda _: {"viewport": {"width": 800, "height": 600}},
        )
        self.browser = BrowserAutomation(settings, "test-profile", profiles)
        self.launch = AsyncMock()
        self.browser._pw = SimpleNamespace(chromium=SimpleNamespace(
            launch_persistent_context=self.launch))
        self.sleep_patch = patch("src.browser_automation.asyncio.sleep", new_callable=AsyncMock)
        self.sleep = self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def context(self, version=156):
        page = SimpleNamespace(evaluate=AsyncMock(return_value=f"Chrome/{version}.0.0.0"))
        return SimpleNamespace(pages=[page], close=AsyncMock())

    async def test_selected_channel_and_profile_cleaned_on_close(self):
        context = self.context()
        self.launch.return_value = context
        result = await self.browser.open_direct_context(proxy={"server": "http://test:123"})
        self.assertIs(result, context)
        self.assertEqual(self.launch.await_args.kwargs["channel"], "chrome")
        self.assertEqual(self.launch.await_args.kwargs["timeout"], 60_000)
        directory = Path(context._personedrip_user_data_dir)
        self.assertTrue(directory.exists())
        await self.browser.close_direct_context(context)
        context.close.assert_awaited_once()
        self.assertFalse(directory.exists())

    async def test_timeout_retries_same_browser_with_fresh_profile(self):
        self.launch.side_effect = [PWTimeout("launch timed out"), self.context()]
        context = await self.browser.open_direct_context()
        calls = self.launch.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c.kwargs["channel"] == "chrome" for c in calls))
        first, second = [Path(c.kwargs["user_data_dir"]) for c in calls]
        self.assertNotEqual(first, second)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        await self.browser.close_direct_context(context)

    async def test_repeated_launch_timeout_is_bounded_without_bundled_fallback(self):
        self.launch.side_effect = PWTimeout("launch timed out")
        with self.assertRaises(PWTimeout):
            await self.browser.open_direct_context()
        self.assertEqual(self.launch.await_count, 2)
        self.assertTrue(all(c.kwargs["channel"] == "chrome" for c in self.launch.await_args_list))
        self.assertEqual(list((self.root / "affiliate_chrome_data").iterdir()), [])

    async def test_missing_browser_is_reported_without_retry_or_fallback(self):
        self.launch.side_effect = RuntimeError("Executable doesn't exist")
        with self.assertRaisesRegex(RuntimeError, "Executable doesn't exist"):
            await self.browser.open_direct_context()
        self.launch.assert_awaited_once()
        self.sleep.assert_not_awaited()
        self.assertEqual(list((self.root / "affiliate_chrome_data").iterdir()), [])

    async def test_version_guard_failure_closes_context_without_retry(self):
        context = self.context(version=148)
        self.launch.return_value = context
        with self.assertRaisesRegex(RuntimeError, "launched Chrome 148"):
            await self.browser.open_direct_context()
        self.launch.assert_awaited_once()
        self.assertGreaterEqual(context.close.await_count, 1)
        self.sleep.assert_not_awaited()
        self.assertEqual(list((self.root / "affiliate_chrome_data").iterdir()), [])

    async def test_validation_error_closes_context_and_preserves_original_error(self):
        context = self.context()
        context.pages[0].evaluate.side_effect = RuntimeError("context disconnected")
        self.launch.return_value = context
        with self.assertRaisesRegex(RuntimeError, "context disconnected"):
            await self.browser.open_direct_context()
        context.close.assert_awaited_once()
        self.launch.assert_awaited_once()
        self.assertEqual(list((self.root / "affiliate_chrome_data").iterdir()), [])

    async def test_cancellation_during_validation_cleans_context(self):
        context = self.context()
        context.pages[0].evaluate.side_effect = asyncio.CancelledError("profile is already in use")
        self.launch.return_value = context
        with self.assertRaises(asyncio.CancelledError):
            await self.browser.open_direct_context()
        context.close.assert_awaited_once()
        self.launch.assert_awaited_once()
        self.assertEqual(list((self.root / "affiliate_chrome_data").iterdir()), [])
