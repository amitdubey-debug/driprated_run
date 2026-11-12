"""
captcha_solver.py
-----------------
CapSolver API integration for automatically solving DataDome slider challenges.
Average solve time: 5–20 seconds.  Cost: ~$0.002 per solve.

Flow:
  1. Popup lands on kelkoo redirect → DataDome shows slider challenge
  2. get_captcha_url() extracts the geo.captcha-delivery.com URL from page HTML
  3. solve_datadome() submits to CapSolver, polls, returns solved cookie value
  4. inject_and_reload() sets datadome cookie + reloads → page redirects to goplaces
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Dict, List

from playwright.async_api import Page

logger = logging.getLogger(__name__)

_API = "https://api.capsolver.com"
_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_UA_FALLBACKS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
]


async def _post(endpoint: str, payload: dict) -> dict:
    """JSON POST to CapSolver API in a thread executor (non-blocking)."""
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{_API}/{endpoint}",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    loop = asyncio.get_event_loop()

    def _do() -> dict:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    try:
        return await loop.run_in_executor(None, _do)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode(errors="ignore")
        except Exception:
            body = ""
        raise RuntimeError(f"CapSolver HTTP {exc.code}: {body[:600]}") from exc
    except Exception as exc:
        raise RuntimeError(f"CapSolver HTTP error: {exc}") from exc


def _normalize_user_agent(user_agent: str) -> str:
    ua = (user_agent or "").strip()
    lowered = ua.lower()
    if not ua or "headless" in lowered or "playwright" in lowered:
        return _DEFAULT_UA
    if "chrome/" not in lowered:
        return _DEFAULT_UA
    version_match = re.search(r"chrome/(\d+)\.", lowered)
    if version_match:
        try:
            major = int(version_match.group(1))
            # CapSolver often rejects very new browser UAs; clamp to known-good fallbacks.
            if major < 122 or major > 124:
                return _DEFAULT_UA
        except ValueError:
            return _DEFAULT_UA
    return ua


def _ua_candidates(user_agent: str) -> List[str]:
    ordered = [_normalize_user_agent(user_agent), *_UA_FALLBACKS]
    dedup: List[str] = []
    seen = set()
    for ua in ordered:
        if ua not in seen:
            dedup.append(ua)
            seen.add(ua)
    return dedup


def _normalize_captcha_url(captcha_url: str) -> str:
    normalized = html.unescape((captcha_url or "").strip()).replace("&amp;", "&")
    # Some pages expose protocol-relative captcha URLs.
    if normalized.startswith("//"):
        normalized = f"https:{normalized}"
    return normalized


def _domain_candidates(current_url: str, configured_domain: Optional[str]) -> List[str]:
    """Build a safe, ordered domain list for DataDome cookie injection."""
    out: List[str] = []
    seen = set()

    def _add(domain: Optional[str]) -> None:
        if not domain:
            return
        d = domain.strip().lstrip(".").lower()
        if not d or d in seen or "." not in d:
            return
        out.append(d)
        seen.add(d)

    host = urllib.parse.urlparse(current_url or "").hostname or ""
    _add(host)

    # Include registrable parent candidates (e.g. uk-go.kelkoogroup.net -> kelkoogroup.net).
    if host:
        parts = host.split(".")
        for i in range(1, len(parts) - 1):
            _add(".".join(parts[i:]))

    _add(configured_domain)
    return out


def _proxy_parts(proxy: Optional[Dict]) -> Optional[Dict[str, str]]:
    if not proxy or not proxy.get("server"):
        return None

    parsed = urllib.parse.urlparse(proxy["server"])
    scheme = parsed.scheme or "http"
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return None

    username = proxy.get("username") or ""
    password = proxy.get("password") or ""
    auth = f"{username}:{password}@" if username and password else ""
    proxy_url = f"{scheme}://{auth}{host}:{port}"
    return {
        "scheme": scheme,
        "host": host,
        "port": str(port),
        "username": username,
        "password": password,
        "proxy_url": proxy_url,
    }


def _task_variants(website_url: str, captcha_url: str, ua: str, proxy: Optional[Dict]) -> List[Dict]:
    base = {
        "type": "DatadomeSliderTask",
        "websiteURL": website_url,
        "captchaUrl": captcha_url,
        "userAgent": ua,
    }
    variants = [base]

    proxy_info = _proxy_parts(proxy)
    if proxy_info:
        with_proxy_url = dict(base)
        with_proxy_url["proxy"] = proxy_info["proxy_url"]
        variants.append(with_proxy_url)

        with_proxy_fields = dict(base)
        with_proxy_fields["proxyType"] = proxy_info["scheme"]
        with_proxy_fields["proxyAddress"] = proxy_info["host"]
        with_proxy_fields["proxyPort"] = proxy_info["port"]
        if proxy_info["username"]:
            with_proxy_fields["proxyLogin"] = proxy_info["username"]
            with_proxy_fields["proxyPassword"] = proxy_info["password"]
        variants.append(with_proxy_fields)

    return variants


async def _create_datadome_task(
    api_key: str,
    website_url: str,
    captcha_url: str,
    user_agent: str,
    proxy: Optional[Dict],
) -> Optional[str]:
    decoded_captcha_url = _normalize_captcha_url(captcha_url)

    for ua in _ua_candidates(user_agent):
        for task_payload in _task_variants(website_url, decoded_captcha_url, ua, proxy):
            try:
                resp = await _post("createTask", {
                    "clientKey": api_key,
                    "task": task_payload,
                })
            except Exception as exc:
                logger.warning(
                    "CapSolver createTask failed: %s | website=%s | captcha=%s | ua=%s",
                    exc,
                    website_url[:120],
                    decoded_captcha_url[:120],
                    ua[:120],
                )
                continue

            if resp.get("errorId", 1) != 0:
                logger.warning("CapSolver error: %s", resp.get("errorDescription", "unknown"))
                continue

            task_id = resp.get("taskId")
            if task_id:
                return task_id

    return None


async def get_captcha_url(page: Page) -> Optional[str]:
    """
    Extract the DataDome captcha-delivery URL from the challenge page source.
    DataDome embeds this as an iframe src or JS variable.
    Returns None if not found.
    """
    try:
        html = await page.content()

        # If the current page/frame is already on captcha-delivery, use it directly.
        page_url = page.url or ""
        if "captcha-delivery.com/captcha/" in page_url:
            return _normalize_captcha_url(page_url)

        for frame in page.frames:
            frame_url = frame.url or ""
            if "captcha-delivery.com/captcha/" in frame_url:
                return _normalize_captcha_url(frame_url)

        # Try several patterns DataDome uses to embed the captcha URL
        patterns = [
            r'https://geo\.captcha-delivery\.com/captcha/\?[^\s"\'<\\]+',
            r'https://ct\.captcha-delivery\.com/captcha/\?[^\s"\'<\\]+',
            r'//geo\.captcha-delivery\.com/captcha/\?[^\s"\'<\\]+',
            r'//ct\.captcha-delivery\.com/captcha/\?[^\s"\'<\\]+',
            r'captchaUrl\s*[=:]\s*["\']([^"\']+captcha-delivery[^"\']+)["\']',
            r'src=["\']([^"\']+captcha-delivery\.com/captcha/[^"\']+)["\']',
            r'https:\\/\\/geo\.captcha-delivery\.com\\/captcha\\/\?[^"\'\s<\\]+',
            r'https:\\/\\/ct\.captcha-delivery\.com\\/captcha\\/\?[^"\'\s<\\]+',
        ]
        for pat in patterns:
            m = re.search(pat, html)
            if m:
                raw = m.group(1) if m.lastindex else m.group(0)
                # Handle JSON-escaped form: https:\/\/geo.captcha-delivery.com\/...
                raw = raw.replace("\\/", "/")
                return _normalize_captcha_url(raw)

    except Exception as exc:
        logger.debug("captcha URL extraction error: %s", exc)
    return None


async def solve_datadome(
    api_key: str,
    website_url: str,
    captcha_url: str,
    user_agent: str = _DEFAULT_UA,
    proxy: Optional[Dict] = None,
) -> Optional[str]:
    """
    Submit DataDome slider to CapSolver and return the solved `datadome` cookie value.

    Args:
        api_key:     CapSolver API key (CAPSOLVER_API_KEY in .env)
        website_url: URL where the DataDome challenge was triggered (popup.url)
        captcha_url: geo.captcha-delivery.com URL extracted from the page
        user_agent:  Browser UA to pass to CapSolver (should match popup UA)

    Returns:
        Solved datadome cookie string, or None on failure.
    """
    task_id = await _create_datadome_task(
        api_key=api_key,
        website_url=website_url,
        captcha_url=captcha_url,
        user_agent=user_agent,
        proxy=proxy,
    )
    if not task_id:
        logger.warning("CapSolver: unable to create DataDome task after retries")
        return None

    logger.info("CapSolver task created (id=%s) — polling for solution…", task_id)

    for tick in range(30):  # up to 90 s (3 s × 30)
        await asyncio.sleep(3)
        try:
            result = await _post("getTaskResult", {
                "clientKey": api_key,
                "taskId": task_id,
            })
        except Exception as exc:
            logger.debug("CapSolver poll error (tick %d): %s", tick, exc)
            continue

        status = result.get("status")
        if status == "ready":
            cookie = result.get("solution", {}).get("cookie", "")
            if cookie:
                logger.info("CapSolver solved in ~%ds — cookie obtained", (tick + 1) * 3)
                return cookie
            logger.warning("CapSolver status=ready but no cookie: %s", result)
            return None

        if result.get("errorId", 0) != 0:
            logger.warning("CapSolver solve error: %s", result.get("errorDescription"))
            return None
        # status == "processing" → keep polling

    logger.warning("CapSolver timed out after 90 s")
    return None


async def inject_and_reload(
    page: Page,
    cookie_value: str,
    domain: str = "uk-go.kelkoogroup.net",
) -> bool:
    """
    Inject the solved datadome cookie into the page context then reload.
    DataDome will recognise the valid cookie and proceed with the redirect.
    """
    try:
        candidates = _domain_candidates(page.url, domain)
        added = 0
        for d in candidates:
            for cookie_domain in (d, f".{d}"):
                try:
                    await page.context.add_cookies([{
                        "name": "datadome",
                        "value": cookie_value,
                        "domain": cookie_domain,
                        "path": "/",
                        "secure": True,
                        "httpOnly": False,
                        "sameSite": "Lax",
                    }])
                    added += 1
                except Exception as cookie_exc:
                    logger.debug("Cookie inject skipped for %s: %s", cookie_domain, cookie_exc)

        if added == 0:
            logger.warning("DataDome cookie injection failed for all domain candidates: %s", candidates)
            return False

        await page.reload(wait_until="domcontentloaded", timeout=20_000)
        logger.info("DataDome cookie injected on %d domain variant(s) — page reloaded", added)
        return True
    except Exception as exc:
        logger.warning("Cookie injection failed: %s", exc)
        return False
