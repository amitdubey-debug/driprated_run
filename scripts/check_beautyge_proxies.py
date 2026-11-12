"""One-pass HTTP diagnostics for beautyge through three explicitly selected proxies.

Reads credentials from residential_proxies.txt; never prints or saves them.
Fetches source HTML, Kelkoo robots.txt and the merchant homepage only. Does not
follow affiliate links, execute page scripts, solve challenges or change routes.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html.parser import HTMLParser
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from config.pages_config import PAGES

ENDPOINTS = (
    ("130.185.126.56", 6671),
    ("209.166.23.134", 5295),
    ("166.0.41.208", 6716),
)
CFG = next(page for page in PAGES if page.name == "beautyge")
TARGETS = (
    ("source_html", CFG.url),
    ("affiliate_origin_connectivity", f"https://{CFG.kelkoo_domain}/robots.txt"),
    ("merchant_homepage", f"https://www.{CFG.confirm_domain}/"),
)


def safe_url(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


class GermanLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href", "") or ""
        try:
            parsed = urlsplit(href)
            if parsed.hostname != CFG.kelkoo_domain:
                return
            merchant = parse_qs(parsed.query).get("merchantUrl", [""])[0]
            host = urlsplit(merchant).hostname or ""
            if host == CFG.confirm_domain or host.endswith("." + CFG.confirm_domain):
                self.links.add(href)
        except ValueError:
            return


def error_kind(exc):
    # Inspect exception text internally, but emit only a fixed label: requests
    # exceptions can contain proxy credentials and must never be serialized.
    message = str(exc).lower()
    if "operation not permitted" in message or "permission denied" in message:
        return "network_permission_denied"
    if isinstance(exc, requests.Timeout):
        return "timeout"
    if "timed out" in message:
        return "timeout"
    if "connection refused" in message:
        return "connection_refused"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy_connection_error"
    return type(exc).__name__


def check_proxy(proxy_url):
    proxy = urlsplit(proxy_url)
    result = {"proxy": f"{proxy.hostname}:{proxy.port}", "checks": []}
    with requests.Session() as session:
        session.trust_env = False
        session.proxies = {"http": proxy_url, "https": proxy_url}
        session.max_redirects = 5
        for name, url in TARGETS:
            check = {"target": name, "requested_url": safe_url(url)}
            result["checks"].append(check)
            try:
                with session.get(url, timeout=(8, 12)) as response:
                    text = response.text
                    body = text.lower()
                    evidence = [marker for marker in (
                        "captcha-delivery.com/captcha", "cf-chl-", "just a moment...",
                        "verify that you're not a robot", "verify you are human",
                        "slide right to secure your access", "access is temporarily restricted",
                    ) if marker in body]
                    check.update(status=response.status_code, final_url=safe_url(response.url),
                                 verification_evidence=evidence)
                    if name == "source_html" and response.status_code == 200 and not evidence:
                        parser = GermanLinks()
                        parser.feed(text)
                        check["published_german_notino_links"] = len(parser.links)
                    if evidence:
                        result["stopped_reason"] = "verification_evidence_detected"
                        break
                    if response.status_code >= 400 and not (
                        name == "affiliate_origin_connectivity" and response.status_code == 404
                    ):
                        result["stopped_reason"] = f"http_{response.status_code}"
                        break
            except requests.RequestException as exc:
                check["error"] = error_kind(exc)
                result["stopped_reason"] = "network_error"
                break
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Show endpoints/targets without requests")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    available = {}
    for line in (ROOT / "residential_proxies.txt").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = urlsplit(line)
        if (parsed.hostname, parsed.port) in ENDPOINTS:
            available.setdefault((parsed.hostname, parsed.port), line)
    missing = [f"{host}:{port}" for host, port in ENDPOINTS if (host, port) not in available]
    if missing:
        parser.error("Requested endpoints missing from residential_proxies.txt: " + ", ".join(missing))
    if args.dry_run:
        print(json.dumps({"page": "beautyge", "proxies": [f"{h}:{p}" for h, p in ENDPOINTS],
                          "targets": dict(TARGETS), "affiliate_clicks": 0}, indent=2))
        return 0

    timestamp = datetime.now(ZoneInfo("Europe/London"))
    with ThreadPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(check_proxy, [available[key] for key in ENDPOINTS]))
    out = args.output_dir or ROOT / "data/reports" / timestamp.strftime("beautyge_proxy_check_%Y-%m-%d_%H-%M-%S")
    out.mkdir(parents=True, exist_ok=True)
    report = {"page": "beautyge", "timestamp_london": timestamp.isoformat(),
              "mode": "http_connectivity_only", "affiliate_clicks": 0, "results": results}
    (out / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    lines = ["# Beauty Germany: three-proxy HTTP checks", "",
             "Fixed proxy per check; no affiliate clicks, JavaScript or challenge solving.", "",
             "| Proxy | Target | HTTP / error | Verification evidence | German Notino links |",
             "|---|---|---|---|---|"]
    for result in results:
        for check in result["checks"]:
            status = check.get("status", check.get("error", "unknown"))
            evidence = ", ".join(check.get("verification_evidence", [])) or "none detected in HTML"
            lines.append(f"| {result['proxy']} | {check['target']} | {status} | {evidence} | "
                         f"{check.get('published_german_notino_links', '—')} |")
            print(f"{result['proxy']}  {check['target']}  {status}  verification={bool(check.get('verification_evidence'))}")
    lines += ["", "HTTP checks do not establish that browser navigation, verification or affiliate tracking succeeds.",
              "Later targets are skipped when an HTTP rejection, verification evidence or network error is encountered."]
    (out / "summary.md").write_text("\n".join(lines) + "\n")
    print(f"Report: {out / 'summary.md'}")
    permission_error = any(c.get("error") == "network_permission_denied"
                           for r in results for c in r["checks"])
    return 2 if permission_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
