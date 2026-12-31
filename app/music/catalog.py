"""The artist library: artists and their releases, grouped from the indexed files.

Nothing is guessed. A release without a type in its tags goes to "Other releases".
"""
from collections import Counter

from app.music import store
from app.music.text import normalize

SHELVES = (("album", "Albums"), ("single", "Singles"), ("ep", "EPs"), ("soundtrack", "Soundtracks"),
           ("other", "Other releases"))
VARIOUS = "Various Artists"


def _album_artists(t: dict) -> list:
    """(name, MusicBrainz id) of the artists a release belongs to."""
    if t.get("album_artists"):
        names = t["album_artists"]
    elif t.get("album_artist"):
        names = [t["album_artist"]]
    elif t.get("release_type") == "soundtrack":
        names = [VARIOUS]
    else:
        names = t.get("artists") or [t.get("artist") or "Unknown artist"]
    ids = t.get("mb_album_artist_ids") or (t.get("mb_artist_ids") if not t.get("album_artist") else None) or []
    return list(zip(names, ids if len(ids) == len(names) else [None] * len(names)))


def _track_artists(t: dict) -> list:
    names = t.get("artists") or [t.get("artist") or "Unknown artist"]
    ids = t.get("mb_artist_ids") or []
    return list(zip(names, ids if len(ids) == len(names) else [None] * len(names)))


def _release_key(t: dict) -> str:
    if t.get("mb_release_group_id"):
        return "mb:" + t["mb_release_group_id"]
    album = normalize(t.get("album") or "")
    if t.get("release_type") == "soundtrack" and not t.get("album_artist"):
        #----- Singers differ from song to song; the film title holds it together
        return "st:" + album
    return "al:" + "|".join(normalize(n) for n, _ in _album_artists(t)) + "|" + album


def _common(values):
    values = [v for v in values if v]
    return Counter(values).most_common(1)[0][0] if values else None


def build(tracks: list, renames: dict) -> dict:
    """{"artists": {id: ...}, "releases": {id: ...}}"""
    #----- A name with two different MusicBrainz ids is two artists
    ids_of: dict = {}
    for t in tracks:
        for name, mbid in [*_album_artists(t), *_track_artists(t)]:
            if mbid:
                ids_of.setdefault(normalize(name), set()).add(mbid)

    artists: dict = {}

    def artist(name: str, mbid):
        key = normalize(name)
        shown = renames.get(key, name)
        ids = ids_of.get(key, set())
        #----- Spellings that share one MusicBrainz id are one artist
        if mbid and key not in renames:
            identity = "mb:" + mbid
        elif len(ids) == 1 and key not in renames:
            identity = "mb:" + next(iter(ids))
        else:
            identity = "n:" + normalize(shown)
        aid = store.artist_id(identity)
        entry = artists.setdefault(aid, {"id": aid, "spellings": Counter(), "keys": set(), "releases": set()})
        entry["spellings"][shown] += 1
        entry["keys"].add(key)
        return entry

    grouped: dict = {}
    for t in tracks:
        grouped.setdefault(_release_key(t), []).append(t)

    releases: dict = {}
    for key, items in grouped.items():
        items.sort(key=lambda t: (t.get("disc_no") or 1, t.get("track_no") or 10_000, t["title"].casefold()))
        rid = "rl-" + store.artist_id(key)[3:]
        kind = _common(t.get("release_type") for t in items) or "other"
        owners = {}
        for t in items:
            for name, mbid in _album_artists(t):
                entry = artist(name, mbid)
                owners[entry["id"]] = entry
        credited = dict(owners)
        if kind == "soundtrack":
            #----- A soundtrack is also listed for each of its singers
            for t in items:
                for name, mbid in _track_artists(t):
                    entry = artist(name, mbid)
                    credited[entry["id"]] = entry
        for entry in credited.values():
            entry["releases"].add(rid)
        dates = [t.get("release_date") or (str(t["year"]) if t.get("year") else "") for t in items]
        releases[rid] = {
            "id": rid, "title": _common(t.get("album") for t in items) or "Unknown release", "type": kind,
            "date": _common(dates) or "", "owners": list(owners), "tracks": items,
        }

    for entry in artists.values():
        entry["name"] = entry.pop("spellings").most_common(1)[0][0]
    return {"artists": artists, "releases": releases}


async def load() -> dict:
    from app.music import resolver

    tracks = resolver.apply(await store.ready_tracks(), await store.resolutions())
    library = build(tracks, await store.artist_names())
    #----- A portrait only where discovery knows the artist; an album cover is not a portrait
    seen = await store.artist_info()
    for artist in library["artists"].values():
        artist["image"] = next((seen[k]["image"] for k in artist["keys"] if seen.get(k, {}).get("image")), None)
    return library


def cover_of(release: dict, art: set):
    for t in release["tracks"]:
        matched = t.get("resolution")
        if matched and "rg-" + matched["group_id"] in art:
            return "rg-" + matched["group_id"]
    return next((t["album_id"] for t in release["tracks"] if t["album_id"] in art), None)


def card(release: dict, art: set) -> dict:
    return {"id": release["id"], "title": release["title"], "type": release["type"], "date": release["date"],
            "cover": cover_of(release, art), "tracks": len(release["tracks"]),
            "image": next((t["resolution"].get("image") for t in release["tracks"] if t.get("resolution")), None)}


def newest_first(releases: list) -> list:
    #----- Undated releases go last, in title order
    ordered = sorted(releases, key=lambda r: r["title"].casefold())
    return sorted(ordered, key=lambda r: r["date"], reverse=True)
