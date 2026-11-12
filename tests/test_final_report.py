"""Offline regression checks for visible per-type summaries and graceful shutdown."""
import ast
import asyncio
import datetime
import json
import logging
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import AsyncMock, Mock, patch
from config.pages_config import resolve_page_names


ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name, namespace):
    tree = ast.parse(path.read_text())
    fn = next(n for n in tree.body if getattr(n, "name", "") == name)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


class FinalReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.stats = []
        fake = ModuleType("tasks.affiliate_click_task")
        fake.ALL_SESSIONS_STATS = self.stats
        fake._captcha_lbl = lambda value: value
        self.module_patch = patch.dict(sys.modules, {"tasks.affiliate_click_task": fake})
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)
        self.generate = load_function(ROOT / "main.py", "_print_and_save_report", dict(
            logging=logging, datetime=datetime, os=os, REPORT_DIR=str(self.directory)))

    def add_session(self, page="gardenfr", confirmed=0, unconfirmed=0, failed=0, cancelled=False):
        self.stats.append({
            "session": len(self.stats) + 1, "page": page, "cancelled": cancelled,
            "redirections": [{"to": "https://merchant.example/", "completed": i < confirmed,
                               "read_secs": 5} for i in range(confirmed + unconfirmed)],
            "failures": [{"href": "https://affiliate.example/full?publisherSubId=557005",
                          "reason": "test failure", "proxy": "test-proxy"} for _ in range(failed)],
        })

    async def report(self, expected_pages=None):
        await self.generate(logging.getLogger("report-test"), expected_pages=expected_pages)
        files = list(self.directory.glob("*_report.txt"))
        self.assertEqual(len(files), 1)
        return files[0].read_text()

    def row(self, text, page):
        return next(line.split() for line in text.splitlines()
                    if re.match(r"^\s{4}" + re.escape(page) + r"\s+\d", line))

    async def test_single_page_summary_is_after_failure_details(self):
        self.add_session(confirmed=2, failed=1)
        text = await self.report()
        self.assertGreater(text.index("PER-PAGE BREAKDOWN"), text.index("FAILED LINK DETAILS"))
        self.assertIn("PER-PAGE BREAKDOWN", "\n".join(text.splitlines()[-6:]))
        self.assertEqual(self.row(text, "gardenfr"), ["gardenfr", "1", "3", "2", "0", "1", "0", "66.7%"])
        self.assertIn("CLICK SUCCESS RATE: 67%", text)
        self.assertIn("https://affiliate.example/full?publisherSubId=557005", text)

    async def test_identical_result_dicts_do_not_cross_count_between_pages(self):
        self.add_session("gardenfr", confirmed=2, failed=1)
        self.add_session("beauty", confirmed=1, failed=1)
        text = await self.report()
        self.assertEqual(self.row(text, "gardenfr")[1:6], ["1", "3", "2", "0", "1"])
        self.assertEqual(self.row(text, "beauty")[1:6], ["1", "2", "1", "0", "1"])

    async def test_interrupted_partial_results_do_not_invent_click_failure(self):
        self.add_session(confirmed=2, cancelled=True)
        text = await self.report()
        self.assertEqual(self.row(text, "gardenfr"), ["gardenfr", "1", "2", "2", "0", "0", "1", "100.0%"])

    async def test_unconfirmed_redirects_count_as_failed_clicks(self):
        self.add_session(confirmed=1, unconfirmed=1, failed=1)
        text = await self.report()
        self.assertEqual(self.row(text, "gardenfr")[1:6], ["1", "3", "1", "1", "2"])

    async def test_selected_pages_without_results_are_visible(self):
        text = await self.report(expected_pages=["gardenfr", "pharmicauk"])
        self.assertEqual(self.row(text, "pharmicauk"), ["pharmicauk", "0", "0", "0", "0", "0", "0", "—"])

    async def test_report_distinguishes_legacy_results_and_saves_validation_evidence(self):
        self.add_session(confirmed=2)
        self.stats[0]["redirections"][0].update(
            merchant_validated_after_dwell=True, http_status=200,
            merchant_validation={"title": "Products", "body_excerpt": "Product catalogue"},
        )
        text = await self.report()
        self.assertIn("With HTTP/content checks after dwell: 1", text)
        self.assertIn("Legacy confirmations without retained validation proof: 1", text)
        evidence = json.loads(next(self.directory.glob("*_evidence.json")).read_text())
        self.assertEqual(evidence["strict_confirmed"], 1)
        self.assertEqual(evidence["legacy_confirmed"], 1)
        self.assertEqual(evidence["sessions"][0]["redirections"][0]["merchant_validation"]["title"], "Products")


class MainShutdownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.args = SimpleNamespace(sessions=1, batch=None, duration=None,
                                    interval_min=None, interval_max=None, task=None,
                                    pages=["gardenfr"], loop=False, headless=None)
        self.settings = SimpleNamespace(logs_dir="unused", task_name="luggage",
                                        loop_interval_min=300, loop_interval_max=440)
        self.orchestrator = SimpleNamespace(run_multi_page=AsyncMock(), run=AsyncMock())
        self.save = AsyncMock()
        self.disk_guard = Mock(return_value=True)
        self.sleep = AsyncMock()
        self.run_config = SimpleNamespace(interval_min_sec=None, interval_max_sec=None,
                                          sessions_per_run=1, default_multi_page=True,
                                          default_pages=["all"])
        self.main = load_function(ROOT / "main.py", "main", dict(
            _parse_args=lambda: self.args, Settings=lambda: self.settings,
            _setup_logging=lambda _: None, _install_asyncio_exception_handler=lambda: None,
            logging=logging, Orchestrator=lambda _: self.orchestrator, time=time, random=random,
            RUN_CONFIG=self.run_config, resolve_page_names=resolve_page_names,
            PAGES=[SimpleNamespace(name=name, enabled=True)
                   for name in ("gardenfr", "beautyuk", "beautyge")],
            _disk_guard_ok=self.disk_guard, _print_and_save_report=self.save,
            asyncio=SimpleNamespace(CancelledError=asyncio.CancelledError, sleep=self.sleep)))

    async def test_normal_single_run_saves_once(self):
        await self.main()
        self.save.assert_awaited_once()
        self.assertEqual(self.save.await_args.kwargs["expected_pages"], ["gardenfr"])

    async def test_explicit_beauty_country_reaches_runner_and_report(self):
        for country in ("beautyuk", "beautyge"):
            with self.subTest(country=country):
                self.args.pages = [country]
                await self.main()
                self.assertEqual(self.orchestrator.run_multi_page.await_args.kwargs["page_names"], [country])
                self.assertEqual(self.save.await_args.kwargs["expected_pages"], [country])

    async def test_legacy_beauty_alias_expands_for_runner_and_report(self):
        self.args.pages = ["beauty,beautyuk", "beautyge"]
        await self.main()
        self.assertEqual(self.orchestrator.run_multi_page.await_args.kwargs["page_names"],
                         ["beautyuk", "beautyge"])
        self.assertEqual(self.save.await_args.kwargs["expected_pages"], ["beautyuk", "beautyge"])

    async def test_beauty_alias_in_defaults_selects_both(self):
        self.args.pages = None
        self.run_config.default_pages = ["beauty"]
        await self.main()
        self.assertEqual(self.orchestrator.run_multi_page.await_args.kwargs["page_names"],
                         ["beautyuk", "beautyge"])

    async def test_cancelled_single_run_saves_once(self):
        self.orchestrator.run_multi_page.side_effect = asyncio.CancelledError()
        await self.main()
        self.save.assert_awaited_once()

    async def test_cancelled_loop_saves_once(self):
        self.args.loop = True
        self.orchestrator.run_multi_page.side_effect = asyncio.CancelledError()
        await self.main()
        self.save.assert_awaited_once()

    async def test_cancellation_between_batches_saves_once(self):
        self.args.loop = True
        self.sleep.side_effect = asyncio.CancelledError()
        await self.main()
        self.save.assert_awaited_once()

    async def test_normal_loop_exit_saves_once(self):
        self.args.loop = True
        self.disk_guard.side_effect = [True, False]
        await self.main()
        self.orchestrator.run_multi_page.assert_awaited_once()
        self.save.assert_awaited_once()

    async def test_legacy_single_run_also_saves_once(self):
        self.args.pages = None
        self.args.task = "luggage"
        await self.main()
        self.orchestrator.run.assert_awaited_once()
        self.save.assert_awaited_once()

    async def test_batch_error_still_writes_report(self):
        self.orchestrator.run_multi_page.side_effect = RuntimeError("test batch failed")
        with self.assertRaises(RuntimeError):
            await self.main()
        self.save.assert_awaited_once()


class SessionCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_flushes_partial_stats_before_browser_cleanup(self):
        stats = []
        namespace = dict(logging=logging, logger=logging.getLogger("cancel-test"),
                         datetime=datetime, ALL_SESSIONS_STATS=stats, _captcha_lbl=lambda s: s)
        tree = ast.parse((ROOT / "tasks/affiliate_click_task.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AffiliateClickTask")
        for method in cls.body:
            if getattr(method, "name", "") in ("on_session_cancelled", "_log_session_summary"):
                exec(compile(ast.Module(body=[method], type_ignores=[]), "<task>", "exec"), namespace)
        task = SimpleNamespace(_summary_logged=False, _session_cancelled=False, _session_num=1,
                               _cfg=SimpleNamespace(name="gardenfr"), _pages_visited=[], _failures=[],
                               _redirections=[{"to": "https://www.agrieuro.fr/", "completed": True}],
                               run=AsyncMock(side_effect=asyncio.CancelledError()))
        for name in ("on_session_cancelled", "_log_session_summary"):
            setattr(task, name, namespace[name].__get__(task))

        async def stop():
            self.assertEqual(len(stats), 1)  # flushed before cleanup can yield
        browser = SimpleNamespace(start=AsyncMock(), new_page=AsyncMock(), stop=AsyncMock(side_effect=stop))
        in_use = set()
        ns = dict(asyncio=asyncio, time=time, random=random, Optional=Optional,
                  logger=logging.getLogger("cancel-test"), _PROFILE_LOCK=asyncio.Lock(),
                  _PROFILES_IN_USE=in_use, BrowserAutomation=lambda **_: browser,
                  SessionResult=SimpleNamespace)
        tree = ast.parse((ROOT / "src/session_manager.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SessionManager")
        method = next(n for n in cls.body if getattr(n, "name", "") == "run_session")
        exec(compile(ast.Module(body=[method], type_ignores=[]), "<session>", "exec"), ns)
        manager = SimpleNamespace(settings=SimpleNamespace(session_hard_timeout_sec=60),
                                  profiles=SimpleNamespace(list_all=lambda: [], create_new=lambda: "profile-test"),
                                  ip_manager=SimpleNamespace(get_proxy=AsyncMock(return_value=None)),
                                  task_cls=lambda **_: task)
        with self.assertRaises(asyncio.CancelledError):
            await ns["run_session"](manager, "gardenfr_01_test")
        self.assertTrue(stats[0]["cancelled"])
        self.assertEqual(stats[0]["failures"], [])
        self.assertEqual(len(stats[0]["redirections"]), 1)
        browser.stop.assert_awaited_once()
        self.assertEqual(in_use, set())
        task.on_session_cancelled()
        self.assertEqual(len(stats), 1)
