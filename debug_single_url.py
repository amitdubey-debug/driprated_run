"""
debug_single_url.py
-------------------
Run one explicit URL with deep diagnostics:
- detailed log file for each stage
- screenshots at key checkpoints
- challenge detection (Cloudflare Turnstile and DataDome)
- final redirect status

Usage:
  source .venv/bin/activate
  python debug_single_url.py --url "https://uk-go.kelkoogroup.net/..."
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import random
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page, async_playwright

from config.settings import Settings
from src.captcha_solver import get_captcha_url, inject_and_reload, solve_datadome


async def _challenge_kind(page: Page, body_text: str = "") -> Optional[str]:
    """Return the visible challenge type without interacting with it."""
    body_l = (body_text or "").lower()
    try:
        title_l = (await page.title()).lower()
    except Exception:
        title_l = ""

    try:
        frame_urls = " ".join(frame.url.lower() for frame in page.frames)
    except Exception:
        frame_urls = ""

    cloudflare_markers = (
        "verify you are human",
        "confirm that you are not a robot",
        "confirm you are not a robot",
        "cf-turnstile",
        "challenges.cloudflare.com",
    )
    if (
        any(marker in body_l for marker in cloudflare_markers)
        or any(marker in title_l for marker in ("just a moment", "attention required"))
        or "challenges.cloudflare.com" in frame_urls
    ):
        return "cloudflare_turnstile"

    datadome_markers = (
        "slide right to secure your access",
        "captcha-delivery.com/captcha/",
        "datadome",
    )
    current_l = page.url.lower()
    if any(marker in body_l for marker in datadome_markers) or "captcha-delivery.com/captcha/" in current_l:
        return "datadome"

    if any(marker in body_l for marker in ("press & hold", "press and hold", "before we continue")):
        return "press_hold"
    return None


async def _wait_for_manual_clearance(
    page: Page,
    challenge_kind: str,
    timeout_sec: int,
    logger: logging.Logger,
) -> bool:
    """Wait for a person to clear a visible challenge in the same browser page."""
    if timeout_sec <= 0:
        return False

    logger.warning(
        "MANUAL ACTION: complete the %s challenge in the visible browser; waiting up to %d seconds",
        challenge_kind,
        timeout_sec,
    )
    for elapsed in range(timeout_sec):
        await asyncio.sleep(1)
        if page.is_closed():
            logger.warning("browser page was closed during manual verification")
            return False
        try:
            body = await page.inner_text("body")
        except Exception:
            body = ""
        remaining = await _challenge_kind(page, body)
        if remaining != challenge_kind:
            logger.info("manual challenge cleared after %d seconds", elapsed + 1)
            return True
        if (elapsed + 1) % 15 == 0:
            logger.info("still waiting for manual verification (%d seconds elapsed)", elapsed + 1)
    logger.warning("manual verification was not cleared within %d seconds", timeout_sec)
    return False


def _load_residential_proxy() -> Optional[Dict]:
    proxy_file = Path("residential_proxies.txt")
    if not proxy_file.exists():
        return None

    for raw in proxy_file.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        p = urlparse(line)
        if not p.scheme or not p.hostname or not p.port:
            continue
        out: Dict[str, str] = {"server": f"{p.scheme}://{p.hostname}:{p.port}"}
        if p.username:
            out["username"] = p.username
        if p.password:
            out["password"] = p.password
        return out
    return None


def _setup_logger(ts: str) -> tuple[logging.Logger, Path]:
    log_dir = Path("data/logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"single_url_debug_{ts}.log"

    logger = logging.getLogger("single_url_debug")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)

    sh = logging.StreamHandler()
    sh.setLevel(logging.INFO)
    sh.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger, log_path


async def _shot(page: Page, shot_dir: Path, idx: int, name: str, logger: logging.Logger) -> int:
    safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name).strip("_") or "step"
    path = shot_dir / f"{idx:02d}_{safe_name}.png"
    try:
        await page.screenshot(path=str(path), full_page=True)
        logger.info("snapshot saved: %s", path)
    except Exception as exc:
        logger.warning("snapshot failed at step %d (%s): %s", idx, safe_name, exc)
    return idx + 1


async def _try_press_hold(page: Page, logger: logging.Logger, shot_dir: Path, idx: int) -> tuple[bool, int]:
    """
    Attempt to solve merchant-side "Press & Hold" gates by holding the CTA.
    Returns (solved_or_progressed, new_snapshot_index).
    """
    selectors = [
        "button:has-text('Press & Hold')",
        "button:has-text('Press and Hold')",
        "[role='button']:has-text('Press & Hold')",
        "[role='button']:has-text('Press and Hold')",
        "text=Press & Hold",
        "text=Press and Hold",
    ]

    max_attempts = 2
    hold_sec = 10.0

    async def _locate_target() -> tuple[Optional[str], Optional[object], Optional[dict]]:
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
        idx = await _shot(page, shot_dir, idx, f"press_hold_attempt_{attempt}_before", logger)

        frame_label, handle, box = await _locate_target()
        if not handle or not box:
            logger.warning("press-hold attempt %d: button not found", attempt)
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

        logger.info(
            "press-hold attempt %d: mouse hold on %s (%.1f, %.1f) hold=%.2fs",
            attempt,
            frame_label,
            cx,
            cy,
            hold_sec,
        )

        try:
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
            logger.warning("press-hold attempt %d mouse flow failed: %s", attempt, exc)
            try:
                await handle.click(delay=140)
                await asyncio.sleep(0.8)
            except Exception:
                pass

        idx = await _shot(page, shot_dir, idx, f"press_hold_attempt_{attempt}_after_mouse", logger)

        try:
            body = (await page.inner_text("body") or "").lower()
        except Exception:
            body = ""

        still_gated = any(k in body for k in [
            "press & hold",
            "press and hold",
            "before we continue",
            "confirm you are a human",
        ])
        if not still_gated:
            idx = await _shot(page, shot_dir, idx, f"press_hold_attempt_{attempt}_cleared", logger)
            logger.info("press-hold gate appears cleared after attempt %d (mouse method)", attempt)
            return True, idx

        # Alternate method in same attempt: dispatch pointer events directly on button.
        try:
            logger.info("press-hold attempt %d: trying JS pointer hold fallback for 10.0s", attempt)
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
            logger.warning("press-hold attempt %d JS fallback failed: %s", attempt, exc)

        idx = await _shot(page, shot_dir, idx, f"press_hold_attempt_{attempt}_after_js", logger)

        try:
            body = (await page.inner_text("body") or "").lower()
        except Exception:
            body = ""
        still_gated = any(k in body for k in [
            "press & hold",
            "press and hold",
            "before we continue",
            "confirm you are a human",
        ])
        if not still_gated:
            logger.info("press-hold gate appears cleared after attempt %d (JS method)", attempt)
            return True, idx

        logger.info("press-hold gate still visible after attempt %d", attempt)

    return False, idx


async def _run(url: str, timeout_sec: int, observe_sec: int, manual_wait_sec: int) -> int:
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    logger, log_path = _setup_logger(ts)

    shot_dir = Path("data/screenshots") / f"single_url_debug_{ts}"
    shot_dir.mkdir(parents=True, exist_ok=True)

    settings = Settings()
    proxy = _load_residential_proxy()
    proxy_label = proxy["server"] if proxy else "direct"
    logger.info("starting single URL debug")
    logger.info("target url: %s", url)
    logger.info("proxy: %s", proxy_label)
    logger.info("capsolver key present: %s", bool(settings.capsolver_api_key))

    final_status = "unknown"
    final_url = ""
    captcha_status = "none"
    captcha_url = ""
    shot_i = 1
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            channel="chrome",
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )

        context_kwargs = {
            "viewport": {"width": 1440, "height": 900},
        }
        if proxy:
            context_kwargs["proxy"] = proxy

        context: BrowserContext = await browser.new_context(**context_kwargs)
        page = await context.new_page()

        try:
            logger.info("navigating to url")
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            shot_i = await _shot(page, shot_dir, shot_i, "initial_landing", logger)

            max_ticks = max(30, timeout_sec)
            host = (urlparse(url).hostname or "").lower()
            inject_domain = host or "uk-go.kelkoogroup.net"

            for tick in range(max_ticks):
                await asyncio.sleep(1)
                current = page.url
                current_l = current.lower()

                try:
                    body = await page.inner_text("body")
                except Exception:
                    body = ""

                body_l = (body or "").lower()
                challenge_kind = await _challenge_kind(page, body)

                if tick % 5 == 0:
                    logger.info("tick=%02d current=%s", tick + 1, current[:220])

                if "kelkoogroup.net" not in current_l and len(current) > 12:
                    if challenge_kind == "cloudflare_turnstile":
                        final_url = current
                        logger.warning("Cloudflare human-verification challenge detected at merchant URL")
                        shot_i = await _shot(page, shot_dir, shot_i, "cloudflare_turnstile", logger)
                        cleared = await _wait_for_manual_clearance(
                            page,
                            "cloudflare_turnstile",
                            manual_wait_sec,
                            logger,
                        )
                        if cleared:
                            final_status = "redirected_after_manual_verification"
                            final_url = page.url
                            captcha_status = "manually_cleared"
                            shot_i = await _shot(page, shot_dir, shot_i, "manual_verification_cleared", logger)
                        else:
                            final_status = "cloudflare_turnstile"
                            captcha_status = "cloudflare_turnstile"
                        break

                    if challenge_kind == "press_hold":
                        logger.warning("merchant press-and-hold challenge detected at redirected URL")
                        shot_i = await _shot(page, shot_dir, shot_i, "merchant_press_hold", logger)
                        final_status = "merchant_press_hold"
                        final_url = current
                        captcha_status = "press_hold"
                        break

                    final_status = "redirected"
                    final_url = current
                    logger.info("redirect detected: %s", final_url)
                    shot_i = await _shot(page, shot_dir, shot_i, "redirected", logger)
                    break

                has_challenge_text = challenge_kind == "datadome"
                has_challenge_url = "captcha-delivery.com/captcha/" in current_l

                if captcha_status == "none" and (has_challenge_text or has_challenge_url):
                    captcha_status = "seen"
                    logger.info("captcha challenge detected")
                    shot_i = await _shot(page, shot_dir, shot_i, "captcha_detected", logger)

                if captcha_status in ("seen", "no_url") and settings.capsolver_api_key:
                    resolved = await get_captcha_url(page)
                    if not resolved and has_challenge_url:
                        resolved = current
                    if resolved:
                        captcha_url = resolved
                        captcha_status = "calling"
                        logger.info("calling capsolver with captcha url")
                        logger.debug("captcha_url=%s", captcha_url)

                        try:
                            ua = await page.evaluate("() => navigator.userAgent")
                        except Exception:
                            ua = ""

                        cookie_val = await solve_datadome(
                            api_key=settings.capsolver_api_key,
                            website_url=current,
                            captcha_url=captcha_url,
                            user_agent=ua,
                            proxy=proxy,
                        )
                        if cookie_val:
                            captcha_status = "solved"
                            logger.info("capsolver returned cookie; injecting and reloading")
                            ok = await inject_and_reload(page, cookie_val, domain=inject_domain)
                            logger.info("inject_and_reload result: %s", ok)
                            shot_i = await _shot(page, shot_dir, shot_i, "post_inject_reload", logger)
                        else:
                            captcha_status = "failed"
                            logger.warning("capsolver returned no cookie")
                            shot_i = await _shot(page, shot_dir, shot_i, "capsolver_failed", logger)
                    else:
                        captcha_status = "no_url"
                        logger.warning("challenge seen but captcha url not found yet")

            else:
                final_status = "timeout"
                final_url = page.url
                logger.warning("timeout reached while waiting for redirect")
                shot_i = await _shot(page, shot_dir, shot_i, "timeout", logger)

            if observe_sec > 0:
                logger.info(
                    "keeping the same page open for %d seconds (no tab/page switching)",
                    observe_sec,
                )
                await asyncio.sleep(observe_sec)
                final_url = page.url
                try:
                    final_body = await page.inner_text("body")
                except Exception:
                    final_body = ""
                final_challenge = await _challenge_kind(page, final_body)
                if final_challenge:
                    final_status = final_challenge
                    captcha_status = final_challenge
                elif final_status in {"cloudflare_turnstile", "merchant_press_hold"}:
                    final_status = "redirected_after_manual_verification"
                    captcha_status = "manually_cleared"
                shot_i = await _shot(page, shot_dir, shot_i, "after_observation", logger)

            summary = {
                "status": final_status,
                "final_url": final_url,
                "captcha_status": captcha_status,
                "captcha_url": captcha_url,
                "log_file": str(log_path),
                "snapshot_dir": str(shot_dir),
            }
            logger.info("summary: %s", json.dumps(summary, ensure_ascii=True))
            print(json.dumps(summary, ensure_ascii=True, indent=2))

            if final_status in {"redirected", "redirected_after_manual_verification"}:
                return 0
            return 2

        finally:
            await context.close()
            await browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Single URL captcha/redirect debug runner")
    parser.add_argument("--url", required=True, help="Exact URL to open")
    parser.add_argument("--timeout", type=int, default=120, help="Max wait seconds")
    parser.add_argument(
        "--observe",
        type=int,
        default=30,
        help="Seconds to keep the same page open after reaching a final state",
    )
    parser.add_argument(
        "--manual-wait",
        type=int,
        default=0,
        help="Seconds to wait for you to clear a visible challenge manually",
    )
    args = parser.parse_args()

    exit_code = asyncio.run(
        _run(
            args.url,
            args.timeout,
            max(0, args.observe),
            max(0, args.manual_wait),
        )
    )
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
