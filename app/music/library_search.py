"""Search and browse the catalogue with indexed, bounded queries and signed cursors.

Words are matched from their start ("rahm" finds "Rahman") so that the index can be used.
A name that begins with what you typed is listed first. No provider or raw track is touched.
"""
import base64
import hashlib
import hmac
import json
import re

from app import config
from app.core.database import db
from app.music import canon
from app.music.text import normalize, query_tokens

#----- How many related songs may lead to an artist or album
RELATED = 300
SOURCES = {"artists": (canon.ARTISTS, {}), "albums": (canon.GROUPS, {"type": "album"}),
           "songs": (canon.RECORDINGS, {})}


def _sign(data: bytes) -> str:
    return hmac.new(config.SECRET_KEY.encode(), data, hashlib.sha256).hexdigest()[:16]


def encode(value: list) -> str:
    data = base64.urlsafe_b64encode(json.dumps(value).encode())
    return f"{data.decode()}.{_sign(data)}"


def decode(cursor: str):
    try:
        data, signature = cursor.split(".")
        if not hmac.compare_digest(signature, _sign(data.encode())):
            raise ValueError
        return json.loads(base64.urlsafe_b64decode(data))
    except Exception:
        raise ValueError("That page link is not valid")


def _words(tokens: list) -> dict:
    return {"$and": [{"terms": {"$regex": "^" + re.escape(t)}} for t in tokens]}


async def _related(mode: str, tokens: list) -> list:
    """IDs found through a song: its artists in Artists mode, its release in Albums mode."""
    rows = await db.tracking[canon.RECORDINGS].find(_words(tokens), {"artist_ids": 1, "owner_ids": 1, "group_id": 1}
                                                    ).limit(RELATED).to_list(RELATED)
    if mode == "artists":
        return list(dict.fromkeys(a for r in rows for a in r["artist_ids"] + r["owner_ids"]))
    ids = [r["group_id"] for r in rows if r["group_id"]]
    if mode == "albums":
        #----- And every release of a matching artist
        artists = await db.tracking[canon.ARTISTS].find(_words(tokens), {"_id": 1}).limit(20).to_list(20)
        if artists:
            owned = await db.tracking[canon.GROUPS].find({"owner_ids": {"$in": [a["_id"] for a in artists]}},
                                                         {"_id": 1}).limit(RELATED).to_list(RELATED)
            ids += [g["_id"] for g in owned]
    return list(dict.fromkeys(ids))


def _after(last: list) -> dict:
    return {"$or": [{"sort": {"$gt": last[0]}}, {"sort": last[0], "_id": {"$gt": last[1]}}]}


def _item(mode: str, d: dict) -> dict:
    if mode == "artists":
        return {"id": d["_id"], "name": d["name"], "image_url": d["image"],
                "release_count": d["albums"] + d["singles"] + d["eps"], "track_count": d["tracks"]}
    art = f"/api/art/{d['cover']}?size=thumb" if d.get("cover") else d.get("image")
    if mode == "albums":
        return {"id": d["_id"], "title": d["title"], "artists": d["artists"], "year": d["date"][:4],
                "artwork_url": art, "track_count": d["tracks"], "available_track_count": d["available"],
                "secondary_types": d["secondary"]}
    return {"recording_id": d["_id"], "title": d["title"], "artists": d["artists"], "album_id": d["group_id"],
            "album_title": d["album_title"], "artwork_url": art, "asset_count": d["asset_count"],
            "playback_asset_id": d["preferred_asset_id"], "format": d["format"].upper(), "codec": None,
            "bit_depth": d["bit_depth"], "sample_rate": d["sample_rate"], "duration_seconds": d["duration"]}


async def search(query: str, mode: str, cursor: str, limit: int) -> dict:
    name, base = SOURCES[mode]
    col = db.tracking[name]
    normalized, tokens = normalize(query), query_tokens(query)
    phase, last = decode(cursor) if cursor else (0, None)
    if query.strip() and not tokens:
        return {"mode": mode, "query": query.strip(), "items": [], "next_cursor": None, "total_estimate": 0}
    if not tokens:
        phases, total = [base], await col.count_documents(base) if base else await col.estimated_document_count()
    else:
        match = _words(tokens)
        if mode != "songs":
            match = {"$or": [match, {"_id": {"$in": await _related(mode, tokens)}}]}
        prefix = {"sort": {"$regex": "^" + re.escape(normalized)}}
        #----- First the names that start with the query, then everything else that matches
        phases = [{"$and": [base, match, prefix]}, {"$and": [base, match, {"sort": {"$not": re.compile(prefix["sort"]["$regex"])}}]}]
        total = await col.count_documents({"$and": [base, match]}, limit=10_000)
    rows = []
    while phase < len(phases) and len(rows) <= limit:
        where = phases[phase] if not last else {"$and": [phases[phase], _after(last)]}
        want = limit + 1 - len(rows)
        found = await col.find(where, {"terms": 0}).sort([("sort", 1), ("_id", 1)]).limit(want).to_list(want)
        rows += [(phase, d) for d in found]
        if len(found) < want:
            phase, last = phase + 1, None
        else:
            break
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode([rows[-1][0], [rows[-1][1]["sort"], rows[-1][1]["_id"]]]) if more else None
    return {"mode": mode, "query": query.strip(), "items": [_item(mode, d) for _, d in rows],
            "next_cursor": next_cursor, "total_estimate": total}
