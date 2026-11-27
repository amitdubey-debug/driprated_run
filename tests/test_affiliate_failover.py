"""Offline checks for connection failover and the shortened click workflow."""
import ast
import asyncio
import logging
from pathlib import Path
import random
import time
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple
import unittest
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlparse, urlsplit

from src.proxy_health import (
    ProxyConnectionRetry, ProxyHealthPool, check_proxy_connectivity, is_connection_failure,
    connection_error_detail, is_proxy_failure, origin_for_url,
)


class BrowserTimeout(Exception):
    pass


class AffiliateFailoverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "tasks/affiliate_click_task.py"
        tree = ast.parse(source.read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name == "AffiliateClickTask")
        names = {"_click_links", "_click_one_affiliate", "_navigate_affiliate",
                 "_expected_merchant_domain", "_is_browser_error_url", "_skip_blocked_challenge",
                 "_browse_briefly", "_verification_evidence", "_wait_for_verification_clear",
                 "_validate_merchant_document"}
        methods = [n for n in cls.body if getattr(n, "name", "") in names]
        reading_limits = {
            target.id: ast.literal_eval(node.value)
            for node in tree.body if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Name)
            and target.id in ("_POPUP_READ_MIN", "_POPUP_READ_MAX")
        }
        self.proxies = [{"server": f"http://proxy-{i}:8080"} for i in range(3)]
        self.pool = ProxyHealthPool(self.proxies)
        self.sleep = AsyncMock()
        self.human_behavior = SimpleNamespace(delay=AsyncMock(), random_mouse_wander=AsyncMock())
        namespace = dict(globals(), Page=object, ElementHandle=object,
                         PWTimeout=BrowserTimeout, PWError=BrowserTimeout, _RESIDENTIAL_POOL=self.proxies,
                         _RESIDENTIAL_HEALTH=self.pool, _next_residential_proxy=self.pool.acquire,
                         CaptchaProxyRetry=type("CaptchaProxyRetry", (Exception,), {}),
                         HB=self.human_behavior, **reading_limits,
                         asyncio=SimpleNamespace(sleep=self.sleep, wait_for=asyncio.wait_for,
                                                 TimeoutError=asyncio.TimeoutError),
                         logger=logging.getLogger(__name__))
        exec(compile(ast.fix_missing_locations(ast.Module(body=methods, type_ignores=[])),
                     str(source), "exec"), namespace)
        task_class = type("ClickMethods", (), {n: namespace[n] for n in names})
        self.task = task_class()
        self.task._cfg = SimpleNamespace(name="gardenfr", confirm_domain="agrieuro.fr",
                                         url="https://driprated.com/garden")
        self.task.settings = SimpleNamespace(luggage_clicks_min=1, luggage_clicks_max=1,
                                             proxy_wait_timeout_sec=0)
        self.task._failures = []
        self.task._redirections = []
        self.task._pages_visited = []
        self.task._install_dialog_guard = lambda *_: None
        self.task._detect_merchant_human_challenge = AsyncMock(return_value=None)
        self.task._wait_for_verification_clear = AsyncMock(side_effect=asyncio.TimeoutError())
        self.task._warm_proxy_once = AsyncMock()
        self.task.browser = SimpleNamespace(open_direct_context=AsyncMock(),
                                            close_direct_context=AsyncMock(),
                                            show_for_verification=AsyncMock(return_value=True),
                                            hide_after_verification=AsyncMock())
        self.href = ("https://fr-go.kelkoogroup.net/permanentLinkGo?"
                     "merchantUrl=https%3A%2F%2Fwww.agrieuro.fr%2Fcategory")

    def context(self, failure=None, status=200, challenge=False):
        response = SimpleNamespace(status=status)
        page = SimpleNamespace(
            goto=AsyncMock(return_value=response, side_effect=failure),
            wait_for_load_state=AsyncMock(),
            url="https://www.agrieuro.fr/category", frames=[],
            inner_text=AsyncMock(return_value="Product category"), close=AsyncMock(),
            evaluate=AsyncMock(),
        )
        if challenge:
            page.url = "https://geo.captcha-delivery.com/captcha/"
            page.inner_text.return_value = "DataDome: slide right to secure your access"
        probe_response = SimpleNamespace(status=204, dispose=AsyncMock())
        page.main_frame = SimpleNamespace(page=page)
        callbacks = []
        def emit_response(status_code=None, url=None, frame=None):
            active_frame = frame or page.main_frame
            observed = SimpleNamespace(status=status if status_code is None else status_code,
                url=url or page.url, request=SimpleNamespace(
                    is_navigation_request=lambda: True, frame=active_frame))
            for callback in callbacks:
                callback(observed)
        def on(event, callback):
            if event == "response":
                callbacks.append(callback)
                emit_response()
        return SimpleNamespace(pages=[page], request=SimpleNamespace(
            get=AsyncMock(return_value=probe_response)), on=Mock(side_effect=on),
            emit_response=emit_response)

    async def test_timeout_uses_next_proxy_and_confirms_with_brief_browsing(self):
        contexts = [self.context(BrowserTimeout("navigation timeout")), self.context()]
        self.task.browser.open_direct_context.side_effect = contexts
        await self.task._click_links([(self.href, None)])
        calls = self.task.browser.open_direct_context.await_args_list
        self.assertEqual([c.kwargs["proxy"] for c in calls], self.proxies[:2])
        self.assertEqual(self.task.browser.close_direct_context.await_count, 2)
        for context in contexts:
            context.pages[0].goto.assert_awaited_once_with(
                self.href, wait_until="commit", timeout=60_000)
        self.assertEqual(self.task._failures, [])
        self.assertEqual(len(self.task._redirections), 1)
        self.assertTrue(self.task._redirections[0]["completed"])
        self.assertGreaterEqual(self.task._redirections[0]["read_secs"], 5)
        self.assertLessEqual(self.task._redirections[0]["read_secs"], 8)
        self.assertEqual(self.task._redirections[0]["http_status"], 200)
        self.assertTrue(self.task._redirections[0]["merchant_validated_after_dwell"])
        self.assertEqual(self.sleep.await_count, 2)  # redirect poll plus short dwell
        self.human_behavior.random_mouse_wander.assert_awaited_once_with(contexts[1].pages[0], moves=2)
        self.assertEqual(contexts[1].pages[0].evaluate.await_count, 3)

    async def test_three_bad_routes_produce_one_terminal_failure(self):
        contexts = [self.context(BrowserTimeout("Page.goto: net::ERR_TIMED_OUT")) for _ in range(3)]
        self.task.browser.open_direct_context.side_effect = contexts
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task.browser.open_direct_context.await_count, 3)
        self.assertEqual(self.task.browser.close_direct_context.await_count, 3)
        self.assertEqual(len(self.task._failures), 1)
        self.assertIn("3 proxy attempts", self.task._failures[0]["reason"])
        self.assertIn("net::ERR_TIMED_OUT", self.task._failures[0]["reason"])
        self.assertEqual(self.task._redirections, [])

    async def test_waiting_for_cooldown_does_not_consume_route_attempts(self):
        now = [100.0]
        self.pool.clock = lambda: now[0]
        async def sleep(seconds):
            now[0] += seconds
        self.pool.sleep = sleep
        self.task.settings.proxy_wait_timeout_sec = 330
        for proxy in self.proxies:
            await self.pool.mark_failed(proxy, self.href)
        self.task.browser.open_direct_context.return_value = self.context()
        await self.task._click_links([(self.href, None)])
        self.assertEqual(now[0], 400)
        self.task.browser.open_direct_context.assert_awaited_once()
        self.assertEqual(self.task._failures, [])
        self.assertTrue(self.task._redirections[0]["completed"])

    async def test_source_timeout_only_excludes_the_source_origin(self):
        self.task.browser.open_direct_context.return_value = self.context()
        self.task._navigate_source_page = AsyncMock(side_effect=BrowserTimeout("net::ERR_TIMED_OUT"))
        with self.assertRaisesRegex(ProxyConnectionRetry, "net::ERR_TIMED_OUT"):
            await self.task._click_one_affiliate(object(), self.href)
        excluded = {p["server"] for p in self.proxies[1:]}
        self.assertEqual(await self.pool.acquire(excluded, origins=[self.href]), self.proxies[0])
        from src.proxy_health import ProxyPoolUnavailable
        with self.assertRaises(ProxyPoolUnavailable):
            await self.pool.acquire(excluded, origins=[self.task._cfg.url])

    async def test_explicit_proxy_connection_error_excludes_other_origins(self):
        self.task.browser.open_direct_context.return_value = self.context(
            BrowserTimeout("net::ERR_PROXY_CONNECTION_FAILED"))
        with self.assertRaisesRegex(ProxyConnectionRetry, "ERR_PROXY_CONNECTION_FAILED"):
            await self.task._click_one_affiliate(None, self.href)
        from src.proxy_health import ProxyPoolUnavailable
        with self.assertRaises(ProxyPoolUnavailable):
            await self.pool.acquire({p["server"] for p in self.proxies[1:]},
                                    origins=["https://uk-go.kelkoogroup.net"])

    async def test_browser_launch_failure_does_not_quarantine_proxy(self):
        self.task.browser.open_direct_context.side_effect = RuntimeError("browser startup failed")
        await self.task._click_one_affiliate(None, self.href)
        self.assertEqual(len(self.task._failures), 1)
        excluded = {p["server"] for p in self.proxies[1:]}
        self.assertEqual(await self.pool.acquire(excluded, origins=[self.href]), self.proxies[0])

    async def test_dead_probe_skips_affiliate_request(self):
        contexts = [self.context(), self.context()]
        contexts[0].request.get.side_effect = TimeoutError("unreachable")
        self.task.browser.open_direct_context.side_effect = contexts
        await self.task._click_links([(self.href, None)])
        contexts[0].pages[0].goto.assert_not_awaited()
        contexts[1].pages[0].goto.assert_awaited_once()
        self.assertTrue(self.task._redirections[0]["completed"])

    async def test_browser_network_error_page_uses_another_route(self):
        contexts = [self.context(), self.context()]
        contexts[0].pages[0].url = "chrome-error://chromewebdata/"
        self.task.browser.open_direct_context.side_effect = contexts
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task.browser.open_direct_context.await_count, 2)
        self.assertEqual(self.task._failures, [])
        self.assertTrue(self.task._redirections[0]["completed"])

    async def test_no_healthy_proxy_never_falls_back_to_direct(self):
        for proxy in self.proxies:
            await self.pool.mark_failed(proxy)
        await self.task._click_links([(self.href, None)])
        self.task.browser.open_direct_context.assert_not_awaited()
        self.assertEqual(len(self.task._failures), 1)
        self.assertIn("No eligible residential proxy", self.task._failures[0]["reason"])

    async def test_http_403_is_terminal_without_proxy_rotation(self):
        context = self.context(status=403)
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.task.browser.open_direct_context.assert_awaited_once()
        self.assertEqual(len(self.task._failures), 1)
        self.assertIn("HTTP 403", self.task._failures[0]["reason"])

    async def test_challenge_is_terminal_without_proxy_rotation(self):
        context = self.context(challenge=True)
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.task.browser.open_direct_context.assert_awaited_once()
        self.assertEqual(len(self.task._failures), 1)
        self.assertEqual(self.task._failures[0]["status"], "blocked")
        self.assertEqual(self.task._redirections, [])
        context.pages[0].close.assert_awaited_once()

    async def test_cleared_challenge_continues_on_same_proxy(self):
        context = self.context(challenge=True)
        self.task.browser.open_direct_context.return_value = context
        async def clear(page):
            page.url = "https://www.agrieuro.fr/category"
            page.inner_text.return_value = "Product category"
            context.emit_response(status_code=200)
        self.task._wait_for_verification_clear.side_effect = clear
        await self.task._click_links([(self.href, None)])
        self.task.browser.open_direct_context.assert_awaited_once()
        self.assertEqual(self.task._failures, [])
        self.assertTrue(self.task._redirections[0]["completed"])
        self.assertEqual(self.task._redirections[0]["to"], "https://www.agrieuro.fr/category")
        context.pages[0].close.assert_not_awaited()

    async def test_cleared_merchant_challenge_refreshes_final_url(self):
        context = self.context()
        context.pages[0].inner_text.side_effect = ["Products", "Press & hold"]
        self.task.browser.open_direct_context.return_value = context
        async def clear(page):
            page.url = "https://www.agrieuro.fr/cleared-category"
            page.inner_text.side_effect = None
            page.inner_text.return_value = "Products"
            context.emit_response(status_code=200)
        self.task._wait_for_verification_clear.side_effect = clear
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._failures, [])
        self.assertTrue(self.task._redirections[0]["completed"])
        self.assertEqual(self.task._redirections[0]["to"], "https://www.agrieuro.fr/cleared-category")
        context.pages[0].close.assert_not_awaited()

    async def test_http_403_verification_can_clear_before_continuing(self):
        context = self.context(status=403)
        self.task._detect_merchant_human_challenge.return_value = "cloudflare_turnstile"
        self.task.browser.open_direct_context.return_value = context
        async def clear(page):
            self.task._detect_merchant_human_challenge.return_value = None
            page.inner_text.return_value = "Products"
            context.emit_response(status_code=200)
        self.task._wait_for_verification_clear.side_effect = clear
        await self.task._click_links([(self.href, None)])
        self.task.browser.open_direct_context.assert_awaited_once()
        self.assertEqual(self.task._failures, [])
        self.assertTrue(self.task._redirections[0]["completed"])
        context.pages[0].close.assert_not_awaited()

    async def test_dom_delay_does_not_replay_a_committed_affiliate_request(self):
        context = self.context()
        context.pages[0].wait_for_load_state.side_effect = BrowserTimeout("slow DOM")
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        context.pages[0].goto.assert_awaited_once()
        self.task.browser.open_direct_context.assert_awaited_once()
        self.assertTrue(self.task._redirections[0]["completed"])

    async def test_blocked_text_on_expected_domain_is_not_success(self):
        context = self.context()
        context.pages[0].inner_text.return_value = "Access has been temporarily blocked."
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._redirections, [])
        self.assertEqual(len(self.task._failures), 1)
        self.assertEqual(self.task._failures[0]["status"], "blocked")
        self.assertEqual(self.task._failures[0]["verification_wait_secs"], 0)
        self.task.browser.show_for_verification.assert_not_awaited()
        self.task._wait_for_verification_clear.assert_not_awaited()

    async def test_block_appearing_during_dwell_is_not_success(self):
        context = self.context()
        async def dwell(page, read_seconds=0):
            page.inner_text.return_value = "Access has been temporarily blocked."
        self.task._browse_briefly = AsyncMock(side_effect=dwell)
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._redirections, [])
        self.assertEqual(self.task._failures[0]["status"], "blocked")

    async def test_unreadable_merchant_body_is_not_success(self):
        context = self.context()
        context.pages[0].inner_text.side_effect = RuntimeError("body unavailable")
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._redirections, [])
        self.assertIn("could not be read", self.task._failures[0]["reason"])

    async def test_empty_merchant_document_is_not_success(self):
        context = self.context()
        context.pages[0].inner_text.return_value = "  "
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._redirections, [])
        self.assertIn("empty", self.task._failures[0]["reason"])

    async def test_missing_merchant_http_evidence_is_not_success(self):
        context = self.context()
        context.on = Mock()  # No document response was observed.
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._redirections, [])
        self.assertIn("status was not observed", self.task._failures[0]["reason"])

    async def test_merchant_http_rejection_after_affiliate_commit_is_not_success(self):
        context = self.context()
        async def dwell(page, read_seconds=0):
            context.emit_response(status_code=403)
        self.task._browse_briefly = AsyncMock(side_effect=dwell)
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._redirections, [])
        self.assertEqual(self.task._failures[0]["http_status"], 403)

    async def test_error_response_from_subframe_does_not_reject_valid_main_document(self):
        context = self.context()
        async def dwell(page, read_seconds=0):
            context.emit_response(status_code=403, frame=SimpleNamespace(page=page, kind="subframe"))
        self.task._browse_briefly = AsyncMock(side_effect=dwell)
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._failures, [])
        self.assertTrue(self.task._redirections[0]["completed"])
        self.assertEqual(self.task._redirections[0]["http_status"], 200)

    async def test_redirect_during_dwell_uses_latest_domain(self):
        context = self.context()
        async def dwell(page, read_seconds=0):
            page.url = "https://wrong-country.example/category"
            context.emit_response(status_code=200)
        self.task._browse_briefly = AsyncMock(side_effect=dwell)
        self.task.browser.open_direct_context.return_value = context
        await self.task._click_links([(self.href, None)])
        self.assertEqual(self.task._failures, [])
        self.assertFalse(self.task._redirections[0]["completed"])
        self.assertEqual(self.task._redirections[0]["to"], "https://wrong-country.example/category")
