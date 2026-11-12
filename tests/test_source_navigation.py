"""Offline source-navigation checks without loading credentials or clicking links."""
import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlparse, urlsplit

from src.proxy_health import (
    ProxyConnectionRetry, ProxyHealthPool, is_connection_failure,
    connection_error_detail, is_proxy_failure, origin_for_url,
)


class BrowserError(Exception):
    pass


class BrowserTimeout(BrowserError):
    pass


class SourceNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "tasks/affiliate_click_task.py"
        tree = ast.parse(source.read_text())
        task_class = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                          and n.name == "AffiliateClickTask")
        names = {"_navigate_source_page", "_navigate_to_page", "_click_one_affiliate", "_navigate_affiliate"}
        methods = [n for n in task_class.body if isinstance(n, ast.AsyncFunctionDef)
                   and n.name in names]
        self.behavior = SimpleNamespace(delay=AsyncMock(), scroll_page=AsyncMock())
        namespace = dict(
            Page=object, ElementHandle=object, Optional=Optional,
            PWError=BrowserError, PWTimeout=BrowserTimeout, HB=self.behavior,
            logger=logging.getLogger(__name__), asyncio=asyncio, urlparse=urlparse, urlsplit=urlsplit,
            random=SimpleNamespace(choice=lambda _: ""), _REFERRERS=[""],
            _next_residential_proxy=AsyncMock(return_value=None),
            CaptchaProxyRetry=type("CaptchaProxyRetry", (Exception,), {}),
            ProxyConnectionRetry=ProxyConnectionRetry, is_connection_failure=is_connection_failure,
            connection_error_detail=connection_error_detail, is_proxy_failure=is_proxy_failure,
            origin_for_url=origin_for_url,
            _RESIDENTIAL_HEALTH=ProxyHealthPool([]), check_proxy_connectivity=AsyncMock(),
        )
        exec(compile(ast.fix_missing_locations(ast.Module(body=methods, type_ignores=[])),
                     str(source), "exec"), namespace)
        self.page = SimpleNamespace(
            goto=AsyncMock(return_value=SimpleNamespace(status=200)),
            wait_for_load_state=AsyncMock(), url="https://driprated.com/kitchen",
        )
        self.task = SimpleNamespace(
            _cfg=SimpleNamespace(name="kitchen", url=self.page.url),
            settings=SimpleNamespace(proxy_wait_timeout_sec=0),
            page=self.page, _pages_visited=[], _failures=[],
            browser=SimpleNamespace(screenshot=AsyncMock()),
            _browse_briefly=AsyncMock(), _warm_proxy_once=AsyncMock(),
        )
        for name in names:
            setattr(self.task, name, namespace[name].__get__(self.task))

    async def test_success_needs_one_request(self):
        await self.task._navigate_source_page(self.page)
        self.page.goto.assert_awaited_once_with(
            self.page.url, wait_until="commit", timeout=35_000,
        )
        self.behavior.delay.assert_not_awaited()

    async def test_transient_network_errors_recover(self):
        for code in ("ERR_TIMED_OUT", "ERR_CONNECTION_RESET", "ERR_NETWORK_CHANGED",
                     "ERR_TUNNEL_CONNECTION_FAILED", "ERR_SOCKET_NOT_CONNECTED",
                     "ERR_NETWORK_IO_SUSPENDED", "ERR_NAME_NOT_RESOLVED", "ERR_ABORTED"):
            with self.subTest(code=code):
                self.page.goto.reset_mock()
                self.page.goto.side_effect = [BrowserError(f"net::{code}"),
                                              SimpleNamespace(status=200)]
                await self.task._navigate_source_page(self.page)
                self.assertEqual(self.page.goto.await_count, 2)

    async def test_timeouts_stop_after_three_attempts(self):
        failure = BrowserTimeout("Timeout 35000ms exceeded")
        self.page.goto.side_effect = failure
        with self.assertRaises(BrowserTimeout) as caught:
            await self.task._navigate_source_page(self.page)
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.page.goto.await_count, 3)
        self.assertEqual(self.behavior.delay.await_args_list[0].args, (1.0, 2.0))
        self.assertEqual(self.behavior.delay.await_args_list[1].args, (2.0, 4.0))
        self.assertEqual(self.behavior.delay.await_count, 2)

    async def test_transient_http_status_recovers(self):
        self.page.goto.side_effect = [SimpleNamespace(status=503), SimpleNamespace(status=200)]
        await self.task._navigate_source_page(self.page)
        self.assertEqual(self.page.goto.await_count, 2)

    async def test_persistent_http_failure_is_reported(self):
        self.page.goto.return_value = SimpleNamespace(status=502)
        with self.assertRaisesRegex(RuntimeError, "HTTP 502"):
            await self.task._navigate_source_page(self.page)
        self.assertEqual(self.page.goto.await_count, 3)

    async def test_http_rejection_does_not_retry(self):
        for status in (403, 404, 429):
            with self.subTest(status=status):
                self.page.goto.reset_mock()
                self.page.goto.return_value = SimpleNamespace(status=status)
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    await self.task._navigate_source_page(self.page)
                self.page.goto.assert_awaited_once()
        self.behavior.delay.assert_not_awaited()

    async def test_closed_browser_error_does_not_retry(self):
        self.page.goto.side_effect = BrowserError("Target page, context or browser has been closed")
        with self.assertRaises(BrowserError):
            await self.task._navigate_source_page(self.page)
        self.page.goto.assert_awaited_once()

    async def test_cancellation_propagates(self):
        self.page.goto.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.task._navigate_source_page(self.page)
        self.page.goto.assert_awaited_once()
        self.behavior.delay.assert_not_awaited()

    async def test_slow_dom_does_not_repeat_committed_navigation(self):
        self.page.wait_for_load_state.side_effect = BrowserTimeout("slow DOM")
        await self.task._navigate_source_page(self.page)
        self.page.goto.assert_awaited_once()

    async def test_initial_navigation_uses_retries(self):
        self.page.goto.side_effect = [BrowserError("net::ERR_TIMED_OUT"),
                                      SimpleNamespace(status=200)]
        await self.task._navigate_to_page()
        self.assertEqual(self.page.goto.await_count, 2)
        self.assertEqual(self.task._pages_visited, [self.page.url])

    async def test_click_preparation_loads_source_without_homepage(self):
        self.page.goto.side_effect = [BrowserError("net::ERR_TIMED_OUT"),
                                      SimpleNamespace(status=200)]
        context = SimpleNamespace(pages=[self.page], on=Mock())
        self.task.browser.open_direct_context = AsyncMock(return_value=context)
        self.task.browser.close_direct_context = AsyncMock()
        self.task._install_dialog_guard = lambda *_: None
        self.task._is_browser_error_url = lambda _: False
        # Stop after source loading; no affiliate request is made in this check.
        self.task._find_matching_link = AsyncMock(return_value=None)
        element = SimpleNamespace(bounding_box=AsyncMock(return_value=None))
        await self.task._click_one_affiliate(element, "https://affiliate.example/link")
        self.assertEqual(self.page.goto.await_count, 2)
        self.assertTrue(all(c.args[0] == self.page.url for c in self.page.goto.await_args_list))
        self.assertEqual(self.task._failures, [])
        self.task._find_matching_link.assert_awaited_once()
        self.task.browser.close_direct_context.assert_awaited_once_with(context)


if __name__ == "__main__":
    unittest.main()
