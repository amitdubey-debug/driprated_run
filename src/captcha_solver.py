"""
captcha_solver.py
-----------------
CapSolver API integration for automatically solving DataDome slider challenges.

Flow:
  1. Popup lands on kelkoo redirect -> DataDome shows slider challenge
  2. get_captcha_url() extracts the captcha-delivery.com URL from page HTML
  3. solve_datadome() submits one validated CapSolver task and polls for result
  4. inject_and_reload() sets the datadome cookie and reloads the page

Important:
  - The browser context and CapSolver task must use the SAME sticky proxy.
  - The userAgent sent to CapSolver must exactly match navigator.userAgent.
  - The captcha URL must contain t=fe. t=bv means the proxy IP is banned.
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
from typing import Dict, Optional

from playwright.async_api import Page


logger = logging.getLogger(__name__)


_API = "https://api.capsolver.com"

# CapSolver currently supports Chrome 140-155 user agents for DataDome.
_SUPPORTED_CHROME_MAJOR_MIN = 140
_SUPPORTED_CHROME_MAJOR_MAX = 155


async def _post(endpoint: str, payload: dict) -> dict:
    """JSON POST to CapSolver API in a thread executor (non-blocking)."""
    body = json.dumps(payload).encode()

    request = urllib.request.Request(
        f"{_API}/{endpoint}",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    loop = asyncio.get_event_loop()

    def _do() -> dict:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())

    try:
        return await loop.run_in_executor(None, _do)

    except urllib.error.HTTPError as exc:
        response_body = ""

        try:
            response_body = exc.read().decode(errors="ignore")
        except Exception:
            pass

        raise RuntimeError(
            f"CapSolver HTTP {exc.code}: {response_body[:1000]}"
        ) from exc

    except Exception as exc:
        raise RuntimeError(f"CapSolver HTTP error: {exc}") from exc


def _validate_user_agent(user_agent: str) -> str:
    """
    Validate and return the browser's actual user agent.

    CapSolver requires the userAgent sent to its API to exactly match the
    userAgent used to load the target website. Never rewrite or downgrade it.
    """
    user_agent = (user_agent or "").strip()

    if not user_agent:
        raise ValueError(
            "A real browser user agent is required for DataDome; got an empty UA."
        )

    lowered = user_agent.lower()

    if "headless" in lowered or "playwright" in lowered:
        raise ValueError(
            "Headless/Playwright user agent cannot be sent to CapSolver. "
            "Configure the browser context with a real, supported Chrome UA."
        )

    if "chrome/" not in lowered:
        raise ValueError(f"Unsupported non-Chrome user agent: {user_agent}")

    version_match = re.search(r"chrome/(\d+)\.", lowered)

    if not version_match:
        raise ValueError(
            f"Unable to determine Chrome version from user agent: {user_agent}"
        )

    try:
        chrome_major = int(version_match.group(1))
    except ValueError as exc:
        raise ValueError(
            f"Invalid Chrome version in user agent: {user_agent}"
        ) from exc

    if not (
        _SUPPORTED_CHROME_MAJOR_MIN
        <= chrome_major
        <= _SUPPORTED_CHROME_MAJOR_MAX
    ):
        raise ValueError(
            f"Chrome {chrome_major} is outside CapSolver's supported range "
            f"{_SUPPORTED_CHROME_MAJOR_MIN}-{_SUPPORTED_CHROME_MAJOR_MAX}: "
            f"{user_agent}"
        )

    return user_agent


def _normalize_captcha_url(captcha_url: str) -> str:
    """Decode HTML entities and normalize protocol-relative captcha URLs."""
    normalized = html.unescape((captcha_url or "").strip())
    normalized = normalized.replace("&amp;", "&")

    if normalized.startswith("//"):
        normalized = f"https:{normalized}"

    return normalized


def _validate_captcha_url(captcha_url: str) -> str:
    """
    Validate the DataDome captcha URL before submitting it to CapSolver.

    CapSolver requires t=fe for a solvable challenge.
    t=bv means the proxy IP is banned and must be rotated.
    """
    captcha_url = _normalize_captcha_url(captcha_url)

    if "captcha-delivery.com/captcha/" not in captcha_url:
        raise ValueError(
            f"URL is not a DataDome captcha URL: {captcha_url[:300]}"
        )

    parsed_url = urllib.parse.urlparse(captcha_url)
    query_parameters = urllib.parse.parse_qs(parsed_url.query)

    challenge_type = (query_parameters.get("t") or [""])[0].lower()

    if challenge_type == "bv":
        raise RuntimeError(
            "DataDome challenge has t=bv: the proxy IP is banned by DataDome. "
            "Rotate to a new sticky proxy IP before retrying."
        )

    if challenge_type != "fe":
        raise ValueError(
            "DataDome challenge is not solvable: expected t=fe, "
            f"got t={challenge_type!r}. Recapture the live challenge URL."
        )

    return captcha_url


def _domain_candidates(
    current_url: str,
    configured_domain: Optional[str],
) -> list[str]:
    """Build a safe, ordered domain list for DataDome cookie injection."""
    candidates: list[str] = []
    seen_domains: set[str] = set()

    def _add(domain: Optional[str]) -> None:
        if not domain:
            return

        cleaned = domain.strip().lstrip(".").lower()

        if not cleaned or cleaned in seen_domains or "." not in cleaned:
            return

        candidates.append(cleaned)
        seen_domains.add(cleaned)

    hostname = urllib.parse.urlparse(current_url or "").hostname or ""
    _add(hostname)

    # Include registrable parent candidates, e.g.
    # it-go.kelkoogroup.net -> kelkoogroup.net
    if hostname:
        hostname_parts = hostname.split(".")

        for index in range(1, len(hostname_parts) - 1):
            _add(".".join(hostname_parts[index:]))

    _add(configured_domain)

    return candidates


def _proxy_parts(proxy: Optional[Dict]) -> Optional[Dict[str, str]]:
    """
    Convert a Playwright proxy configuration into a CapSolver proxy URL.

    Expected input:
        {
            "server": "http://proxy-host:port",
            "username": "optional-user",
            "password": "optional-password",
        }

    Output:
        http://user:password@host:port
    """
    if not proxy or not proxy.get("server"):
        return None

    parsed_proxy = urllib.parse.urlparse(proxy["server"])

    scheme = parsed_proxy.scheme or "http"
    host = parsed_proxy.hostname
    port = parsed_proxy.port

    if not host or not port:
        return None

    username = proxy.get("username") or ""
    password = proxy.get("password") or ""

    # URL-encode credentials so special characters do not break the proxy URL.
    encoded_username = urllib.parse.quote(username, safe="")
    encoded_password = urllib.parse.quote(password, safe="")

    credentials = ""
    if encoded_username and encoded_password:
        credentials = f"{encoded_username}:{encoded_password}@"

    proxy_url = f"{scheme}://{credentials}{host}:{port}"

    return {
        "scheme": scheme,
        "host": host,
        "port": str(port),
        "username": username,
        "password": password,
        "proxy_url": proxy_url,
    }


def _redact_proxy_url(proxy_url: str) -> str:
    """Mask proxy credentials before logging."""
    return re.sub(r"(//)([^:/@]+):([^@]+)@", r"\1<redacted>@", proxy_url)


def _build_datadome_task(
    website_url: str,
    captcha_url: str,
    user_agent: str,
    proxy: Optional[Dict],
) -> Dict[str, str]:
    """
    Build exactly one valid DatadomeSliderTask payload.

    CapSolver requires:
      - a proxy
      - the exact browser user agent
      - a captchaUrl containing t=fe
    """
    proxy_info = _proxy_parts(proxy)

    if not proxy_info:
        raise ValueError(
            "DatadomeSliderTask requires a proxy, but no usable proxy was supplied."
        )

    task = {
        "type": "DatadomeSliderTask",
        "websiteURL": website_url,
        "captchaUrl": captcha_url,
        "userAgent": user_agent,
        "proxy": proxy_info["proxy_url"],
    }

    logger.info(
        "CapSolver DataDome task prepared | proxy=%s | ua=%s | captcha=%s",
        _redact_proxy_url(proxy_info["proxy_url"]),
        user_agent,
        captcha_url[:250],
    )

    return task


async def _create_datadome_task(
    api_key: str,
    website_url: str,
    captcha_url: str,
    user_agent: str,
    proxy: Optional[Dict],
) -> str:
    """
    Create one CapSolver DataDome task.

    Raises a descriptive error instead of silently retrying obsolete
    user agents or invalid proxy payload variants.
    """
    validated_user_agent = _validate_user_agent(user_agent)
    validated_captcha_url = _validate_captcha_url(captcha_url)

    task = _build_datadome_task(
        website_url=website_url,
        captcha_url=validated_captcha_url,
        user_agent=validated_user_agent,
        proxy=proxy,
    )

    payload = {
        "clientKey": api_key,
        "task": task,
    }

    try:
        response = await _post("createTask", payload)

    except Exception as exc:
        error_text = str(exc)

        logger.error(
            "CapSolver createTask request failed: %s | captcha_url=%s | ua=%s",
            error_text,
            validated_captcha_url[:300],
            validated_user_agent,
        )

        if "ERROR_PROXY_CONNECT_REFUSED" in error_text:
            logger.error(
                "CapSolver could not connect to the supplied proxy. Check that: "
                "1) the proxy is publicly reachable; "
                "2) the protocol is correct (http/https/socks5); "
                "3) the username/password are correct and URL-safe; "
                "4) the proxy provider allows CapSolver outbound connections; "
                "5) the same sticky proxy is used by both Playwright and CapSolver."
            )

        raise

    if response.get("errorId", 1) != 0:
        error_code = response.get("errorCode")
        error_description = response.get("errorDescription", "unknown")

        logger.error(
            "CapSolver rejected DataDome task: %s (%s) | payload=%s",
            error_description,
            error_code,
            json.dumps(
                {
                    **task,
                    "proxy": _redact_proxy_url(task["proxy"]),
                },
                default=str,
            )[:1500],
        )

        raise RuntimeError(
            f"CapSolver createTask failed: {error_code}: {error_description}"
        )

    task_id = response.get("taskId")

    if not task_id:
        raise RuntimeError(f"CapSolver returned no taskId: {response}")

    return task_id


async def get_captcha_url(page: Page) -> Optional[str]:
    """
    Extract the DataDome captcha-delivery URL from the challenge page source.

    DataDome may embed this URL in an iframe src, JavaScript variable, or the
    URL of the current challenge frame.
    """
    try:
        page_html = await page.content()

        page_url = page.url or ""

        if "captcha-delivery.com/captcha/" in page_url:
            return _normalize_captcha_url(page_url)

        for frame in page.frames:
            frame_url = frame.url or ""

            if "captcha-delivery.com/captcha/" in frame_url:
                return _normalize_captcha_url(frame_url)

        patterns = [
            r"https://geo\.captcha-delivery\.com/captcha/\?[^\s\"'<\\]+",
            r"https://ct\.captcha-delivery\.com/captcha/\?[^\s\"'<\\]+",
            r"//geo\.captcha-delivery\.com/captcha/\?[^\s\"'<\\]+",
            r"//ct\.captcha-delivery\.com/captcha/\?[^\s\"'<\\]+",
            r"captchaUrl\s*[=:]\s*[\"']([^\"']+captcha-delivery[^\"']+)[\"']",
            r"src=[\"']([^\"']+captcha-delivery\.com/captcha/[^\"']+)[\"']",
            r"https:\\/\\/geo\.captcha-delivery\.com\\/captcha\\/\?[^\"'\s<\\]+",
            r"https:\\/\\/ct\.captcha-delivery\.com\\/captcha\\/\?[^\"'\s<\\]+",
        ]

        for pattern in patterns:
            match = re.search(pattern, page_html)

            if not match:
                continue

            raw_url = match.group(1) if match.lastindex else match.group(0)
            raw_url = raw_url.replace("\\/", "/")

            return _normalize_captcha_url(raw_url)

    except Exception as exc:
        logger.debug("captcha URL extraction error: %s", exc)

    return None


async def solve_datadome(
    api_key: str,
    website_url: str,
    captcha_url: str,
    user_agent: str,
    proxy: Optional[Dict] = None,
) -> Optional[str]:
    """
    Submit one DataDome slider task to CapSolver and return the solved
    `datadome` cookie value.

    Args:
        api_key: CapSolver API key.
        website_url: URL where the DataDome challenge was triggered.
        captcha_url: captcha-delivery.com URL extracted from the challenge page.
        user_agent: The actual browser UA used to load the challenge page.
        proxy: Playwright proxy configuration:
               {"server": "...", "username": "...", "password": "..."}.

    Returns:
        The solved datadome cookie string, or None on failure.
    """
    try:
        task_id = await _create_datadome_task(
            api_key=api_key,
            website_url=website_url,
            captcha_url=captcha_url,
            user_agent=user_agent,
            proxy=proxy,
        )

    except Exception as exc:
        logger.error("CapSolver DataDome task creation failed: %s", exc)
        return None

    logger.info(
        "CapSolver DataDome task created (id=%s); polling for solution...",
        task_id,
    )

    for tick in range(30):  # Up to 90 seconds: 30 polls x 3 seconds.
        await asyncio.sleep(3)

        try:
            result = await _post(
                "getTaskResult",
                {
                    "clientKey": api_key,
                    "taskId": task_id,
                },
            )

        except Exception as exc:
            logger.debug("CapSolver poll error (tick %d): %s", tick, exc)
            continue

        if result.get("errorId", 0) != 0:
            logger.error(
                "CapSolver solve error: %s (%s)",
                result.get("errorDescription", "unknown"),
                result.get("errorCode"),
            )
            return None

        status = result.get("status")

        if status == "ready":
            cookie = result.get("solution", {}).get("cookie", "")

            if cookie:
                logger.info(
                    "CapSolver solved DataDome in ~%d seconds; cookie obtained.",
                    (tick + 1) * 3,
                )
                return cookie

            logger.error(
                "CapSolver returned status=ready but no cookie: %s", result
            )
            return None

        if status == "failed":
            logger.error("CapSolver task failed: %s", result)
            return None

        # status == "processing": continue polling.

    logger.error("CapSolver DataDome solve timed out after 90 seconds.")
    return None


async def inject_and_reload(
    page: Page,
    cookie_value: str,
    domain: str = "uk-go.kelkoogroup.net",
) -> bool:
    """
    Inject the solved datadome cookie into the browser context and reload.

    DataDome should recognize the valid cookie and allow the page to proceed.
    """
    try:
        candidates = _domain_candidates(page.url, domain)
        added = 0

        for candidate_domain in candidates:
            for cookie_domain in (candidate_domain, f".{candidate_domain}"):
                try:
                    await page.context.add_cookies(
                        [
                            {
                                "name": "datadome",
                                "value": cookie_value,
                                "domain": cookie_domain,
                                "path": "/",
                                "secure": True,
                                "httpOnly": False,
                                "sameSite": "Lax",
                            }
                        ]
                    )
                    added += 1

                except Exception as cookie_exc:
                    logger.debug(
                        "Cookie injection skipped for %s: %s",
                        cookie_domain,
                        cookie_exc,
                    )

        if added == 0:
            logger.error(
                "DataDome cookie injection failed for all domain candidates: %s",
                candidates,
            )
            return False

        await page.reload(wait_until="domcontentloaded", timeout=20_000)

        logger.info(
            "DataDome cookie injected on %d domain variant(s); page reloaded.",
            added,
        )
        return True

    except Exception as exc:
        logger.error("DataDome cookie injection failed: %s", exc)
        return False