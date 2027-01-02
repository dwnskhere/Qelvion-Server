"""Optional artist discovery through YouTube Music, using the unofficial ytmusicapi library.

Public mode only: no account, cookies or proxies. It has its own pacing, cache and circuit
breaker, so it can fail or be switched off without touching anything else.
"""
import asyncio
import functools
import random
import time

import requests

from app.core.database import db
from app.logger import LOGGER

INTERVAL = 2.0
TTL, MISSING_TTL = 14 * 86400, 86400
SCHEMA = 2


class Unavailable(RuntimeError):
    def __init__(self, message: str, wait: int = 600):
        super().__init__(message)
        self.wait = wait


def _thumbnail(data: dict) -> str:
    found = data.get("thumbnails") or []
    url = found[-1].get("url", "") if found else ""
    return url if url.startswith("https://") else ""


def _credits(entries) -> list:
    return [{"id": a.get("id") or "", "name": a["name"]} for a in entries or [] if a.get("name")]


def _kind(value) -> str:
    value = str(value or "").lower()
    return value if value in ("album", "single", "ep") else ""


class YouTubeMusic:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._client = None
        self.factory = self._build
        self.failures = 0
        self.open_until = 0.0
        self.last_ok = 0
        self.last_error = ""

    @staticmethod
    def _build():
        from ytmusicapi import YTMusic

        session = requests.Session()
        session.request = functools.partial(session.request, timeout=20)
        return YTMusic(requests_session=session)

    async def load(self) -> None:
        saved = await db.tracking["music_provider_state"].find_one({"_id": "youtube"}) or {}
        self.open_until, self.failures = saved.get("open_until", 0.0), saved.get("failures", 0)

    async def save(self) -> None:
        await db.tracking["music_provider_state"].replace_one(
            {"_id": "youtube"}, {"_id": "youtube", "open_until": self.open_until, "failures": self.failures},
            upsert=True)

    def status(self) -> dict:
        return {"last_ok": self.last_ok, "last_error": self.last_error,
                "paused_for": max(0, int(self.open_until - time.time()))}

    async def _call(self, method: str, *args, **kwargs):
        if self.open_until > time.time():
            raise Unavailable("YouTube Music is paused after errors", int(self.open_until - time.time()) + 1)
        async with self._lock:
            await asyncio.sleep(max(0, self._last + INTERVAL - time.time()))
            try:
                if not self._client:
                    self._client = await asyncio.to_thread(self.factory)
                result = await asyncio.to_thread(getattr(self._client, method), *args, **kwargs)
            except Exception as e:
                #----- Blocks, throttling and changed page layouts all mean "not available now"
                self.failures += 1
                self.last_error = f"{type(e).__name__}: {str(e)[:120]}"
                wait = min(60 * 2 ** (self.failures - 1), 3600) + random.randint(0, 15)
                self.open_until = time.time() + wait
                raise Unavailable(f"YouTube Music: {self.last_error}", wait)
            finally:
                self._last = time.time()
        self.failures, self.last_ok = 0, int(time.time())
        return result

    async def _cached(self, key: str, fetch):
        cache = db.tracking["music_yt_cache"]
        key = f"{SCHEMA}:{key}"
        hit = await cache.find_one({"_id": key})
        if hit and hit["expires"] > time.time():
            return hit["data"]
        data = await fetch()
        try:
            expires = time.time() + (TTL if data else MISSING_TTL)
            await cache.replace_one({"_id": key}, {"_id": key, "data": data, "expires": expires}, upsert=True)
        except Exception as e:
            LOGGER.warning(f"Discovery cache not saved: {e}")
        return data

    async def search_artists(self, name: str) -> list:
        async def fetch():
            found = await self._call("search", name, filter="artists", limit=5)
            return [{"id": r["browseId"], "name": r.get("artist") or r.get("title", ""), "image": _thumbnail(r)}
                    for r in found[:5] if r.get("browseId")]

        return await self._cached(f"search:{name.casefold()}", fetch)

    async def discography(self, artist_id: str) -> dict:
        async def fetch():
            artist = await self._call("get_artist", artist_id)
            releases = {}
            for shelf, default in (("albums", "album"), ("singles", "")):
                section = artist.get(shelf) or {}
                rows = section.get("results") or []
                if section.get("params") and section.get("browseId"):
                    rows = await self._call("get_artist_albums", section["browseId"], section["params"], limit=None)
                for row in rows:
                    if row.get("browseId") and row.get("title"):
                        #----- The singles shelf also holds EPs: the type stays open until the release page says
                        releases[row["browseId"]] = {"id": row["browseId"], "title": row["title"],
                                                     "type": _kind(row.get("type")) or default,
                                                     "year": str(row.get("year") or ""), "image": _thumbnail(row)}
            return {"id": artist_id, "name": artist.get("name", ""), "image": _thumbnail(artist),
                    "releases": list(releases.values())}

        return await self._cached(f"artist:{artist_id}", fetch)

    async def release(self, release_id: str) -> dict:
        async def fetch():
            album = await self._call("get_album", release_id)
            tracks = [{"disc": 1, "no": t.get("trackNumber") or number, "title": t.get("title", ""),
                       "duration": t.get("duration_seconds"), "recording": None,
                       "artists": _credits(t.get("artists"))}
                      for number, t in enumerate(album.get("tracks") or [], 1)]
            return {"id": release_id, "title": album.get("title", ""), "type": _kind(album.get("type")),
                    "year": str(album.get("year") or ""), "artists": _credits(album.get("artists")),
                    "image": _thumbnail(album), "tracks": tracks}

        return await self._cached(f"release:{release_id}", fetch)


youtube = YouTubeMusic()
