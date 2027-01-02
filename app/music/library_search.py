"""One search over the stored catalogue. The mode picks what is listed, not what is searched.

Nothing here calls a metadata provider or reads the raw Telegram records.
"""
import re

from app.core.database import db
from app.music.text import normalize, query_tokens

SOURCES = {"artists": ("music_artists", {}),
           "albums": ("music_release_groups", {"type": "album"}),
           "songs": ("music_recordings", {"asset_ids.0": {"$exists": True}})}


def _rank(name: str, query: str, tokens: list) -> int:
    """Exact name, then prefix, then in the name, then found through something related."""
    if not tokens:
        return 0
    if name == query:
        return 0
    if name.startswith(query):
        return 1
    return 2 if all(t in name for t in tokens) else 3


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
            "album_title": d["album_title"], "artwork_url": art, "asset_count": len(d["asset_ids"]),
            "playback_asset_id": d["asset_ids"][0], "format": d["format"].upper(), "codec": None,
            "bit_depth": d["bit_depth"], "sample_rate": d["sample_rate"], "duration_seconds": d["duration"]}


async def search(query: str, mode: str, page: int, limit: int) -> dict:
    name, mongo = SOURCES[mode]
    normalized, tokens = normalize(query), query_tokens(query)
    if query.strip() and not tokens:
        #----- Only punctuation was typed: that matches nothing, not everything
        mongo = {**mongo, "_id": None}
    if tokens:
        mongo = {**mongo, "$and": [{"search": {"$regex": re.escape(t)}} for t in tokens]}
    col = db.tracking[name]
    #----- Rank on names only, then load just the page
    found = await col.find(mongo, {"sort": 1}).to_list(None)
    found.sort(key=lambda d: (_rank(d.get("sort", ""), normalized, tokens), d.get("sort", ""), d["_id"]))
    ids = [d["_id"] for d in found[page * limit:(page + 1) * limit]]
    docs = {d["_id"]: d for d in await col.find({"_id": {"$in": ids}}, {"search": 0}).to_list(None)}
    return {"mode": mode, "query": query.strip(), "page": page, "limit": limit, "total": len(found),
            "has_more": (page + 1) * limit < len(found), "items": [_item(mode, docs[i]) for i in ids if i in docs]}
