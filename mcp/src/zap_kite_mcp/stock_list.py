"""Kite's instruments list, prepared once by this server for scripts that keep no files.

Kite makes a new list every day, usually before 08:30 IST, and sometimes replaces it later in the
day. No fixed time is documented, so the server asks often whether it changed ("304 Not Modified"
has no content) and downloads it only when it did.

Each such script would otherwise download and index the list again. Kite serves it without a
login, so no user's session is involved. Scripts see the folder read-only.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from pathlib import Path

import httpx

from zapkite.instruments import cache_filename, prune_cache, write_cache

log = logging.getLogger(__name__)

CHECK_EVERY_S = 30 * 60.0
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
        self._checked_at = float("-inf")
        # The file made from the last download and Kite's version tag for it.
        self._made: tuple[Path, str] | None = None

    @property
    def _file(self) -> Path:
        return self.folder / cache_filename()

    def _due(self) -> bool:
        return not self._file.exists() or time.monotonic() - self._checked_at >= CHECK_EVERY_S

    def refresh(self) -> threading.Thread | None:
        """Look for a newer list in the background when there is none for today or it is time to."""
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
        headers = {"X-Kite-Version": "3"}
        made = self._made if self._made is not None and self._made[0].exists() else None
        if made is not None:
            headers["If-None-Match"] = made[1]
        with (
            tempfile.TemporaryFile("w+b") as raw,
            httpx.Client(transport=self._transport, timeout=30, trust_env=False) as http,
            http.stream("GET", self._url, headers=headers) as response,
        ):
            if made is not None and response.status_code == httpx.codes.NOT_MODIFIED:
                # The first check of a day: the list is still the latest, only its name changes.
                os.replace(made[0], target)
                self._made = (target, made[1])
                self._checked_at = time.monotonic()
                return
            response.raise_for_status()
            for chunk in response.iter_bytes():
                raw.write(chunk)
            raw.seek(0)
            if not raw.readline().startswith(b"instrument_token,") or not raw.readline():
                raise ValueError("the answer is not an instruments list")
            raw.seek(0)
            count = write_cache(str(target), (line.decode("utf-8") for line in raw))
            tag = response.headers.get("etag")
            written = response.headers.get("last-modified", "unknown")
        self._made = (target, tag) if tag else None
        self._checked_at = time.monotonic()
        prune_cache(str(self.folder), target.name)
        log.info("stock list ready: %d instruments, written by Kite %s", count, written)
