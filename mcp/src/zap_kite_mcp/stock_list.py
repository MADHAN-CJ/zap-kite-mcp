"""Kite's daily instruments list, prepared once by this server for scripts that keep no files.

Each such script would otherwise download and index the list again. Kite serves it without a
login, so no user's session is involved. Scripts see the folder read-only.
"""

from __future__ import annotations

import logging
import tempfile
import threading
import time
from datetime import datetime
from datetime import time as clock
from pathlib import Path

import httpx

from zapkite.config import IST, now_ist
from zapkite.instruments import cache_filename, prune_cache, write_cache

log = logging.getLogger(__name__)

# Kite publishes the new list in the morning; one fetched earlier is yesterday's.
PUBLISHED_AT = clock(8, 45)
RETRY_AFTER_S = 60.0
WAIT_S = 20.0


class StockList:
    def __init__(
        self, folder: Path, base_url: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.folder = folder
        self._url = f"{base_url}/instruments"
        self._transport = transport
        self._lock = threading.Lock()
        self._job: threading.Thread | None = None
        self._failed_at = float("-inf")

    @property
    def _file(self) -> Path:
        return self.folder / cache_filename()

    def _due(self) -> bool:
        try:
            made = datetime.fromtimestamp(self._file.stat().st_mtime, IST)
        except FileNotFoundError:
            return True
        now = now_ist()
        published = datetime.combine(now.date(), PUBLISHED_AT, IST)
        return made < published <= now

    def refresh(self) -> threading.Thread | None:
        """Start preparing today's list in the background when it is missing or outdated."""
        with self._lock:
            if self._job is not None and self._job.is_alive():
                return self._job
            if not self._due() or time.monotonic() - self._failed_at < RETRY_AFTER_S:
                return None
            self._job = threading.Thread(target=self._prepare, name="stock-list", daemon=True)
            self._job.start()
            return self._job

    def ready(self) -> None:
        """Wait for today's list if there is none yet. When it cannot be prepared the script
        downloads its own copy, so this never fails."""
        job = self.refresh()
        if job is not None and not self._file.exists():
            job.join(WAIT_S)

    def _prepare(self) -> None:
        try:
            self._download()
        except Exception as e:
            self._failed_at = time.monotonic()
            log.warning("stock list not prepared: %s", e)

    def _download(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        target = self._file
        with (
            tempfile.TemporaryFile("w+b") as raw,
            httpx.Client(transport=self._transport, timeout=30, trust_env=False) as http,
            http.stream("GET", self._url, headers={"X-Kite-Version": "3"}) as response,
        ):
            response.raise_for_status()
            for chunk in response.iter_bytes():
                raw.write(chunk)
            raw.seek(0)
            if not raw.readline().startswith(b"instrument_token,") or not raw.readline():
                raise ValueError("the answer is not an instruments list")
            raw.seek(0)
            count = write_cache(str(target), (line.decode("utf-8") for line in raw))
        prune_cache(str(self.folder), target.name)
        log.info("stock list ready: %s (%d instruments)", target.name, count)
