"""The canonical catalogue: artists, release groups, editions, recordings and their Telegram files.

It is rebuilt in the background from the tracks, the accepted matches and your corrections,
and the Library only reads the result. Nothing here ever changes a track or a match, so the
whole catalogue can be dropped and built again. IDs stay the same across rebuilds.
"""
import asyncio
import hashlib
import json
import secrets
import time
from collections import Counter

from app.core.database import db
from app.logger import LOGGER
from app.music import store
from app.music.text import normalize

VERSION = 2
TYPES = ("album", "single", "ep")
VARIOUS = normalize("Various Artists")
NO_NAME = {"", "unknown artist", "unknown"}
COLLECTIONS = ("music_artists", "music_release_groups", "music_releases", "music_recordings",
               "music_recording_assets")
MIN_GAP = 60
_lock = asyncio.Lock()
_built = 0.0


def _col(name: str):
    return db.tracking[name]


def release_key(t: dict) -> str:
    """Which files belong to one release, before any match. Performers do not split an album."""
    if t.get("mb_release_group_id"):
        return "mb:" + t["mb_release_group_id"]
    album = normalize(t.get("album") or "")
    if t.get("album_artist"):
        return f"al:{normalize(t['album_artist'])}|{album}"
    #----- Without an album artist, the title and year hold the release together
    return f"al:?|{album}|{t.get('year') or ''}"


def clusters(tracks: list) -> dict:
    out: dict = {}
    for t in tracks:
        #----- A file without an album tag is looked at on its own
        loose = not (t.get("album") or t.get("mb_release_group_id"))
        out.setdefault("tr:" + t["id"] if loose else release_key(t), []).append(t)
    #----- Two different songs at one track number mean two different albums with one title
    for key in [k for k in out if k.startswith("al:?|")]:
        seen: dict = {}
        clash = any(t.get("track_no") and seen.setdefault((t.get("disc_no"), t["track_no"]), normalize(t["title"]))
                    != normalize(t["title"]) for t in out[key])
        if clash:
            for t in out.pop(key):
                out.setdefault(f"{key}|{normalize(t.get('artist') or '')}", []).append(t)
    return out


#----- Artist identity -----

class Identities:
    """Credits become artists: joined by provider IDs, and by name only when that is unambiguous."""

    def __init__(self, renames: dict):
        self.renames = renames
        self.seen: list = []

    def add(self, name: str, mb: str = "", yt: str = "") -> int:
        key = normalize(name)
        shown = self.renames.get(key, name)
        self.seen.append((normalize(shown), shown, key, mb or "", yt or "", key in self.renames))
        return len(self.seen) - 1

    def solve(self):
        by_name: dict = {}
        for name, _, _, mb, yt, _ in self.seen:
            entry = by_name.setdefault(name, {"mb": set(), "yt": set()})
            if mb:
                entry["mb"].add(mb)
            if yt:
                entry["yt"].add(yt)
        keys = []
        for name, _, _, mb, yt, renamed in self.seen:
            ids = by_name[name]
            single = len(ids["mb"]) <= 1 and len(ids["yt"]) <= 1
            if single or renamed:
                #----- One provider identity at most for this name (or you merged it by renaming)
                keys.append("name:" + name)
            else:
                #----- Two artists share the name: only an ID can say which one a credit means
                keys.append("mb:" + mb if mb else "yt:" + yt if yt else "name:" + name)
        #----- Different spellings with one provider ID are one artist
        parent: dict = {}

        def find(x):
            while parent.setdefault(x, x) != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for key, (_, _, _, mb, yt, _) in zip(keys, self.seen):
            for extra in (("mb:" + mb) if mb else None, ("yt:" + yt) if yt else None):
                if extra:
                    parent[find(extra)] = find(key)
        groups: dict = {}
        owner = []
        for number, key in enumerate(keys):
            root = find(key)
            groups.setdefault(root, []).append(number)
            owner.append(root)
        return owner, groups


class Registry:
    """Remembers which Qelvion ID belongs to which identity, so IDs survive rebuilds."""

    def __init__(self, known: dict):
        self.known, self.new, self.taken = known, {}, set()

    def get(self, prefix: str, keys: list) -> str:
        keys = sorted(set(keys), key=lambda k: (k.startswith("name:"), k))
        for key in keys:
            found = self.known.get(f"{prefix}|{key}")
            if found and found not in self.taken:
                break
        else:
            found = f"{prefix}_{secrets.token_hex(8)}"
        self.taken.add(found)
        for key in keys:
            if self.known.get(f"{prefix}|{key}") != found:
                self.known[f"{prefix}|{key}"] = self.new[f"{prefix}|{key}"] = found
        return found


#----- Reading one cluster -----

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


def _own(t: dict, field: str, fallback):
    return (t.get("override") or {}).get(field, fallback)


def _track_names(t: dict) -> list:
    if "artist" in (t.get("override") or {}):
        return [t["artist"]]
    return t.get("artists") or ([t["artist"]] if t.get("artist") else [])


def _owner_credits(items: list, doc: dict) -> list:
    """(name, mb, yt) of the artists a release belongs to. Never every performer on it."""
    own = next((t["override"]["album_artist"] for t in items if (t.get("override") or {}).get("album_artist")), None)
    if own:
        return [(own, "", "")]
    if doc:
        yt = doc.get("source") == "ytmusic"
        found = [(a["name"], "" if yt else a.get("id", ""), a.get("id", "") if yt else "") for a in doc["artists"]]
        if found:
            return found
    for t in items:
        names = t.get("album_artists") or ([t["album_artist"]] if t.get("album_artist") else [])
        if names:
            ids = t.get("mb_album_artist_ids") or []
            return [(n, ids[i] if len(ids) == len(names) else "", "") for i, n in enumerate(names)]
    #----- No album artist anywhere: only someone on most of the songs can be the owner
    counts = Counter(n for t in items for n in set(_track_names(t)))
    top = [n for n, c in counts.items() if c == max(counts.values())]
    if top and counts[top[0]] * 2 > len(items):
        ids = {n: i for t in items for n, i in zip(_track_names(t), t.get("mb_artist_ids") or [])}
        return [(n, ids.get(n, ""), "") for n in top]
    return []


def build(tracks: list, resolutions: dict, info: dict, renames: dict, art: set, registry: Registry) -> dict:
    names = Identities(renames)
    drafts = []
    for key, items in sorted(clusters(tracks).items()):
        doc = resolutions.get(key)
        doc = doc if doc and doc.get("status") == "resolved" else None
        album = _own(items[0], "album", (doc or {}).get("title") or items[0].get("album") or "")
        owners = [names.add(*c) for c in _owner_credits(items, doc)] if album else []
        songs = []
        for t in items:
            index = (doc or {}).get("matches", {}).get(t["id"])
            row = doc["tracklist"][index] if index is not None else None
            credits = []
            if row and row.get("artists") and "artist" not in (t.get("override") or {}):
                yt = doc.get("source") == "ytmusic"
                credits = [names.add(a["name"], "" if yt else a.get("id", ""), a.get("id", "") if yt else "")
                           for a in row["artists"]]
            else:
                ids = t.get("mb_artist_ids") or []
                listed = _track_names(t)
                credits = [names.add(n, ids[i] if len(ids) == len(listed) else "") for i, n in enumerate(listed)]
            songs.append((t, row, index, credits))
        drafts.append({"key": key, "doc": doc, "album": album, "items": items, "owners": owners, "songs": songs})
    #----- Artists that discovery identified from your own songs
    for akey, entry in info.items():
        if entry.get("artist_id"):
            names.add(entry.get("name", akey), "", entry["artist_id"])

    owner_of, groups = names.solve()
    artist_id, artists = {}, {}
    for root, members in sorted(groups.items()):
        rows = [names.seen[n] for n in members]
        shown = Counter(r[1] for r in rows).most_common(1)[0][0]
        renamed = [r[1] for r in rows if r[5]]
        mb = sorted({r[3] for r in rows if r[3]})
        yt = sorted({r[4] for r in rows if r[4]})
        aid = registry.get("qar", [f"mb:{i}" for i in mb] + [f"yt:{i}" for i in yt]
                           + ([] if root.startswith(("mb:", "yt:")) else [root]))
        artist_id[root] = aid
        aliases = sorted({r[1] for r in rows} | {r[2] for r in rows})
        image = next((info[r[2]]["image"] for r in rows if info.get(r[2], {}).get("image")
                      and info[r[2]].get("artist_id") in (yt or [info[r[2]].get("artist_id")])), None)
        artists[aid] = {"_id": aid, "name": renamed[0] if renamed else shown, "aliases": aliases,
                        "external_ids": {"musicbrainz": mb, "youtube_music": yt}, "image": image,
                        "albums": 0, "singles": 0, "eps": 0, "unsorted": 0, "tracks": 0}

    def ids_of(numbers):
        return list(dict.fromkeys(artist_id[owner_of[n]] for n in numbers
                                  if normalize(names.seen[n][1]) not in NO_NAME))

    #----- Release groups. One release found through two providers is still one card
    merged: dict = {}
    for draft in drafts:
        if not draft["album"]:
            continue
        draft["owner_ids"] = ids_of(draft["owners"])
        draft["type"], draft["secondary"] = _types(draft["doc"], draft["items"])
        base = (normalize(draft["album"]), tuple(sorted(draft["owner_ids"])), draft["type"])
        doc = draft["doc"]
        provider = None if not doc else ("youtube_music" if doc.get("source") == "ytmusic" else "musicbrainz")
        group_id = doc["group_id"].removeprefix("yt:") if doc else None
        if not provider and draft["key"].startswith("mb:"):
            provider, group_id = "musicbrainz", draft["key"][3:]
        slot = base if draft["owner_ids"] else (draft["key"],)
        bucket = merged.setdefault(slot, [])
        target = next((g for g in bucket if not provider or provider not in g["ext"] or g["ext"][provider] == group_id),
                      None)
        if not target:
            target = {"drafts": [], "ext": {}}
            bucket.append(target)
        if provider:
            target["ext"][provider] = group_id
        target["drafts"].append(draft)

    group_docs, releases, recordings, assets = {}, {}, {}, {}
    for slot, bucket in sorted(merged.items(), key=lambda kv: str(kv[0])):
        for group in bucket:
            parts = group["drafts"]
            first = max(parts, key=lambda d: (d["doc"] is not None, len(d["items"])))
            prefix = {"musicbrainz": "mb", "youtube_music": "yt"}
            gid = registry.get("qrg", [f"{prefix[p]}:{i}" for p, i in group["ext"].items()]
                               + [f"local:{d['key']}" for d in parts])
            owners = list(dict.fromkeys(a for d in parts for a in d["owner_ids"]))
            doc = first["doc"]
            dates = sorted(v for d in parts for v in [(d["doc"] or {}).get("date")] + [
                t.get("release_date") or str(t.get("year") or "") for t in d["items"]] if v)
            cover_ids = [f"rg-{d['doc']['group_id']}" for d in parts if d["doc"]] + \
                        [t["album_id"] for d in parts for t in d["items"]]
            editions = {}
            for draft in parts:
                chosen = draft["doc"]
                ekey = (chosen.get("release_id") or chosen["group_id"]) if chosen else draft["key"]
                rid = registry.get("qrel", [f"edition:{ekey}"])
                edition = editions.setdefault(rid, {
                    "_id": rid, "group_id": gid, "title": draft["album"],
                    "date": (chosen or {}).get("date", ""), "rows": {},
                    "provider": None if not chosen else chosen.get("source", "musicbrainz")})
                if chosen:
                    for index, row in enumerate(chosen["tracklist"]):
                        edition["rows"].setdefault((row["disc"], row["no"], ""), {
                            "disc": row["disc"], "no": row["no"], "title": row["title"],
                            "duration": row["duration"], "credits": ", ".join(a["name"] for a in row["artists"]),
                            "recording_id": None, "index": index})
                for t, row, index, credits in draft["songs"]:
                    if row:
                        slot_key = (row["disc"], row["no"], "")
                        identity = f"mbrec:{row['recording']}" if row.get("recording") else \
                            f"{gid}|{row['disc']}|{row['no']}|{normalize(row['title'])}"
                    else:
                        slot_key = (t.get("disc_no") or 1, t.get("track_no"), normalize(t["title"]))
                        identity = f"mbrec:{t['mb_recording_id']}" if t.get("mb_recording_id") else \
                            f"{gid}|{t.get('disc_no') or 1}|{normalize(t['title'])}"
                    rec = registry.known.get(f"qrec|{identity}") or registry.get("qrec", [identity])
                    entry = edition["rows"].setdefault(slot_key, {
                        "disc": slot_key[0], "no": slot_key[1], "title": t["title"], "duration": t.get("duration"),
                        "credits": t.get("artist", ""), "recording_id": None})
                    entry["recording_id"] = entry["recording_id"] or rec
                    recordings.setdefault(entry["recording_id"], {
                        "_id": entry["recording_id"], "title": entry["title"], "artist_ids": ids_of(credits),
                        "duration": entry["duration"], "isrc": t.get("isrc", "")})
                    assets[t["id"]] = _asset(t, entry["recording_id"], gid)
            have = set()
            for rid, edition in editions.items():
                rows = sorted(edition.pop("rows").values(), key=lambda r: (r["disc"] or 1, r["no"] or 10_000,
                                                                          r["title"].casefold()))
                for row in rows:
                    row.pop("index", None)
                    have.add(row["recording_id"] or f"{rid}|{row['disc']}|{row['no']}")
                edition["tracks"] = rows
                edition["available"] = sum(bool(r["recording_id"]) for r in rows)
                releases[rid] = edition
            default = max(editions, key=lambda r: (releases[r]["available"], len(releases[r]["tracks"])))
            group_docs[gid] = {
                "_id": gid, "title": first["album"], "type": first["type"], "secondary": first["secondary"],
                "artist_ids": owners, "date": dates[0] if dates else "", "external_ids": group["ext"],
                "cover": next((c for c in cover_ids if c in art), None), "image": (doc or {}).get("image") or None,
                "editions": list(editions), "default_edition": default,
                "tracks": len(releases[default]["tracks"]), "available": releases[default]["available"]}
            for aid in owners:
                field = {"album": "albums", "single": "singles", "ep": "eps", "unknown": "unsorted"}[first["type"]]
                artists[aid][field] += 1

    #----- Files that are on no release still belong to their artist
    for draft in drafts:
        for t, _, _, credits in draft["songs"]:
            linked = assets.get(t["id"])
            owners = group_docs[linked["group_id"]]["artist_ids"] if linked else []
            if not linked:
                identity = f"mbrec:{t['mb_recording_id']}" if t.get("mb_recording_id") else f"asset:{t['id']}"
                rec = registry.known.get(f"qrec|{identity}") or registry.get("qrec", [identity])
                recordings.setdefault(rec, {"_id": rec, "title": t["title"], "artist_ids": ids_of(credits),
                                            "duration": t.get("duration"), "isrc": t.get("isrc", "")})
                assets[t["id"]] = _asset(t, rec, None)
            if not owners:
                for aid in ids_of(credits)[:1]:
                    artists[aid]["unsorted"] += 1
            for aid in owners or ids_of(credits)[:1]:
                artists[aid]["tracks"] += 1

    #----- Only artists with something of yours get a card
    artists = {k: a for k, a in artists.items() if a["tracks"]}
    for a in artists.values():
        a["sort"] = normalize(a["name"]) or a["name"].casefold()
        a["search"] = " | ".join([a["sort"], *(normalize(x) for x in a["aliases"])])
    _index_search(artists, group_docs, releases, recordings, assets, art)
    return {"music_artists": artists, "music_release_groups": group_docs, "music_releases": releases,
            "music_recordings": recordings, "music_recording_assets": assets}


#----- Search fields: each entity also carries the names of what is related to it -----

LOSSLESS = ("flac", "wav")


def _asset(t: dict, recording: str, group: str) -> dict:
    return {"_id": t["id"], "recording_id": recording, "group_id": group, "format": t["format"],
            "bit_depth": t.get("bit_depth"), "sample_rate": t.get("sample_rate"), "duration": t.get("duration"),
            "isrc": t.get("isrc", ""), "album_id": t.get("album_id"), "text": f"{t['title']} {t.get('artist', '')}"}


def _quality(a: dict):
    return (a["format"] in LOSSLESS, a.get("bit_depth") or 0, a.get("sample_rate") or 0, a["_id"])


def _text(*values) -> str:
    seen = dict.fromkeys(normalize(str(v)) for v in values if v)
    return " | ".join(v for v in seen if v)


def _index_search(artists: dict, groups: dict, releases: dict, recordings: dict, assets: dict, art: set) -> None:
    files: dict = {}
    for a in assets.values():
        files.setdefault(a["recording_id"], []).append(a)
    related: dict = {k: [] for k in artists}
    on_group: dict = {k: [] for k in groups}
    for rid, rec in recordings.items():
        owned = sorted(files.get(rid, []), key=_quality, reverse=True)
        if not owned:
            continue
        group = next((groups[a["group_id"]] for a in owned if a["group_id"]), None)
        #----- Performers of the song, then the artists of its release
        credited = list(dict.fromkeys(rec["artist_ids"] + (group["artist_ids"] if group else [])))
        names = [artists[i]["name"] for i in rec["artist_ids"] if i in artists]
        aliases = [x for i in credited if i in artists for x in artists[i]["aliases"]]
        best = owned[0]
        album = group["title"] if group else ""
        own_cover = next((a["album_id"] for a in owned if a.get("album_id") in art), None)
        rec.update(
            artists=names, group_id=group["_id"] if group else None, album_title=album,
            cover=(group or {}).get("cover") or own_cover, image=(group or {}).get("image"),
            asset_ids=[a["_id"] for a in owned], format=best["format"], bit_depth=best.get("bit_depth"),
            sample_rate=best.get("sample_rate"), duration=rec.get("duration") or best.get("duration"),
            sort=normalize(rec["title"]),
            search=_text(rec["title"], *(a["text"] for a in owned), *names,
                         *(artists[i]["name"] for i in credited if i in artists), *aliases, album,
                         rec.get("isrc"), rid.removeprefix("mbrec:")))
        for aid in credited:
            if aid in related:
                related[aid] += [rec["title"], album]
        if group:
            on_group[group["_id"]] += [rec["title"], *names, *aliases, *(a["text"] for a in owned)]
    for gid, group in groups.items():
        owners = [artists[i] for i in group["artist_ids"] if i in artists]
        editions = [releases[r] for r in group["editions"]]
        group.update(
            artists=[a["name"] for a in owners], sort=normalize(group["title"]),
            search=_text(group["title"], *(a["name"] for a in owners), *(x for a in owners for x in a["aliases"]),
                         *(r["title"] for e in editions for r in e["tracks"]),
                         *(r["credits"] for e in editions for r in e["tracks"]), *on_group[gid],
                         *group["external_ids"].values()))
        for a in owners:
            related[a["_id"]] += [group["title"]]
    for aid, artist in artists.items():
        ids = artist["external_ids"]
        artist["search"] = _text(artist["search"], *related[aid], *ids["musicbrainz"], *ids["youtube_music"])


#----- Persisting -----

async def ensure_indexes() -> None:
    await _col("music_artists").create_index([("sort", 1), ("_id", 1)])
    await _col("music_release_groups").create_index([("artist_ids", 1), ("type", 1), ("date", -1)])
    await _col("music_releases").create_index("group_id")
    await _col("music_recording_assets").create_index("recording_id")


async def _write(name: str, docs: dict) -> None:
    """Only changed documents are written; vanished ones are removed."""
    old = {d["_id"]: d.get("hash") for d in await _col(name).find({}, {"hash": 1}).to_list(None)}
    gate = asyncio.Semaphore(16)

    async def put(key, doc):
        digest = hashlib.sha1(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()
        if old.get(key) != digest:
            async with gate:
                await _col(name).replace_one({"_id": key}, {**doc, "hash": digest}, upsert=True)

    await asyncio.gather(*(put(k, v) for k, v in docs.items()))
    gone = [k for k in old if k not in docs]
    if gone:
        await _col(name).delete_many({"_id": {"$in": gone}})


async def _rebuild() -> None:
    global _built
    stamp = store.changed
    tracks = await store.ready_tracks()
    #----- A missing storage database must not make its music vanish from the catalogue
    if any(not s["online"] for s in db.storages.values()):
        raise RuntimeError("A storage database is offline; keeping the last catalogue")
    known = {d["_id"]: d["id"] for d in await _col("music_ids").find({}).to_list(None)}
    registry = Registry(known)
    built = build(tracks, await store.resolutions(), await store.artist_info(), await store.artist_names(),
                  await store.art_ids(), registry)
    gate = asyncio.Semaphore(16)

    async def remember(key, value):
        async with gate:
            await _col("music_ids").replace_one({"_id": key}, {"_id": key, "id": value}, upsert=True)

    await asyncio.gather(*(remember(k, v) for k, v in registry.new.items()))
    for name in COLLECTIONS:
        await _write(name, built[name])
    groups = built["music_release_groups"].values()
    counts = {"artists": len(built["music_artists"]), "releases": len(built["music_releases"]),
              "recordings": len(built["music_recordings"]), "files": len(tracks),
              **{t: sum(g["type"] == t for g in groups) for t in (*TYPES, "unknown")}}
    await _col("music_catalog_state").replace_one(
        {"_id": "build"}, {"_id": "build", "version": VERSION, "stamp": stamp, "at": int(time.time()),
                           "counts": counts}, upsert=True)
    _built = time.time()


#----- A web request must answer well inside the host's 30 second limit
PATIENCE = 20
_task = None


async def _locked() -> None:
    async with _lock:
        await _rebuild()


async def rebuild() -> None:
    """Rebuild now. A long one carries on in the background and this says so."""
    global _task
    #----- A build already running may have read the data before this change: queue another
    task = _task = asyncio.create_task(_locked())
    done, _ = await asyncio.wait({task}, timeout=PATIENCE)
    if not done:
        raise RuntimeError("The library is still being prepared. Try again in a minute")
    task.result()


async def state() -> dict:
    return await _col("music_catalog_state").find_one({"_id": "build"}) or {}


async def fresh() -> None:
    """Build now if there is no catalogue yet; otherwise the background worker keeps it current."""
    if (await state()).get("version") == VERSION:
        return
    #----- Join a first build that is already running instead of starting more
    if _task and not _task.done():
        done, _ = await asyncio.wait({_task}, timeout=PATIENCE)
        if done:
            return
        raise RuntimeError("The library is still being prepared. Try again in a minute")
    await rebuild()


async def loop() -> None:
    while True:
        try:
            built = await state()
            if built.get("version") != VERSION or (built.get("stamp") != store.changed and time.time() - _built > MIN_GAP):
                await _locked()
        except Exception as e:
            LOGGER.warning(f"Catalogue rebuild: {e}")
        await asyncio.sleep(10)
