"""Identify each local release on MusicBrainz.

Results are stored beside the tracks, never written into them. A match is applied only when
the evidence is strong; anything else waits for review.
"""
import asyncio
import hashlib
import re
import time
from difflib import SequenceMatcher

from app.logger import LOGGER
from app.music import catalog, store
from app.music.providers import Unavailable, musicbrainz
from app.music.text import normalize

VERSION = 1
ACCEPT, REVIEW, LEAD = 0.95, 0.75, 0.05
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
#----- Words that mark a different recording of the same song
VERSIONS = ("live", "remix", "acoustic", "instrumental", "karaoke", "reprise", "unplugged", "demo")


def clusters(tracks: list) -> dict:
    out: dict = {}
    for t in tracks:
        #----- Without an album tag each track is looked at on its own
        loose = not (t.get("album") or t.get("mb_release_group_id"))
        out.setdefault("tr:" + t["id"] if loose else catalog._release_key(t), []).append(t)
    return out


def evidence(items: list) -> str:
    fields = ("id", "title", "artist", "album", "album_artist", "duration", "track_no", "disc_no",
              "mb_release_id", "mb_release_group_id", "release_type")
    text = repr(sorted(tuple(str(t.get(f)) for f in fields) for t in items))
    return hashlib.sha256(f"{VERSION}{text}".encode()).hexdigest()[:16]


def similar(a: str, b: str) -> float:
    a, b = normalize(a), normalize(b)
    return 1.0 if a == b else SequenceMatcher(None, a, b).ratio()


def _credits(entity: dict) -> list:
    return [{"id": c["artist"]["id"], "name": c["artist"].get("name") or c.get("name", ""),
             "credited": c.get("name", "")} for c in entity.get("artist-credit", []) if c.get("artist")]


def _local_artists(items: list) -> list:
    names = []
    for t in items:
        names += t.get("album_artists") or ([t["album_artist"]] if t.get("album_artist") else [])
        names += t.get("artists") or ([t["artist"]] if t.get("artist") else [])
    return list(dict.fromkeys(names))


def _artist_score(items: list, credits: list):
    local = _local_artists(items)
    theirs = [n for c in credits for n in (c["name"], c["credited"]) if n and n != "Various Artists"]
    if not local or not theirs:
        #----- No evidence either way
        return None
    return max(similar(a, b) for a in local for b in theirs)


def type_of(group: dict) -> str:
    primary = (group.get("primary-type") or "").lower()
    secondary = [s.lower() for s in group.get("secondary-types") or []]
    if "soundtrack" in secondary:
        return "soundtrack"
    #----- Compilations, live albums and mixes are not passed off as ordinary albums
    return primary if primary in ("album", "single", "ep") and not secondary else "other"


def tracklist(release: dict) -> list:
    out = []
    for medium in release.get("media", []):
        for track in medium.get("tracks", []):
            recording = track.get("recording") or {}
            out.append({"disc": medium.get("position", 1), "no": track.get("position"),
                        "title": track.get("title") or recording.get("title", ""),
                        "duration": round((track.get("length") or recording.get("length") or 0) / 1000) or None,
                        "recording": recording.get("id"),
                        "artists": _credits(track) or _credits(recording)})
    return out


def _same_song(local: dict, theirs: dict) -> float:
    a, b = normalize(local["title"]), normalize(theirs["title"])
    if any((w in a.split()) != (w in b.split()) for w in VERSIONS):
        return 0.0
    score = similar(a, b)
    if local.get("duration") and theirs.get("duration") and abs(local["duration"] - theirs["duration"]) > 7:
        score -= 0.3
    return score


def match_tracks(items: list, listing: list) -> dict:
    """{track id: index in the tracklist}. Several copies may match the same position."""
    matches = {}
    for t in items:
        scored = [(_same_song(t, row), row["no"] == t.get("track_no") and row["disc"] == (t.get("disc_no") or 1), i)
                  for i, row in enumerate(listing)]
        best = max(scored, default=(0, False, None))
        if best[0] >= 0.9:
            matches[t["id"]] = best[2]
    return matches


def representative(releases: list, wanted: int) -> dict:
    """Official, enough tracks, closest in size, then earliest."""
    def rank(r):
        count = sum(m.get("track-count", 0) for m in r.get("media", []))
        return (r.get("status") != "Official", count < wanted, abs(count - wanted), r.get("date") or "9999")

    return min(releases, key=rank) if releases else None


async def _release(release_id: str, contact: str):
    return await musicbrainz.get(f"release/{release_id}", contact, inc="recordings+artist-credits+release-groups")


async def _best_release(group_id: str, wanted: int, contact: str):
    found = await musicbrainz.get("release", contact, **{"release-group": group_id, "inc": "media", "limit": 100})
    chosen = representative((found or {}).get("releases", []), wanted)
    return await _release(chosen["id"], contact) if chosen else None


def _candidate(items: list, group: dict, release) -> dict:
    album = items[0].get("album") or ""
    listing = tracklist(release) if release else []
    matches = match_tracks(items, listing)
    credits = _credits(group)
    signals = {"title": (similar(album, group.get("title", "")) if album else None, 0.4),
               "artist": (_artist_score(items, credits), 0.3),
               "tracks": (len(matches) / len(items) if listing else None, 0.3)}
    known = [(v, w) for v, w in signals.values() if v is not None]
    score = sum(v * w for v, w in known) / sum(w for _, w in known) if known else 0
    return {"group_id": group["id"], "release_id": (release or {}).get("id"), "title": group.get("title", ""),
            "type": type_of(group), "artists": credits, "date": group.get("first-release-date", ""),
            "score": round(score, 3), "complete": all(v is not None for v, _ in signals.values()),
            "reasons": {k: round(v, 2) for k, (v, _) in signals.items() if v is not None}}


def _accepted(items: list, release: dict, candidate: dict) -> dict:
    listing = tracklist(release)
    return {"group_id": candidate["group_id"], "release_id": release["id"], "title": candidate["title"],
            "type": candidate["type"], "date": candidate["date"] or release.get("date", ""),
            "artists": candidate["artists"], "tracklist": listing, "matches": match_tracks(items, listing)}


async def from_release(items: list, release_id: str, contact: str) -> dict:
    """Result for a release chosen by identifier (from the tags, or by you)."""
    release = await _release(release_id, contact)
    if not release or not release.get("release-group"):
        return None
    group = {**release["release-group"]}
    group.setdefault("artist-credit", release.get("artist-credit", []))
    candidate = _candidate(items, group, release)
    return {**_accepted(items, release, candidate), "score": candidate["score"], "candidates": [candidate]}


async def from_group(items: list, group_id: str, contact: str) -> dict:
    release = await _best_release(group_id, len(items), contact)
    return await from_release(items, release["id"], contact) if release else None


def _quote(value: str) -> str:
    return '"' + value.replace("\\", " ").replace('"', " ") + '"'


async def resolve(items: list, contact: str) -> dict:
    """{"status": resolved | needs_review | unmatched, ...}"""
    release_id = next((t["mb_release_id"] for t in items if UUID.fullmatch(t.get("mb_release_id") or "")), None)
    group_id = next((t["mb_release_group_id"] for t in items
                     if UUID.fullmatch(t.get("mb_release_group_id") or "")), None)
    if release_id or group_id:
        found = await (from_release(items, release_id, contact) if release_id else from_group(items, group_id, contact))
        if found:
            #----- An identifier that fits none of the files is probably wrong
            return {"status": "resolved" if found["matches"] else "needs_review", **found}

    album = items[0].get("album")
    if not album:
        return {"status": "unmatched", "reason": "The files have no album tag", "candidates": []}
    query = f"releasegroup:{_quote(album)}"
    names = _local_artists(items)
    if names and items[0].get("release_type") != "soundtrack":
        query += f" AND artist:{_quote(names[0])}"
    found = await musicbrainz.get("release-group", contact, query=query, limit=5)
    candidates, releases = [], {}
    #----- Track lists cost a request each, so only the best two titles are compared in full
    groups = sorted((found or {}).get("release-groups", []), key=lambda g: -similar(album, g.get("title", "")))
    for number, group in enumerate(groups[:5]):
        release = await _best_release(group["id"], len(items), contact) if number < 2 else None
        releases[group["id"]] = release
        candidates.append(_candidate(items, group, release))
    candidates.sort(key=lambda c: -c["score"])
    if not candidates or candidates[0]["score"] < REVIEW:
        return {"status": "unmatched", "reason": "Nothing on MusicBrainz is close enough", "candidates": candidates}
    best = candidates[0]
    clear = len(candidates) == 1 or best["score"] - candidates[1]["score"] >= LEAD
    release = releases.get(best["group_id"])
    if best["score"] >= ACCEPT and clear and best["complete"] and release:
        return {"status": "resolved", "score": best["score"], "candidates": candidates,
                **_accepted(items, release, best)}
    return {"status": "needs_review", "reason": "Close match" if clear else "Several similar releases",
            "score": best["score"], "candidates": candidates}


async def save(key: str, items: list, result: dict, contact: str, manual: bool = False) -> None:
    doc = {"key": key, "evidence": evidence(items), "manual": manual, "updated": int(time.time()), **result}
    if result["status"] == "resolved":
        art = "rg-" + result["group_id"]
        if not await store.get_art(art):
            cover = await musicbrainz.cover(result["group_id"], contact)
            if cover:
                await store.save_art(art, *cover)
    await store.save_resolution(doc)


def due(doc: dict, items: list) -> bool:
    if not doc:
        return True
    if doc.get("manual"):
        return False
    #----- MusicBrainz checks what discovery found, once
    if doc.get("source") == "ytmusic" and not doc.get("checked"):
        return True
    if doc["status"] == "failed":
        return doc.get("retry_at", 0) < time.time()
    return doc["evidence"] != evidence(items)


async def pending(tracks: list = None) -> list:
    tracks = tracks if tracks is not None else await store.ready_tracks()
    done = await store.resolutions()
    return [(k, v) for k, v in clusters(tracks).items() if due(done.get(k), v)]


async def run_one(contact: str) -> bool:
    """Resolve one waiting release. False when there is nothing to do."""
    #----- Releases with the most files first: each request then covers more of the library
    waiting = sorted(await pending(), key=lambda kv: -len(kv[1]))
    if not waiting:
        return False
    key, items = waiting[0]
    try:
        old = (await store.resolutions()).get(key)
        result = await resolve(items, contact)
        if old and old.get("source") == "ytmusic" and result["status"] != "resolved":
            await store.save_resolution({**old, "checked": True})
        else:
            await save(key, items, result, contact)
    except Unavailable as e:
        #----- The provider, not this release, is the problem: wait, then carry on
        LOGGER.warning(str(e))
        await asyncio.sleep(min(e.wait, 900))
    except Exception as e:
        LOGGER.error(f"Metadata for {key} failed: {e}")
        await store.save_resolution({"key": key, "evidence": evidence(items), "status": "failed", "candidates": [],
                                     "reason": str(e)[:200], "retry_at": int(time.time()) + 86400,
                                     "updated": int(time.time())})
    return True


async def loop() -> None:
    while True:
        busy = False
        try:
            cfg = await store.get_config()
            if cfg["enabled"] and cfg.get("metadata_enabled") and cfg.get("metadata_contact"):
                busy = await run_one(cfg["metadata_contact"])
        except Exception as e:
            LOGGER.warning(f"Metadata worker: {e}")
        await asyncio.sleep(0.2 if busy else 30)


#----- Overlay used by the library -----

def apply(tracks: list, resolutions: dict) -> list:
    """Copies of the tracks carrying their matched release. Your own edits always win."""
    out = []
    for key, items in clusters(tracks).items():
        doc = resolutions.get(key)
        if not doc or doc.get("status") != "resolved":
            out += items
            continue
        for t in items:
            own = t.get("override") or {}
            copy = {**t, "mb_release_group_id": doc["group_id"], "album": doc["title"], "release_type": doc["type"],
                    "release_date": doc["date"], "album_artists": [a["name"] for a in doc["artists"]],
                    "mb_album_artist_ids": [a["id"] for a in doc["artists"] if a["id"]], "resolution": doc}
            index = doc["matches"].get(t["id"])
            if index is not None:
                row = doc["tracklist"][index]
                copy.update(track_no=row["no"], disc_no=row["disc"])
                if row["artists"] and "artist" not in own:
                    copy.update(artists=[a["name"] for a in row["artists"]],
                                mb_artist_ids=[a["id"] for a in row["artists"] if a["id"]])
            for field in ("album", "release_type", "track_no", "disc_no"):
                if field in own:
                    copy[field] = own[field]
            if "album_artist" in own:
                copy.update(album_artist=own["album_artist"], album_artists=[], mb_album_artist_ids=[])
            out.append(copy)
    return out
