"""Window state and manual-verification focus tests without launching a browser."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.browser_automation import BrowserAutomation


class WindowVisibilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = SimpleNamespace(headless=False, browser_type="chromium",
                                        background_browser_windows=True)
        self.browser = BrowserAutomation(self.settings, "test-profile", SimpleNamespace())
        self.state = "normal"

        async def send(method, params=None):
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42, "bounds": {"windowState": self.state}}
            if method == "Browser.setWindowBounds":
                self.assertEqual(params["windowId"], 42)
                self.state = params["bounds"]["windowState"]
            return {}

        self.cdp = SimpleNamespace(send=AsyncMock(side_effect=send), detach=AsyncMock())
        self.context = SimpleNamespace(new_cdp_session=AsyncMock(return_value=self.cdp),
                                       on=Mock(), pages=[])
        self.page = self.new_page()
        self.context.pages.append(self.page)

    def new_page(self):
        return SimpleNamespace(context=self.context, bring_to_front=AsyncMock(),
                               url="https://www.hartsofstur.com/category?private=secret")

    async def test_initial_and_popup_windows_are_minimized(self):
        await self.browser._configure_window_visibility(self.context)
        self.assertEqual(self.state, "minimized")
        event, handler = self.context.on.call_args.args
        self.assertEqual(event, "page")
        self.state = "normal"
        popup = self.new_page()
        await handler(popup)
        self.assertEqual(self.state, "minimized")
        self.cdp.detach.assert_awaited()

    async def test_verification_restores_window_and_clearance_minimizes_it(self):
        await self.browser.minimize_window(self.page)
        await self.browser.show_for_verification(self.page)
        self.assertEqual(self.state, "normal")
        self.page.bring_to_front.assert_awaited_once()
        await self.browser.minimize_window(self.new_page())
        self.assertEqual(self.state, "normal")  # automatic popup handling preserves manual focus
        await self.browser.hide_after_verification(self.page)
        self.assertEqual(self.state, "minimized")

    async def test_pending_minimize_cannot_hide_a_verification_window(self):
        async with self.browser._window_lock:
            minimizing = asyncio.create_task(self.browser.minimize_window(self.page))
            await asyncio.sleep(0)
            showing = asyncio.create_task(self.browser.show_for_verification(self.page))
            await asyncio.sleep(0)
        await asyncio.gather(minimizing, showing)
        self.assertEqual(self.state, "normal")
        states = [c.args[1]["bounds"]["windowState"] for c in self.cdp.send.await_args_list
                  if c.args[0] == "Browser.setWindowBounds"]
        self.assertEqual(states, ["normal"])

    async def test_headless_mode_does_not_use_window_protocol(self):
        self.settings.headless = True
        await self.browser._configure_window_visibility(self.context)
        await self.browser.minimize_window(self.page)
        self.context.on.assert_not_called()
        self.context.new_cdp_session.assert_not_awaited()

    async def test_disabled_option_preserves_regular_window_behavior(self):
        self.settings.background_browser_windows = False
        await self.browser._configure_window_visibility(self.context)
        await self.browser.show_for_verification(self.page)
        await self.browser.hide_after_verification(self.page)
        self.page.bring_to_front.assert_awaited_once()
        self.context.new_cdp_session.assert_not_awaited()

    async def test_protocol_failure_does_not_abort_navigation(self):
        self.context.new_cdp_session.side_effect = RuntimeError("window was closed")
        await self.browser.minimize_window(self.page)
        restored = await self.browser.show_for_verification(self.page)
        self.assertFalse(restored)
        self.assertEqual(self.page.bring_to_front.await_count, 2)
        self.assertTrue(self.browser._window_warning_logged)

    async def test_restore_retries_transient_window_error(self):
        self.state = "minimized"
        self.context.new_cdp_session.side_effect = [RuntimeError("temporarily unavailable"), self.cdp]
        self.assertTrue(await self.browser.show_for_verification(self.page))
        self.assertEqual(self.context.new_cdp_session.await_count, 2)
        self.assertEqual(self.state, "normal")

    async def test_focus_retries_before_reported_success(self):
        self.page.bring_to_front.side_effect = [RuntimeError("temporary focus failure"), None]
        self.assertTrue(await self.browser.show_for_verification(self.page))
        self.assertEqual(self.page.bring_to_front.await_count, 2)

    async def test_ignored_restore_does_not_report_success(self):
        async def ignored(method, params=None):
            return {"windowId": 42, "bounds": {"windowState": "minimized"}}
        self.cdp.send.side_effect = ignored
        self.assertFalse(await self.browser.show_for_verification(self.page))
        self.assertEqual(self.page.bring_to_front.await_count, 2)

    async def test_headless_verification_cannot_be_reported_visible(self):
        self.settings.headless = True
        self.assertFalse(await self.browser.show_for_verification(self.page))
        self.context.new_cdp_session.assert_not_awaited()
        self.page.bring_to_front.assert_not_awaited()

    async def test_cancelled_window_operation_propagates_and_detaches(self):
        self.cdp.send.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.browser.minimize_window(self.page)
        self.cdp.detach.assert_awaited_once()

    async def test_desktop_attention_targets_owned_profile_processes_only(self):
        self.context._personedrip_user_data_dir = "/tmp/personedrip-test/ctx-owned"
        status = {"desktop_focus_requested": True, "desktop_focus_confirmed": True,
                  "notification_requested": True}
        self.browser._run_ui_command = AsyncMock(side_effect=[
            (0, b"123\n456\n"), (0, json.dumps(status).encode()),
        ])
        with patch("src.browser_automation.sys.platform", "darwin"):
            self.assertEqual(await self.browser._request_manual_attention(self.page), status)
        commands = self.browser._run_ui_command.await_args_list
        self.assertIn("ctx", commands[0].args[2])
        script = commands[1].args[-1]
        self.assertIn("[123, 456]", script)
        self.assertIn("runningApplicationWithProcessIdentifier", script)
        self.assertIn("www.hartsofstur.com", script)
        self.assertNotIn("secret", script)

    async def test_unknown_process_can_request_notification_without_global_activation(self):
        self.context._personedrip_user_data_dir = "/tmp/personedrip-test/ctx-owned"
        status = {"desktop_focus_requested": False, "desktop_focus_confirmed": False,
                  "notification_requested": True}
        self.browser._run_ui_command = AsyncMock(side_effect=[
            (1, b""), (0, json.dumps(status).encode()),
        ])
        with patch("src.browser_automation.sys.platform", "darwin"):
            self.assertEqual(await self.browser._request_manual_attention(self.page), status)
        script = self.browser._run_ui_command.await_args_list[1].args[-1]
        self.assertIn("var pids = [];", script)

    async def test_no_desktop_helper_for_an_unowned_context(self):
        self.browser._run_ui_command = AsyncMock()
        with patch("src.browser_automation.sys.platform", "darwin"):
            status = await self.browser._request_manual_attention(self.page)
        self.assertFalse(any(status.values()))
        self.browser._run_ui_command.assert_not_awaited()

    async def test_desktop_helper_failure_does_not_claim_foreground(self):
        self.context._personedrip_user_data_dir = "/tmp/personedrip-test/ctx-owned"
        self.browser._run_ui_command = AsyncMock(side_effect=TimeoutError())
        with patch("src.browser_automation.sys.platform", "darwin"):
            status = await self.browser._request_manual_attention(self.page)
        self.assertFalse(any(status.values()))

    async def test_cancelled_desktop_attention_propagates(self):
        self.context._personedrip_user_data_dir = "/tmp/personedrip-test/ctx-owned"
        self.browser._run_ui_command = AsyncMock(side_effect=asyncio.CancelledError())
        with patch("src.browser_automation.sys.platform", "darwin"):
            with self.assertRaises(asyncio.CancelledError):
                await self.browser._request_manual_attention(self.page)
