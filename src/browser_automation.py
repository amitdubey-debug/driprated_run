"""
browser_automation.py
---------------------
Playwright wrapper that:
  - Launches a real (non-headless) Chromium with a persistent context
  - Injects stealth patches on every new page to defeat bot detection
  - Applies proxy, viewport, locale, UA from the given profile fingerprint
  - Exposes a simple Page factory used by tasks
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PWTimeout,
    async_playwright,
)

from src.browser_profiles import BrowserProfiles

logger = logging.getLogger(__name__)

_CHROME_MAJOR_RE = re.compile(r"(?:Chrome|HeadlessChrome)/(\d+)\.", re.IGNORECASE)

# â”€â”€ Stealth init script â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Injected into every page before any site JS runs.
# Removes the most common Playwright/Chromium fingerprints.
_STEALTH_SCRIPT = """
(() => {
  // 1. Remove webdriver flag
  try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  } catch(_) {}

  // 2. Restore chrome runtime (removed by Playwright)
  if (!window.chrome) window.chrome = {};
  if (!window.chrome.runtime) {
    window.chrome.runtime = {
      PlatformOs: { MAC:'mac', WIN:'win', ANDROID:'android', CROS:'cros', LINUX:'linux' },
      PlatformArch: { ARM:'arm', X86_32:'x86-32', X86_64:'x86-64' },
    };
  }

  // 3. Realistic navigator.plugins (empty plugins = obvious headless)
  try {
    const pArray = [
      { name:'Chrome PDF Plugin',  filename:'internal-pdf-viewer',        description:'Portable Document Format' },
      { name:'Chrome PDF Viewer',  filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai', description:'' },
      { name:'Native Client',      filename:'internal-nacl-plugin',        description:'' },
    ];
    Object.defineProperty(navigator, 'plugins', {
      get: () => { Object.setPrototypeOf(pArray, PluginArray.prototype); return pArray; },
      configurable: true,
    });
  } catch(_) {}

  // 4. Languages
  try {
    Object.defineProperty(navigator, 'languages', {
      get: () => ['en-US', 'en'],
      configurable: true,
    });
  } catch(_) {}

  // 5. Realistic hardware metrics
  try {
    Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8, configurable: true });
  } catch(_) {}
  try {
    if ('deviceMemory' in navigator)
      Object.defineProperty(navigator, 'deviceMemory', { get: () => 8, configurable: true });
  } catch(_) {}

  // 6. Permissions API â€” return realistic permission state
  try {
    const origQuery = window.navigator.permissions.query.bind(window.navigator.permissions);
    window.navigator.permissions.query = (p) =>
      p.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : origQuery(p);
  } catch(_) {}

  // 7. Mask automation-specific properties
  try { delete window.__playwright; }  catch(_) {}
  try { delete window.__pw_manual; }   catch(_) {}
  try { delete window.playwright; }    catch(_) {}

  // 8. Realistic screen properties
  try {
    Object.defineProperty(screen, 'colorDepth', { get: () => 24, configurable: true });
    Object.defineProperty(screen, 'pixelDepth',  { get: () => 24, configurable: true });
  } catch(_) {}
})();
"""


class BrowserAutomation:
    """
    Manages the lifecycle of a single Playwright browser context
    tied to one profile + one proxy.
    """

    def __init__(
        self,
        settings,
        profile_id: str,
        profiles: BrowserProfiles,
        proxy: Optional[Dict[str, str]] = None,
    ) -> None:
        self.settings = settings
        self.profile_id = profile_id
        self.profiles = profiles
        self.proxy = proxy

        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._window_lock = asyncio.Lock()
        self._window_warning_logged = False

    def _background_windows_enabled(self) -> bool:
        return (
            getattr(self.settings, "background_browser_windows", False)
            and not self.settings.headless
            and self.settings.browser_type == "chromium"
        )

    async def _set_window_state(self, page: Page, state: str, timeout_sec: float = 3) -> bool:
        """Change only the window belonging to this page, never other Chrome instances."""
        if not self._background_windows_enabled():
            return True

        async def apply():
            async with self._window_lock:
                context = page.context
                if state == "minimized" and getattr(context, "_manual_verification_visible", False):
                    return True
                cdp = await context.new_cdp_session(page)
                try:
                    window = await cdp.send("Browser.getWindowForTarget")
                    if state == "minimized" and getattr(context, "_manual_verification_visible", False):
                        return True
                    await cdp.send("Browser.setWindowBounds", {
                        "windowId": window["windowId"], "bounds": {"windowState": state},
                    })
                    if state == "normal":
                        confirmed = await cdp.send("Browser.getWindowForTarget")
                        if confirmed.get("bounds", {}).get("windowState") not in (
                            "normal", "maximized", "fullscreen",
                        ):
                            raise RuntimeError("Verification window restore was not confirmed")
                    return True
                finally:
                    try:
                        await asyncio.wait_for(cdp.detach(), timeout=1)
                    except Exception:
                        pass

        try:
            return await asyncio.wait_for(apply(), timeout=timeout_sec)
        except Exception as exc:
            if state == "normal" or not self._window_warning_logged:
                logger.warning("Browser window control failed | profile=%s state=%s error=%s",
                               self.profile_id, state, type(exc).__name__)
                self._window_warning_logged = True
            return False

    async def minimize_window(self, page: Page) -> None:
        await self._set_window_state(page, "minimized")

    async def _configure_window_visibility(self, context: BrowserContext) -> None:
        if not self._background_windows_enabled():
            return
        # New popup windows must follow the same rule as initial browser windows.
        context.on("page", self.minimize_window)
        for page in list(context.pages):
            await self.minimize_window(page)

    async def _run_ui_command(self, *args, timeout_sec=3):
        """Bound a local UI helper; do not log command arguments or process output."""
        process = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_sec)
        except BaseException:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=1)
                except Exception:
                    pass
            raise
        return process.returncode, output

    async def _request_manual_attention(self, page: Page) -> dict:
        """Ask macOS to foreground this runner-owned Chrome instance and notify locally."""
        status = {"desktop_focus_requested": False, "desktop_focus_confirmed": False,
                  "notification_requested": False}
        directory = getattr(page.context, "_personedrip_user_data_dir", None)
        if sys.platform != "darwin" or not directory:
            return status
        try:
            # Match only our unique browser profile, never another user's Chrome.
            pattern = r"(^|[[:space:]])--user-data-dir=" + re.escape(str(directory)) + r"([[:space:]]|$)"
            code, output = await self._run_ui_command("/usr/bin/pgrep", "-f", pattern)
            pids = sorted({int(token) for token in output.decode().split()
                           if token.isdigit() and int(token) > 0}) if code == 0 else []
            host = urlsplit(page.url).hostname or "Chrome"
            seconds = getattr(self.settings, "verification_wait_sec", 20)
            message = f"Complete the check in the restored Chrome window. You have up to {seconds} seconds."
            script = '''
                ObjC.import('AppKit');
                var activated = false;
                var pids = __PIDS__;
                for (var i = 0; i < pids.length; i++) {
                    try {
                        var target = $.NSRunningApplication.runningApplicationWithProcessIdentifier(pids[i]);
                        if (target.activateWithOptions(2)) { activated = true; break; }
                    } catch (e) {}
                }
                var foreground = false;
                for (var attempt = 0; attempt < 5; attempt++) {
                    try {
                        var frontPid = Number($.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier);
                        if (pids.indexOf(frontPid) >= 0) { foreground = true; break; }
                    } catch (e) {}
                    $.NSThread.sleepForTimeInterval(0.1);
                }
                var notification = false;
                try {
                    var app = Application.currentApplication();
                    app.includeStandardAdditions = true;
                    app.displayNotification(__MESSAGE__, {
                        withTitle: 'Manual verification required', subtitle: __HOST__, soundName: 'Glass'
                    });
                    notification = true;
                } catch (e) {}
                JSON.stringify({desktop_focus_requested: activated,
                                desktop_focus_confirmed: foreground, notification_requested: notification});
            '''.replace("__PIDS__", json.dumps(pids)).replace("__MESSAGE__", json.dumps(message)).replace("__HOST__", json.dumps(host))
            code, output = await self._run_ui_command("/usr/bin/osascript", "-l", "JavaScript", "-e", script)
            if code != 0:
                raise RuntimeError("Desktop attention helper failed")
            response = json.loads(output.decode())
            status = {key: response.get(key) is True for key in status}
        except Exception as exc:
            logger.warning("Desktop verification attention unavailable | profile=%s error=%s",
                           self.profile_id, type(exc).__name__)
        logger.warning(
            "Verification desktop attention | profile=%s desktop_focus_requested=%s "
            "desktop_focus_confirmed=%s notification_requested=%s",
            self.profile_id, status["desktop_focus_requested"], status["desktop_focus_confirmed"],
            status["notification_requested"],
        )
        return status

    async def show_for_verification(self, page: Page) -> bool:
        if self.settings.headless:
            logger.error("Manual verification requires HEADLESS=false | profile=%s", self.profile_id)
            return False
        if self._background_windows_enabled():
            setattr(page.context, "_manual_verification_visible", True)
        for attempt in (1, 2):
            restored = await self._set_window_state(page, "normal", timeout_sec=5)
            focused = False
            try:
                await asyncio.wait_for(page.bring_to_front(), timeout=2)
                focused = True
            except Exception as exc:
                logger.warning("Verification focus failed | profile=%s attempt=%d error=%s",
                               self.profile_id, attempt, type(exc).__name__)
            if restored and focused:
                attention = await self._request_manual_attention(page)
                setattr(page.context, "_manual_verification_attention", attention)
                logger.info("Manual verification window state restored | profile=%s", self.profile_id)
                return True
            if attempt == 1:
                await asyncio.sleep(0.25)
        logger.error("Could not confirm verification window restored; check Chrome manually | profile=%s",
                     self.profile_id)
        attention = await self._request_manual_attention(page)
        setattr(page.context, "_manual_verification_attention", attention)
        return False

    async def hide_after_verification(self, page: Page) -> None:
        if self._background_windows_enabled():
            setattr(page.context, "_manual_verification_visible", False)
            await self.minimize_window(page)

    async def _validate_chrome_version(self, context: BrowserContext) -> str:
        """Require the native Chrome UA and enforce the configured minimum version."""
        page = context.pages[0] if context.pages else await context.new_page()
        user_agent = await page.evaluate("() => navigator.userAgent")
        match = _CHROME_MAJOR_RE.search(user_agent or "")
        if not match:
            await context.close()
            raise RuntimeError(f"Expected Chrome user agent, received: {user_agent!r}")

        major = int(match.group(1))
        minimum = self.settings.minimum_chrome_major
        if major < minimum:
            await context.close()
            raise RuntimeError(
                f"Chrome {minimum}+ is required; launched Chrome {major}. "
                "Update Google Chrome or adjust MINIMUM_CHROME_MAJOR explicitly."
            )
        logger.info("Native Chrome validated | major=%d | minimum=%d", major, minimum)
        return user_agent

    # â”€â”€ Lifecycle â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def start(self) -> BrowserContext:
        """Launch browser and return the context."""
        self._pw = await async_playwright().start()

        fp = self.profiles.get_fingerprint(self.profile_id)
        profile_path = self.profiles.profile_path(self.profile_id)

        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-infobars",
            f"--window-size={fp['viewport']['width']},{fp['viewport']['height']}",
        ]
        if self._background_windows_enabled():
            launch_args.append("--start-minimized")

        # Use launch_persistent_context so cookies / localStorage survive
        browser_launcher = getattr(self._pw, self.settings.browser_type)
        launch_kwargs = dict(
            user_data_dir=str(profile_path / "chrome_data"),
            headless=self.settings.headless,
            args=launch_args,
            viewport=fp["viewport"],
            locale=fp["locale"],
            timezone_id=fp["timezone"],
            proxy=self.proxy,             # None â†’ no proxy
            ignore_https_errors=True,     # prevents cert errors on some proxies
            accept_downloads=False,
            color_scheme="light",
            java_script_enabled=True,
        )
        if self.settings.browser_channel and self.settings.browser_type == "chromium":
            launch_kwargs["channel"] = self.settings.browser_channel
        self._context = await browser_launcher.launch_persistent_context(**launch_kwargs)
        setattr(self._context, "_personedrip_user_data_dir", str(profile_path / "chrome_data"))
        await self._configure_window_visibility(self._context)
        await self._validate_chrome_version(self._context)

        # Inject stealth on every new page
        await self._context.add_init_script(script=_STEALTH_SCRIPT)

        logger.info(
            "Browser started | profile=%s | proxy=%s | viewport=%dx%d",
            self.profile_id,
            self.proxy["server"] if self.proxy else "direct",
            fp["viewport"]["width"],
            fp["viewport"]["height"],
        )
        return self._context

    async def stop(self) -> None:
        """Close context and stop Playwright."""
        try:
            if self._context:
                await self._context.close()
        except Exception as exc:
            logger.debug("Error closing context: %s", exc)
        try:
            if self._pw:
                await self._pw.stop()
        except Exception as exc:
            logger.debug("Error stopping playwright: %s", exc)
        logger.info("Browser closed | profile=%s", self.profile_id)

    # â”€â”€ Page helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    async def new_page(self) -> Page:
        """Reuse the persistent context's initial blank tab, or open a new one."""
        assert self._context is not None, "Call start() first"
        for page in self._context.pages:
            if not page.is_closed() and page.url == "about:blank":
                return page
        return await self._context.new_page()

    async def close_primary_context(self) -> None:
        """Close the primary browser while keeping Playwright available for direct contexts."""
        if self._context is None:
            return
        try:
            await self._context.close()
        finally:
            self._context = None

    async def screenshot(self, page: Page, name: str) -> None:
      """Screenshot capture disabled to avoid disk growth during long runs."""
      return

    async def open_direct_context(
        self, proxy: Optional[Dict[str, str]] = None
    ) -> BrowserContext:
        """
        Launch a SECOND browser using REAL installed Chrome (channel='chrome').

        DataDome fingerprints at multiple layers:
          â€¢ TLS/JA3 handshake  â€” Playwright Chromium differs from real Chrome
          â€¢ Canvas/WebGL hash  â€” Chromium renders slightly differently
          â€¢ Chrome internals   â€” real Chrome has cast, translate, extensions etc.
        Using channel='chrome' bypasses all of these because it IS real Chrome.

        proxy â€” a residential proxy dict {"server": ..., "username": ..., "password": ...}
                 Rotated by the caller (luggage_task) across the residential pool.
                 Pass None to use the machine's direct IP (not recommended with DataDome).
        """
        assert self._pw is not None, "Call start() first"

        fp = self.profiles.get_fingerprint(self.profile_id)

        # Every launch attempt owns a fresh profile, including a retry after a
        # startup timeout or profile lock. Never reuse another attempt's files.
        affiliate_root = self.profiles.profile_path(self.profile_id) / "affiliate_chrome_data"
        affiliate_root.mkdir(parents=True, exist_ok=True)

        launch_kwargs = dict(
            timeout=60_000,
            headless=self.settings.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-infobars",
                "--disable-sync",
                "--disable-features=SigninIntercept",
            ],
            viewport=fp["viewport"],
            locale=fp.get("locale", "en-GB"),
            timezone_id=fp.get("timezone", "Europe/London"),
            proxy=proxy,              # â† residential proxy from caller; None = direct IP
            ignore_https_errors=True,
            java_script_enabled=True,
        )
        if self._background_windows_enabled():
            launch_kwargs["args"].append("--start-minimized")

        browser_launcher = getattr(self._pw, self.settings.browser_type)
        if self.settings.browser_type == "chromium" and self.settings.browser_channel:
            launch_kwargs["channel"] = self.settings.browser_channel
        for attempt in (1, 2):
            affiliate_dir = affiliate_root / f"ctx_{uuid.uuid4().hex[:12]}"
            affiliate_dir.mkdir(parents=True, exist_ok=True)
            ctx = None
            launching = True
            try:
                ctx = await browser_launcher.launch_persistent_context(
                    user_data_dir=str(affiliate_dir), **launch_kwargs,
                )
                launching = False
                await self._configure_window_visibility(ctx)
                await self._validate_chrome_version(ctx)
                setattr(ctx, "_personedrip_user_data_dir", str(affiliate_dir))
                return ctx
            except BaseException as exc:
                try:
                    if ctx is not None:
                        await asyncio.wait_for(ctx.close(), timeout=8)
                except Exception:
                    pass
                finally:
                    shutil.rmtree(affiliate_dir, ignore_errors=True)
                if not isinstance(exc, Exception):
                    raise
                transient_launch = launching and (
                    isinstance(exc, PWTimeout) or any(marker in str(exc).lower() for marker in (
                        "profile is already in use", "opening in existing browser session",
                        "singletonlock", "target page, context or browser has been closed",
                    ))
                )
                if not transient_launch or attempt == 2:
                    raise
                logger.warning(
                    "Browser launch attempt %d/2 failed for channel=%s (%s); "
                    "retrying the same browser with a fresh temporary profile",
                    attempt, self.settings.browser_channel or "bundled", str(exc).splitlines()[0],
                )
                await asyncio.sleep(1)

    async def close_direct_context(self, ctx: BrowserContext, timeout_sec: float = 8.0) -> None:
        """Close a direct context and cleanup its isolated profile directory."""
        try:
            await ctx.close()
        except Exception as exc:
            logger.debug("Error closing direct context: %s", exc)

        data_dir = getattr(ctx, "_personedrip_user_data_dir", None)
        if data_dir:
            try:
                shutil.rmtree(data_dir, ignore_errors=True)
            except Exception as exc:
                logger.debug("Error cleaning direct context profile dir %s: %s", data_dir, exc)
