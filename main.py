"""
main.py — Entry point for PersoneDrip browser automation.

Usage (Windows):
    python main.py
    python main.py --sessions 3
    python main.py --sessions 5 --task driprated
    python main.py --headless        (not recommended — reduces stealth)
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import logging
import os
import random
import shutil
import sys
import time

import colorlog

from config.pages_config import PAGES, REPORT_DIR, RUN_CONFIG, resolve_page_names
from config.settings import Settings
from src.orchestrator import Orchestrator


def _free_gib(path: str) -> float:
    usage = shutil.disk_usage(path)
    return usage.free / (1024 ** 3)


def _disk_guard_ok(settings: Settings, logger: logging.Logger) -> bool:
    min_free = max(0, int(getattr(settings, "disk_min_free_gb", 0)))
    guard_path = getattr(settings, "disk_guard_path", ".") or "."
    if min_free <= 0:
        return True

    try:
        free_gib = _free_gib(guard_path)
    except Exception as exc:
        logger.warning("Disk guard check failed for path=%s (%s) — continuing", guard_path, exc)
        return True

    if free_gib < float(min_free):
        logger.error(
            "Disk guard stop: free space on %s is %.1f GiB (min required: %d GiB)",
            guard_path,
            free_gib,
            min_free,
        )
        return False
    return True


def _setup_logging(logs_dir: str) -> None:
    """Configure colored console logging + plain file logging."""
    fmt_console = "%(log_color)s%(asctime)s [%(levelname)s]%(reset)s %(name)s — %(message)s"
    fmt_file = "%(asctime)s [%(levelname)s] %(name)s — %(message)s"

    console_handler = colorlog.StreamHandler()
    console_handler.setFormatter(
        colorlog.ColoredFormatter(
            fmt_console,
            log_colors={
                "DEBUG": "cyan",
                "INFO": "green",
                "WARNING": "yellow",
                "ERROR": "red",
                "CRITICAL": "bold_red",
            },
        )
    )

    import os
    os.makedirs(logs_dir, exist_ok=True)
    file_handler = logging.FileHandler(f"{logs_dir}/run.log", encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(fmt_file))

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(console_handler)
    root.addHandler(file_handler)

    # Reduce noisy third-party loggers
    logging.getLogger("playwright").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)


def _install_asyncio_exception_handler() -> None:
    """Ignore Playwright's known late TargetClosed future during clean shutdown only."""
    loop = asyncio.get_running_loop()

    def _handle(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        message = str(context.get("message", ""))
        is_playwright_close_race = (
            message == "Future exception was never retrieved"
            and exc is not None
            and type(exc).__name__ == "TargetClosedError"
            and "page, context or browser has been closed" in str(exc).lower()
        )
        if is_playwright_close_race:
            logging.getLogger("asyncio").debug(
                "Ignored late Playwright shutdown future: %s",
                exc,
            )
            return
        loop.default_exception_handler(context)

    loop.set_exception_handler(_handle)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="PersoneDrip — Human-like browser automation with IP rotation"
    )
    parser.add_argument(
        "--sessions",
        type=int,
        default=1,
        metavar="N",
        help="Number of browsing sessions to run (default: 1). Ignored in --loop mode.",
    )
    parser.add_argument(
        "--task",
        type=str,
        default=None,
        metavar="NAME",
        help="Task name for single-page mode (default: luggage)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        default=False,
        help="Run continuously until Ctrl+C, with random interval between sessions",
    )
    parser.add_argument(
        "--interval-min",
        type=int,
        default=None,
        metavar="SEC",
        help="Min seconds between loop batches (default: RUN_CONFIG.interval_min_sec)",
    )
    parser.add_argument(
        "--interval-max",
        type=int,
        default=None,
        metavar="SEC",
        help="Max seconds between loop batches (default: RUN_CONFIG.interval_max_sec)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=None,
        help="Run in headless mode (otherwise use HEADLESS from .env)",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=None,
        metavar="MIN",
        help="Stop loop after N minutes (default: run until Ctrl+C)",
    )
    parser.add_argument(
        "--batch",
        type=int,
        default=None,
        metavar="N",
        help="Single-page sessions per run (default: RUN_CONFIG.sessions_per_run). Ignored in multi-page mode.",
    )
    parser.add_argument(
        "--pages",
        type=str,
        nargs="+",
        default=None,
        metavar="PAGES",
        help=(
            "Comma-separated list of pages to run in multi-page mode, e.g. 'luggage,kitchen' "
            "or 'all' (default: RUN_CONFIG.default_pages when default_multi_page=True). "
            "Overrides --task; sessions_per_batch from pages_config.py controls concurrency."
        ),
    )
    return parser.parse_args()


async def main() -> None:
    args = _parse_args()
    if args.sessions < 1:
        raise SystemExit("--sessions must be at least 1")
    if args.batch is not None and args.batch < 1:
        raise SystemExit("--batch must be at least 1")
    if args.duration is not None and args.duration < 1:
        raise SystemExit("--duration must be at least 1 minute")
    if args.interval_min is not None and args.interval_min < 0:
        raise SystemExit("--interval-min cannot be negative")
    if args.interval_max is not None and args.interval_max < 0:
        raise SystemExit("--interval-max cannot be negative")
    settings = Settings()
    _setup_logging(settings.logs_dir)
    _install_asyncio_exception_handler()

    logger = logging.getLogger("main")

    task_name = args.task or settings.task_name or "luggage"

    # Explicit CLI values win. A non-None pages_config value intentionally
    # overrides .env; otherwise use the validated .env setting.
    interval_min = (
        args.interval_min
        if args.interval_min is not None
        else RUN_CONFIG.interval_min_sec
        if RUN_CONFIG.interval_min_sec is not None
        else settings.loop_interval_min
    )
    interval_max = (
        args.interval_max
        if args.interval_max is not None
        else RUN_CONFIG.interval_max_sec
        if RUN_CONFIG.interval_max_sec is not None
        else settings.loop_interval_max
    )
    if interval_min > interval_max:
        interval_min, interval_max = interval_max, interval_min
    batch_size = args.batch if args.batch is not None else RUN_CONFIG.sessions_per_run

    orchestrator = Orchestrator(settings)

    # ── Determine if we are in multi-page mode ───────────────────────────────
    page_names: list[str] | None = None
    pages_arg = None
    if args.pages:
        # Accept both quoted CSV and spaced values, e.g.:
        # --pages "gardenit,gardenfr,beauty,sales"
        # --pages gardenit,gardenfr,beauty, sales
        pages_arg = ",".join(args.pages)
    if pages_arg is None and RUN_CONFIG.default_multi_page and args.task is None:
        configured = [p.strip().lower() for p in RUN_CONFIG.default_pages if p.strip()]
        pages_arg = "all" if (not configured or configured == ["all"]) else ",".join(configured)

    multi_page_mode = pages_arg is not None
    if multi_page_mode and pages_arg is not None:
        raw = pages_arg.strip().lower()
        if raw == "all":
            page_names = None
        else:
            page_names = resolve_page_names([raw])
            if "all" in page_names:
                raise SystemExit("Use --pages all by itself, or list individual page names")

    report_pages = (
        [p.name for p in PAGES if p.enabled and (not page_names or p.name in page_names)]
        if multi_page_mode else ["luggage"] if task_name == "luggage" else []
    )
    try:
        if args.loop:
            duration_secs = args.duration * 60 if args.duration else None
            deadline = time.monotonic() + duration_secs if duration_secs else None
            mode_label = f"pages={pages_arg}" if multi_page_mode else f"task={task_name} | batch={batch_size}"
            logger.info(
                "LOOP MODE | %s | interval=%d–%d s%s | Ctrl+C to stop",
                mode_label, interval_min, interval_max,
                f" | duration={args.duration} min" if args.duration else "",
            )
            batch_num = 0
            try:
                while True:
                    if not _disk_guard_ok(settings, logger):
                        logger.error("Stopping loop before next batch due to low disk space")
                        break
                    if deadline and time.monotonic() >= deadline:
                        logger.info("Duration limit reached (%d min) — stopping.", args.duration)
                        break
                    batch_num += 1
                    logger.info("── Batch #%d ────────", batch_num)
                    try:
                        if multi_page_mode:
                            await orchestrator.run_multi_page(
                                page_names=page_names,
                                headless=args.headless,
                            )
                        else:
                            await orchestrator.run(
                                task_name=task_name,
                                num_sessions=batch_size,
                                headless=args.headless,
                            )
                    except (KeyboardInterrupt, asyncio.CancelledError):
                        raise  # let outer handler print report and exit
                    except Exception as exc:
                        logger.error(
                            "Batch #%d failed (%s: %s) — will retry after interval",
                            batch_num, type(exc).__name__, exc,
                        )
                    if deadline and time.monotonic() >= deadline:
                        logger.info("Duration limit reached (%d min) — stopping.", args.duration)
                        break
                    wait = random.randint(interval_min, interval_max)
                    mins, secs = divmod(wait, 60)
                    logger.info(
                        "Next batch in %d min %d s  (Ctrl+C to stop)", mins, secs
                    )
                    await asyncio.sleep(wait)
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass  # fall through to report
        else:
            logger.info("PersoneDrip starting | task=%s | sessions=%d", task_name, args.sessions)
            if not _disk_guard_ok(settings, logger):
                logger.error("Aborting run due to low disk space")
                return
            if multi_page_mode:
                await orchestrator.run_multi_page(
                    page_names=page_names,
                    headless=args.headless,
                )
            else:
                await orchestrator.run(
                    task_name=task_name,
                    num_sessions=args.sessions,
                    headless=args.headless,
                )

    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Run interrupted; saving completed and partial session results")
    finally:
        await _print_and_save_report(logger, expected_pages=report_pages)


async def _print_and_save_report(logger: logging.Logger, expected_pages=None) -> None:
    """Generate the final click results table and save it to a timestamped file."""
    try:
        import json
        from tasks.affiliate_click_task import ALL_SESSIONS_STATS, _captcha_lbl

        all_r = [r for s in ALL_SESSIONS_STATS for r in s["redirections"]]
        all_f = [f for s in ALL_SESSIONS_STATS for f in s["failures"]]
        confirmed   = [r for r in all_r if r.get("completed")]
        unconfirmed = [r for r in all_r if not r.get("completed")]
        failed_total = len(all_f) + len(unconfirmed)
        total_attempts = len(all_r) + len(all_f)

        W = 126
        lines: list[str] = []

        def _l(msg: str, *a) -> None:
            """Log + accumulate for file."""
            formatted = msg % a if a else msg
            logger.info(formatted)
            lines.append(formatted)

        _l("")
        _l("═" * W)
        _l("  KELKOO CLICK RESULTS — %d sessions | %d total attempts",
           len(ALL_SESSIONS_STATS), total_attempts)
        _l("═" * W)
        _l("  %-4s  %-8s  %-14s  %-22s  %-38s  %4s  %-12s  %s",
           "#", "Session", "Page", "Proxy", "Merchant URL", "Wait", "Captcha", "Status")
        _l("  " + "─" * (W - 2))

        row = 0
        for s in ALL_SESSIONS_STATS:
            page_lbl = s.get("page", "?")[:14]
            for r in s["redirections"]:
                row += 1
                status = "✅ CONFIRMED" if r.get("completed") else "❌ UNCONFIRMED"
                merchant = r["to"][:38] if r.get("to") else "—"
                cap = _captcha_lbl(r.get("captcha", "none"))
                _l("  %-4d  %-8s  %-14s  %-22s  %-38s  %3ds  %-12s  %s",
                   row, f"#{s['session']}", page_lbl,
                   r.get("proxy", "?")[:22], merchant,
                   r.get("read_secs", 0), cap, status)
            for f in s["failures"]:
                row += 1
                cap = _captcha_lbl(f.get("captcha", "none"))
                _l("  %-4d  %-8s  %-14s  %-22s  %-38s  %4s  %-12s  ❌",
                   row, f"#{s['session']}", page_lbl, f.get("proxy", "—")[:22],
                   f["reason"][:38], "—", cap)

        _l("  " + "─" * (W - 2))
        _l("  ✅ Confirmed (merchant opened + checked): %d", len(confirmed))
        strict_confirmed = sum(
            bool(r.get("merchant_validated_after_dwell")) and 200 <= (r.get("http_status") or 0) < 300
            for r in confirmed
        )
        _l("     With HTTP/content checks after dwell: %d", strict_confirmed)
        _l("     Legacy confirmations without retained validation proof: %d", len(confirmed) - strict_confirmed)
        _l("  ❌ Unconfirmed (opened but incomplete): %d", len(unconfirmed))
        _l("  ❌ Failed (errors/challenges/timeouts): %d", len(all_f))
        _l("  ❌ TOTAL FAILED CLICKS:                %d", failed_total)

        cap_seen   = (sum(1 for r in all_r if r.get("captcha", "none") != "none") +
                      sum(1 for f in all_f if f.get("captcha", "none") != "none"))
        cap_solved = (sum(1 for r in all_r if r.get("captcha") == "solved") +
                      sum(1 for f in all_f if f.get("captcha") == "solved"))
        challenge_rows = [
            r for r in all_r
            if r.get("captcha", "none") != "none"
        ] + [
            f for f in all_f
            if f.get("captcha", "none") != "none" or "press-and-hold" in (f.get("reason", "").lower())
        ]
        if cap_seen:
            _l("  🧩 Captcha: %d seen  |  %d solved by CapSolver  |  %d not solved",
               cap_seen, cap_solved, cap_seen - cap_solved)
        if challenge_rows:
            pages = sorted({c.get("page", "?") for c in challenge_rows})
            press_hold_count = sum(
                1 for c in challenge_rows
                if "press_hold" in str(c.get("captcha", "")) or "press-and-hold" in str(c.get("reason", "")).lower()
            )
            _l("  🧩 Challenge pages: %s", ", ".join(pages))
            _l("  🧩 Press-and-hold hits: %d", press_hold_count)

        if all_f:
            _l("  " + "─" * (W - 2))
            _l("  FAILED LINK DETAILS:")
            for session in ALL_SESSIONS_STATS:
                for failure in session["failures"]:
                    _l("    Session #%s | page=%s | proxy=%s",
                       session["session"], session.get("page", "?"), failure.get("proxy", "—"))
                    _l("      Affiliate URL: %s", failure.get("href") or "—")
                    _l("      Reason: %s", failure.get("reason", "unknown"))
                    if failure.get("challenge_url"):
                        _l("      Verification page: %s", failure["challenge_url"])

        # Keep the compact summary last so verbose failure details cannot hide it.
        page_totals = dict.fromkeys(expected_pages or [])
        for session in ALL_SESSIONS_STATS:
            page_totals.setdefault(session.get("page", "?"), None)
        page_totals = {page: {"sessions": 0, "interrupted": 0, "attempts": 0,
                              "confirmed": 0, "unconfirmed": 0, "errors": 0}
                       for page in page_totals}
        for session in ALL_SESSIONS_STATS:
            counts = page_totals[session.get("page", "?")]
            counts["sessions"] += 1
            counts["interrupted"] += int(session.get("cancelled", False))
            redirects = session["redirections"]
            counts["confirmed"] += sum(bool(r.get("completed")) for r in redirects)
            counts["unconfirmed"] += sum(not r.get("completed") for r in redirects)
            counts["errors"] += len(session["failures"])
            counts["attempts"] += len(redirects) + len(session["failures"])
        _l("  " + "─" * (W - 2))
        _l("  PER-PAGE BREAKDOWN (click results):")
        _l("    %-16s %8s %8s %9s %11s %8s %12s %10s",
           "Page", "Sessions", "Attempts", "Confirmed", "Unconfirmed", "Failed", "Interrupted", "Click rate")
        for page, counts in page_totals.items():
            rate = ("%.1f%%" % (100 * counts["confirmed"] / counts["attempts"])
                    if counts["attempts"] else "—")
            _l("    %-16s %8d %8d %9d %11d %8d %12d %10s",
               page, counts["sessions"], counts["attempts"], counts["confirmed"],
               counts["unconfirmed"], counts["errors"] + counts["unconfirmed"],
               counts["interrupted"], rate)
        _l("  ── TOTAL ATTEMPTS: %d  │  CLICK SUCCESS RATE: %.0f%%",
           total_attempts,
           100 * len(confirmed) / total_attempts if total_attempts else 0)
        _l("═" * W)

        # ── Save to file ──────────────────────────────────────────────────
        os.makedirs(REPORT_DIR, exist_ok=True)
        ts_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        report_path = os.path.join(REPORT_DIR, f"{ts_str}_report.txt")
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        evidence_path = report_path.replace("_report.txt", "_evidence.json")
        with open(evidence_path, "w", encoding="utf-8") as fh:
            json.dump({"schema_version": 2, "strict_confirmed": strict_confirmed,
                       "legacy_confirmed": len(confirmed) - strict_confirmed,
                       "sessions": ALL_SESSIONS_STATS}, fh, ensure_ascii=False, indent=2)
        logger.info("Report saved → %s", report_path)
        logger.info("Merchant validation evidence saved → %s", evidence_path)

    except Exception as report_exc:
        logger.warning("Could not generate report: %s", report_exc)


if __name__ == "__main__":
    # Windows requires ProactorEventLoop for subprocess support
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    asyncio.run(main())
