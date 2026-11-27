"""
affiliate_click_task.py
-----------------------
Generic Kelkoo affiliate link clicker â€” works for any page in pages_config.PAGES.
Parameterised by PageConfig: handles luggage, kitchen, garden (and future pages)
with a shared click path, connection failover, and merchant-page verification.

Module-level state
------------------
  ALL_SESSIONS_STATS  â€” accumulated across all task instances in the process.
                        Read by main.py to build the final report.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import random
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlencode, unquote, urlparse, urlsplit, urlunsplit

from playwright.async_api import ElementHandle, Page, Error as PWError, TimeoutError as PWTimeout

from config.pages_config import PageConfig
from src.browser_automation import BrowserAutomation
from src.human_behavior import HumanBehavior as HB
from src.proxy_health import (
    ProxyConnectionRetry, ProxyHealthPool, check_proxy_connectivity, is_connection_failure,
    connection_error_detail, is_proxy_failure, origin_for_url,
)
from src.proxy_warmup import ProxyWarmupRegistry
from tasks.base_task import BaseTask

logger = logging.getLogger(__name__)

# â”€â”€ Residential proxy pool (shared across all task instances) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _load_residential_proxies() -> List[Dict]:
    p = Path(__file__).parent.parent / "residential_proxies.txt"
    proxies: List[Dict] = []
    if p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parsed = urlparse(line)
            proxy: Dict = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
            if parsed.username:
                proxy["username"] = parsed.username
            if parsed.password:
                proxy["password"] = parsed.password
            proxies.append(proxy)
    if proxies:
        logger.info("Loaded %d residential proxies", len(proxies))
    else:
        logger.warning("No residential proxies found â€” all clicks will use direct IP")
    return proxies


_RESIDENTIAL_POOL = _load_residential_proxies()
_RESIDENTIAL_HEALTH = ProxyHealthPool(_RESIDENTIAL_POOL)
_PROXY_WARMUPS = ProxyWarmupRegistry(Path(__file__).resolve().parents[1] / "data/proxy_warmups")


async def _next_residential_proxy(excluded=None, *, origins=(), wait_timeout=330) -> Optional[Dict]:
    """Pick a different route, skipping recently failed configured proxies."""
    return await _RESIDENTIAL_HEALTH.acquire(excluded, origins=origins, wait_timeout=wait_timeout)



class CaptchaProxyRetry(Exception):
    """Legacy signal for a terminal merchant verification failure."""
# â”€â”€ Captcha status label â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _captcha_lbl(status: str) -> str:
    return {
        "none":    "â€”",
        "seen":    "seen",
        "calling": "callingâ€¦",
        "solved":  "âœ… solved",
        "failed":  "âŒ failed",
        "no_url":  "âŒ no_url",
        "no_key":  "âŒ no_key",
        "popup_timeout": "âŒ no_popup",
        "press_hold": "âš ï¸ press&hold",
        "press_hold_solved": "âœ… press&hold",
        "cloudflare_turnstile": "âŒ cloudflare",
    }.get(status, status)


# â”€â”€ Module-level stats accumulator â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
ALL_SESSIONS_STATS: List[Dict] = []
_session_counter = 0
_counter_lock = asyncio.Lock()

# â”€â”€ Constants â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
_POPUP_READ_MIN = 5
_POPUP_READ_MAX = 8

_REFERRERS = [
    "https://www.google.com/search?q=best+luggage+2026",
    "https://www.google.co.uk/search?q=best+suitcase+uk",
    "https://www.google.com/search?q=kitchen+equipment+reviews",
    "https://www.google.co.uk/search?q=best+cookware+sets+uk",
    "https://www.google.fr/search?q=avis+tondeuse+robot+jardin",
    "https://www.google.fr/search?q=meilleure+tondeuse+autoportee",
    "https://www.bing.com/search?q=best+deals+uk",
    "https://driprated.com/",
    "",
]


# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•
#  Task class
# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•

class AffiliateClickTask(BaseTask):
    """
    Generic affiliate link clicker parameterised by PageConfig.
    Instantiated by the orchestrator via a lambda factory so the task_cls
    interface (page, browser, settings) remains unchanged.
    """

    def __init__(
        self,
        page: Page,
        browser: BrowserAutomation,
        settings,
        page_config: PageConfig,
    ) -> None:
        super().__init__(page, browser, settings)
        self._cfg = page_config
        self._redirections: List[Dict] = []
        self._failures: List[Dict] = []
        self._pages_visited: List[str] = []
        self._session_num = 0   # assigned in run()
        self._summary_logged = False
        self._session_cancelled = False

    # â”€â”€ Entry point â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def run(self) -> None:
        global _session_counter
        async with _counter_lock:
            _session_counter += 1
            self._session_num = _session_counter

        if self._cfg.synthetic_only:
            logger.info(
                "[%s] Synthetic-only mode â€” using %d configured merchant links",
                self._cfg.name,
                len(self._cfg.synthetic_merchant_urls),
            )
            links = await self._collect_affiliate_links()
            # The primary persistent browser otherwise remains visible as one
            # or more about:blank tabs throughout the synthetic direct run.
            await self.browser.close_primary_context()
        else:
            await self._navigate_to_page()
            links = await self._collect_affiliate_links()
        await self._click_links(links)
        await self._end_session()

    def get_session_metrics(self) -> Dict[str, int]:
        confirmed = sum(1 for r in self._redirections if r.get("completed"))
        unconfirmed = sum(1 for r in self._redirections if not r.get("completed"))
        failed = len(self._failures)
        attempted = len(self._redirections) + failed
        captcha_seen = sum(1 for r in self._redirections if r.get("captcha", "none") != "none") + \
                       sum(1 for f in self._failures if f.get("captcha", "none") != "none")
        captcha_solved = sum(1 for r in self._redirections if r.get("captcha") == "solved") + \
                         sum(1 for f in self._failures if f.get("captcha") == "solved")
        return {
            "attempted_clicks": attempted,
            "confirmed_clicks": confirmed,
            "unconfirmed_clicks": unconfirmed,
            "failed_clicks": unconfirmed + failed,
            "captcha_seen": captcha_seen,
            "captcha_solved": captcha_solved,
        }

    def on_session_error(self, reason: str, proxy_label: str = "direct") -> None:
        """Flush partial session stats when the session aborts (e.g. timeout/cancel)."""
        if self._summary_logged:
            return
        self._failures.append({
            "page": self._cfg.name,
            "href": "â€”",
            "proxy": proxy_label or "direct",
            "reason": f"session_abort: {reason}"[:220],
            "captcha": "none",
        })
        self._log_session_summary()

    def on_session_cancelled(self, proxy_label: str = "direct") -> None:
        """Preserve completed work without inventing a failed click on shutdown."""
        if self._summary_logged:
            return
        self._session_cancelled = True
        self._log_session_summary()

    # â”€â”€ Phase 1: Navigate â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _navigate_to_page(self) -> None:
        referrer = random.choice(_REFERRERS)
        logger.info("[%s] Navigate â†’ %s | referrer=%s",
                    self._cfg.name, self._cfg.url, referrer or "direct")
        if referrer:
            await self.page.set_extra_http_headers({"Referer": referrer})

        await self._navigate_source_page(self.page)
        await self._browse_briefly(self.page, read_seconds=1.5)
        self._pages_visited.append(self.page.url)
        await self.browser.screenshot(self.page, f"{self._cfg.name}_01_arrived")

    async def _browse_briefly(self, page: Page, read_seconds: float = 1.5) -> None:
        """Two mouse movements and three bounded scrolls before a reading pause."""
        try:
            await HB.random_mouse_wander(page, moves=2)
            for distance in (240, 240, -160):
                await page.evaluate(
                    "distance => window.scrollBy({top: distance, behavior: 'smooth'})", distance,
                )
                await HB.delay(0.3, 0.6)
        except PWError as exc:
            logger.debug("[%s] Brief page interaction skipped: %s", self._cfg.name, type(exc).__name__)
        await asyncio.sleep(read_seconds)

    async def _warm_proxy_once(self, page: Page, proxy: Optional[Dict]) -> None:
        sites = getattr(self._cfg, "warmup_sites", [])
        if proxy is None or not sites:
            return

        async def visit():
            url = random.choice(sites)
            logger.info("[%s] One-time proxy warm-up: %s", self._cfg.name, urlparse(url).netloc)
            response = await page.goto(url, wait_until="commit", timeout=8_000)
            if (response is not None and response.status >= 400) or "captcha-delivery.com" in page.url:
                return False
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=2_000)
            except PWTimeout:
                pass
            await self._browse_briefly(page, read_seconds=0.5)
            return True

        await _PROXY_WARMUPS.run_once(proxy, visit)

    async def _navigate_source_page(self, page: Page) -> None:
        """Load the source page with bounded retries before any affiliate click."""
        max_attempts = 3
        transient_errors = (
            "err_timed_out",
            "err_connection_timed_out",
            "err_connection_closed",
            "err_connection_reset",
            "err_connection_refused",
            "err_network_changed",
            "err_network_io_suspended",
            "err_socket_not_connected",
            "err_tunnel_connection_failed",
            "err_name_not_resolved",
            "err_aborted",
            "interrupted by another navigation",
        )
        for attempt in range(1, max_attempts + 1):
            try:
                response = await page.goto(
                    self._cfg.url, wait_until="commit", timeout=35_000,
                )
            except PWError as exc:
                retryable = isinstance(exc, PWTimeout) or any(
                    marker in str(exc).lower() for marker in transient_errors
                )
                if not retryable or attempt == max_attempts:
                    raise
                reason = str(exc).splitlines()[0]
            else:
                status = response.status if response is not None else None
                if status is None or status < 400:
                    break
                reason = f"HTTP {status}"
                if status not in (408, 502, 503, 504) or attempt == max_attempts:
                    raise RuntimeError(
                        f"Source navigation failed for {self._cfg.url}: {reason}"
                    )
            logger.warning(
                "[%s] Source navigation attempt %d/%d failed for %s: %s; retrying",
                self._cfg.name, attempt, max_attempts, self._cfg.url, reason,
            )
            backoff = 2 ** (attempt - 1)
            await HB.delay(float(backoff), float(backoff * 2))

        # A slow DOM event after a committed response does not justify another
        # request. In particular, do not replay an affiliate destination here.
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15_000)
        except PWTimeout:
            logger.warning(
                "[%s] DOMContentLoaded was slow; continuing after navigation committed",
                self._cfg.name,
            )

    # â”€â”€ Phase 2: Browse â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


    # â”€â”€ Phase 3: Collect links â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _collect_affiliate_links(self) -> List[Tuple[str, Optional[ElementHandle]]]:
        found: Dict[str, ElementHandle] = {}
        for sel in self._cfg.selectors:
            try:
                for el in await self.page.query_selector_all(sel):
                    try:
                        href = await el.get_attribute("href") or ""
                        if href and href not in found:
                            found[href] = el
                    except Exception:
                        continue
            except Exception:
                continue

        # Keep only links for this page's configured Kelkoo redirect domain.
        # This avoids, for example, gardenfr accidentally clicking it-go links.
        expected_kelkoo = (self._cfg.kelkoo_domain or "").lower()
        extra_seeds = getattr(self._cfg, "additional_seed_affiliate_urls", [])
        expected_domains = {expected_kelkoo} | {
            urlsplit(seed).hostname for seed in extra_seeds
        }
        if expected_kelkoo:
            affiliate = {
                h: el
                for h, el in found.items()
                if urlsplit(h).hostname in expected_domains
            }
        else:
            affiliate = {h: el for h, el in found.items() if "kelkoogroup.net" in h.lower()}

        if self._cfg.name in ("beautyuk", "beautyge"):
            # Reject links whose merchant belongs to the other country, then
            # let the configured country fallback handle an empty result.
            affiliate = {h: el for h, el in affiliate.items()
                         if self._canonicalize_affiliate_url(h) is not None}

        # Garden FR fallback: if page only exposes IT kelkoo links, synthesize
        # FR links from those so we can still validate/use FR merchant paths.
        if not affiliate and self._cfg.name == "gardenfr":
            synthesized: Dict[str, Optional[ElementHandle]] = {}
            for src_href in found.keys():
                fr_href = self._rewrite_it_kelkoo_to_fr(src_href)
                if fr_href and fr_href not in synthesized:
                    synthesized[fr_href] = None
            if synthesized:
                affiliate = synthesized
                logger.warning(
                    "[%s] FR fallback: synthesized %d fr-go links from it-go source links",
                    self._cfg.name,
                    len(affiliate),
                )

        # Multi-country pages retain their published product links. Add only a
        # missing country's configured homepage seed, without rewriting products
        # from another country's catalogue.
        if extra_seeds:
            for seed in [self._cfg.seed_affiliate_url, *extra_seeds]:
                if seed and not any(
                    urlsplit(h).hostname == urlsplit(seed).hostname for h in affiliate
                ):
                    affiliate[seed] = None
                    logger.info(
                        "[%s] No published links for %s; using configured country fallback",
                        self._cfg.name, urlsplit(seed).hostname,
                    )

        # Generic synthesized fallback: if the page has no usable links, build
        # affiliate links from configured merchant URLs using the seed affiliate URL.
        if not affiliate and self._cfg.seed_affiliate_url and self._cfg.synthetic_merchant_urls:
            synthesized: Dict[str, Optional[ElementHandle]] = {}
            for merchant_url in self._cfg.synthetic_merchant_urls:
                aff_url = self._build_affiliate_from_seed(self._cfg.seed_affiliate_url, merchant_url)
                if aff_url and aff_url not in synthesized:
                    synthesized[aff_url] = None
            if synthesized:
                affiliate = synthesized
                logger.warning(
                    "[%s] Synth fallback: built %d links from configured merchant URLs",
                    self._cfg.name,
                    len(affiliate),
                )

        # Apply the configured attribution values to both links found in the
        # page and links synthesized from fallbacks. Preserve merchantUrl and
        # any page-specific parameters, but use this page's country/host.
        canonical: Dict[str, Optional[ElementHandle]] = {}
        for href, element in affiliate.items():
            normalized = self._canonicalize_affiliate_url(href)
            if normalized:
                canonical[normalized] = element
        affiliate = canonical

        logger.info(
            "[%s] Found %d kelkoo links (domain=%s)",
            self._cfg.name,
            len(affiliate),
            ",".join(sorted(d for d in expected_domains if d)) or "any",
        )
        return list(affiliate.items())

    def _canonicalize_affiliate_url(self, href: str) -> Optional[str]:
        """Apply canonical Kelkoo attribution while preserving the merchant target."""
        try:
            src = urlsplit(href.strip())
            if not src.netloc or "kelkoogroup.net" not in src.netloc.lower():
                return None
            country_specific_beauty = self._cfg.name in ("beautyuk", "beautyge")
            if country_specific_beauty and src.hostname != self._cfg.kelkoo_domain:
                return None

            query = parse_qs(src.query, keep_blank_values=True)

            # Choose the matching country's seed so German links keep their
            # country, redirect host, and merchant destination.
            seed_url = self._cfg.seed_affiliate_url
            for candidate in getattr(self._cfg, "additional_seed_affiliate_urls", []):
                if urlsplit(candidate).hostname == src.hostname:
                    seed_url = candidate
                    break
            if seed_url:
                seed = urlsplit(seed_url)
                seed_query = parse_qs(seed.query, keep_blank_values=True)
                src = src._replace(
                    scheme=seed.scheme or src.scheme,
                    netloc=seed.netloc or src.netloc,
                    path=seed.path or src.path,
                )
                if seed_query.get("country"):
                    query["country"] = seed_query["country"]
                if not query.get("merchantUrl") and seed_query.get("merchantUrl"):
                    query["merchantUrl"] = seed_query["merchantUrl"]

            if country_specific_beauty:
                merchant_host = urlsplit(query.get("merchantUrl", [""])[0]).hostname or ""
                domain = self._cfg.confirm_domain
                if merchant_host != domain and not merchant_host.endswith("." + domain):
                    return None

            query["id"] = [self._cfg.affiliate_id or self.settings.affiliate_id]
            query["originReferer"] = [
                self._cfg.affiliate_origin_referer or self.settings.affiliate_origin_referer
            ]
            traffic_type = self._cfg.affiliate_traffic_type
            if traffic_type is None:
                traffic_type = self.settings.affiliate_traffic_type
            if traffic_type:
                query["publisherTrafficType"] = [traffic_type]
            else:
                query.pop("publisherTrafficType", None)
            # One publisher sub-ID for every page, including published links
            # and provided seeds that contain a different historical value.
            query["publisherSubId"] = [self.settings.affiliate_sub_id]
            return urlunsplit(src._replace(query=urlencode(query, doseq=True, quote_via=quote)))
        except Exception as exc:
            logger.warning("[%s] Could not normalize affiliate URL: %s", self._cfg.name, exc)
            return None

    def _expected_merchant_domain(self, href: str) -> str:
        """Confirm against the configured country of the requested merchant."""
        merchant = parse_qs(urlsplit(href).query).get("merchantUrl", [""])[0]
        host = urlsplit(merchant).hostname or ""
        for domain in [self._cfg.confirm_domain, *getattr(self._cfg, "additional_confirm_domains", [])]:
            if host == domain or host.endswith("." + domain):
                return domain
        return self._cfg.confirm_domain

    @staticmethod
    def _rewrite_it_kelkoo_to_fr(href: str) -> Optional[str]:
        """Build an fr-go kelkoo URL from an it-go URL, rewriting country and merchant host."""
        try:
            src = href.strip()
            if not src:
                return None
            parts = urlsplit(src)
            if "it-go.kelkoogroup.net" not in parts.netloc.lower():
                return None

            query = parse_qs(parts.query, keep_blank_values=True)
            query["country"] = ["fr"]

            merchant_vals = query.get("merchantUrl")
            if merchant_vals:
                merchant_raw = merchant_vals[0]
                merchant_decoded = unquote(merchant_raw)
                merchant_parts = urlsplit(merchant_decoded)
                if merchant_parts.netloc:
                    merchant_parts = merchant_parts._replace(netloc="www.agrieuro.fr")
                    merchant_decoded = urlunsplit(merchant_parts)
                query["merchantUrl"] = [merchant_decoded]

            new_query = urlencode(query, doseq=True, quote_via=quote)
            fr_parts = parts._replace(netloc="fr-go.kelkoogroup.net", query=new_query)
            return urlunsplit(fr_parts)
        except Exception:
            return None

    @staticmethod
    def _build_affiliate_from_seed(seed_affiliate_url: str, merchant_url: str) -> Optional[str]:
        """Create a new affiliate URL by injecting merchant_url into seed_affiliate_url query."""
        try:
            seed = seed_affiliate_url.strip()
            merchant = merchant_url.strip()
            if not seed or not merchant:
                return None

            parts = urlsplit(seed)
            query = parse_qs(parts.query, keep_blank_values=True)
            query["merchantUrl"] = [merchant]
            new_query = urlencode(query, doseq=True, quote_via=quote)
            return urlunsplit(parts._replace(query=new_query))
        except Exception:
            return None

    # â”€â”€ Phase 4: Click â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _click_links(self, links: List[Tuple[str, Optional[ElementHandle]]]) -> None:
        if not links:
            logger.warning("[%s] No kelkoo links found â€” skipping", self._cfg.name)
            await HB.delay(5.0, 10.0)
            return

        click_all = bool(getattr(self._cfg, "click_all_links", False))
        if click_all:
            chosen = list(links)
            random.shuffle(chosen)
            n = len(chosen)
            logger.info("[%s] click_all_links enabled â€” clicking all %d links", self._cfg.name, n)
        else:
            # Clamp both ends to the available link count. Previously a page
            # with one link and CLICKS_PER_SESSION_MIN=2 raised randint(2, 1).
            upper = min(max(1, self.settings.luggage_clicks_max), len(links))
            lower = min(max(1, self.settings.luggage_clicks_min), upper)
            n = random.randint(lower, upper)
            chosen = random.sample(links, n)
            if getattr(self._cfg, "additional_seed_affiliate_urls", []):
                # Ensure both configured countries run even when random link
                # sampling would otherwise choose only the larger catalogue.
                groups: Dict[str, List] = {}
                for link in links:
                    groups.setdefault(urlsplit(link[0]).hostname, []).append(link)
                chosen = [random.choice(group) for group in groups.values()]
                remaining = [link for link in links if link not in chosen]
                chosen += random.sample(remaining, max(0, n - len(chosen)))
                random.shuffle(chosen)
                n = len(chosen)
        logger.info("[%s] Clicking %d/%d links", self._cfg.name, n, len(links))
        max_proxy_retries = min(
            3,
            len(_RESIDENTIAL_POOL) or 1,
        )

        for idx, (href, element) in enumerate(chosen, 1):
            logger.info(
                "[%s] Click %d/%d → %s",
                self._cfg.name,
                idx,
                n,
                urlparse(href).netloc or href[:50],
            )

            excluded_proxies = set()
            for proxy_attempt in range(1, max_proxy_retries + 1):
                try:
                    await self._click_one_affiliate(element, href, excluded_proxies)
                    break
                except ProxyConnectionRetry as exc:
                    logger.warning(
                        "[%s] Connection failed on proxy attempt %d/%d: %s",
                        self._cfg.name, proxy_attempt, max_proxy_retries, exc,
                    )
                    if proxy_attempt == max_proxy_retries:
                        self._failures.append({
                            "page": self._cfg.name, "href": href, "proxy": "multiple",
                            "reason": f"connection failed after {proxy_attempt} proxy attempts: {exc}",
                            "captcha": "none",
                        })
                        break
                    await HB.delay(0.5, 1.0)
                    continue
                except CaptchaProxyRetry as exc:
                    self._failures.append({
                        "page": self._cfg.name, "href": href, "proxy": "blocked",
                        "reason": str(exc), "captcha": "blocked",
                    })
                    break

            if idx < n:
                await HB.delay(1.0, 2.0)

    async def _navigate_affiliate(self, page: Page, href: str) -> None:
        """Give one route 60 seconds; transport failures retry on a new route."""
        response = await page.goto(href, wait_until="commit", timeout=60_000)
        if response is not None and response.status >= 400:
            try:
                body = await page.inner_text("body", timeout=1_000)
                evidence, _ = await self._verification_evidence(page, body)
            except Exception:
                evidence = []
            if not evidence:
                raise RuntimeError(f"Affiliate navigation HTTP {response.status} for {urlsplit(href).hostname}")
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=4_000)
        except PWTimeout:
            pass

    async def _click_one_affiliate(
        self, element: Optional[ElementHandle], href: str,
        excluded_proxies: Optional[set[str]] = None,
    ) -> None:
        proxy_label = "direct"
        res_proxy = None
        stage = "select_proxy"
        try:
            required_origins = [href]
            if element is not None:
                required_origins.append(self._cfg.url)
            res_proxy = await _next_residential_proxy(
                excluded_proxies, origins=required_origins,
                wait_timeout=getattr(self.settings, "proxy_wait_timeout_sec", 330),
            )
            if res_proxy and excluded_proxies is not None:
                excluded_proxies.add(res_proxy["server"])
            stage = "browser_launch"
            proxy_label = (
                res_proxy["server"].replace("http://", "").replace("https://", "")
                if res_proxy else "direct"
            )
            if res_proxy:
                logger.info("[%s] Proxy: %s", self._cfg.name, proxy_label)
            else:
                logger.warning("[%s] No residential proxies â€” using direct IP", self._cfg.name)

            direct_ctx = await self.browser.open_direct_context(proxy=res_proxy)
            document_responses = {}

            def record_document_response(response):
                try:
                    request = response.request
                    frame = request.frame
                    response_page = frame.page
                    if request.is_navigation_request() and frame == response_page.main_frame:
                        document_responses[id(response_page)] = {
                            "url": response.url, "status": response.status,
                        }
                except Exception:
                    # Frames/subresources without an owning document are not proof
                    # of the merchant page's HTTP outcome.
                    pass

            try:
                direct_ctx.on("response", record_document_response)
                pg = (
                    direct_ctx.pages[0]
                    if direct_ctx.pages
                    else await direct_ctx.new_page()
                )
                self._install_dialog_guard(pg, "preclick")

                stage = "connectivity"
                await check_proxy_connectivity(direct_ctx, res_proxy, href, _RESIDENTIAL_HEALTH)
                await self._warm_proxy_once(pg, res_proxy)

                # DOM-backed links need their source page. Fully configured
                # synthetic links can open directly and must not depend on the
                # availability of DripRated.
                if element is not None:
                    stage = "source_navigation"
                    await self._navigate_source_page(pg)
                    await self._browse_briefly(pg, read_seconds=1.5)

                    if self._is_browser_error_url(pg.url):
                        if pg.url.lower().startswith("chrome-error://"):
                            await _RESIDENTIAL_HEALTH.mark_failed(res_proxy, self._cfg.url)
                            raise ProxyConnectionRetry("Source navigation reached a browser network error page")
                        self._failures.append({
                            "page": self._cfg.name,
                            "href": href,
                            "proxy": proxy_label,
                            "reason": f"browser error page before click: {pg.url[:80]}",
                            "captcha": "none",
                        })
                        return

                popup: Page
                same_tab_mode = False
                popup = pg
                click_opened = False

                if element is None:
                    logger.info("[%s] Synthesized link direct-open", self._cfg.name)
                    stage = "affiliate_navigation"
                    await self._navigate_affiliate(pg, href)
                    same_tab_mode = True
                    click_opened = True
                else:
                    # â”€â”€ Find the matching link on this fresh page â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
                    target_el = await self._find_matching_link(pg, href)
                    if target_el is None:
                        logger.warning("[%s] Matching link not found â€” skipping", self._cfg.name)
                        return

                    # The live page may contain an older ID/referrer/sub-ID.
                    # Replace its destination immediately before the click so
                    # the browser opens the canonical URL collected above.
                    await target_el.evaluate(
                        "(el, destination) => el.setAttribute('href', destination)",
                        href,
                    )

                    await target_el.scroll_into_view_if_needed()

                    # â”€â”€ Click â†’ popup (or same-tab) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
                    pre_click_url = pg.url
                    stage = "affiliate_click"
                    for attempt in (1, 2):
                        try:
                            async with pg.expect_popup(timeout=20_000) as popup_info:
                                await target_el.click(timeout=60_000)
                            popup = await popup_info.value
                            click_opened = True
                            break
                        except PWTimeout:
                            current_url = pg.url
                            url_changed = current_url != pre_click_url
                            same_tab_candidate = (
                                "kelkoogroup.net" in current_url
                                or self._cfg.confirm_domain in current_url
                                or (url_changed and "driprated.com" not in current_url)
                            )
                            if same_tab_candidate:
                                popup = pg
                                same_tab_mode = True
                                click_opened = True
                                logger.info("[%s] No popup; continuing in same tab", self._cfg.name)
                                break

                            if attempt == 1:
                                logger.warning("[%s] Timeout waiting for popup â€” retrying click once", self._cfg.name)
                                await HB.delay(0.8, 1.8)
                                retry_el = await self._find_matching_link(pg, href)
                                if retry_el is None:
                                    break
                                target_el = retry_el
                                try:
                                    await target_el.scroll_into_view_if_needed()
                                    await HB.delay(0.4, 1.0)
                                except Exception:
                                    pass
                                continue
                            break

                if not click_opened:
                    logger.warning("[%s] Timeout waiting for popup", self._cfg.name)
                    self._failures.append({
                        "page": self._cfg.name,
                        "href": href,
                        "proxy": proxy_label,
                        "reason": "TimeoutError: Timeout 20000ms exceeded",
                        "captcha": "popup_timeout",
                    })
                    return

                if not same_tab_mode:
                    self._install_dialog_guard(popup, "popup")

                # Allow a short passive clearance window on the same page.
                merchant_url = ""
                captcha_status = "none"

                redirect_deadline = time.monotonic() + 60
                while time.monotonic() < redirect_deadline:
                    await asyncio.sleep(0.25)
                    current = popup.url
                    current_l = (current or "").lower()
                    if self._is_browser_error_url(current):
                        if current_l.startswith("chrome-error://"):
                            await _RESIDENTIAL_HEALTH.mark_failed(res_proxy, href)
                            raise ProxyConnectionRetry("Affiliate navigation reached a browser network error page")
                        self._failures.append({
                            "page": self._cfg.name,
                            "href": href,
                            "proxy": proxy_label,
                            "reason": f"browser error page during redirect: {current[:80]}",
                            "captcha": captcha_status,
                        })
                        try:
                            await asyncio.wait_for(popup.close(), timeout=5)
                        except Exception:
                            pass
                        return
                    try:
                        body = await popup.inner_text("body", timeout=1_000)
                    except Exception:
                        body = ""

                    if await self._skip_blocked_challenge(
                        popup,
                        body,
                        href,
                        proxy_label,
                    ):
                        return

                    current = popup.url
                    if (
                        "kelkoogroup.net" not in current
                        and len(current) > 10
                    ):
                        merchant_url = current
                        break

                if not merchant_url:
                    logger.warning("[%s] Redirect timed out â€” still on kelkoo", self._cfg.name)
                    self._failures.append({
                        "page": self._cfg.name, "href": href,
                        "proxy": proxy_label,
                        "reason": "redirect timeout â€” still on kelkoo",
                        "captcha": captcha_status,
                    })
                    try:
                        await asyncio.wait_for(popup.close(), timeout=5)
                    except Exception:
                        pass
                    return

                if self._is_browser_error_url(merchant_url):
                    self._failures.append({
                        "page": self._cfg.name,
                        "href": href,
                        "proxy": proxy_label,
                        "reason": f"merchant browser error page: {merchant_url[:80]}",
                        "captcha": captcha_status,
                    })
                    try:
                        await asyncio.wait_for(popup.close(), timeout=5)
                    except Exception:
                        pass
                    return

                expected_merchant = self._expected_merchant_domain(href)

                # Merchant-side human gate (e.g. Wayfair press-and-hold) must count as failure
                try:
                    merchant_body = (await popup.inner_text("body") or "").lower()
                except Exception:
                    merchant_body = ""

                if await self._skip_blocked_challenge(
                    popup,
                    merchant_body,
                    href,
                    proxy_label,
                ):
                    return

                # Verification may have redirected to another URL during the grace period.
                final_url = popup.url
                self._pages_visited.append(final_url)
                logger.info("[%s] Affiliate page: %s", self._cfg.name, final_url[:80])

                read_time = 0.0
                post_ok = False
                http_status = None
                validation_proof = {}
                validation_reason = "merchant check did not complete"
                try:
                    stage = "merchant_check"
                    read_time = random.uniform(_POPUP_READ_MIN, _POPUP_READ_MAX)
                    await self._browse_briefly(popup, read_seconds=read_time)
                    # The merchant can become blocked or redirect during the dwell.
                    # A successful scroll/sleep is not merchant validation.
                    try:
                        final_body = await popup.inner_text("body", timeout=2_000)
                    except Exception:
                        final_body = None
                    if final_body is not None and await self._skip_blocked_challenge(
                        popup, final_body, href, proxy_label,
                    ):
                        return
                    post_ok, validation_reason, http_status, validation_proof = await self._validate_merchant_document(
                        popup, document_responses,
                    )
                    final_url = popup.url
                    if not post_ok:
                        self._failures.append({
                            "page": self._cfg.name, "href": href, "proxy": proxy_label,
                            "reason": validation_reason, "captcha": captcha_status,
                            "merchant_url": final_url, "http_status": http_status,
                            "merchant_validation": validation_proof,
                        })
                        logger.warning("[%s] Merchant validation failed: %s", self._cfg.name, validation_reason)
                        return
                except Exception as post_exc:
                    logger.warning("[%s] Post-click error: %s", self._cfg.name, post_exc)
                    self._failures.append({
                        "page": self._cfg.name, "href": href, "proxy": proxy_label,
                        "reason": f"merchant validation error: {type(post_exc).__name__}",
                        "captcha": captcha_status,
                    })
                    return
                finally:
                    if not same_tab_mode:
                        try:
                            logger.info("[%s] [PHD_MARKER:close_popup] reason=merchant_check_complete", self._cfg.name)
                            await asyncio.wait_for(popup.close(), timeout=5)
                            logger.info("[%s] [PHD_MARKER:close_popup_done] closed=%s", self._cfg.name, popup.is_closed())
                        except Exception:
                            pass
                        logger.info("[%s] Affiliate window closed", self._cfg.name)
                    else:
                        logger.info("[%s] Affiliate tab finished", self._cfg.name)

                final_host = urlsplit(final_url).hostname or ""
                is_confirmed = final_host == expected_merchant or final_host.endswith("." + expected_merchant)
                completed = is_confirmed and post_ok
                self._redirections.append({
                    "page":      self._cfg.name,
                    "from":      href,
                    "to":        final_url,
                    "proxy":     proxy_label,
                    "read_secs": int(read_time),
                    "completed": completed,
                    "captcha":   captcha_status,
                    "http_status": http_status,
                    "merchant_validated_after_dwell": post_ok,
                    "merchant_validation": validation_proof,
                })
                if completed:
                    logger.info("âœ… [%s] Confirmed: %s opened + checked %ds",
                                self._cfg.name, expected_merchant, int(read_time))
                else:
                    logger.warning("âš ï¸  [%s] Redirect ok but confirm domain missing (url=%s)",
                                   self._cfg.name, final_url[:60])

            finally:
                try:
                    await asyncio.wait_for(self.browser.close_direct_context(direct_ctx), timeout=12)
                except Exception:
                    pass
        except ProxyConnectionRetry:
            raise
        except CaptchaProxyRetry:
            raise

        except Exception as exc:
            if stage in ("connectivity", "source_navigation", "affiliate_navigation", "affiliate_click") and (
                isinstance(exc, PWTimeout) or is_connection_failure(exc)
            ):
                failed_origin = origin_for_url(self._cfg.url if stage == "source_navigation" else href)
                scope = None if is_proxy_failure(exc) else failed_origin
                await _RESIDENTIAL_HEALTH.mark_failed(res_proxy, scope)
                detail = connection_error_detail(exc)
                logger.warning("[%s] Transport failure at %s on %s | origin=%s | cooldown_scope=%s | %s",
                               self._cfg.name, stage, proxy_label, failed_origin,
                               scope or "all origins (proxy connection failure)", detail)
                raise ProxyConnectionRetry(
                    f"{stage} failed on {proxy_label} for {failed_origin}: {detail}"
                ) from exc
            logger.warning("[%s] Click error (%s): %s",
                           self._cfg.name, href[:50], exc)
            self._failures.append({
                "page": self._cfg.name, "href": href,
                "proxy": proxy_label,
                "reason": f"{type(exc).__name__}: {exc}",
                "captcha": "none",
            })

    async def _validate_merchant_document(self, page: Page, document_responses):
        """Fail closed without a readable, non-blocked, successful merchant document."""
        proof = {"url": page.url, "body_readable": False}
        try:
            body = await page.inner_text("body", timeout=2_000)
        except Exception:
            return False, "merchant body could not be read after dwell", None, proof
        proof["body_readable"] = True
        proof["body_excerpt"] = " ".join((body or "").split())[:300]
        if not body or not body.strip():
            return False, "merchant document was empty after dwell", None, proof
        evidence, title = await self._verification_evidence(page, body)
        proof.update(title=title, blocking_evidence=evidence, url=page.url)
        if evidence:
            return False, "merchant verification or blocked content remained after dwell", None, proof
        document = document_responses.get(id(page))
        if not document or origin_for_url(document["url"]) != origin_for_url(page.url):
            return False, "merchant HTTP document status was not observed", None, proof
        status = document["status"]
        proof.update(http_status=status, document_url=document["url"])
        if not 200 <= status < 300:
            return False, f"merchant document HTTP {status}", status, proof
        return True, "readable merchant document with successful HTTP status", status, proof

    async def _verification_evidence(self, page: Page, body_text: str):
        """Inspect the current page without interacting with verification controls."""
        body = " ".join((body_text or "").lower().split())
        frame_urls = [(getattr(frame, "url", "") or "").lower() for frame in page.frames]
        evidence = []
        if "captcha-delivery.com/captcha" in (page.url or "").lower():
            evidence.append("challenge_url")
        if any("captcha-delivery.com/captcha" in url for url in frame_urls):
            evidence.append("challenge_frame")
        challenge_frames = [frame for frame in page.frames
                            if frame is not getattr(page, "main_frame", None)
                            and "captcha-delivery.com/captcha" in (getattr(frame, "url", "") or "").lower()]
        frame_bodies = []
        for frame in challenge_frames:
            try:
                text = await frame.inner_text("body", timeout=500)
                frame_bodies.append(" ".join((text or "").lower().split()))
            except Exception:
                # An unreadable challenge frame cannot establish a hard block.
                continue
        denial_markers = (
            "access is temporarily restricted",
            "access has been temporarily blocked", "access is temporarily blocked",
            "your access has been blocked", "you have been blocked",
            "access to this page has been denied", "access denied", "request blocked",
            "zugriff verweigert", "zugriff wurde blockiert",
        )
        block_markers = (
            "slide right to secure your access", "press & hold", "press and hold", "before we continue",
        ) + denial_markers
        for marker in block_markers:
            if marker in body:
                evidence.append("text:" + marker)
        try:
            title = (await page.title() or "")[:160]
        except Exception:
            title = ""
        normalized_title = " ".join(title.lower().split())
        for marker in block_markers:
            if marker in normalized_title:
                evidence.append("title:" + marker)
            if any(marker in text for text in frame_bodies):
                evidence.append("frame_text:" + marker)
        merchant_challenge = await self._detect_merchant_human_challenge(page, body)
        if merchant_challenge:
            evidence.append(merchant_challenge)
        combined = " ".join([body, normalized_title, *frame_bodies])
        interactive_markers = (
            "slide right to secure your access", "slide to verify", "drag the slider",
            "press & hold", "press and hold", "verify you are human",
            "verify that you are human", "confirm you are human", "complete the captcha",
            "i am not a robot", "i'm not a robot", "je ne suis pas un robot",
            "ich bin kein roboter",
        )
        interactive = bool(merchant_challenge) or any(marker in combined for marker in interactive_markers)
        if any(marker in combined for marker in denial_markers) and not interactive:
            # A denial heading can accompany a real checkbox/slider. Preserve its
            # manual window when a visible verification control is available.
            for scope in [page, *challenge_frames]:
                try:
                    controls = await scope.query_selector_all(
                        'input[type="checkbox"], input[type="range"], [role="checkbox"], [role="slider"]'
                    )
                    for control in controls:
                        if await control.is_visible():
                            interactive = True
                            break
                except Exception:
                    continue
                if interactive:
                    break
            if not interactive:
                evidence.append("hard_block")
        return evidence, title

    async def _wait_for_verification_clear(self, page: Page) -> Optional[tuple]:
        """Return denial evidence immediately, or None when verification clears."""
        try:
            await page.bring_to_front()
        except Exception:
            pass
        while True:
            await asyncio.sleep(0.5)
            try:
                body = await page.inner_text("body", timeout=500)
                evidence, title = await self._verification_evidence(page, body)
            except Exception:
                # An unreadable/navigating page is not evidence of clearance.
                continue
            if "hard_block" in evidence:
                return evidence, title
            if not evidence:
                return

    async def _skip_blocked_challenge(
        self, page: Page, body_text: str, href: str, proxy_label: str,
    ) -> bool:
        """Close explicit denials immediately; allow manual checks their grace period."""
        evidence, title = await self._verification_evidence(page, body_text)
        if not evidence:
            return False
        hard_block = "hard_block" in evidence
        wait_seconds = 0 if hard_block else max(1, int(getattr(self.settings, "verification_wait_sec", 20)))
        safe_url = urlparse(page.url or "")._replace(query="", fragment="").geturl()
        window_restored = False
        attention = {}
        if not hard_block:
            logger.warning(
                "[%s] Verification detected; requesting manual window | proxy=%s | rules=%s | url=%s | title=%s",
                self._cfg.name, proxy_label, ",".join(evidence), safe_url, title,
            )
            window_restored = await self.browser.show_for_verification(page)
            attention = getattr(getattr(page, "context", None), "_manual_verification_attention", {})
            logger.warning(
                "[%s] MANUAL VERIFICATION: up to %ds to complete | window_restored=%s "
                "desktop_focus_confirmed=%s notification_requested=%s | url=%s",
                self._cfg.name, wait_seconds, window_restored,
                attention.get("desktop_focus_confirmed"), attention.get("notification_requested"), safe_url,
            )
            started = time.monotonic()
            try:
                denial = await asyncio.wait_for(self._wait_for_verification_clear(page), timeout=wait_seconds)
            except asyncio.TimeoutError:
                pass
            else:
                if denial is None:
                    await self.browser.hide_after_verification(page)
                    logger.info("[%s] Verification cleared within %ds; continuing", self._cfg.name, wait_seconds)
                    return False
                evidence, title = denial
                hard_block = True
                wait_seconds = round(time.monotonic() - started, 3)
                safe_url = urlparse(page.url or "")._replace(query="", fragment="").geturl()
        if hard_block:
            reason = "access blocked; no interactive verification detected"
            logger.warning(
                "[%s] Access blocked; closing immediately | proxy=%s | rules=%s | url=%s | title=%s",
                self._cfg.name, proxy_label, ",".join(evidence), safe_url, title,
            )
        else:
            reason = f"verification challenge; not cleared in {wait_seconds}s"
            logger.warning("[%s] Verification still present after %ds; closing page", self._cfg.name, wait_seconds)
        self._failures.append({
            "page": self._cfg.name, "href": href, "proxy": proxy_label,
            "reason": reason,
            "captcha": "cloudflare_turnstile" if "cloudflare_turnstile" in evidence else "blocked",
            "status": "blocked", "verification_wait_secs": wait_seconds,
            "block_type": "hard_block" if hard_block else "verification_timeout",
            "verification_window_restored": window_restored,
            "verification_desktop_attention": attention,
            "challenge_evidence": evidence, "challenge_url": safe_url, "challenge_title": title,
        })
        try:
            await page.close()
        except Exception:
            pass
        return True

    @staticmethod
    def _is_browser_error_url(url: str) -> bool:
        u = (url or "").lower()
        return u.startswith("chrome-error://") or "about:blank#blocked" in u

    def _install_dialog_guard(self, page: Page, where: str) -> None:
        async def _handle_dialog(dialog) -> None:
            try:
                logger.warning(
                    "[%s] Browser dialog intercepted (%s): type=%s msg=%s",
                    self._cfg.name,
                    where,
                    getattr(dialog, "type", "unknown"),
                    (dialog.message or "")[:120],
                )
                await dialog.dismiss()
            except Exception:
                pass

        try:
            page.on("dialog", lambda d: asyncio.create_task(_handle_dialog(d)))
        except Exception:
            pass

    @staticmethod
    async def _detect_merchant_human_challenge(page: Page, body_text: str = "") -> Optional[str]:
        """Identify merchant verification pages so they are never counted as conversions."""
        body = (body_text or "").lower()
        try:
            title = (await page.title() or "").lower()
        except Exception:
            title = ""
        try:
            frame_urls = " ".join((frame.url or "").lower() for frame in page.frames)
        except Exception:
            frame_urls = ""

        cloudflare_markers = (
            "verify you are human",
            "confirm you are human",
            "vous nâ€™Ãªtes pas un robot",
            "vous n'Ãªtes pas un robot",
            "merci de confirmer que vous",
            "cf-turnstile",
            "challenges.cloudflare.com",
        )
        combined = " ".join((body, title, frame_urls))
        if (
            any(marker in combined for marker in cloudflare_markers)
            or "just a moment" in title
            or ("cloudflare" in combined and "human" in combined)
        ):
            return "cloudflare_turnstile"
        return None

    # â”€â”€ Link finder â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _find_matching_link(self, page: Page, href: str) -> Optional[ElementHandle]:
        # 1. Exact JS attribute match
        try:
            jsh = await page.evaluate_handle(
                """(h) => {
                    for (const a of document.querySelectorAll('a')) {
                        if (a.getAttribute('href') === h) return a;
                    }
                    return null;
                }""",
                href,
            )
            el = jsh.as_element()
            if el:
                return el
        except Exception:
            pass

        # 2. Same domain as original href
        target_domain = urlparse(href).netloc
        if target_domain:
            for sel in self._cfg.selectors:
                try:
                    for el in await page.query_selector_all(sel):
                        el_href = await el.get_attribute("href") or ""
                        if target_domain in el_href:
                            return el
                except Exception:
                    continue
            try:
                candidates = await page.query_selector_all(
                    f'a[href*="{target_domain.replace(chr(34), "")}"]'
                )
                if candidates:
                    return candidates[0]
            except Exception:
                pass

        # 3. Any kelkoo link as fallback
        for sel in self._cfg.selectors:
            try:
                for el in await page.query_selector_all(sel):
                    el_href = await el.get_attribute("href") or ""
                    if "kelkoogroup.net" in el_href:
                        return el
            except Exception:
                continue

        return None

    async def _log_press_hold_state(self, page: Page, marker: str) -> bool:
        """Log a detailed merchant gate marker and return whether gate text is present."""
        try:
            is_closed = page.is_closed()
        except Exception:
            is_closed = False

        try:
            current_url = page.url
        except Exception:
            current_url = "<unavailable>"

        try:
            title = await page.title()
        except Exception:
            title = "<unavailable>"

        try:
            body = (await page.inner_text("body") or "").lower()
        except Exception:
            body = ""

        has_press_hold = "press & hold" in body or "press and hold" in body
        has_before_continue = "before we continue" in body
        has_human_confirm = "confirm you are a human" in body
        still_gated = has_press_hold or has_before_continue or has_human_confirm
        body_head = " ".join(body.split())[:180] if body else ""

        logger.info(
            "[%s] [PHD_MARKER:%s] closed=%s gated=%s url=%s title=%s flags={press_hold:%s,before_continue:%s,human_confirm:%s} body_head=%s",
            self._cfg.name,
            marker,
            is_closed,
            still_gated,
            current_url[:140],
            title[:80],
            has_press_hold,
            has_before_continue,
            has_human_confirm,
            body_head,
        )
        return still_gated

    async def _solve_merchant_press_hold(self, page: Page) -> bool:
        """Attempt to clear merchant-side press-and-hold gate using repeated click-hold pulses."""
        selectors = [
            "button:has-text('Press & Hold')",
            "button:has-text('Press and Hold')",
            "[role='button']:has-text('Press & Hold')",
            "[role='button']:has-text('Press and Hold')",
        ]
        max_attempts = 2
        hold_sec = 10.0

        if page.is_closed():
            logger.warning("[%s] [PHD_MARKER:solver_start] popup already closed before solving", self._cfg.name)
            return False

        async def _locate_target() -> tuple[Optional[str], Optional[ElementHandle], Optional[Dict]]:
            contexts = [("main", page)] + [(f"frame:{i}", fr) for i, fr in enumerate(page.frames)]
            for frame_label, ctx in contexts:
                for sel in selectors:
                    try:
                        handle = await ctx.query_selector(sel)
                        if not handle:
                            continue
                        box = await handle.bounding_box()
                        if box and box.get("width", 0) > 10 and box.get("height", 0) > 10:
                            return frame_label, handle, box
                    except Exception:
                        continue
            return None, None, None

        for attempt in range(1, max_attempts + 1):
            if page.is_closed():
                logger.warning("[%s] [PHD_MARKER:attempt_%d_precheck] popup closed before attempt", self._cfg.name, attempt)
                return False

            frame_label, handle, box = await _locate_target()
            if not handle or not box:
                logger.warning("[%s] Press-hold attempt %d: button not found", self._cfg.name, attempt)
                await asyncio.sleep(0.8)
                continue

            jitter_x = random.uniform(-min(5.0, box["width"] / 6), min(5.0, box["width"] / 6))
            jitter_y = random.uniform(-min(3.5, box["height"] / 6), min(3.5, box["height"] / 6))
            cx = box["x"] + (box["width"] / 2) + jitter_x
            cy = box["y"] + (box["height"] / 2) + jitter_y

            try:
                await page.evaluate(
                    """
                    () => {
                      const sel = window.getSelection && window.getSelection();
                      if (sel && sel.removeAllRanges) sel.removeAllRanges();
                      if (document && document.documentElement) document.documentElement.style.userSelect = 'none';
                      if (document && document.body) document.body.style.userSelect = 'none';
                      if (document && document.activeElement && document.activeElement.blur) document.activeElement.blur();
                    }
                    """
                )
            except Exception:
                pass

            try:
                logger.info(
                    "[%s] Press-hold attempt %d: mouse hold on %s (%.1f, %.1f) hold=%.2fs",
                    self._cfg.name,
                    attempt,
                    frame_label,
                    cx,
                    cy,
                    hold_sec,
                )
                await page.mouse.move(cx, cy, steps=7)
                await asyncio.sleep(random.uniform(0.08, 0.16))
                await page.mouse.down()
                elapsed = 0.0
                while elapsed < hold_sec:
                    step_sleep = min(0.4, hold_sec - elapsed)
                    await asyncio.sleep(step_sleep)
                    elapsed += step_sleep
                    micro_x = cx + random.uniform(-1.2, 1.2)
                    micro_y = cy + random.uniform(-1.2, 1.2)
                    await page.mouse.move(micro_x, micro_y, steps=2)
                await page.mouse.up()
                await asyncio.sleep(random.uniform(0.7, 1.4))
            except Exception as exc:
                logger.warning("[%s] Press-hold attempt %d mouse flow failed: %s", self._cfg.name, attempt, exc)
                try:
                    await handle.click(delay=140)
                    await asyncio.sleep(0.8)
                except Exception:
                    pass

            try:
                body = (await page.inner_text("body") or "").lower()
            except Exception:
                body = ""

            if page.is_closed():
                logger.warning("[%s] [PHD_MARKER:attempt_%d_after_mouse] popup closed during mouse hold", self._cfg.name, attempt)
                return False

            still_gated = (
                "press & hold" in body
                or "press and hold" in body
                or "before we continue" in body
                or "confirm you are a human" in body
            )
            if not still_gated:
                logger.info("[%s] Press-hold gate cleared after attempt %d (mouse method)", self._cfg.name, attempt)
                return True

            try:
                logger.info("[%s] Press-hold attempt %d: trying JS pointer hold fallback for 10.0s", self._cfg.name, attempt)
                await handle.evaluate(
                    """
                    (el) => {
                      const p = {
                        bubbles: true,
                        cancelable: true,
                        composed: true,
                        pointerId: 1,
                        pointerType: 'mouse',
                        isPrimary: true,
                        button: 0,
                        buttons: 1,
                      };
                      el.dispatchEvent(new PointerEvent('pointerover', p));
                      el.dispatchEvent(new PointerEvent('pointerenter', p));
                      el.dispatchEvent(new PointerEvent('pointerdown', p));
                      el.dispatchEvent(new MouseEvent('mousedown', p));
                    }
                    """
                )
                await asyncio.sleep(hold_sec)
                await handle.evaluate(
                    """
                    (el) => {
                      const up = {
                        bubbles: true,
                        cancelable: true,
                        composed: true,
                        pointerId: 1,
                        pointerType: 'mouse',
                        isPrimary: true,
                        button: 0,
                        buttons: 0,
                      };
                      el.dispatchEvent(new PointerEvent('pointerup', up));
                      el.dispatchEvent(new MouseEvent('mouseup', up));
                      el.dispatchEvent(new MouseEvent('click', up));
                    }
                    """
                )
                await asyncio.sleep(1.2)
            except Exception as exc:
                logger.warning("[%s] Press-hold attempt %d JS fallback failed: %s", self._cfg.name, attempt, exc)

            try:
                body = (await page.inner_text("body") or "").lower()
            except Exception:
                body = ""

            if page.is_closed():
                logger.warning("[%s] [PHD_MARKER:attempt_%d_after_js] popup closed during JS hold", self._cfg.name, attempt)
                return False

            still_gated = (
                "press & hold" in body
                or "press and hold" in body
                or "before we continue" in body
                or "confirm you are a human" in body
            )
            if not still_gated:
                logger.info("[%s] Press-hold gate cleared after attempt %d (JS method)", self._cfg.name, attempt)
                return True

            logger.info("[%s] Press-hold gate still visible after attempt %d", self._cfg.name, attempt)

        logger.warning("[%s] Press-hold gate not cleared after click-hold retries", self._cfg.name)
        return False

    # â”€â”€ Session end â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def _end_session(self) -> None:
        self._log_session_summary()
        await HB.delay(1.5, 3.5)
        await self.browser.screenshot(self.page, f"{self._cfg.name}_99_done")

    def _log_session_summary(self) -> None:
        if self._summary_logged:
            return
        self._summary_logged = True

        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        confirmed   = [r for r in self._redirections if r.get("completed")]
        unconfirmed = [r for r in self._redirections if not r.get("completed")]
        fail        = self._failures
        cap_seen    = sum(1 for r in self._redirections if r.get("captcha", "none") != "none") + \
                      sum(1 for f in fail if f.get("captcha", "none") != "none")
        cap_solved  = sum(1 for r in self._redirections if r.get("captcha") == "solved") + \
                      sum(1 for f in fail if f.get("captcha") == "solved")

        W = 94
        logger.info("â”Œâ”€â”€ [%s] Session #%d  (%s) %s",
                    self._cfg.name.upper(), self._session_num, ts, "â”€" * 25)
        logger.info("â”‚  %-22s  %-38s  %5s  %-12s  %s",
                    "Proxy", "Merchant URL", "Wait", "Captcha", "OK?")
        logger.info("â”‚  %s", "â”€" * W)
        for r in self._redirections:
            logger.info("â”‚  %-22s  %-38s  %4ds  %-12s  %s",
                        r.get("proxy", "?")[:22],
                        r["to"][:38] if r["to"] else "â€”",
                        r.get("read_secs", 0),
                        _captcha_lbl(r.get("captcha", "none")),
                        "âœ…" if r.get("completed") else "âš ï¸ ")
        for f in fail:
            logger.info("â”‚  %-22s  %-38s  %5s  %-12s  âŒ",
                        "â€”", f["reason"][:38], "â€”",
                        _captcha_lbl(f.get("captcha", "none")))
        logger.info("â”‚  %s", "â”€" * W)
        logger.info("â”‚  CONFIRMED: %d  â”‚  unconfirmed: %d  â”‚  failed: %d",
                    len(confirmed), len(unconfirmed), len(fail))
        if cap_seen:
            logger.info("â”‚  ðŸ§© Captcha: %d seen  â”‚  %d solved", cap_seen, cap_solved)
        logger.info("â””%s", "â”€" * W)

        ALL_SESSIONS_STATS.append({
            "session":        self._session_num,
            "page":           self._cfg.name,
            "ts":             ts,
            "redirections":   list(self._redirections),
            "failures":       list(self._failures),
            "pages_visited":  list(self._pages_visited),
            "cancelled":      self._session_cancelled,
        })
