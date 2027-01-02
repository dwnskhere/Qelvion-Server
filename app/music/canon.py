"""The canonical catalogue, kept up to date one changed file at a time.

Each Telegram file has a "contribution record" naming its recording, release and artists. When a
file changes, only those entries are recalculated from their own files, so the cost does not grow
with the size of the library, and running the same update twice changes nothing.
Tracks and matches are never altered here, so the catalogue can be built again from them.
"""
import asyncio
import json
import secrets
import time
from collections import Counter

from app.core.database import db
from app.logger import LOGGER
from app.music import jobs, store
from app.music.text import normalize

TYPES = ("album", "single", "ep")
NO_NAME = {"", "unknown artist", "unknown", normalize("Various Artists")}
LOSSLESS = ("flac", "wav")
#----- Wait before asking a provider, so that an album's files arrive together
SETTLE = 30
#----- New names, so the 0.6 collections stay untouched for a rollback
ARTISTS, GROUPS, EDITIONS, RECORDINGS, FILES, KEYS = (
    "cat_artists", "cat_groups", "cat_editions", "cat_recordings", "cat_files", "cat_keys")
_locks: dict = {}


def _col(name: str):
    return db.tracking[name]


def _lock(key: str) -> asyncio.Lock:
    if len(_locks) > 5000:
        for old in [k for k, v in _locks.items() if not v.locked()]:
            del _locks[old]
    return _locks.setdefault(key, asyncio.Lock())


def release_key(t: dict) -> str:
    """Which files belong to one release, before any match. Performers do not split an album."""
    if t.get("mb_release_group_id"):
        return "mb:" + t["mb_release_group_id"]
    album = normalize(t.get("album") or "")
    if t.get("album_artist"):
        return f"al:{normalize(t['album_artist'])}|{album}"
    #----- Without an album artist, the title and year hold the release together
    return f"al:?|{album}|{t.get('year') or ''}"


def cluster_key(t: dict) -> str:
    """The unit that is matched with a provider. A file without an album tag stands alone."""
    if not (t.get("album") or t.get("mb_release_group_id")):
        return "tr:" + t["id"]
    key = release_key(t)
    #----- Without an album artist, one channel's upload is the safest boundary for a shared title
    return f"{key}|{t['chat_id']}" if key.startswith("al:?|") else key


def clusters(tracks: list) -> dict:
    out: dict = {}
    for t in tracks:
        out.setdefault(cluster_key(t), []).append(t)
    return out


def terms(*values) -> list:
    """Words to search by. Bounded, so no document grows with the library."""
    return list(dict.fromkeys(w for v in values if v for w in normalize(str(v)).split()))[:80]


def quality(f: dict):
    return (f["format"] in LOSSLESS, f.get("bit_depth") or 0, f.get("sample_rate") or 0, f["_id"])


#----- Identity: a key (provider ID, name, release) is claimed once and keeps its Qelvion ID -----

async def _lookup(key: str):
    found = await _col(KEYS).find_one({"_id": key})
    return found["id"] if found else None


async def _claim(key: str, ident: str) -> str:
    await _col(KEYS).update_one({"_id": key}, {"$setOnInsert": {"id": ident}}, upsert=True)
    return await _lookup(key)


def _new(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


async def artist_for(name: str, mb: str, yt: str, renames: dict):
    """The artist a credit means, or None for "Unknown" and "Various Artists"."""
    if normalize(name) in NO_NAME:
        return None
    original = normalize(name)
    renamed = original in renames
    if renamed:
        #----- Your spelling wins over provider IDs, which also merges two entries
        name, mb, yt = renames[original], "", ""
    key = normalize(name) or name.casefold()
    ids = [(p, v) for p, v in (("musicbrainz", mb), ("youtube_music", yt)) if v]
    async with _lock("artist:" + key):
        found = None
        for provider, value in ids:
            found = found or await _lookup(f"a|{provider}:{value}")
        if not found:
            held = await _lookup(f"a|name:{key}")
            other = await _col(ARTISTS).find_one({"_id": held}) if held else None
            #----- Same name but a different ID from the same provider: a namesake, not this artist
            namesake = other and any(other["external_ids"].get(p) and v not in other["external_ids"][p] for p, v in ids)
            found = held if held and not namesake else _new("qar")
            if not namesake:
                found = await _claim(f"a|name:{key}", found)
        for provider, value in ids:
            await _claim(f"a|{provider}:{value}", found)
        doc = await _col(ARTISTS).find_one({"_id": found})
        before = json.dumps(doc, sort_keys=True)
        if not doc:
            doc = {"_id": found, "name": name, "sort": key, "aliases": [], "terms": [], "image": None,
                   "external_ids": {"musicbrainz": [], "youtube_music": []},
                   "albums": 0, "singles": 0, "eps": 0, "unsorted": 0, "tracks": 0}
        if renamed:
            doc.update(name=name, sort=key)
        doc["aliases"] = list(dict.fromkeys([*doc["aliases"], name, original]))[:30]
        for provider, value in ids:
            doc["external_ids"][provider] = list(dict.fromkeys([*doc["external_ids"][provider], value]))[:10]
        doc["terms"] = terms(doc["name"], *doc["aliases"])
        if json.dumps(doc, sort_keys=True) != before:
            await _col(ARTISTS).replace_one({"_id": found}, doc, upsert=True)
    return found


def _types(doc: dict, items: list):
    """(primary type, secondary types). Your correction first, then the match, then the files."""
    own = next((t["override"]["release_type"] for t in items if (t.get("override") or {}).get("release_type")), None)
    tagged = Counter(t["release_type"] for t in items if t.get("release_type")).most_common(1)
    tagged = tagged[0][0] if tagged else None
    secondary = set((doc or {}).get("secondary", []))
    matched = (doc or {}).get("type")
    if "soundtrack" in (matched, tagged, own):
        secondary.add("soundtrack")
    for value in (own, matched, tagged):
        if value in TYPES:
            return value, sorted(secondary)
        #----- A film soundtrack is an album unless something says single or EP
        if value == "soundtrack":
            return "album", sorted(secondary)
        if value == "other" and value == own:
            break
    return "unknown", sorted(secondary)


def _track_names(t: dict) -> list:
    if "artist" in (t.get("override") or {}):
        return [t["artist"]]
    return t.get("artists") or ([t["artist"]] if t.get("artist") else [])


#----- One file -----

async def _file_record(t: dict) -> dict:
    renames = await store.artist_names()
    ck = cluster_key(t)
    doc = await store.resolution(ck)
    doc = doc if doc and doc.get("status") == "resolved" else None
    youtube = bool(doc) and doc.get("source") == "ytmusic"
    override = t.get("override") or {}
    index = (doc or {}).get("matches", {}).get(t["id"])
    row = doc["tracklist"][index] if index is not None else None

    async def ids(credits):
        found = [await artist_for(n, mb, yt, renames) for n, mb, yt in credits]
        return list(dict.fromkeys(i for i in found if i))

    if row and row.get("artists") and "artist" not in override:
        performers = [(a["name"], "" if youtube else a.get("id", ""), a.get("id", "") if youtube else "")
                      for a in row["artists"]]
    else:
        names, mbids = _track_names(t), t.get("mb_artist_ids") or []
        performers = [(n, mbids[i] if len(mbids) == len(names) else "", "") for i, n in enumerate(names)]
    #----- Only a stated album artist owns a release here; otherwise the release decides
    if override.get("album_artist"):
        owners = [(override["album_artist"], "", "")]
    elif doc and doc.get("artists"):
        owners = [(a["name"], "" if youtube else a.get("id", ""), a.get("id", "") if youtube else "")
                  for a in doc["artists"]]
    else:
        names = t.get("album_artists") or ([t["album_artist"]] if t.get("album_artist") else [])
        mbids = t.get("mb_album_artist_ids") or []
        owners = [(n, mbids[i] if len(mbids) == len(names) else "", "") for i, n in enumerate(names)]

    performer_ids, owner_ids = await ids(performers), await ids(owners)
    kind, secondary = _types(doc, [t])
    album = override.get("album") or (doc or {}).get("title") or t.get("album") or ""
    provider = None
    if doc:
        provider = "youtube_music:" + doc["group_id"][3:] if youtube else "musicbrainz:" + doc["group_id"]
    elif t.get("mb_release_group_id"):
        provider = "musicbrainz:" + t["mb_release_group_id"]

    gid = None
    if album:
        who = ",".join(sorted(owner_ids)) or f"?{t.get('year') or ''}:{t['chat_id']}"
        local = f"g|local:{normalize(album) or album}|{who}"
        async with _lock("group:" + local):
            gid = (await _lookup("g|" + provider) if provider else None) or await _lookup(local) or _new("qrg")
            if provider:
                gid = await _claim("g|" + provider, gid)
            await _claim(local, gid)

    disc, number = (row["disc"], row["no"]) if row else (t.get("disc_no") or 1, t.get("track_no"))
    if row and row.get("recording"):
        identity = f"mb:{row['recording']}"
    elif t.get("mb_recording_id"):
        identity = f"mb:{t['mb_recording_id']}"
    elif gid:
        identity = f"{gid}|{disc}|{normalize(row['title'] if row else t['title'])}"
    else:
        identity = f"file:{t['id']}"
    recording = await _claim("r|" + identity, _new("qrec"))

    names = _track_names(t)
    return {
        "_id": t["id"], "recording_id": recording, "group_id": gid, "cluster": ck,
        "akey": normalize((t.get("album_artists") or [t.get("album_artist") or (names[0] if names else "")])[0]),
        "matched": bool(doc), "artist_ids": performer_ids, "owner_ids": owner_ids, "type": kind,
        "secondary": secondary, "album": album, "title": row["title"] if row else t["title"],
        "credits": ", ".join(n for n, _, _ in performers), "disc": disc, "no": number,
        "date": (doc or {}).get("date") or t.get("release_date") or str(t.get("year") or ""),
        "format": t["format"], "bit_depth": t.get("bit_depth"), "sample_rate": t.get("sample_rate"),
        "duration": t.get("duration"), "isrc": t.get("isrc", ""), "album_id": t.get("album_id"),
        "art_group": "rg-" + doc["group_id"] if doc else None, "image": (doc or {}).get("image"),
        "edition": (doc.get("release_id") or doc["group_id"]) if doc else None, "at": int(time.time()),
    }


async def project(track_id: str, heartbeat=None) -> None:
    """Bring the catalogue in line with one file: added, changed, hidden or gone."""
    old = await _col(FILES).find_one({"_id": track_id})
    track = await store.get_track(track_id)
    if not track and any(not s["online"] for s in db.storages.values()):
        raise RuntimeError("A storage database is offline; the file may be on it")
    new = await _file_record(track) if track and track.get("status") == "ready" else None
    if new:
        await _col(FILES).replace_one({"_id": track_id}, new, upsert=True)
    else:
        await _col(FILES).delete_one({"_id": track_id})
    both = [f for f in (old, new) if f]
    artists = {a for f in both for a in f["artist_ids"] + f["owner_ids"]}
    for gid in {f["group_id"] for f in both if f["group_id"]}:
        artists |= await refresh_group(gid)
    #----- After the release, which gives the recording its cover and title
    for rid in {f["recording_id"] for f in both}:
        await refresh_recording(rid)
    for aid in artists:
        await refresh_artist(aid)
    #----- Ask providers about what is still unidentified
    if new and not new["matched"]:
        if new["album"]:
            await jobs.enqueue("match", new["cluster"], delay=SETTLE, again=False)
        if new["akey"] not in NO_NAME:
            await jobs.enqueue("discover", new["akey"], delay=SETTLE, again=False)


#----- Entities, each recalculated from its own files -----

async def refresh_recording(rid: str) -> None:
    async with _lock(rid):
        files = await _col(FILES).find({"recording_id": rid}).limit(200).to_list(200)
        if not files:
            await _col(RECORDINGS).delete_one({"_id": rid})
            return
        files.sort(key=quality, reverse=True)
        best = files[0]
        linked = next((f for f in files if f["group_id"]), None)
        group = await _col(GROUPS).find_one({"_id": linked["group_id"]}) if linked else None
        ids = list(dict.fromkeys(a for f in files for a in f["artist_ids"]))[:20]
        found = await _col(ARTISTS).find({"_id": {"$in": ids}}).to_list(None)
        names = {a["_id"]: a["name"] for a in found}
        album = group["title"] if group else best["album"]
        #----- The release's artists find the song too, even when someone else sings it
        owners = (group or {}).get("owner_ids", [])
        owner_names = (group or {}).get("artists", [])
        art = await store.art_among([f["album_id"] for f in files if f.get("album_id")])
        shown = [names[i] for i in ids if i in names]
        await _col(RECORDINGS).replace_one({"_id": rid}, {
            "_id": rid, "title": best["title"], "sort": normalize(best["title"]), "artist_ids": ids,
            "artists": shown, "owner_ids": owners, "group_id": linked["group_id"] if linked else None, "album_title": album,
            "cover": (group or {}).get("cover") or next((f["album_id"] for f in files if f.get("album_id") in art), None),
            "image": (group or {}).get("image"), "preferred_asset_id": best["_id"], "asset_count": len(files),
            "format": best["format"], "bit_depth": best.get("bit_depth"), "sample_rate": best.get("sample_rate"),
            "duration": best.get("duration"),
            "terms": terms(best["title"], *(f["title"] for f in files), *shown, *(f["credits"] for f in files), album, *owner_names,
                           *(f.get("isrc") for f in files)),
        }, upsert=True)


async def refresh_group(gid: str) -> set:
    """Returns every artist whose counts this release touches."""
    async with _lock(gid):
        old = await _col(GROUPS).find_one({"_id": gid})
        touched = set((old or {}).get("owner_ids", []))
        files = await _col(FILES).find({"group_id": gid}).limit(3000).to_list(3000)
        if not files:
            await _col(GROUPS).delete_one({"_id": gid})
            await _col(EDITIONS).delete_many({"group_id": gid})
            return touched
        owners = list(dict.fromkeys(a for f in files for a in f["owner_ids"]))[:10]
        if not owners:
            #----- No album artist anywhere: only someone on most of the songs can be the owner
            counts = Counter(a for f in files for a in set(f["artist_ids"]))
            if counts and max(counts.values()) * 2 > len(files):
                owners = [a for a, n in counts.items() if n == max(counts.values())]
        known = Counter(f["type"] for f in files if f["type"] != "unknown").most_common(1)
        dates = sorted(f["date"] for f in files if f["date"])
        art = await store.art_among([x for f in files for x in (f.get("art_group"), f.get("album_id")) if x])
        covers = [f["art_group"] for f in files] + [f["album_id"] for f in files]
        found = await _col(ARTISTS).find({"_id": {"$in": owners}}).to_list(None)
        names = [a["name"] for a in found]
        recordings = {f["recording_id"] for f in files}
        tracks = len(recordings)
        editions = {}
        for f in files:
            if f["edition"] and f["edition"] not in editions:
                doc = await store.resolution(f["cluster"])
                if doc and doc.get("tracklist"):
                    editions[f["edition"]] = doc
        await _col(EDITIONS).delete_many({"group_id": gid})
        for edition, doc in editions.items():
            await _col(EDITIONS).replace_one({"_id": f"{gid}:{edition}"}, {
                "_id": f"{gid}:{edition}", "group_id": gid, "edition": edition, "title": doc["title"],
                "date": doc.get("date", ""), "tracklist": doc["tracklist"]}, upsert=True)
            tracks = max(tracks, len(doc["tracklist"]))
        title = Counter(f["album"] for f in files).most_common(1)[0][0]
        await _col(GROUPS).replace_one({"_id": gid}, {
            "_id": gid, "title": title, "sort": normalize(title), "type": known[0][0] if known else "unknown",
            "secondary": sorted({s for f in files for s in f["secondary"]}), "owner_ids": owners, "artists": names,
            "date": dates[0] if dates else "", "cover": next((c for c in covers if c in art), None),
            "image": next((f["image"] for f in files if f.get("image")), None),
            "tracks": tracks, "available": len(recordings), "terms": terms(title, *names),
        }, upsert=True)
        return touched | set(owners)


async def refresh_artist(aid: str) -> None:
    async with _lock(aid):
        doc = await _col(ARTISTS).find_one({"_id": aid})
        if not doc:
            return
        before = dict(doc)
        for kind, field in (("album", "albums"), ("single", "singles"), ("ep", "eps"), ("unknown", "unsorted")):
            doc[field] = await _col(GROUPS).count_documents({"owner_ids": aid, "type": kind})
        doc["tracks"] = await _col(FILES).count_documents({"artist_ids": aid})
        if not doc["tracks"] and not any(doc[f] for f in ("albums", "singles", "eps", "unsorted")):
            #----- Nothing of yours is left. The key stays, so the same ID returns with the music
            await _col(ARTISTS).delete_one({"_id": aid})
            return
        info = await _col("music_artist_info").find_one({"key": {"$in": [normalize(a) for a in doc["aliases"]]},
                                                         "image": {"$gt": ""}})
        doc["image"] = info["image"] if info else doc.get("image")
        if doc != before:
            await _col(ARTISTS).replace_one({"_id": aid}, doc, upsert=True)


#----- Backfill: one bounded batch per job, with a checkpoint -----

BATCH = 300
QUEUE_LIMIT = 3000
#----- Above this many tracks you start the backfill yourself, after checking database space
AUTO_BACKFILL = 50_000


async def backfill(storage_id: str, heartbeat=None) -> bool:
    """Queue the next batch of existing tracks. True while there is more."""
    if storage_id not in db.storages:
        return False
    #----- Backpressure: the queue never holds much more than this
    if await _col("music_jobs").count_documents({"kind": "asset", "status": "queued"}, limit=QUEUE_LIMIT) >= QUEUE_LIMIT:
        await asyncio.sleep(5)
        return True
    state = await _col("cat_state").find_one({"_id": storage_id}) or {"last": "", "queued": 0}
    col = db.storages[storage_id]["db"]["music_tracks"]
    rows = await col.find({"id": {"$gt": state["last"]}}, {"_id": 0, "id": 1, "chat_id": 1, "msg_id": 1}
                          ).sort("id", 1).limit(BATCH).to_list(BATCH)
    if not rows:
        await _col("cat_state").update_one({"_id": storage_id}, {"$set": {"done": True}}, upsert=True)
        return False
    for t in rows:
        await store._route(t, storage_id)
        await jobs.enqueue("asset", t["id"], priority=20)
    #----- Saved after the batch is queued: a crash repeats a batch, never skips one
    await _col("cat_state").replace_one({"_id": storage_id}, {"_id": storage_id, "last": rows[-1]["id"],
                                        "queued": state["queued"] + len(rows), "done": False}, upsert=True)
    return True


async def start_backfill(restart: bool = False) -> None:
    for sid in db.storages:
        state = await _col("cat_state").find_one({"_id": sid})
        if restart:
            await _col("cat_state").delete_one({"_id": sid})
        if restart or not (state or {}).get("done"):
            await jobs.enqueue("backfill", sid, priority=80)


async def start_if_small() -> None:
    if await _col("cat_state").count_documents({}) or await store.count() <= AUTO_BACKFILL:
        await start_backfill()
    else:
        LOGGER.warning("Large library: press Tools, Re-check catalogue, once the tracking database has room")


async def state() -> dict:
    """Cheap counters for the panel: nothing is scanned."""
    storages = await _col("cat_state").find({}).to_list(None)
    waiting = await _col("music_jobs").count_documents({"kind": "asset", "status": {"$in": ["queued", "running"]}})
    return {"artists": await _col(ARTISTS).estimated_document_count(),
            "releases": await _col(GROUPS).estimated_document_count(),
            "recordings": await _col(RECORDINGS).estimated_document_count(),
            "files": await _col(FILES).estimated_document_count(), "waiting": waiting,
            "backfilling": len(storages) < len(db.storages) or any(not s.get("done") for s in storages),
            "started": bool(storages) or bool(await _col("music_jobs").count_documents({"kind": "backfill"}))}


async def ensure_indexes() -> None:
    for name in (ARTISTS, GROUPS, RECORDINGS):
        await _col(name).create_index([("sort", 1), ("_id", 1)])
        await _col(name).create_index("terms")
    await _col(GROUPS).create_index([("type", 1), ("sort", 1), ("_id", 1)])
    await _col(GROUPS).create_index([("owner_ids", 1), ("type", 1), ("date", -1), ("_id", 1)])
    await _col(RECORDINGS).create_index("artist_ids")
    await _col(EDITIONS).create_index("group_id")
    for field in ("recording_id", "group_id", "artist_ids", "owner_ids", "akey", "cluster"):
        await _col(FILES).create_index(field)
