"""
debug_click.py
--------------
Interactive step-by-step affiliate click test.
ONE Chrome window. Pauses at each step so you can see what's happening.
Run:  source venv/bin/activate && python debug_click.py
"""
from playwright.sync_api import sync_playwright

LUGGAGE_URL = "https://driprated.com/luggage"

# Credentials are read locally and are never stored in this script.
# Optionally set DEBUG_PROXY_ENDPOINT=host:port to select a particular entry.
def load_proxy():
    import os
    from pathlib import Path
    from urllib.parse import urlsplit, unquote

    selected = os.getenv("DEBUG_PROXY_ENDPOINT", "").strip()
    path = Path(__file__).resolve().parent / "residential_proxies.txt"
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parsed = urlsplit(line.strip())
        if selected and f"{parsed.hostname}:{parsed.port}" != selected:
            continue
        proxy = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
        if parsed.username:
            proxy["username"] = unquote(parsed.username)
        if parsed.password:
            proxy["password"] = unquote(parsed.password)
        return proxy
    raise RuntimeError("No matching proxy in residential_proxies.txt")


def ask(prompt="Press Enter to continue…"):
    input(f"\n{'─'*60}\n▶  {prompt}\n{'─'*60}")


def main():
    with sync_playwright() as pw:
        # ── Step 1: Launch ONE real Chrome window ────────────────────────
        ask("STEP 1 — Press Enter to open Chrome at driprated.com")

        browser = pw.chromium.launch(
            channel="chrome",
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ctx = browser.new_context(
            viewport={"width": 1440, "height": 900},
            proxy=load_proxy(),
        )
        page = ctx.new_page()

        # ── Step 2: Navigate home → luggage ──────────────────────────────
        print("[2] Navigating: driprated.com → /luggage …")
        page.goto("https://driprated.com/", wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(3_000)
        page.goto(LUGGAGE_URL, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(3_000)

        ask("STEP 2 — Can you see the /luggage page? Press Enter to scroll and find links…")

        # ── Step 3: Scroll and collect affiliate links ────────────────────
        page.evaluate("window.scrollTo({top: document.body.scrollHeight / 2, behavior: 'smooth'})")
        page.wait_for_timeout(2_000)
        page.evaluate("window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'})")
        page.wait_for_timeout(2_000)

        links_raw = page.query_selector_all("a")
        affiliate_links = []
        seen_hrefs = set()
        for a in links_raw:
            href = (a.get_attribute("href") or "").strip()
            if not href or href in seen_hrefs:
                continue
            if any(d in href for d in ["kelkoogroup.net", "awaytravel.com", "rimowa.com", "wayfair.com"]):
                text = a.inner_text().strip()[:50] or "(no text)"
                affiliate_links.append((href, text, a))
                seen_hrefs.add(href)
                print(f"  [{len(affiliate_links)}] {text:<30}  {href[:65]}")

        if not affiliate_links:
            print("\n❌  No affiliate links found on the page.")
            ask("Press Enter to close Chrome.")
            browser.close()
            return

        # ── Step 4: User picks which link ────────────────────────────────
        while True:
            raw = input(f"\nSTEP 3 — Which link do you want to click? Enter number (1–{len(affiliate_links)}): ").strip()
            try:
                idx = int(raw)
                if 1 <= idx <= len(affiliate_links):
                    break
            except ValueError:
                pass
            print("  Please enter a valid number.")

        chosen_href, chosen_text, chosen_el = affiliate_links[idx - 1]
        print(f"\n  → Will click: {chosen_text}  ({chosen_href[:70]})")
        ask("STEP 4 — Press Enter to click the link (popup will open)…")

        # ── Step 5: Click and wait for popup ─────────────────────────────
        try:
            with page.expect_popup(timeout=15_000) as popup_info:
                chosen_el.scroll_into_view_if_needed()
                page.wait_for_timeout(500)
                chosen_el.click()
            popup = popup_info.value
        except Exception as exc:
            print(f"\n❌  Click/popup error: {exc}")
            ask("Press Enter to close.")
            browser.close()
            return

        print(f"\n[5] Popup URL: {popup.url[:100]}")

        # ── Step 6: Poll the popup URL ────────────────────────────────────
        print("\n[6] Watching popup URL (up to 90 seconds)…")
        print("    If you see a SLIDER or CAPTCHA — solve it manually in Chrome.")
        print("    The script will keep watching and report when it redirects.\n")

        final_url = ""
        for tick in range(90):
            page.wait_for_timeout(1_000)
            url = popup.url
            if tick % 5 == 0 or "kelkoogroup.net" not in url:
                print(f"  t={tick+1:02d}s  {url[:100]}")
            if "kelkoogroup.net" not in url and len(url) > 10:
                final_url = url
                break

        if final_url:
            print(f"\n✅  SUCCESS — Redirected to: {final_url}")
        else:
            print(f"\n❌  TIMEOUT — Still stuck at: {popup.url[:100]}")

        ask("STEP 5 — Done. Press Enter to close Chrome.")
        browser.close()


if __name__ == "__main__":
    main()
