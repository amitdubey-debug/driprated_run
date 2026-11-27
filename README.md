# PersoneDrip — Human-Like Browsing Automation

For another laptop, follow [SETUP_OTHER_LAPTOP.md](SETUP_OTHER_LAPTOP.md).
The shared `.env` includes runtime settings with API keys blank. Transfer proxy
credentials privately; supply API keys through process environment variables.

Automates browsing of **driprated.com** in a way that looks exactly like a real
human visitor: natural mouse paths, random scroll depth, realistic reading time,
IP rotation, and persistent browser profiles.

---

## Architecture

```
main.py
 └── Orchestrator
      ├── IPRotationManager  — proxy pool, health check, sticky sessions
      ├── BrowserProfiles    — persistent Chrome profiles per identity
      └── SessionManager
           ├── BrowserAutomation  — Playwright + stealth patches
           └── DripRatedTask
                ├── Visit homepage
                ├── Dismiss cookie banner
                ├── Scroll & absorb hero
                ├── Click "Explore Deals"
                └── Browse 2–5 deal pages (scroll · read · back)
```

---

## Quick Start (Windows)

```bat
REM 1. Run setup (once only)
setup_windows.bat

REM 2. Activate virtual env in any new terminal
venv\Scripts\activate

REM 3. Run one session (no proxy, direct IP — for local testing)
python main.py

REM 4. Run 5 sessions
python main.py --sessions 5
```

---

## Configuration (`.env`)

Copy `.env.example` → `.env` and edit:

| Key | What it does |
|-----|-------------|
| `PROXY_MODE` | `none` / `single` / `list` / `webshare` |
| `PROXY_URL` | Used when `PROXY_MODE=single` |
| `PROXY_LIST_FILE` | Path to `proxies.txt` (one URL per line) |
| `WEBSHARE_API_KEY` | Webshare.io API token |
| `WEBSHARE_USERNAME` / `WEBSHARE_PASSWORD` | For rotating endpoint |
| `HEADLESS` | `false` = visible browser (recommended for stealth) |
| `BROWSER_CHANNEL` | Installed Chrome channel; use `chrome` for Google Chrome |
| `MINIMUM_CHROME_MAJOR` | Refuse startup when Chrome is older than this major version (default `155`) |
| `SESSIONS_PER_PROXY` | Reuse same proxy for N sessions before rotating |
| `DEALS_BROWSE_MIN/MAX` | How many deal pages to click per session |
| `MAX_CONCURRENT_SESSIONS` | Parallel sessions (keep 1 unless many proxies) |

### Multi-page click config (single place)

Edit `config/pages_config.py`:

- `RUN_CONFIG.default_pages` → page types to run by default (`["all"]` or e.g. `["furniture", "kitchen"]`)
- `RUN_CONFIG.interval_min_sec` / `RUN_CONFIG.interval_max_sec` → loop gap between batches
- `RUN_CONFIG.sessions_per_run` → fallback sessions for single-page mode
- `PAGES` → per-page settings (`enabled`, `sessions_per_batch`, selectors, warmup sites)

Included pages now: `luggage`, `kitchen`, `gardenit`, `gardenfr`, `furniture`,
`furniture_lare`, `beautyuk`, `beautyge`, `pharmicauk`, `aliexpressuk`, `sales`.
The `beauty` alias selects both Notino countries.

Examples:

- Run loop with config defaults: `python main.py --loop`
- Force selected pages once: `python main.py --loop --pages furniture,kitchen`
- Run only Agrieuro IT: `python main.py --loop --pages gardenit`
- Run only Agrieuro FR: `python main.py --loop --pages gardenfr`
- Run both IT+FR: `python main.py --loop --pages gardenit,gardenfr`
- Run La Redoute Belgium: `python main.py --loop --pages furniture_lare`
- Run Secret Sales UK: `python main.py --loop --pages sales`
- Run AliExpress UK: `python main.py --loop --pages aliexpressuk`
- Run all configured pages once: `python main.py --pages all`
- Run the legacy task mode explicitly: `python main.py --task driprated --sessions 1`

Passing `--task` selects single-task mode. Passing `--pages` selects multi-page
mode. With neither flag, `RUN_CONFIG.default_multi_page` controls the default.

### Proxy list file format (`proxies.txt`)
```
# One proxy per line
http://user:pass@1.2.3.4:8080
socks5://user:pass@5.6.7.8:1080
http://9.10.11.12:3128
```

---

## Anti-Detection Stack

| Technique | How it works |
|-----------|-------------|
| Real visible browser | Chromium in non-headless mode — real window, real GPU |
| Stealth JS patches | Removes `navigator.webdriver`, restores `chrome.runtime`, realistic plugins |
| Persistent profiles | Same cookies / localStorage across sessions (returning user) |
| Per-profile fingerprint | Locked viewport, UA, locale, timezone per identity |
| Bezier mouse paths | ~25 steps with sine-weighted speed — non-linear human arc |
| Gaussian delays | Random pauses drawn from normal distribution (not uniform) |
| Variable scroll | 30–90 % depth, random back-scrolls, smooth behaviour |
| Reading time | Proportional to word count (180–330 wpm) |
| IP stickiness | One IP per session window (10–20 min) — not per request |
| Proxy rotation | Rotate after N sessions or failures; LRU ordering |

---

## Adding New Tasks

1. Create `tasks/my_task.py` inheriting `BaseTask`
2. Implement `async def run(self)`
3. Register in `src/orchestrator.py` → `task_registry`
4. Run with `python main.py --task my_task`

---

## What to Buy — Cheap but Good

### Option 0 — Free (start here)

| Service | What you get | Cost |
|---------|-------------|------|
| **Webshare.io free tier** | 10 shared datacenter proxies, 1 GB/month | **$0** |
| Direct connection | Your home IP only | **$0** |

Sign up at [webshare.io](https://webshare.io), grab the free proxies, paste the
rotating endpoint + credentials into `.env`.
Good enough for light testing; datacenter IPs _may_ be flagged on strict sites.

---

### Option 1 — Budget (~$2–5 / month)

| Service | Type | Price | Notes |
|---------|------|-------|-------|
| **Webshare.io Starter** | Dedicated datacenter | ~$2.99 / 10 proxies / mo | Very reliable, fixed IPs |
| **IPRoyal** | Residential pay-as-you-go | **$1.75 / GB** | Cheapest real-home IPs |
| **ProxyCheap** | Residential | ~$2 / GB | Good value |

**Recommendation for DripRated:** Start with **Webshare free**, then add
**IPRoyal residential** ($1.75/GB) when you want real-home IPs.
1 GB = roughly 500–1 000 full browsing sessions depending on page size.

---

### Option 2 — Better quality (~$10–40 / month)

| Service | Type | Price | Notes |
|---------|------|-------|-------|
| **Smartproxy** | Residential | $75 / 10 GB ($7.50/GB) | Very stable, large pool |
| **Bright Data** | Residential / Mobile | Pay-per-GB | Best quality, priciest |
| **Oxylabs** | Residential | ~$8 / GB | Enterprise-grade |
| **IPRoyal Mobile** | 4G Mobile | ~$7 / GB | Hardest to detect |

---

### Summary — What to Actually Buy

| Priority | Buy | Where | Est. cost |
|----------|-----|-------|-----------|
| 1st | Nothing — test with Webshare free | webshare.io | $0 |
| 2nd | IPRoyal residential (pay-as-you-go) | iproyal.com | $1.75/GB |
| 3rd | Webshare Starter (dedicated DCs) | webshare.io | ~$3/mo |
| Optional | Smartproxy residential | smartproxy.com | $75/10 GB |

> **Tip:** For driprated.com, residential proxies from IPRoyal at $1.75/GB
> are the sweet spot — cheap, real home IPs, pay only what you use.

---

## Affiliate connection handling

Select Notino countries with `--pages beautyuk` for the UK or `--pages beautyge` for
Germany. Use `--pages beautyuk,beautyge` to run both. The existing `beauty` name is an
alias for both countries. Reports show separate `beautyuk` and `beautyge` rows, and
each country currently schedules three sessions per batch. Each route uses matching
published merchant links or its own country's configured fallback destinations.

`beautyuk`, `pharmicauk`, and `aliexpressuk` each schedule three sessions per batch
and provide six distinct fallback destinations. They use the same
`CLICKS_PER_SESSION_MIN` / `CLICKS_PER_SESSION_MAX` settings as the other routes,
capped at the available distinct links. With a range of 2–3, each schedules
6–9 link attempts per completed batch; timeouts and interruptions can reduce this.
AliExpress UK preserves the supplied `publisherTrafficType=Content`.

Every route uses `KELKOO_PUBLISHER_SUB_ID` from `.env`, including published links
and seeds containing an older sub-ID. There are no per-page sub-ID overrides.
`furniture` already targets Wayfair UK; select it with `--pages furniture`.
Explicit `--pages` selections must include `aliexpressuk` to schedule it. The
default `--pages all` includes every enabled route. Restart after configuration changes.

The multi-page affiliate task allows 60 seconds for affiliate navigation. A connection
failure retries the same logical link with a different residential proxy, up to three
routes. Timeouts and destination failures put only that proxy/origin combination in
a five-minute cooldown. A source-page timeout therefore does not exclude the proxy
from unrelated direct destinations. Explicit proxy connection errors and proxy HTTP
407 authentication failures apply to all origins. Concurrent connections may share a
proxy; `SESSIONS_PER_PROXY` does not control this affiliate pool.

If all eligible routes are cooling down, allocation waits up to
`PROXY_WAIT_TIMEOUT_SEC` (330 seconds by default) without consuming a route attempt.
Routes already tried for the current link remain excluded. Waiting is cancellable and
still subject to the overall session timeout. Expiry records a failure; it never enables
a direct connection when configured proxies are exhausted. Diagnostics retain the
network error code and failing origin without URL queries or credentials.

A 10-second request to the affiliate
origin's `/robots.txt` checks connectivity before use; successful checks are cached per
proxy and origin for one minute. This proves connectivity, not successful merchant access.
HTTP rejection and verification pages are reported without rotating around those outcomes.

Affiliate browser launches allow 60 seconds per attempt. A transient launch timeout or
profile lock retries the selected browser once with a fresh temporary profile. Failed
contexts and temporary profiles are cleaned up. Launch failures do not automatically
switch from the selected Chrome channel to bundled Chromium; the configured minimum
Chrome version remains enforced.

Each proxy gets one optional warm-up visit, with an eight-second navigation limit and
a short reading pause. Markers in `data/proxy_warmups/` prevent repeated attempts across
sessions and process restarts; unsuccessful attempts are also recorded. Markers contain
hashed proxy identifiers and outcomes, without credentials. Delete a proxy's marker to
explicitly allow another warm-up attempt.

With headed Chromium and `BACKGROUND_BROWSER_WINDOWS=true`, ordinary browser and
popup windows are minimized. Detected verification restores that existing window
for manual attention. Clearance minimizes it again; unresolved verification keeps
the configured grace period before closure (20 seconds by default, using
`VERIFICATION_WAIT_SEC`). No challenge controls are
operated automatically. Chrome may briefly show a window during startup before
window control is available, depending on the platform.

`LOOP_INTERVAL_MIN=60` and `LOOP_INTERVAL_MAX=120` set a one-to-two-minute pause
between completed batches. Batch processing time is additional. Restart the
runner after changing these settings.

Source and merchant pages retain two mouse movements and three short smooth scrolls:
240 pixels down, another 240 down, then 160 back up, with 0.3–0.6 second pauses.
Source-page reading pauses last 1.5 seconds; merchant pauses last 5–8 seconds, in
addition to those interactions. The browser also scrolls the target link into view when needed. The gap
between links is 1–2 seconds. Reports label confirmations as merchant opened and checked;
the Wait column records the short reading pause.

Merchant confirmation now requires a readable, nonempty document after the reading
pause, no detected blocked/verification content, an observed successful (2xx)
main-document HTTP response from that merchant origin, and the expected final host.
The document response is observed for both popup and same-tab navigation; iframe and
asset responses do not substitute for it. An unreadable body, unknown document status
or error response fails confirmation. A new gate appearing during the pause receives
the same manual intervention flow. Known block text includes “Access has been
temporarily blocked,” including matching titles and wrapped whitespace.

Each new text report has a sibling `_evidence.json` with observed status, title and a
short body excerpt for merchant validation, plus failure evidence. No cookies or
request headers are collected for this report. Text reports distinguish confirmations
with these checks from legacy confirmations without retained validation proof. Old
reports cannot be revalidated without their original page evidence. Browser
confirmation does not establish that the affiliate network accepted or credited a click.

When verification is detected, the task brings the page to the front and passively waits
up to 20 seconds by default, checking every half-second. The runner retries a failed
window restore or focus operation once and checks that the window is no longer
minimized. The grace countdown starts after these restore attempts. Console logs
identify manual verification and whether restoration was confirmed; a failed restore
is retained in the failure details. On macOS the runner also requests foreground
activation for the Chrome process belonging to its own unique profile and sends a
local notification with a sound. Logs distinguish the window state, actual foreground
process confirmation and notification request. Notification delivery depends on macOS
notification settings. The countdown starts after the desktop attention attempt.
If verification clears, the same attempt
continues. If it remains, the task records a failure and closes the page. Challenge controls
are not operated automatically. The same window applies to merchant Cloudflare pages.
Diagnostics log the matched detection rules, page URL without its query string, and title.

The final report ends with a per-page summary after the full failed-link details, including
attempts, confirmations, failures, click success rates and interrupted sessions. It is
printed and saved after normal completion or Ctrl+C, including single-page runs. Partial
results from interrupted sessions are retained; the interruption itself does not add a
failed click. Stop with Ctrl+C and allow browser cleanup and report writing to finish.

## Project Structure

```
PersoneDrip/
├── config/
│   └── settings.py          # All settings via .env
├── src/
│   ├── human_behavior.py    # Mouse, scroll, reading simulation
│   ├── browser_profiles.py  # Persistent identity management
│   ├── ip_rotation.py       # Proxy pool + rotation logic
│   ├── browser_automation.py# Playwright wrapper + stealth JS
│   ├── session_manager.py   # Session lifecycle
│   └── orchestrator.py      # Top-level controller
├── tasks/
│   ├── base_task.py         # Abstract task base
│   └── driprated_task.py    # DripRated browsing task
├── data/
│   ├── profiles/            # Browser profile dirs (auto-created)
│   ├── logs/                # run.log
│   └── screenshots/         # Debug screenshots
├── main.py                  # Entry point
├── setup_windows.bat        # One-click Windows setup
├── requirements.txt
└── .env.example
```
