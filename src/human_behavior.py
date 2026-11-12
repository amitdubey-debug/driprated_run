"""
human_behavior.py
-----------------
Simulates human-like browser interaction to evade bot detection.
Covers: realistic mouse paths, natural scrolling, reading time,
hover-before-click, and random micro-movements.
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
from typing import Optional, Tuple

from playwright.async_api import ElementHandle, Page
from playwright.async_api import Error as PWError

logger = logging.getLogger(__name__)


class HumanBehavior:
    """All human-like interaction helpers are static / class methods."""

    # ── Timing ────────────────────────────────────────────────────────────

    @staticmethod
    async def delay(min_sec: float = 1.0, max_sec: float = 5.0) -> None:
        """Sleep for a Gaussian-distributed duration, clamped to [min, max]."""
        mean = (min_sec + max_sec) / 2
        std = (max_sec - min_sec) / 4
        duration = random.gauss(mean, std)
        duration = max(min_sec, min(max_sec, duration))
        await asyncio.sleep(duration)

    @staticmethod
    async def micro_pause() -> None:
        """Very short pause between atomic actions."""
        await asyncio.sleep(random.uniform(0.05, 0.18))

    # ── Mouse ─────────────────────────────────────────────────────────────

    @staticmethod
    def _cubic_bezier(
        p0: Tuple[float, float],
        p1: Tuple[float, float],
        p2: Tuple[float, float],
        p3: Tuple[float, float],
        t: float,
    ) -> Tuple[float, float]:
        """Return (x, y) on a cubic Bezier curve at parameter t."""
        u = 1 - t
        x = u**3 * p0[0] + 3 * u**2 * t * p1[0] + 3 * u * t**2 * p2[0] + t**3 * p3[0]
        y = u**3 * p0[1] + 3 * u**2 * t * p1[1] + 3 * u * t**2 * p2[1] + t**3 * p3[1]
        return x, y

    @staticmethod
    async def move_mouse_to(
        page: Page,
        target_x: float,
        target_y: float,
        start_x: Optional[float] = None,
        start_y: Optional[float] = None,
    ) -> None:
        """
        Move the mouse from (start_x, start_y) to target along a natural
        cubic Bezier path, simulating human hand movement.
        """
        vp = page.viewport_size or {"width": 1280, "height": 720}

        if start_x is None:
            start_x = random.uniform(vp["width"] * 0.1, vp["width"] * 0.9)
        if start_y is None:
            start_y = random.uniform(vp["height"] * 0.1, vp["height"] * 0.9)

        # Offset control points for a natural arc
        spread_x = abs(target_x - start_x) * random.uniform(0.3, 0.7)
        spread_y = abs(target_y - start_y) * random.uniform(0.3, 0.7)

        cp1 = (
            start_x + random.uniform(-spread_x, spread_x),
            start_y + random.uniform(-spread_y, spread_y),
        )
        cp2 = (
            target_x + random.uniform(-spread_x, spread_x),
            target_y + random.uniform(-spread_y, spread_y),
        )

        steps = random.randint(20, 40)
        for i in range(steps + 1):
            t = i / steps
            x, y = HumanBehavior._cubic_bezier(
                (start_x, start_y), cp1, cp2, (target_x, target_y), t
            )
            # Add tiny hand-tremor jitter
            x += random.gauss(0, 0.4)
            y += random.gauss(0, 0.4)
            try:
                await page.mouse.move(x, y)
            except PWError as e:
                if "closed" in str(e).lower():
                    raise
                break  # ignore transient move errors
            # Non-linear speed: slow at start and end, fast in middle
            speed = 0.008 + 0.025 * math.sin(math.pi * t)
            await asyncio.sleep(speed)

    @staticmethod
    async def random_mouse_wander(page: Page, moves: int = 3) -> None:
        """Make a few random mouse movements to simulate idle presence."""
        vp = page.viewport_size or {"width": 1280, "height": 720}
        for _ in range(moves):
            x = random.uniform(vp["width"] * 0.1, vp["width"] * 0.9)
            y = random.uniform(vp["height"] * 0.1, vp["height"] * 0.9)
            await HumanBehavior.move_mouse_to(page, x, y)
            await HumanBehavior.delay(0.2, 0.8)

    # ── Scroll ────────────────────────────────────────────────────────────

    @staticmethod
    async def scroll_page(page: Page) -> None:
        """
        Scroll the page at variable speed to a random depth (30–90 %).
        Occasionally scrolls back up to simulate re-reading.
        """
        try:
            page_height: int = await page.evaluate("document.body.scrollHeight")
        except Exception:
            return

        vp = page.viewport_size or {"width": 1280, "height": 720}
        if page_height <= vp["height"]:
            return

        target = int(page_height * random.uniform(0.30, 0.90))
        pos = 0

        while pos < target:
            chunk = random.randint(80, 350)
            pos = min(pos + chunk, target)
            await page.evaluate(
                f"window.scrollTo({{top: {pos}, behavior: 'smooth'}})"
            )
            await HumanBehavior.delay(0.25, 1.2)

            # ~15 % chance to scroll back a little (natural re-reading)
            if random.random() < 0.15:
                rewind = random.randint(40, 180)
                pos = max(0, pos - rewind)
                await page.evaluate(
                    f"window.scrollTo({{top: {pos}, behavior: 'smooth'}})"
                )
                await HumanBehavior.delay(0.4, 1.0)

        # Pause at bottom as if finishing reading
        await HumanBehavior.delay(1.0, 3.5)

    # ── Reading simulation ────────────────────────────────────────────────

    @staticmethod
    async def simulate_reading(page: Page) -> None:
        """
        Wait proportionally to page word count, mimicking reading speed.
        Clamped to 4–35 seconds.
        """
        try:
            word_count: int = await page.evaluate(
                "() => (document.body.innerText || '').split(/\\s+/).filter(Boolean).length"
            )
        except Exception:
            word_count = 200

        words_per_sec = random.uniform(3.0, 5.5)  # 180–330 wpm
        read_time = word_count / words_per_sec
        read_time = max(4.0, min(35.0, read_time))
        logger.debug("Simulating %.1f s reading time (%d words)", read_time, word_count)
        await asyncio.sleep(read_time)

    # ── Element interaction ───────────────────────────────────────────────

    @staticmethod
    async def hover_element(page: Page, selector: str, timeout: int = 6000) -> bool:
        """Move mouse naturally over an element's centre. Returns True on success."""
        try:
            el: Optional[ElementHandle] = await page.wait_for_selector(
                selector, timeout=timeout, state="visible"
            )
            if el is None:
                return False
            box = await el.bounding_box()
            if box is None:
                return False
            cx = box["x"] + box["width"] / 2 + random.uniform(-4, 4)
            cy = box["y"] + box["height"] / 2 + random.uniform(-3, 3)
            await HumanBehavior.move_mouse_to(page, cx, cy)
            await HumanBehavior.delay(0.3, 1.1)
            return True
        except Exception as exc:
            logger.debug("hover_element(%s) failed: %s", selector, exc)
            return False

    @staticmethod
    async def human_click(
        page: Page, selector: str, timeout: int = 8000
    ) -> bool:
        """
        Hover over element first, then click with a realistic hold duration.
        Returns True if click succeeded.
        """
        if not await HumanBehavior.hover_element(page, selector, timeout):
            return False
        try:
            await page.click(
                selector,
                delay=random.randint(60, 180),  # ms button hold
                timeout=timeout,
            )
            logger.debug("Clicked: %s", selector)
            return True
        except Exception as exc:
            logger.debug("human_click(%s) failed: %s", selector, exc)
            return False

    @staticmethod
    async def human_click_element(
        page: Page, element: ElementHandle
    ) -> bool:
        """Click an ElementHandle with human timing."""
        try:
            box = await element.bounding_box()
            if box:
                cx = box["x"] + box["width"] / 2 + random.uniform(-3, 3)
                cy = box["y"] + box["height"] / 2 + random.uniform(-2, 2)
                await HumanBehavior.move_mouse_to(page, cx, cy)
                await HumanBehavior.delay(0.3, 0.9)
            await element.click(delay=random.randint(60, 160))
            return True
        except Exception as exc:
            logger.debug("human_click_element failed: %s", exc)
            return False

    # ── Post-click behavior ───────────────────────────────────────────────

    @staticmethod
    async def post_click_behavior(page: Page) -> None:
        """
        After a navigation/click: scroll, read, maybe wander mouse.
        Mirrors the 'Post-Click Behavior' block from the design.
        """
        await HumanBehavior.delay(1.5, 4.0)          # wait / absorb page
        await HumanBehavior.random_mouse_wander(page, moves=random.randint(1, 3))
        await HumanBehavior.scroll_page(page)
        await HumanBehavior.simulate_reading(page)
        # Occasionally move mouse around again at end
        if random.random() < 0.4:
            await HumanBehavior.random_mouse_wander(page, moves=2)
