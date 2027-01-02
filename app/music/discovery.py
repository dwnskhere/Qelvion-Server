"""Artist first: identify an artist once, then match all of their local releases at once."""
import hashlib
import re
import time

from app.core.database import db
from app.music import canon, jobs, rates, resolver, store
from app.music.text import normalize
from app.music.ytmusic import youtube

MAX_RELEASE_PAGES = 40
MAX_VALIDATE = 15
SKIP = {"", "various artists", "unknown artist", "unknown"}
SUFFIX = re.compile(r"\s*[\(\[](from|feat\.?|ft\.?|original motion picture soundtrack)\b[^\)\]]*[\)\]]", re.I)


def clean(title: str) -> str:
    """Drop labels such as (From "Film") that one source adds and another does not."""
    return SUFFIX.sub("", title or "").strip() or (title or "")


def primary_artist(t: dict) -> str:
    names = t.get("album_artists") or ([t["album_artist"]] if t.get("album_artist") else []) or t.get("artists")
    return (names[0] if names else t.get("artist") or "").strip()


def _open(doc: dict) -> bool:
    #----- Only releases nobody has matched or chosen
    return not doc or (not doc.get("manual") and doc["status"] in ("unmatched", "failed"))


#----- One artist job never loads more than this; a larger backlog is continued by queuing it again
MAX_FILES = 300


async def _groups(akey: str, tried: dict):
    """([(cluster key, tracks)], more) for the artist's files that still have no match."""
    rows = await db.tracking[canon.FILES].find({"akey": akey, "matched": False}, {"cluster": 1}
                                               ).limit(5000).to_list(5000)
    wanted: dict = {}
    for row in rows:
        wanted.setdefault(row["cluster"], []).append(row["_id"])
    groups, loaded = [], 0
    for key, ids in wanted.items():
        if not _open(await store.resolution(key)):
            continue
        if loaded >= MAX_FILES:
            return groups, True
        items = [t for t in [await store.get_track(i) for i in ids[:200]] if t and t["status"] == "ready"]
        if items and tried.get(_field(key)) != resolver.evidence(items):
            groups.append((key, items))
            loaded += len(items)
    return groups, False


def _field(key: str) -> str:
    #----- Cluster keys contain dots, which cannot be Mongo field names
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _matches(items: list, release: dict) -> dict:
    listing = [{**row, "title": clean(row["title"])} for row in release["tracks"]]
    return resolver.match_tracks([{**t, "title": clean(t["title"])} for t in items], listing)


def _result(items: list, release: dict, matches: dict, score: float) -> dict:
    #----- IDs here are YouTube Music IDs; "source" keeps them apart from MusicBrainz ones
    local = next((t.get("release_type") for t in items if t.get("release_type")), None)
    soundtrack = local == "soundtrack" or "motion picture soundtrack" in release["title"].lower()
    return {"status": "resolved", "source": "ytmusic", "group_id": "yt:" + release["id"], "release_id": release["id"],
            "title": clean(release["title"]), "score": round(score, 3), "candidates": [],
            "type": release["type"] or "other", "secondary": ["soundtrack"] if soundtrack else [],
            "date": release["year"], "artists": release["artists"], "image": release["image"],
            "tracklist": release["tracks"], "matches": matches}


async def match_cluster(items: list, discography: dict):
    """A result when the evidence is strong, else None."""
    album = items[0].get("album")
    rows = discography["releases"]
    if album:
        rows = [r for r in rows if resolver.similar(clean(r["title"]), clean(album)) >= 0.95]
        #----- A single and an album often share a name: the track list decides
        candidates = rows[:4]
    else:
        titles = [normalize(clean(t["title"])) for t in items]
        named = [r for r in rows if any(normalize(clean(r["title"])) == t for t in titles)]
        candidates = (named + [r for r in rows if r not in named])[:MAX_RELEASE_PAGES]
    hits = []
    for row in candidates:
        release = await youtube.release(row["id"])
        matches = _matches(items, release)
        share = len(matches) / len(items)
        if share >= 0.8:
            own = {"id": discography["id"], "name": discography["name"]}
            #----- Keep the artist's ID on the credit that carries their name
            credits = [own if normalize(a["name"]) == normalize(own["name"]) else a for a in release["artists"]]
            release = {**release, "artists": credits or [own]}
            #----- Prefer the release whose size is closest to what you have
            hits.append((share, -abs(len(release["tracks"]) - len(items)), release, matches))
    if not hits:
        return None
    hits.sort(key=lambda h: h[:2], reverse=True)
    if len(hits) > 1 and hits[0][:2] == hits[1][:2]:
        #----- The same song on two releases: do not invent an album
        return None
    share, _, release, matches = hits[0]
    return _result(items, release, matches, share)


async def _songs_found(discography: dict, local_albums: set, local_songs: set) -> int:
    """How many of your songs appear in this artist's track lists (release titles are only hints)."""
    rows = discography["releases"]
    named = [r for r in rows if normalize(clean(r["title"])) in local_albums | local_songs]
    found: set = set()
    for row in (named + [r for r in rows if r not in named])[:MAX_VALIDATE]:
        release = await youtube.release(row["id"])
        found |= {normalize(clean(t["title"])) for t in release["tracks"]} & local_songs
        if len(found) >= min(3, len(local_songs)):
            break
    return len(found)


async def identify(name: str, groups: list) -> dict:
    """Accept an artist only when the name is exact AND their track lists hold songs of yours."""
    exact = [a for a in await youtube.search_artists(name) if normalize(a["name"]) == normalize(name)]
    albums = {normalize(clean(t["album"])) for _, items in groups for t in items if t.get("album")}
    songs = {normalize(clean(t["title"])) for _, items in groups for t in items}
    scored = []
    for candidate in exact[:3]:
        discography = await youtube.discography(candidate["id"])
        hits = await _songs_found(discography, albums, songs)
        if hits:
            scored.append((hits, discography))
    scored.sort(key=lambda s: -s[0])
    #----- One candidate must clearly hold more of your songs than the others
    if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return {"status": "matched", "discography": scored[0][1]}
    return {"status": "ambiguous" if len(exact) > 1 else "unmatched",
            "candidates": [{"id": a["id"], "name": a["name"]} for a in exact[:5]]}


async def handle(akey: str, heartbeat=None) -> bool:
    """Look up one artist once and match their releases. True when some are left for another turn."""
    info = await db.tracking["music_artist_info"].find_one({"key": akey}, {"_id": 0}) or {"key": akey, "tried": {}}
    if info.get("status") == "ambiguous":
        return False
    groups, more = await _groups(akey, info.get("tried", {}))
    if not groups:
        return False
    name = info.get("name") or primary_artist(groups[0][1][0])
    info["name"] = name
    if info.get("artist_id"):
        found = {"status": "matched", "discography": await youtube.discography(info["artist_id"])}
    else:
        found = await identify(name, groups)
    info.update(status=found["status"], candidates=found.get("candidates", []), updated=int(time.time()))
    if found["status"] == "matched":
        discography = found["discography"]
        info.update(artist_id=discography["id"], image=discography["image"], releases=len(discography["releases"]))
    for key, items in groups:
        if heartbeat:
            await heartbeat()
        if found["status"] == "matched":
            result = await match_cluster(items, found["discography"])
            if result:
                await store.save_resolution({"key": key, "evidence": resolver.evidence(items), "manual": False,
                                             "updated": int(time.time()), **result})
                await store.changed(result["matches"].keys() | {t["id"] for t in items}, priority=70)
        #----- Saved as we go, so a restart or an outage loses nothing
        info.setdefault("tried", {})[_field(key)] = resolver.evidence(items)
        await store.save_artist_info(info)
    return more and found["status"] == "matched"


async def choose(akey: str, artist_id: str) -> None:
    """Your pick for a name that matched several artists."""
    info = (await store.artist_info()).get(akey)
    if not info or artist_id not in [c["id"] for c in info.get("candidates", [])]:
        raise ValueError("That choice is no longer offered")
    await store.save_artist_info({**info, "artist_id": artist_id, "status": "chosen", "tried": {}})
    await jobs.enqueue("discover", akey, priority=80)


async def run_one() -> bool:
    return await jobs.run_one("discover", handle)


async def loop() -> None:
    async def enabled():
        cfg = await store.get_config()
        paused = (await rates.state("youtube")).get("cooldown_until", 0) > time.time()
        return cfg["enabled"] and bool(cfg.get("discovery_enabled")) and not paused

    await jobs.worker("discover", handle, enabled)
