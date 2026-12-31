"""One tracking database plus any number of storage databases."""
import asyncio
import hashlib
import secrets
from urllib.parse import urlsplit

from motor.motor_asyncio import AsyncIOMotorClient

from app import config
from app.core import crypto
from app.logger import LOGGER

QUOTA_WORDS = ("quota", "storage", "space", "over your")


class StorageFull(RuntimeError):
    pass


class StorageOffline(RuntimeError):
    pass


def fingerprint(uri: str) -> str:
    #----- Host and database only, so a changed password keeps the same identity
    parts = urlsplit(uri)
    return hashlib.sha256(f"{parts.netloc.split('@')[-1]}{parts.path}".encode()).hexdigest()[:16]


def masked(uri: str) -> str:
    parts = urlsplit(uri)
    return f"{parts.scheme}://{parts.netloc.split('@')[-1]}"


class Database:
    def __init__(self):
        self.tracking = None
        #----- id -> {"db", "label", "uri", "env", "online"}
        self.storages: dict = {}
        self.active = ""
        self.limit_mb = 450

    def _client(self, uri: str):
        return AsyncIOMotorClient(uri, serverSelectionTimeoutMS=8000)

    async def connect(self) -> None:
        self.tracking = self._client(config.DATABASE[0])[config.DB_NAME]
        await self.tracking.command("ping")
        state = await self.tracking["state"].find_one({"_id": "storage"}) or {}
        self.limit_mb = state.get("limit_mb", 450)
        for uri in config.DATABASE[1:]:
            await self._attach(uri, env=True)
        async for doc in self.tracking["storages"].find({"env": False}):
            uri = crypto.decrypt(doc.get("uri", ""))
            if uri:
                await self._attach(uri, env=False)
        self.active = state.get("active") if state.get("active") in self.storages else next(iter(self.storages), "")

    async def _attach(self, uri: str, env: bool) -> str:
        key = fingerprint(uri)
        if key == fingerprint(config.DATABASE[0]):
            raise ValueError("That is the tracking database")
        doc = await self.tracking["storages"].find_one({"fingerprint": key})
        if not doc:
            doc = {"fingerprint": key, "id": secrets.token_hex(4), "env": env, "uri": "" if env else crypto.encrypt(uri)}
            await self.tracking["storages"].insert_one(dict(doc))
        entry = {"db": self._client(uri)[config.DB_NAME], "uri": uri, "env": doc["env"], "online": True}
        try:
            await entry["db"].command("ping")
            await entry["db"]["music_tracks"].create_index("id", unique=True)
        except Exception as e:
            entry["online"] = False
            LOGGER.error(f"Storage {masked(uri)} is offline: {e}")
        self.storages[doc["id"]] = entry
        return doc["id"]

    async def add_storage(self, uri: str) -> str:
        if not uri.startswith(("mongodb://", "mongodb+srv://")):
            raise ValueError("Enter a mongodb:// or mongodb+srv:// address")
        if any(fingerprint(s["uri"]) == fingerprint(uri) for s in self.storages.values()):
            raise ValueError("This database is already added")
        await self._client(uri)[config.DB_NAME].command("ping")
        return await self._attach(uri, env=False)

    async def remove_storage(self, sid: str) -> None:
        entry = self.storages.get(sid)
        if not entry:
            raise ValueError("Unknown storage")
        if entry["env"]:
            raise ValueError("Remove this one from the DATABASE setting")
        if not entry["online"] or await entry["db"]["music_tracks"].count_documents({}):
            raise ValueError("Drain it first")
        self.storages.pop(sid)
        await self.tracking["storages"].delete_one({"id": sid})
        if self.active == sid:
            await self.set_active(next(iter(self.storages)))

    async def set_active(self, sid: str) -> None:
        self.active = sid
        await self.tracking["state"].update_one({"_id": "storage"}, {"$set": {"active": sid}}, upsert=True)

    async def set_limit(self, limit_mb: int) -> None:
        self.limit_mb = max(10, limit_mb)
        await self.tracking["state"].update_one({"_id": "storage"}, {"$set": {"limit_mb": self.limit_mb}}, upsert=True)

    async def size_mb(self, sid: str) -> float:
        try:
            stats = await self.storages[sid]["db"].command("dbStats")
            return (stats.get("dataSize", 0) + stats.get("indexSize", 0)) / 1_048_576
        except Exception:
            #----- Some hosts forbid dbStats; the quota error is then the signal
            return 0.0

    async def writable(self, exclude: tuple = ()) -> str:
        """Id of a storage with room, preferring the active one."""
        order = [self.active, *[s for s in self.storages if s != self.active]]
        for sid in order:
            if sid and sid not in exclude and self.storages[sid]["online"] and await self.size_mb(sid) < self.limit_mb:
                if sid != self.active:
                    await self.set_active(sid)
                    LOGGER.info(f"Switched to storage {sid}")
                return sid
        raise StorageFull("Every storage database is full or offline. Add one in Settings")

    async def fan_out(self, func, strict: bool = False) -> list:
        """Run func on every storage in parallel: [(id, result)]. Offline ones are skipped unless strict."""
        ids = list(self.storages)

        async def one(sid):
            try:
                if not self.storages[sid]["online"]:
                    #----- Try again: an outage at startup should not need a restart
                    await self.storages[sid]["db"].command("ping")
                    self.storages[sid]["online"] = True
                return sid, await func(self.storages[sid]["db"])
            except Exception as e:
                if strict:
                    raise StorageOffline(f"Storage {sid} is not reachable") from e
                LOGGER.warning(f"Storage {sid} skipped: {e}")
                return None

        return [r for r in await asyncio.gather(*(one(s) for s in ids)) if r]


db = Database()
