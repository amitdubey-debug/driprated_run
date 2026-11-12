"""One-time warm-up and limited page browsing, entirely offline."""
import ast
import asyncio
import json
import logging
from pathlib import Path
import random
import tempfile
from types import SimpleNamespace
from typing import Dict, Optional
import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlparse

from src.proxy_warmup import ProxyWarmupRegistry


class ProxyWarmupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / "warmups"
        self.registry = ProxyWarmupRegistry(self.directory)
        self.proxy = {"server": "http://proxy.test:8080", "username": "private-user",
                      "password": "private-password"}

    async def test_marker_skips_later_sessions_and_restarted_registry(self):
        visit = AsyncMock(return_value=True)
        self.assertTrue(await self.registry.run_once(self.proxy, visit))
        self.assertFalse(await self.registry.run_once(self.proxy, visit))
        restarted = ProxyWarmupRegistry(self.directory)
        self.assertFalse(await restarted.run_once(self.proxy, visit))
        visit.assert_awaited_once()

    async def test_concurrent_registry_instances_claim_only_one_visit(self):
        visit = AsyncMock(return_value=True)
        another = ProxyWarmupRegistry(self.directory)
        results = await asyncio.gather(*(registry.run_once(self.proxy, visit)
                                        for registry in (self.registry, another, self.registry)))
        self.assertEqual(results.count(True), 1)
        visit.assert_awaited_once()

    async def test_different_proxies_each_get_one_visit(self):
        visit = AsyncMock(return_value=True)
        await self.registry.run_once(self.proxy, visit)
        await self.registry.run_once({"server": "http://other.test:8080"}, visit)
        self.assertEqual(visit.await_count, 2)

    async def test_failed_visit_is_optional_and_not_repeated(self):
        visit = AsyncMock(side_effect=TimeoutError("unreachable warm-up site"))
        self.assertTrue(await self.registry.run_once(self.proxy, visit))
        self.assertFalse(await self.registry.run_once(self.proxy, visit))
        visit.assert_awaited_once()
        marker = next(self.directory.glob("*.json"))
        self.assertEqual(json.loads(marker.read_text())["status"], "failed")

    async def test_marker_does_not_store_proxy_credentials_or_address(self):
        await self.registry.run_once(self.proxy, AsyncMock(return_value=True))
        marker = next(self.directory.glob("*.json"))
        content = marker.name + marker.read_text()
        for value in self.proxy.values():
            self.assertNotIn(value, content)

    async def test_cancellation_propagates_and_remains_recorded(self):
        visit = AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self.registry.run_once(self.proxy, visit)
        self.assertFalse(await self.registry.run_once(self.proxy, visit))
        self.assertEqual(json.loads(next(self.directory.glob("*.json")).read_text())["status"],
                         "cancelled")

    async def test_direct_connection_has_no_proxy_warmup(self):
        visit = AsyncMock()
        self.assertFalse(await self.registry.run_once(None, visit))
        visit.assert_not_awaited()
        self.assertFalse(self.directory.exists())


class BriefBrowsingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = ProxyWarmupRegistry(Path(self.tmp.name) / "warmups")
        source = Path(__file__).resolve().parents[1] / "tasks/affiliate_click_task.py"
        tree = ast.parse(source.read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name == "AffiliateClickTask")
        names = {"_warm_proxy_once", "_browse_briefly"}
        methods = [n for n in cls.body if getattr(n, "name", "") in names]
        self.sleep = AsyncMock()
        self.behavior = SimpleNamespace(random_mouse_wander=AsyncMock(), delay=AsyncMock())
        namespace = dict(globals(), Page=object, PWError=RuntimeError, PWTimeout=TimeoutError,
                         HB=self.behavior, _PROXY_WARMUPS=self.registry,
                         asyncio=SimpleNamespace(sleep=self.sleep), logger=logging.getLogger(__name__))
        exec(compile(ast.fix_missing_locations(ast.Module(body=methods, type_ignores=[])),
                     str(source), "exec"), namespace)
        task_class = type("BrowsingMethods", (), {n: namespace[n] for n in names})
        self.task = task_class()
        self.task._cfg = SimpleNamespace(name="test", warmup_sites=["https://warmup.test/"])
        self.page = SimpleNamespace(
            url="https://warmup.test/", evaluate=AsyncMock(),
            goto=AsyncMock(return_value=SimpleNamespace(status=200)),
            wait_for_load_state=AsyncMock(),
        )
        self.proxy = {"server": "http://proxy.test:8080"}

    async def test_browsing_is_two_moves_and_three_limited_scrolls(self):
        await self.task._browse_briefly(self.page, read_seconds=1.5)
        self.behavior.random_mouse_wander.assert_awaited_once_with(self.page, moves=2)
        self.assertEqual([call.args[1] for call in self.page.evaluate.await_args_list], [240, 240, -160])
        self.sleep.assert_awaited_once_with(1.5)

    async def test_one_short_warmup_per_proxy(self):
        await self.task._warm_proxy_once(self.page, self.proxy)
        await self.task._warm_proxy_once(self.page, self.proxy)
        self.page.goto.assert_awaited_once_with("https://warmup.test/", wait_until="commit", timeout=8_000)
        self.page.wait_for_load_state.assert_awaited_once_with("domcontentloaded", timeout=2_000)
        self.behavior.random_mouse_wander.assert_awaited_once_with(self.page, moves=2)
        self.sleep.assert_awaited_once_with(0.5)

    async def test_warmup_timeout_does_not_block_click_path_or_repeat(self):
        self.page.goto.side_effect = TimeoutError("warm-up timed out")
        await self.task._warm_proxy_once(self.page, self.proxy)
        await self.task._warm_proxy_once(self.page, self.proxy)
        self.page.goto.assert_awaited_once()
        self.behavior.random_mouse_wander.assert_not_awaited()

    async def test_rejected_warmup_page_is_not_browsed_or_repeated(self):
        self.page.goto.return_value.status = 403
        await self.task._warm_proxy_once(self.page, self.proxy)
        await self.task._warm_proxy_once(self.page, self.proxy)
        self.page.goto.assert_awaited_once()
        self.behavior.random_mouse_wander.assert_not_awaited()

    async def test_empty_site_list_does_not_claim_a_warmup(self):
        self.task._cfg.warmup_sites = []
        await self.task._warm_proxy_once(self.page, self.proxy)
        self.task._cfg.warmup_sites = ["https://warmup.test/"]
        await self.task._warm_proxy_once(self.page, self.proxy)
        self.page.goto.assert_awaited_once()
