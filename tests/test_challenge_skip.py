"""Offline checks; do not import the task's proxy pool or launch browsers."""
import ast
import asyncio
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlparse


SOURCE = Path(__file__).resolve().parents[1] / "tasks/affiliate_click_task.py"


class ChallengeSkipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tree = ast.parse(SOURCE.read_text())
        task = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                    and n.name == "AffiliateClickTask")
        names = {"_skip_blocked_challenge", "_verification_evidence", "_wait_for_verification_clear",
                 "_detect_merchant_human_challenge"}
        methods = [n for n in task.body if getattr(n, "name", "") in names]
        module = ast.Module(body=methods, type_ignores=[])
        self.asyncio = SimpleNamespace(sleep=AsyncMock(), TimeoutError=asyncio.TimeoutError,
                                       wait_for=AsyncMock(wraps=asyncio.wait_for))
        namespace = dict(asyncio=self.asyncio, time=time, urlparse=urlparse, Page=object, Optional=Optional,
                         logger=logging.getLogger(__name__))
        exec(compile(ast.fix_missing_locations(module), str(SOURCE), "exec"), namespace)
        self.skip = namespace["_skip_blocked_challenge"]
        task_class = type("VerificationMethods", (), {n:namespace[n] for n in names})
        self.task = task_class()
        self.task._cfg = SimpleNamespace(name="test")
        self.task.settings = SimpleNamespace(verification_wait_sec=20)
        self.task._failures = []
        self.task.browser = SimpleNamespace(show_for_verification=AsyncMock(return_value=True),
                                             hide_after_verification=AsyncMock())
        self.poll = self.task._wait_for_verification_clear
        self.task._wait_for_verification_clear = AsyncMock(side_effect=asyncio.TimeoutError())
        self.page = SimpleNamespace(url="https://example.com/", frames=[], close=AsyncMock(),
                                    bring_to_front=AsyncMock(), inner_text=AsyncMock(return_value="Products"))

    async def check_blocked(self, body=""):
        self.assertTrue(await self.skip(self.task, self.page, body, "test-link", "test-proxy"))
        self.assertEqual(len(self.task._failures), 1)
        self.assertEqual(self.task._failures[0]["status"], "blocked")
        self.assertEqual(self.asyncio.wait_for.await_args.kwargs["timeout"], 20)
        self.assertEqual(self.task._failures[0]["verification_wait_secs"], 20)
        self.task.browser.show_for_verification.assert_awaited_once_with(self.page)
        self.task.browser.hide_after_verification.assert_not_awaited()
        self.page.close.assert_awaited_once()

    async def check_hard_block(self, body=""):
        self.assertTrue(await self.skip(self.task, self.page, body, "test-link", "test-proxy"))
        self.assertEqual(len(self.task._failures), 1)
        failure = self.task._failures[0]
        self.assertEqual(failure["status"], "blocked")
        self.assertEqual(failure["block_type"], "hard_block")
        self.assertEqual(failure["verification_wait_secs"], 0)
        self.assertIn("access blocked", failure["reason"])
        self.asyncio.wait_for.assert_not_awaited()
        self.task._wait_for_verification_clear.assert_not_awaited()
        self.task.browser.show_for_verification.assert_not_awaited()
        self.page.close.assert_awaited_once()

    async def test_standalone_challenge(self):
        self.page.url = "https://geo.captcha-delivery.com/captcha/"
        await self.check_blocked()

    async def test_embedded_challenge(self):
        self.page.frames = [SimpleNamespace(url="https://geo.captcha-delivery.com/captcha/")]
        await self.check_blocked()

    async def test_diagnostics_preserve_rule_and_strip_query(self):
        self.page.url = "https://www.agrieuro.fr/category?tracking=private#fragment"
        self.page.frames = [SimpleNamespace(url="https://geo.captcha-delivery.com/captcha/")]
        self.page.title = AsyncMock(return_value="Verification required")
        await self.check_blocked()
        failure = self.task._failures[0]
        self.assertEqual(failure["challenge_url"], "https://www.agrieuro.fr/category")
        self.assertEqual(failure["challenge_title"], "Verification required")
        self.assertIn("challenge_frame", failure["challenge_evidence"])

    async def test_diagnostics_identify_broad_text_rule(self):
        await self.check_blocked("Before we continue")
        self.assertEqual(self.task._failures[0]["challenge_evidence"], ["text:before we continue"])

    async def test_challenge_text(self):
        await self.check_blocked("DataDome: slide right to secure your access")

    async def test_press_hold(self):
        await self.check_blocked("Press & hold")

    async def test_temporarily_blocked_text_closes_without_wait(self):
        await self.check_hard_block("Access has been temporarily blocked.")
        self.assertIn("text:access has been temporarily blocked",
                      self.task._failures[0]["challenge_evidence"])

    async def test_denial_in_title_and_wrapped_body_text_are_detected(self):
        self.page.title = AsyncMock(return_value="Access Denied")
        await self.check_hard_block("Access has been\n temporarily   blocked.")
        rules = self.task._failures[0]["challenge_evidence"]
        self.assertIn("text:access has been temporarily blocked", rules)
        self.assertIn("title:access denied", rules)

    async def test_close_failure_still_skips(self):
        self.page.close.side_effect = RuntimeError("already closed")
        await self.check_hard_block("Access is temporarily restricted")

    async def test_denial_in_title_alone_closes_without_wait(self):
        self.page.title = AsyncMock(return_value="Access to this page has been denied")
        await self.check_hard_block()

    async def test_embedded_blocked_page_closes_without_wait(self):
        self.page.frames = [SimpleNamespace(
            url="https://geo.captcha-delivery.com/captcha/?private=value",
            inner_text=AsyncMock(return_value="Access has been temporarily blocked."),
        )]
        await self.check_hard_block()
        self.assertIn("frame_text:access has been temporarily blocked",
                      self.task._failures[0]["challenge_evidence"])

    async def test_embedded_interactive_check_keeps_manual_wait(self):
        self.page.frames = [SimpleNamespace(
            url="https://geo.captcha-delivery.com/captcha/",
            inner_text=AsyncMock(return_value="Access denied. Slide right to secure your access."),
        )]
        await self.check_blocked()

    async def test_denial_with_press_hold_keeps_manual_wait(self):
        await self.check_blocked("Access denied. Press & hold to verify.")

    async def test_denial_with_visible_checkbox_keeps_manual_wait(self):
        self.page.query_selector_all = AsyncMock(return_value=[
            SimpleNamespace(is_visible=AsyncMock(return_value=True)),
        ])
        await self.check_blocked("Access denied")

    async def test_denial_with_hidden_checkbox_closes_without_wait(self):
        self.page.query_selector_all = AsyncMock(return_value=[
            SimpleNamespace(is_visible=AsyncMock(return_value=False)),
        ])
        await self.check_hard_block("Access denied")

    async def test_denial_with_cloudflare_check_keeps_manual_wait(self):
        self.page.title = AsyncMock(return_value="Just a moment...")
        await self.check_blocked("Access denied. Verify you are human.")

    async def test_normal_page(self):
        self.assertFalse(await self.skip(self.task, self.page, "Product details", "link", "proxy"))
        self.assertEqual(self.task._failures, [])
        self.page.close.assert_not_awaited()
        self.asyncio.wait_for.assert_not_awaited()
        self.task.browser.show_for_verification.assert_not_awaited()

    async def test_cleared_verification_continues_without_closing_or_failure(self):
        self.task._wait_for_verification_clear.side_effect = None
        self.task._wait_for_verification_clear.return_value = None
        self.assertFalse(await self.skip(self.task, self.page, "Press & hold", "link", "proxy"))
        self.assertEqual(self.task._failures, [])
        self.page.close.assert_not_awaited()
        self.task.browser.show_for_verification.assert_awaited_once_with(self.page)
        self.task.browser.hide_after_verification.assert_awaited_once_with(self.page)

    async def test_failure_is_not_recorded_until_clearance_window_expires(self):
        async def expire(_):
            self.assertEqual(self.task._failures, [])
            self.page.close.assert_not_awaited()
            raise asyncio.TimeoutError()
        self.task._wait_for_verification_clear.side_effect = expire
        await self.check_blocked("Press & hold")

    async def test_poll_checks_fresh_page_until_challenge_disappears(self):
        self.task._verification_evidence = AsyncMock(side_effect=[(["challenge_frame"], ""), ([], "")])
        await self.poll(self.page)
        self.page.bring_to_front.assert_awaited_once()
        self.assertEqual(self.page.inner_text.await_count, 2)
        self.assertEqual(self.asyncio.sleep.await_count, 2)
        self.page.close.assert_not_awaited()

    async def test_unreadable_page_is_not_treated_as_cleared(self):
        self.page.inner_text.side_effect = [RuntimeError("navigating"), "Products"]
        self.task._verification_evidence = AsyncMock(return_value=([], ""))
        await self.poll(self.page)
        self.assertEqual(self.asyncio.sleep.await_count, 2)
        self.task._verification_evidence.assert_awaited_once()

    async def test_poll_stops_as_soon_as_verification_becomes_a_hard_block(self):
        evidence = ["text:access denied", "hard_block"]
        self.task._verification_evidence = AsyncMock(return_value=(evidence, "Access denied"))
        self.assertEqual(await self.poll(self.page), (evidence, "Access denied"))
        self.assertEqual(self.asyncio.sleep.await_count, 1)

    async def test_hard_block_during_manual_wait_closes_early(self):
        self.task._wait_for_verification_clear.side_effect = None
        self.task._wait_for_verification_clear.return_value = (["hard_block"], "Access denied")
        self.assertTrue(await self.skip(self.task, self.page, "Press & hold", "link", "proxy"))
        failure = self.task._failures[0]
        self.assertEqual(failure["block_type"], "hard_block")
        self.assertLess(failure["verification_wait_secs"], 20)
        self.assertEqual(failure["challenge_title"], "Access denied")
        self.page.close.assert_awaited_once()
        self.task.browser.hide_after_verification.assert_not_awaited()

    async def test_cancellation_propagates_without_recording_timeout(self):
        self.task._wait_for_verification_clear.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.skip(self.task, self.page, "Press & hold", "link", "proxy")
        self.assertEqual(self.task._failures, [])
        self.page.close.assert_not_awaited()

    async def test_cloudflare_gets_the_same_twenty_second_window(self):
        self.page.title = AsyncMock(return_value="Just a moment...")
        await self.check_blocked()
        self.assertEqual(self.task._failures[0]["captcha"], "cloudflare_turnstile")
        self.assertTrue(self.task._failures[0]["verification_window_restored"])

    async def test_countdown_starts_after_window_restore_attempt(self):
        events = []
        async def restore(page):
            events.append("restore")
            return True
        async def wait(page):
            events.append("countdown")
            raise asyncio.TimeoutError()
        self.task.browser.show_for_verification.side_effect = restore
        self.task._wait_for_verification_clear.side_effect = wait
        await self.check_blocked("Press & hold")
        self.assertEqual(events, ["restore", "countdown"])

    async def test_failed_window_restore_is_preserved_in_diagnostics(self):
        self.task.browser.show_for_verification.return_value = False
        await self.check_blocked("Press & hold")
        self.assertFalse(self.task._failures[0]["verification_window_restored"])

    async def test_grace_period_uses_configured_value(self):
        self.task.settings.verification_wait_sec = 35
        self.assertTrue(await self.skip(self.task, self.page, "Press & hold", "link", "proxy"))
        self.assertEqual(self.asyncio.wait_for.await_args.kwargs["timeout"], 35)
        self.assertEqual(self.task._failures[0]["verification_wait_secs"], 35)
        self.assertIn("35s", self.task._failures[0]["reason"])

    def test_no_solver_calls(self):
        tree = ast.parse(SOURCE.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                self.assertNotIn(name, {"solve_datadome", "inject_and_reload", "_solve_merchant_press_hold"})


if __name__ == "__main__":
    unittest.main()
