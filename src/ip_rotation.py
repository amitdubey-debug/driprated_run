"""
ip_rotation.py
--------------
Manages a pool of proxies with:
  - Multiple source modes: none, single, list-file, webshare
  - Async health checking via httpbin
  - Per-session stickiness (rotate only after N sessions or timeout)
  - Auto-failover to the next healthy proxy
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import urlparse

import aiohttp

logger = logging.getLogger(__name__)

_HEALTH_CHECK_URL = "https://httpbin.org/ip"
_HEALTH_TIMEOUT = 12  # seconds


@dataclass
class Proxy:
    url: str
    last_used: float = 0.0
    use_count: int = 0
    fail_count: int = 0
    healthy: bool = True

    # â”€â”€ Playwright-compatible accessors â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    @property
    def server(self) -> str:
        p = urlparse(self.url)
        return f"{p.scheme}://{p.hostname}:{p.port}"

    @property
    def username(self) -> Optional[str]:
        return urlparse(self.url).username or None

    @property
    def password(self) -> Optional[str]:
        return urlparse(self.url).password or None

    def as_playwright_proxy(self) -> Dict[str, str]:
        cfg: Dict[str, str] = {"server": self.server}
        if self.username:
            cfg["username"] = self.username
        if self.password:
            cfg["password"] = self.password
        return cfg

    def __repr__(self) -> str:
        p = urlparse(self.url)
        return f"Proxy({p.hostname}:{p.port}, healthy={self.healthy}, uses={self.use_count})"


class IPRotationManager:
    """
    Maintains a proxy pool and assigns one proxy per session window.
    Rotation happens when:
      â€¢ sessions_per_proxy is exhausted, OR
      â€¢ session_duration_max seconds have passed, OR
      â€¢ 3+ consecutive failures on the current proxy.
    """

    def __init__(self, settings) -> None:
        self.settings = settings
        self.proxies: List[Proxy] = []
        self._current: Optional[Proxy] = None
        self._session_start: float = 0.0
        self._lock = asyncio.Lock()

    # â”€â”€ Public API â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def initialize(self) -> None:
        """Load proxies from configured source and run initial health check."""
        mode = self.settings.proxy_mode

        if mode == "none":
            logger.info("Proxy mode=none â†’ using direct connection")
            return

        loaders = {
            "single": self._load_single,
            "list": self._load_from_file,
            "webshare": self._load_webshare,
        }
        loader = loaders.get(mode)
        if loader is None:
            logger.warning("Unknown proxy_mode=%s, falling back to none", mode)
            return

        await loader()

        if self.proxies:
            await self._health_check_all()
            healthy = sum(1 for p in self.proxies if p.healthy)
            logger.info("Proxy pool ready: %d/%d healthy", healthy, len(self.proxies))
        else:
            logger.warning("No proxies loaded â€” running without proxy")

    async def get_proxy(self) -> Optional[Dict[str, str]]:
        """Return the Playwright proxy dict for the current session window."""
        async with self._lock:
            if not self.proxies:
                return None

            if self._should_rotate():
                await self._rotate()

            if self._current:
                self._current.use_count += 1
                self._current.last_used = time.time()
                return self._current.as_playwright_proxy()
        return None

    async def mark_failed(self) -> None:
        """Report current proxy as failed; rotate if threshold exceeded."""
        async with self._lock:
            if not self.proxies:
                return

            if self._current:
                self._current.fail_count += 1
                logger.warning(
                    "Proxy %s failed (%d times)", self._current.server, self._current.fail_count
                )
                if self._current.fail_count >= 3:
                    self._current.healthy = False
                    logger.error("Proxy %s marked unhealthy", self._current.server)
            await self._rotate()

    # â”€â”€ Loaders â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _load_single(self) -> None:
        url = self.settings.single_proxy_url
        if url:
            if not url.startswith(("http", "socks")):
                url = f"http://{url}"
            self.proxies = [Proxy(url=url)]
            logger.info("Single proxy loaded: %s", urlparse(url).hostname)

    async def _load_from_file(self) -> None:
        try:
            with open(self.settings.proxy_list_file) as f:
                lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]
            for line in lines:
                if not line.startswith(("http", "socks")):
                    line = f"http://{line}"
                self.proxies.append(Proxy(url=line))
            logger.info("Loaded %d proxies from %s", len(self.proxies), self.settings.proxy_list_file)
        except FileNotFoundError:
            logger.warning("Proxy file not found: %s", self.settings.proxy_list_file)

    async def _load_webshare(self) -> None:
        # Try API key first (fetches individual IPs)
        if self.settings.webshare_api_key:
            await self._load_webshare_api()
            if self.proxies:
                return

        # Fall back to rotating endpoint (works on free tier with username/pass)
        if self.settings.webshare_username and self.settings.webshare_password:
            ep = self.settings.webshare_rotating_endpoint
            url = (
                f"http://{self.settings.webshare_username}:"
                f"{self.settings.webshare_password}@{ep}"
            )
            self.proxies = [Proxy(url=url)]
            logger.info("Webshare rotating endpoint configured: %s", ep)
        else:
            logger.warning("Webshare credentials not set â€” skipping proxy load")

    async def _load_webshare_api(self) -> None:
        headers = {"Authorization": f"Token {self.settings.webshare_api_key}"}
        url = "https://proxy.webshare.io/api/v2/proxy/list/?mode=direct&page=1&page_size=100"
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        for p in data.get("results", []):
                            proxy_url = (
                                f"http://{p['username']}:{p['password']}"
                                f"@{p['proxy_address']}:{p['port']}"
                            )
                            self.proxies.append(Proxy(url=proxy_url))
                        logger.info("Fetched %d proxies from Webshare API", len(self.proxies))
                    else:
                        logger.warning("Webshare API returned status %d", resp.status)
        except Exception as exc:
            logger.error("Webshare API error: %s", exc)

    # â”€â”€ Health checking â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _health_check_proxy(self, proxy: Proxy) -> bool:
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(
                    _HEALTH_CHECK_URL,
                    proxy=proxy.url,
                    timeout=aiohttp.ClientTimeout(total=_HEALTH_TIMEOUT),
                    ssl=False,
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        logger.debug("Proxy %s healthy â€” origin IP: %s", proxy.server, data.get("origin"))
                        return True
        except Exception as exc:
            logger.debug("Proxy %s unhealthy: %s", proxy.server, exc)
        return False

    async def _health_check_all(self) -> None:
        results = await asyncio.gather(
            *[self._health_check_proxy(p) for p in self.proxies],
            return_exceptions=True,
        )
        for proxy, result in zip(self.proxies, results):
            proxy.healthy = bool(result) and not isinstance(result, Exception)

    # â”€â”€ Rotation logic â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def _should_rotate(self) -> bool:
        if self._current is None:
            return True
        if not self._current.healthy:
            return True
        if self._current.use_count >= self.settings.sessions_per_proxy:
            return True
        elapsed = time.time() - self._session_start
        if elapsed > self.settings.session_duration_max:
            return True
        return False

    async def _rotate(self) -> None:
        if not self.proxies:
            self._current = None
            return

        candidates = [
            p for p in self.proxies
            if p.healthy and p is not self._current
        ]
        if not candidates:
            # Re-validate all and try again
            await self._health_check_all()
            candidates = [p for p in self.proxies if p.healthy]

        if not candidates:
            logger.error("No healthy proxies available")
            self._current = None
            return

        # Pick least-recently-used proxy for even distribution
        candidates.sort(key=lambda p: p.last_used)
        self._current = candidates[0]
        self._current.use_count = 0
        self._current.fail_count = 0
        self._session_start = time.time()
        logger.info("Rotated to proxy: %s", self._current.server)