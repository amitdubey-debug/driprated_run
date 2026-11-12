"""Persist one warm-up attempt per proxy without storing credentials."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class ProxyWarmupRegistry:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self._locks = {}

    async def run_once(self, proxy, visit):
        if proxy is None:
            return False
        key = hashlib.sha256(proxy["server"].encode()).hexdigest()
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            marker = self.directory / f"{key}.json"
            record = {"attempted_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                      "status": "started"}
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                # Exclusive creation also prevents duplicate visits from another process.
                with marker.open("x", encoding="utf-8") as file:
                    json.dump(record, file)
            except FileExistsError:
                return False
            except OSError:
                logger.warning("Cannot save proxy warm-up marker; skipping optional visit")
                return False

            try:
                record["status"] = "completed" if await visit() else "skipped"
            except asyncio.CancelledError:
                record["status"] = "cancelled"
                raise
            except Exception as exc:
                record["status"] = "failed"
                logger.info("Optional proxy warm-up failed (%s); continuing", type(exc).__name__)
            finally:
                try:
                    marker.write_text(json.dumps(record) + "\n", encoding="utf-8")
                except OSError:
                    logger.warning("Could not update proxy warm-up outcome")
            return True
