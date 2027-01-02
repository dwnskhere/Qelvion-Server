"""MusicBrainz and Cover Art Archive: one shared rate limit, a cache, backoff and a circuit breaker."""
import asyncio
import random
import time
from urllib.parse import urlencode

import httpx

from app.core.database import db
from app.logger import LOGGER
from app.version import VERSION

API = "https://musicbrainz.org/ws/2"
ART = "https://coverartarchive.org"
INTERVAL = 1.1
FOUND_TTL, MISSING_TTL = 30 * 86400, 86400
MAX_ART = 1_500_000


class Unavailable(RuntimeError):
    """The provider cannot be asked right now; try again after `wait` seconds."""

    def __init__(self, message: str, wait: int = 600):
        super().__init__(message)
        self.wait = wait


class MusicBrainz:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._last = 0.0
        self.failures = 0
        self.open_until = 0.0
        self.last_ok = 0
        self.last_error = ""
        self.transport = None

    async def load(self) -> None:
        #----- A restart must not start asking again during a pause
        saved = await db.tracking["music_provider_state"].find_one({"_id": "musicbrainz"}) or {}
        self.open_until, self.failures = saved.get("open_until", 0.0), saved.get("failures", 0)

    async def save(self) -> None:
        await db.tracking["music_provider_state"].replace_one(
            {"_id": "musicbrainz"}, {"_id": "musicbrainz", "open_until": self.open_until, "failures": self.failures},
            upsert=True)

    def status(self) -> dict:
        return {"last_ok": self.last_ok, "last_error": self.last_error,
                "paused_for": max(0, int(self.open_until - time.time()))}

    async def _send(self, url: str, contact: str):
        if self.open_until > time.time():
            raise Unavailable("MusicBrainz is paused after errors", int(self.open_until - time.time()) + 1)
        headers = {"User-Agent": f"Qelvion/{VERSION} ( {contact} )", "Accept": "application/json"}
        async with self._lock:
            await asyncio.sleep(max(0, self._last + INTERVAL - time.time()))
            try:
                async with httpx.AsyncClient(timeout=20, follow_redirects=True, transport=self.transport) as client:
                    reply = await client.get(url, headers=headers)
            except httpx.HTTPError as e:
                self._fail(f"{type(e).__name__}", 60)
            finally:
                self._last = time.time()
        if reply.status_code in (429, 503):
            after = reply.headers.get("retry-after", "")
            self._fail(f"HTTP {reply.status_code}", int(after) if after.isdigit() else 60)
        if reply.status_code >= 500:
            self._fail(f"HTTP {reply.status_code}", 60)
        self.failures, self.last_ok = 0, int(time.time())
        return reply

    def _fail(self, reason: str, wait: int):
        self.failures += 1
        self.last_error = reason
        #----- Back off further each time in a row, with jitter
        wait = max(wait, min(60 * 2 ** (self.failures - 1), 1800)) + random.randint(0, 10)
        self.open_until = time.time() + wait
        raise Unavailable(f"MusicBrainz: {reason}", wait)

    async def get(self, path: str, contact: str, **params):
        """Parsed JSON, or None when there is no such record. Both answers are cached."""
        url = f"{API}/{path}?{urlencode({**params, 'fmt': 'json'})}"
        cache = db.tracking["music_mb_cache"]
        hit = await cache.find_one({"_id": url})
        if hit and hit["expires"] > time.time():
            return hit["data"]
        reply = await self._send(url, contact)
        if reply.status_code not in (200, 400, 404):
            self._fail(f"HTTP {reply.status_code}", 300)
        data = reply.json() if reply.status_code == 200 else None
        ttl = FOUND_TTL if data else MISSING_TTL
        try:
            await cache.replace_one({"_id": url}, {"_id": url, "data": data, "expires": time.time() + ttl}, upsert=True)
        except Exception as e:
            LOGGER.warning(f"Metadata cache not saved: {e}")
        return data

    async def cover(self, group_id: str, contact: str):
        """(mime, bytes) of the release group's front cover thumbnail, or None."""
        try:
            reply = await self._send(f"{ART}/release-group/{group_id}/front-250", contact)
        except Unavailable:
            return None
        data = reply.content if reply.status_code == 200 else b""
        if not data or len(data) > MAX_ART:
            return None
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg", data
        return ("image/png", data) if data[:8] == b"\x89PNG\r\n\x1a\n" else None


musicbrainz = MusicBrainz()
