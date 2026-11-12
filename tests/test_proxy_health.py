"""Proxy health checks without external requests or credentials."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.proxy_health import (
    ProxyConnectionRetry, ProxyHealthPool, ProxyPoolUnavailable, check_proxy_connectivity,
    connection_error_detail,
)


class ProxyHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100.0
        self.proxies = [{"server": f"http://proxy-{i}:8080"} for i in range(3)]
        self.pool = ProxyHealthPool(self.proxies, clock=lambda: self.now)
        self.response = SimpleNamespace(status=204, dispose=AsyncMock())
        self.context = SimpleNamespace(request=SimpleNamespace(
            get=AsyncMock(return_value=self.response)))
        self.url = "https://fr-go.kelkoogroup.net/permanentLinkGo?merchantUrl=example"

    async def test_round_robin_excludes_attempted_routes(self):
        excluded = set()
        for _ in range(3):
            proxy = await self.pool.acquire(excluded)
            self.assertNotIn(proxy["server"], excluded)
            excluded.add(proxy["server"])
        with self.assertRaises(ProxyPoolUnavailable):
            await self.pool.acquire(excluded)

    async def test_failed_routes_cool_down_then_become_eligible(self):
        for proxy in self.proxies:
            await self.pool.mark_failed(proxy)
        with self.assertRaises(ProxyPoolUnavailable):
            await self.pool.acquire()
        self.now += 300
        self.assertIn(await self.pool.acquire(), self.proxies)

    async def test_empty_pool_explicitly_allows_direct(self):
        self.assertIsNone(await ProxyHealthPool([]).acquire())

    async def test_probe_is_cached_per_proxy_and_origin(self):
        proxy = self.proxies[0]
        await check_proxy_connectivity(self.context, proxy, self.url, self.pool)
        await check_proxy_connectivity(self.context, proxy, self.url, self.pool)
        self.context.request.get.assert_awaited_once_with(
            "https://fr-go.kelkoogroup.net/robots.txt", timeout=10_000)
        self.response.dispose.assert_awaited_once()
        await check_proxy_connectivity(self.context, proxy,
                                       "https://uk-go.kelkoogroup.net/link", self.pool)
        self.assertEqual(self.context.request.get.await_count, 2)
        self.now += 60
        await check_proxy_connectivity(self.context, proxy, self.url, self.pool)
        self.assertEqual(self.context.request.get.await_count, 3)

    async def test_connectivity_failure_quarantines_route(self):
        self.context.request.get.side_effect = TimeoutError("connect timeout")
        with self.assertRaises(ProxyConnectionRetry):
            await check_proxy_connectivity(self.context, self.proxies[0], self.url, self.pool)
        self.assertNotEqual(await self.pool.acquire(origins=[self.url]), self.proxies[0])

    async def test_destination_failure_does_not_exclude_other_origins(self):
        proxy = self.proxies[0]
        await self.pool.mark_failed(proxy, self.url)
        excluded = {p["server"] for p in self.proxies[1:]}
        with self.assertRaises(ProxyPoolUnavailable):
            await self.pool.acquire(excluded, origins=[self.url])
        self.assertEqual(await self.pool.acquire(excluded, origins=["https://uk-go.kelkoogroup.net"]), proxy)

    async def test_multiple_connections_can_share_one_proxy(self):
        pool = ProxyHealthPool([self.proxies[0]])
        first, second = await asyncio.gather(pool.acquire(), pool.acquire())
        self.assertEqual(first, second)

    async def test_wait_recovers_when_cooldown_expires(self):
        waits = []
        async def sleep(seconds):
            waits.append(seconds)
            self.now += seconds
        self.pool.sleep = sleep
        for proxy in self.proxies:
            await self.pool.mark_failed(proxy, self.url)
        proxy = await self.pool.acquire(origins=[self.url], wait_timeout=330)
        self.assertIn(proxy, self.proxies)
        self.assertAlmostEqual(sum(waits), 300)

    async def test_wait_stops_at_deadline(self):
        waits = []
        async def sleep(seconds):
            waits.append(seconds)
            self.now += seconds
        self.pool.sleep = sleep
        for proxy in self.proxies:
            await self.pool.mark_failed(proxy)
        with self.assertRaisesRegex(ProxyPoolUnavailable, "waiting up to 12s"):
            await self.pool.acquire(origins=[self.url], wait_timeout=12)
        self.assertEqual(sum(waits), 12)

    async def test_excluded_routes_are_not_retried_after_waiting(self):
        self.pool.sleep = AsyncMock()
        with self.assertRaisesRegex(ProxyPoolUnavailable, "already attempted"):
            await self.pool.acquire({p["server"] for p in self.proxies}, wait_timeout=330)
        self.pool.sleep.assert_not_awaited()

    async def test_delayed_wakeup_does_not_allocate_after_deadline(self):
        self.pool.cooldown_seconds = 60
        async def delayed_sleep(seconds):
            self.now += seconds + 60
        self.pool.sleep = delayed_sleep
        for proxy in self.proxies:
            await self.pool.mark_failed(proxy)
        with self.assertRaisesRegex(ProxyPoolUnavailable, "waiting up to 12s"):
            await self.pool.acquire(wait_timeout=12)

    async def test_wait_cancellation_propagates(self):
        entered = asyncio.Event()
        async def sleep(seconds):
            entered.set()
            await asyncio.Event().wait()
        self.pool.sleep = sleep
        for proxy in self.proxies:
            await self.pool.mark_failed(proxy)
        waiting = asyncio.create_task(self.pool.acquire(wait_timeout=330))
        await entered.wait()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting

    async def test_required_source_origin_does_not_affect_direct_links(self):
        pool = ProxyHealthPool([self.proxies[0]])
        await pool.mark_failed(self.proxies[0], "https://driprated.com/beauty")
        with self.assertRaises(ProxyPoolUnavailable):
            await pool.acquire(origins=[self.url, "https://driprated.com/kitchen"])
        self.assertEqual(await pool.acquire(origins=[self.url]), self.proxies[0])

    async def test_origin_failure_only_invalidates_that_probe_cache(self):
        proxy = self.proxies[0]
        fr, uk = "https://fr-go.kelkoogroup.net", "https://uk-go.kelkoogroup.net"
        await self.pool.mark_healthy(proxy, fr)
        await self.pool.mark_healthy(proxy, uk)
        await self.pool.mark_failed(proxy, fr)
        await self.pool.mark_healthy(proxy, fr)  # stale concurrent result
        self.assertTrue(await self.pool.needs_check(proxy, fr))
        self.assertFalse(await self.pool.needs_check(proxy, uk))

    async def test_proxy_authentication_failure_affects_every_origin(self):
        pool = ProxyHealthPool([self.proxies[0]])
        self.response.status = 407
        with self.assertRaises(ProxyConnectionRetry):
            await check_proxy_connectivity(self.context, self.proxies[0], self.url, pool)
        with self.assertRaises(ProxyPoolUnavailable):
            await pool.acquire(origins=["https://unrelated.example"])

    def test_network_diagnostic_keeps_error_code_and_removes_credentials(self):
        detail = connection_error_detail(RuntimeError(
            "Page.goto: net::ERR_TIMED_OUT at https://user:secret@example.com/?token=secret"))
        self.assertIn("net::ERR_TIMED_OUT", detail)
        self.assertNotIn("secret", detail)
        detail = connection_error_detail(TimeoutError(
            "timeout requesting https://user:secret@example.com/path?token=secret"))
        self.assertIn("https://example.com", detail)
        self.assertNotIn("secret", detail)

    async def test_bad_gateway_probe_is_disposed_and_rejected(self):
        self.response.status = 502
        with self.assertRaises(ProxyConnectionRetry):
            await check_proxy_connectivity(self.context, self.proxies[0], self.url, self.pool)
        self.response.dispose.assert_awaited_once()

    async def test_404_proves_connectivity(self):
        self.response.status = 404
        await check_proxy_connectivity(self.context, self.proxies[0], self.url, self.pool)
        self.assertFalse(await self.pool.needs_check(self.proxies[0], "https://fr-go.kelkoogroup.net"))

    async def test_403_does_not_trigger_ip_failover(self):
        self.response.status = 403
        await check_proxy_connectivity(self.context, self.proxies[0], self.url, self.pool)
        self.assertEqual(await self.pool.acquire(), self.proxies[0])

    async def test_failed_route_invalidates_probe_cache(self):
        proxy = self.proxies[0]
        await check_proxy_connectivity(self.context, proxy, self.url, self.pool)
        await self.pool.mark_failed(proxy)
        self.assertTrue(await self.pool.needs_check(proxy, "https://fr-go.kelkoogroup.net"))
        await self.pool.mark_healthy(proxy, "https://fr-go.kelkoogroup.net")
        self.assertTrue(await self.pool.needs_check(proxy, "https://fr-go.kelkoogroup.net"))

    async def test_probe_cancellation_propagates(self):
        self.context.request.get.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await check_proxy_connectivity(self.context, self.proxies[0], self.url, self.pool)
        self.assertEqual(await self.pool.acquire(), self.proxies[0])
