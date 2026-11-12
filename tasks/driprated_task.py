"""
driprated_task.py
-----------------
Task: browse driprated.com like a real human visitor.

Flow
────
1. Navigate to driprated.com homepage
2. Dismiss any cookie / consent overlays
3. Scroll hero section — absorb the page
4. Click "Explore Deals" button
5. On the deals page: scroll & browse
6. Click 2–5 individual deal links at random
7. On each deal page: scroll, read, simulate interaction
8. Sometimes use browser Back instead of navigation links
9. End session naturally (close tab)

Adding more steps in the future:
  Subclass DripRatedTask and override `_browse_deals()`,
  or add a new phase method below `_end_session()`.
"""
from __future__ import annotations

import logging
import random
from typing import List, Optional
from urllib.parse import urljoin, urlparse

from playwright.async_api import ElementHandle, Page, TimeoutError as PWTimeout

from src.browser_automation import BrowserAutomation
from src.human_behavior import HumanBehavior as HB
from tasks.base_task import BaseTask

logger = logging.getLogger(__name__)

# Selectors tried in order to find the "Explore Deals" CTA
_EXPLORE_DEALS_SELECTORS = [
    "text=Explore Deals",
    "a:has-text('Explore Deals')",
    "button:has-text('Explore Deals')",
    "[href*='deals']",
    "[href*='deal']",
]

# Selectors that identify deal / product links on the deals listing page.
# Ordered: most specific first.
_DEAL_LINK_SELECTORS = [
    # driprated.com — blog/deal posts are anchored with #wbb1
    "a[href*='#wbb1']",
    # Sub-pages under /Blogging/ (slug always contains a hyphen)
    "a[href*='/Blogging/'][href*='-']",
    # Generic fallbacks for future tasks
    "a[href*='/deal']",
    "a[href*='/deals/']",
    "a[href*='/product']",
    "article a",
    ".deal a",
    ".card a",
    ".post a",
]

# Selectors for cookie / GDPR banners to dismiss
_COOKIE_SELECTORS = [
    "button:has-text('Accept')",
    "button:has-text('Accept All')",
    "button:has-text('I Accept')",
    "button:has-text('OK')",
    "button:has-text('Got it')",
    "[id*='cookie'] button",
    "[class*='cookie'] button",
]


class DripRatedTask(BaseTask):
    """
    One full browsing session on driprated.com.
    Extensible: override individual phase methods to add custom behaviour.
    """

    def __init__(self, page: Page, browser: BrowserAutomation, settings) -> None:
        super().__init__(page, browser, settings)
        self._origin = urlparse(settings.target_url).netloc

    # ── Entry point ───────────────────────────────────────────────────────

    async def run(self) -> None:
        await self._visit_homepage()
        await self._dismiss_cookie_banner()
        await self._absorb_homepage()
        explored = await self._click_explore_deals()
        if explored:
            await self._browse_deals()
        await self._end_session()

    # ── Phase 1: Homepage ─────────────────────────────────────────────────

    async def _visit_homepage(self) -> None:
        logger.info("Navigating to %s", self.settings.target_url)
        await self.page.goto(
            self.settings.target_url,
            wait_until="domcontentloaded",
            timeout=30_000,
        )
        # Best-effort networkidle wait — some sites never fully settle
        try:
            await self.page.wait_for_load_state("networkidle", timeout=8_000)
        except PWTimeout:
            logger.debug("networkidle timeout (non-fatal) — continuing")
        await HB.delay(1.5, 3.5)
        await self.browser.screenshot(self.page, "01_homepage")

    # ── Phase 2: Cookie banner ─────────────────────────────────────────────

    async def _dismiss_cookie_banner(self) -> None:
        for sel in _COOKIE_SELECTORS:
            try:
                btn = await self.page.wait_for_selector(sel, timeout=2_500, state="visible")
                if btn:
                    logger.debug("Dismissing cookie banner with selector: %s", sel)
                    await HB.human_click_element(self.page, btn)
                    await HB.delay(0.5, 1.5)
                    return
            except PWTimeout:
                continue
            except Exception as exc:
                logger.debug("Cookie dismiss error: %s", exc)

    # ── Phase 3: Absorb homepage ──────────────────────────────────────────

    async def _absorb_homepage(self) -> None:
        logger.info("Absorbing homepage…")
        await HB.random_mouse_wander(self.page, moves=random.randint(2, 4))
        await HB.scroll_page(self.page)
        # Scroll back to top before clicking CTA
        await self.page.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
        await HB.delay(1.0, 2.5)

    # ── Phase 4: Click "Explore Deals" ────────────────────────────────────

    async def _click_explore_deals(self) -> bool:
        logger.info("Looking for 'Explore Deals' CTA…")
        for sel in _EXPLORE_DEALS_SELECTORS:
            try:
                clicked = await HB.human_click(self.page, sel, timeout=5_000)
                if clicked:
                    logger.info("Clicked 'Explore Deals' via selector: %s", sel)
                    await self.page.wait_for_load_state("domcontentloaded", timeout=15_000)
                    await HB.delay(1.5, 3.0)
                    await self.browser.screenshot(self.page, "02_explore_deals")
                    return True
            except Exception as exc:
                logger.debug("Selector %s failed: %s", sel, exc)

        logger.warning("Could not find 'Explore Deals' button — screenshot for debug")
        await self.browser.screenshot(self.page, "02_no_explore_deals")
        return False

    # ── Phase 5: Browse deals ─────────────────────────────────────────────

    async def _browse_deals(self) -> None:
        logger.info("Browsing deals page…")
        await HB.scroll_page(self.page)
        await HB.simulate_reading(self.page)

        deal_links = await self._collect_deal_links()
        if not deal_links:
            logger.warning("No deal links found on deals page")
            await HB.delay(3.0, 6.0)
            return

        count = random.randint(
            self.settings.deals_browse_min,
            min(self.settings.deals_browse_max, len(deal_links)),
        )
        chosen = random.sample(deal_links, count)
        logger.info("Will click %d deal links out of %d found", count, len(deal_links))

        for idx, (href, element) in enumerate(chosen, 1):
            await self._visit_deal(idx, href, element)

    async def _collect_deal_links(self) -> List[tuple]:
        """
        Return a list of (absolute_href, ElementHandle) for deal links
        on the current page. Only includes same-origin links.
        """
        links: List[tuple] = []
        for sel in _DEAL_LINK_SELECTORS:
            try:
                elements: List[ElementHandle] = await self.page.query_selector_all(sel)
                for el in elements:
                    try:
                        href = await el.get_attribute("href")
                        if not href:
                            continue
                        absolute = urljoin(self.page.url, href)
                        if urlparse(absolute).netloc == self._origin:
                            links.append((absolute, el))
                    except Exception:
                        continue
            except Exception:
                continue

        # Deduplicate by URL and exclude the current listing page itself
        listing_url = self.page.url.split("#")[0].rstrip("/")
        seen: set = set()
        unique = []
        for href, el in links:
            clean = href.split("#")[0].rstrip("/")
            if clean not in seen and clean != listing_url:
                seen.add(clean)
                unique.append((href, el))

        logger.debug("Found %d unique deal links", len(unique))
        return unique

    # ── Phase 5a: Visit one deal ──────────────────────────────────────────

    async def _visit_deal(self, idx: int, href: str, element: ElementHandle) -> None:
        logger.info("Deal %d/%d → %s", idx, self.settings.deals_browse_max, href)
        deals_page_url = self.page.url

        try:
            # Click element if still in DOM, else navigate directly
            try:
                await HB.human_click_element(self.page, element)
                await self.page.wait_for_load_state("domcontentloaded", timeout=15_000)
            except Exception:
                await self.page.goto(href, wait_until="domcontentloaded", timeout=20_000)

            await HB.delay(1.5, 4.0)
            await self.browser.screenshot(self.page, f"03_deal_{idx:02d}")

            # Simulate reading the deal page
            await HB.post_click_behavior(self.page)

            # 35 % chance: use the Back button to return
            if random.random() < 0.35:
                logger.debug("Going back via browser history")
                await self.page.go_back(wait_until="domcontentloaded", timeout=15_000)
                await HB.delay(1.0, 2.5)
            else:
                # Navigate back to deals listing
                await self.page.goto(deals_page_url, wait_until="domcontentloaded", timeout=20_000)
                await HB.delay(1.0, 2.5)

        except Exception as exc:
            logger.warning("Error on deal %d (%s): %s", idx, href, exc)
            # Try to recover: go back to the deals page
            try:
                await self.page.goto(deals_page_url, wait_until="domcontentloaded", timeout=15_000)
            except Exception:
                pass

        # Inter-deal pause — varies to avoid pattern detection
        await HB.delay(2.0, 6.0)

    # ── Phase 6: End session ──────────────────────────────────────────────

    async def _end_session(self) -> None:
        logger.info("Ending session — saving data and closing")
        await HB.delay(1.0, 3.0)
        await self.browser.screenshot(self.page, "99_session_end")
