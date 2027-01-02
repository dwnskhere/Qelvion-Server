import hashlib
import re
import secrets
import time

from app.core import crypto
from app.core.database import QUOTA_WORDS, StorageOffline, db
from app.music import jobs
from app.music.text import normalize, query_tokens

EDITABLE = ("title", "artist", "album", "album_artist", "genre", "year", "track_no", "disc_no", "duration", "release_type")
NO_ID = {"_id": 0}
SLIM = {"_id": 0, "lyrics": 0}
SEALED = ("addon_key", "signing_secret", "app_password")
#----- Your own data: mirrored to the tracking DB so a lost storage DB can be rebuilt by rescanning
USER_FIELDS = ("override", "hidden", "starred", "album_starred", "artist_starred", "plays", "played", "added")
SCHEMA = 1
def _col(name: str):
    return db.tracking[name]


def _hash(*parts) -> str:
    return hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()[:20]


async def ensure_indexes() -> None:
    await _col("music_user").create_index("id", unique=True)
    await _col("music_asset_registry").create_index("chat_id")
    await _col("music_resolutions").create_index("key")
    await _col("music_resolutions").create_index("status")
    for entry in db.storages.values():
        if entry["online"]:
            await entry["db"]["music_tracks"].create_index([("chat_id", 1), ("id", 1)])
            await entry["db"]["music_tracks"].create_index([("added", -1), ("msg_id", -1)])


#----- Config, key and app password (secrets are stored encrypted) -----

async def get_config() -> dict:
    doc = await _col("music_config").find_one({"_id": "config"}) or {}
    for name in SEALED:
        doc[name] = crypto.decrypt(doc.get(name, ""))
    return {"enabled": True, "auto_index": True, "channels": [], **doc}


async def set_config(**values) -> None:
    sealed = {k: crypto.encrypt(v) if k in SEALED else v for k, v in values.items()}
    await _col("music_config").update_one({"_id": "config"}, {"$set": sealed}, upsert=True)


#----- A new key also gets a new signing secret, so old media links stop working
async def rotate_key() -> None:
    await set_config(addon_key=secrets.token_urlsafe(32), signing_secret=secrets.token_hex(32))


async def revoke_key() -> None:
    await set_config(addon_key="", signing_secret="")


#----- Tracks -----

def track_id(chat_id: int, msg_id: int) -> str:
    return _hash(chat_id, msg_id)


def artist_name(t: dict) -> str:
    return t.get("album_artist") or t.get("artist") or "Unknown artist"


def artist_id(name: str) -> str:
    return "ar-" + _hash(normalize(name))


def album_id(t: dict) -> str:
    return "al-" + _hash(normalize(artist_name(t)), normalize(t.get("album") or ""))


def _derive(track: dict) -> dict:
    override = track.get("override") or {}
    track.update(override)
    #----- A hand-typed name replaces the list read from the file
    for field, names in (("artist", "artists"), ("album_artist", "album_artists")):
        if field in override:
            track[names] = []
    track["search_text"] = normalize(f"{track['title']} {track['artist']} {track['album']}")
    track["album_id"] = album_id(track)
    track["artist_id"] = artist_id(artist_name(track))
    complete = track["title"] != "Unknown" and track["artist"] and track.get("duration")
    track["status"] = "hidden" if track.get("hidden") else "ready" if complete else "needs_review"
    return track


async def _locate(tid: str, strict: bool = False):
    """(storage id, track) or (None, None). The registry normally names the one database to ask."""
    entry = await _col("music_asset_registry").find_one({"_id": tid})
    sid = (entry or {}).get("storage_id")
    if sid in db.storages and db.storages[sid]["online"]:
        doc = await db.storages[sid]["db"]["music_tracks"].find_one({"id": tid}, NO_ID)
        if doc:
            return sid, doc
    elif sid in db.storages and strict:
        raise StorageOffline(f"Storage {sid} is not reachable")
    for sid, doc in await db.fan_out(lambda d: d["music_tracks"].find_one({"id": tid}, NO_ID), strict):
        if doc:
            await _route(doc, sid)
            return sid, doc
    return None, None


async def _route(track: dict, sid: str) -> None:
    await _col("music_asset_registry").replace_one(
        {"_id": track["id"]}, {"_id": track["id"], "storage_id": sid, "chat_id": track["chat_id"],
                               "msg_id": track["msg_id"]}, upsert=True)


async def changed(ids, priority: int = 50) -> None:
    """The catalogue looks at these files again."""
    for tid in ids:
        await jobs.enqueue("asset", tid, priority=priority)


async def _write(track: dict, sid) -> str:
    """Update in place, or insert where there is room. A full database hands the record on."""
    tried = []
    while True:
        target = sid or await db.writable(tuple(tried))
        try:
            await db.storages[target]["db"]["music_tracks"].replace_one({"id": track["id"]}, track, upsert=True)
            break
        except Exception as e:
            if not any(w in str(e).lower() for w in QUOTA_WORDS):
                raise
            tried.append(target)
            sid = None
    for other in tried:
        await db.storages[other]["db"]["music_tracks"].delete_one({"id": track["id"]})
    await _route(track, target)
    return target


async def _mirror(track: dict) -> None:
    values = {k: track.get(k) for k in USER_FIELDS}
    await _col("music_user").update_one({"id": track["id"]}, {"$set": {"id": track["id"], **values}}, upsert=True)


async def upsert_track(track: dict) -> None:
    sid, old = await _locate(track["id"])
    if not old:
        #----- A record we cannot see might be on an offline database: do not duplicate it
        sid, old = await _locate(track["id"], strict=True)
    saved = await _col("music_user").find_one({"id": track["id"]}, NO_ID) or {}
    for field in USER_FIELDS:
        value = saved.get(field, (old or {}).get(field))
        if value is not None:
            track[field] = value
    track.setdefault("added", int(time.time()))
    track["schema_version"] = SCHEMA
    await _write(_derive(track), sid)
    await _mirror(track)
    await changed([track["id"]])


async def get_track(tid: str):
    return (await _locate(tid))[1]


async def _change(tid: str, apply, project: bool = True):
    sid, t = await _locate(tid)
    if not t:
        return None
    apply(t)
    await _write(_derive(t), sid)
    await _mirror(t)
    if project:
        await changed([tid], priority=90)
    return t


async def edit_track(tid: str, changes: dict):
    return await _change(tid, lambda t: t.update(override={**(t.get("override") or {}),
                                                         **{k: v for k, v in changes.items() if k in EDITABLE}}))


async def set_fields(tid: str, **values) -> None:
    await _change(tid, lambda t: t.update(values))


async def add_play(tid: str) -> None:
    await _change(tid, lambda t: t.update(plays=(t.get("plays") or 0) + 1, played=int(time.time())), project=False)


async def _find(mongo: dict) -> list:
    found = await db.fan_out(lambda d: d["music_tracks"].find(mongo, SLIM).to_list(None))
    #----- A half-finished drain can leave one record in two places
    return list({t["id"]: t for _, rows in found for t in rows}.values())


async def ready_tracks() -> list:
    return await _find({"status": "ready"})


def _filter(tokens: list, mongo: dict) -> dict:
    if tokens:
        mongo["$and"] = [{"search_text": {"$regex": re.escape(t)}} for t in tokens]
    return mongo


async def search(query: str, limit: int = 30) -> list:
    tokens = query_tokens(query)
    if not tokens:
        return []
    rows = await _find(_filter(tokens, {"status": "ready"}))
    wanted = normalize(query)

    def rank(t):
        title = normalize(t["title"])
        return (title == wanted or wanted.startswith(title + " "), title in wanted,
                t.get("bit_depth") or 0, t.get("sample_rate") or 0)

    return sorted(rows, key=rank, reverse=True)[:limit]


async def browse(query: str = "", status: str = "", page: int = 0, size: int = 50):
    mongo = _filter(query_tokens(query), {"status": status} if status else {"status": {"$ne": "hidden"}})
    top = (page + 1) * size
    order = [("added", -1), ("msg_id", -1)]
    found = await db.fan_out(lambda d: d["music_tracks"].find(mongo, SLIM).sort(order).limit(top).to_list(top))
    rows = sorted((t for _, part in found for t in part), key=lambda t: (t.get("added") or 0, t["msg_id"]), reverse=True)
    totals = await db.fan_out(lambda d: d["music_tracks"].count_documents(mongo))
    return rows[page * size:top], sum(n for _, n in totals)


async def count(status: str = "") -> int:
    mongo = {"status": status} if status else {"status": {"$ne": "hidden"}}
    return sum(n for _, n in await db.fan_out(lambda d: d["music_tracks"].count_documents(mongo)))


async def batches(mongo: dict = None, size: int = 200):
    """Every matching track, a bounded batch at a time, database by database."""
    for sid in list(db.storages):
        last = ""
        while db.storages[sid]["online"]:
            query = {**(mongo or {}), "id": {"$gt": last}}
            col = db.storages[sid]["db"]["music_tracks"]
            rows = await col.find(query, SLIM).sort("id", 1).limit(size).to_list(size)
            if not rows:
                break
            last = rows[-1]["id"]
            yield sid, rows


async def delete_messages(chat_id: int, msg_ids: list) -> None:
    ids = [track_id(chat_id, m) for m in msg_ids]
    await db.fan_out(lambda d: d["music_tracks"].delete_many({"chat_id": chat_id, "msg_id": {"$in": msg_ids}}))
    await _col("music_asset_registry").delete_many({"_id": {"$in": ids}})
    await changed(ids)


#----- Artist names corrected by hand: original (normalised) name -> shown name -----

async def artist_names() -> dict:
    return {d["key"]: d["name"] for d in await _col("music_artist_names").find({}, NO_ID).to_list(None)}


async def rename_artist(keys: list, name: str) -> None:
    for key in keys:
        await _col("music_artist_names").update_one({"key": key}, {"$set": {"key": key, "name": name}}, upsert=True)


#----- Metadata matches (in the tracking DB; rebuildable except the ones you chose) -----

async def resolution(key: str):
    return await _col("music_resolutions").find_one({"key": key}, NO_ID)


async def resolutions() -> dict:
    return {d["key"]: d for d in await _col("music_resolutions").find({}, NO_ID).to_list(None)}


async def save_resolution(doc: dict) -> None:
    await _col("music_resolutions").replace_one({"key": doc["key"]}, doc, upsert=True)


async def clear_resolutions(key: str = "") -> None:
    #----- Without a key, everything you did not choose yourself is looked up again
    await _col("music_resolutions").delete_many({"key": key} if key else {"manual": {"$ne": True}})


#----- Artists found by discovery -----

async def artist_info() -> dict:
    return {d["key"]: d for d in await _col("music_artist_info").find({}, NO_ID).to_list(None)}


async def save_artist_info(doc: dict) -> None:
    await _col("music_artist_info").replace_one({"key": doc["key"]}, doc, upsert=True)


async def reset_artist_info() -> None:
    #----- Looked-up artists are asked again; the ones you picked stay
    await _col("music_artist_info").delete_many({"status": {"$ne": "chosen"}})
    for doc in await artist_info():
        await _col("music_artist_info").update_one({"key": doc}, {"$set": {"tried": {}}})


#----- Cover art, one per album -----

async def art_among(ids: list) -> set:
    """Which of these covers exist, answered by the registry without touching storage."""
    rows = await _col("music_art_registry").find({"_id": {"$in": list(ids)}}).to_list(None)
    return {r["_id"] for r in rows}


async def save_art(aid: str, mime: str, data: bytes) -> None:
    sid = await db.writable()
    await db.storages[sid]["db"]["music_art"].replace_one({"id": aid}, {"id": aid, "mime": mime, "data": data},
                                                          upsert=True)
    await _col("music_art_registry").replace_one({"_id": aid}, {"_id": aid, "storage_id": sid}, upsert=True)


async def get_art(aid: str):
    entry = await _col("music_art_registry").find_one({"_id": aid})
    sid = (entry or {}).get("storage_id")
    if sid in db.storages and db.storages[sid]["online"]:
        return await db.storages[sid]["db"]["music_art"].find_one({"id": aid}, NO_ID)
    for sid, doc in await db.fan_out(lambda d: d["music_art"].find_one({"id": aid}, NO_ID)):
        if doc:
            await _col("music_art_registry").replace_one({"_id": aid}, {"_id": aid, "storage_id": sid}, upsert=True)
            return doc
    return None


#----- Empty one storage database so it can be removed -----

async def drain(sid: str) -> int:
    source, moved = db.storages[sid]["db"], 0
    for name in ("music_tracks", "music_art"):
        async for doc in source[name].find({}, NO_ID):
            target = await db.writable((sid,))
            await db.storages[target]["db"][name].replace_one({"id": doc["id"]}, doc, upsert=True)
            registry = "music_asset_registry" if name == "music_tracks" else "music_art_registry"
            await _col(registry).update_one({"_id": doc["id"]}, {"$set": {"storage_id": target}})
            await source[name].delete_one({"id": doc["id"]})
            moved += 1
    return moved


#----- Scan job -----

async def scan_job() -> dict:
    return await _col("music_scan_state").find_one({"_id": "job"}, NO_ID) or {}


async def save_scan_job(job: dict) -> None:
    await _col("music_scan_state").replace_one({"_id": "job"}, {"_id": "job", **job}, upsert=True)


async def pending(max_attempts: int, limit: int = 20) -> list:
    mongo = {"tags_pending": True, "tag_attempts": {"$lt": max_attempts}}
    found = await db.fan_out(lambda d: d["music_tracks"].find(mongo, SLIM).limit(limit).to_list(limit))
    return [t for _, rows in found for t in rows][:limit]


async def clear_tracks(chat_id: int) -> None:
    #----- Strict: a database that is away would keep its share of the channel
    await db.fan_out(lambda d: d["music_tracks"].find_one({"chat_id": chat_id}), strict=True)
    async for _, rows in batches({"chat_id": chat_id}):
        ids = [t["id"] for t in rows]
        await db.fan_out(lambda d: d["music_tracks"].delete_many({"id": {"$in": ids}}), strict=True)
        await _col("music_asset_registry").delete_many({"_id": {"$in": ids}})
        await changed(ids)
