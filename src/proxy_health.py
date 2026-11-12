"""Connectivity checks and temporary quarantine for the affiliate proxy pool."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


def origin_for_url(url):
    """Discard paths, queries and credentials when identifying a destination."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "[invalid origin]"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme.lower()}://{host.lower()}{port}" if host else ""


def is_proxy_failure(exc):
    """Only explicit proxy connection errors justify excluding every origin."""
    return any(code in str(exc).lower() for code in (
        "err_proxy_connection_failed", "err_socks_connection_failed",
        "err_no_supported_proxies",
    ))


def connection_error_detail(exc):
    """Keep the network error code without leaking URL credentials or queries."""
    message = str(exc).splitlines()[0] if str(exc) else "no detail"
    code = re.search(r"(?:net::)?ERR_[A-Z_0-9]+", message, re.I)
    if code:
        message = code.group(0)
    else:
        message = re.sub(r"https?://[^\s)]+", lambda m: origin_for_url(m.group(0)), message)
    return f"{type(exc).__name__}: {message[:240]}"


class ProxyPoolUnavailable(Exception):
    """No eligible configured proxy is available for this operation."""


class ProxyConnectionRetry(Exception):
    """A transport failure permits another attempt through a different proxy."""


def is_connection_failure(exc: Exception) -> bool:
    message = str(exc).lower()
    return isinstance(exc, TimeoutError) or any(marker in message for marker in (
        "err_timed_out", "err_connection_timed_out", "err_connection_closed",
        "err_connection_reset", "err_connection_refused", "err_network_changed",
        "err_network_io_suspended", "err_socket_not_connected",
        "err_tunnel_connection_failed", "err_proxy_connection_failed",
        "err_name_not_resolved",
    ))


class ProxyHealthPool:
    def __init__(self, proxies, cooldown_seconds=300, health_seconds=60,
                 clock=time.monotonic, sleep=asyncio.sleep):
        self.proxies = list({p["server"]: p for p in proxies}.values())
        self.cooldown_seconds = cooldown_seconds
        self.health_seconds = health_seconds
        self.clock = clock
        self.sleep = sleep
        self._cursor = 0
        self._blocked_until = {}
        self._checked_until = {}
        self._lock = asyncio.Lock()

    async def acquire(self, excluded=None, *, origins=(), wait_timeout=0):
        """Allow shared connections; wait only for eligible routes in cooldown.

        No configured proxies permits direct mode. An exhausted configured pool
        never does. Already-attempted routes remain excluded for this link.
        """
        if not self.proxies:
            return None
        excluded = excluded or set()
        if isinstance(origins, str):
            origins = (origins,)
        origins = tuple(dict.fromkeys(origin_for_url(url) for url in origins if url))
        deadline = self.clock() + max(0, wait_timeout)
        logged_wait = False
        while True:
            async with self._lock:
                ready_times = []
                now = self.clock()
                for _ in self.proxies:
                    proxy = self.proxies[self._cursor]
                    self._cursor = (self._cursor + 1) % len(self.proxies)
                    server = proxy["server"]
                    if server in excluded:
                        continue
                    ready_at = max(
                        [self._blocked_until.get((server, None), 0)]
                        + [self._blocked_until.get((server, origin), 0) for origin in origins]
                    )
                    # A delayed event loop must not start work after the wait budget.
                    if ready_at <= now and (not logged_wait or now <= deadline):
                        return proxy
                    ready_times.append(ready_at)
            if not ready_times:
                raise ProxyPoolUnavailable("No eligible residential proxy; all configured routes already attempted")
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise ProxyPoolUnavailable(
                    f"No eligible residential proxy after waiting up to {wait_timeout:g}s; "
                    "failed routes are cooling down"
                )
            if not logged_wait:
                logger.info("Proxy pool cooling down for %s; waiting up to %gs",
                            ", ".join(origins) or "all destinations", wait_timeout)
                logged_wait = True
            # Recheck periodically: another in-flight failure can extend cooldown.
            await self.sleep(min(5.0, remaining, max(0.01, min(ready_times) - self.clock())))

    async def mark_failed(self, proxy, origin=None):
        if proxy is None:
            return
        async with self._lock:
            server = proxy["server"]
            origin = origin_for_url(origin) if origin else None
            self._blocked_until[(server, origin)] = self.clock() + self.cooldown_seconds
            self._checked_until = {
                k: v for k, v in self._checked_until.items()
                if k[0] != server or (origin is not None and k[1] != origin)
            }

    async def needs_check(self, proxy, origin):
        origin = origin_for_url(origin)
        async with self._lock:
            return self._checked_until.get((proxy["server"], origin), 0) <= self.clock()

    async def mark_healthy(self, proxy, origin):
        origin = origin_for_url(origin)
        async with self._lock:
            # A concurrent failure must not be undone by an older successful probe.
            blocked_until = max(self._blocked_until.get((proxy["server"], None), 0),
                                self._blocked_until.get((proxy["server"], origin), 0))
            if blocked_until <= self.clock():
                self._checked_until[(proxy["server"], origin)] = self.clock() + self.health_seconds


async def check_proxy_connectivity(context, proxy, affiliate_url, pool):
    """Probe the affiliate origin without firing an affiliate link or running scripts."""
    parts = urlsplit(affiliate_url)
    origin = origin_for_url(affiliate_url)
    if proxy is None or not await pool.needs_check(proxy, origin):
        return
    response = None
    try:
        response = await context.request.get(origin + "/robots.txt", timeout=10_000)
        if response.status == 407 or response.status >= 500:
            raise ProxyConnectionRetry(f"Connectivity probe HTTP {response.status} for {parts.hostname}")
        # A 404 also proves transport connectivity. A 403 does not authorize
        # bypassing restrictions; the actual navigation must report its result.
        await pool.mark_healthy(proxy, origin)
    except Exception as exc:
        global_failure = (response is not None and response.status == 407) or is_proxy_failure(exc)
        await pool.mark_failed(proxy, None if global_failure else origin)
        if isinstance(exc, ProxyConnectionRetry):
            raise
        raise ProxyConnectionRetry(
            f"Connectivity probe failed for {parts.hostname}: {connection_error_detail(exc)}"
        ) from exc
    finally:
        if response is not None:
            try:
                await response.dispose()
            except Exception:
                pass
