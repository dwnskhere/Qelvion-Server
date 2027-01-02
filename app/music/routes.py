import asyncio
import hashlib
import hmac
import io
import os
import re
import secrets
import time

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.core.settings import settings
from app.core.database import db
from app.logger import LOGGER
from app.music import canon, discovery, library_search, resolver, scanner, signing, store
from app.music.ytmusic import youtube
from app.music.providers import Unavailable, musicbrainz
from app.music.text import normalize
from app.telegram import streamer
from app.telegram.clients import tg
from app.web.auth import require_auth
from app.web.themes import get_all_themes, get_theme, theme_key

router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "web", "templates"))


def _public_base(request: Request) -> str:
    return settings.base_url or str(request.base_url).rstrip("/")


#----- Web panel (admin session) -----

@router.get("/")
async def panel(request: Request, _=Depends(require_auth)):
    return templates.TemplateResponse(request, "panel.html", {"theme": get_theme(theme_key(request)), "themes": get_all_themes(), "current_theme": theme_key(request)})


async def _names(cfg: dict) -> dict:
    names = dict(cfg.get("names") or {})
    missing = [c for c in cfg["channels"] if str(c) not in names]
    for chat_id in missing:
        try:
            names[str(chat_id)] = (await tg.bot.get_chat(chat_id)).title or str(chat_id)
        except Exception:
            continue
    if missing:
        await store.set_config(names=names)
    return names


async def _state(request: Request) -> dict:
    cfg = await store.get_config()
    key, base = cfg["addon_key"], _public_base(request)
    tracks = await store.ready_tracks()
    names = await _names(cfg)
    #----- Strings: channel ids are too long to trust to every JSON client as numbers
    channels = [{"id": str(c), "name": names.get(str(c), str(c)), "tracks": sum(t["chat_id"] == c for t in tracks)}
                for c in cfg["channels"]]
    return {
        "enabled": cfg["enabled"], "auto_index": cfg["auto_index"], "channels": channels,
        "manifest_url": f"{base}/a/{key}/manifest.json" if key else "",
        "subsonic_url": base,
        "username": settings.username, "app_password": cfg["app_password"],
        "counts": {"tracks": len(tracks), "albums": len({t["album_id"] for t in tracks}),
                   "artists": len({t["artist_id"] for t in tracks}), "review": await store.count("needs_review")},
    }


@router.get("/api/state")
async def state(request: Request, _=Depends(require_auth)):
    return await _state(request)


@router.get("/api/library/search")
async def library(q: str = Query("", max_length=120), mode: Literal["artists", "albums", "songs"] = "artists",
                  page: int = Query(0, ge=0, le=100_000), limit: int = Query(30, ge=1, le=100),
                  _=Depends(require_auth)):
    await _ready()
    return await library_search.search(q, mode, page, limit)


@router.get("/api/tracks/{track_id}")
async def track(track_id: str, _=Depends(require_auth)):
    found = await store.get_track(track_id)
    if not found:
        raise HTTPException(404, "Track not found")
    fields = ("id", "title", "artist", "album", "album_artist", "genre", "year", "track_no", "disc_no",
              "duration", "format", "status")
    return {f: found.get(f) for f in fields}


@router.get("/api/tracks")
async def tracks(q: str = "", status: str = "", page: int = 0, _=Depends(require_auth)):
    rows, total = await store.browse(q, status if status in ("ready", "needs_review", "hidden") else "", max(page, 0))
    fields = ("id", "title", "artist", "album", "album_artist", "genre", "year", "track_no", "disc_no",
              "duration", "format", "bit_depth", "sample_rate", "status")
    return {"total": total, "size": 50, "tracks": [{f: t.get(f) for f in fields} for t in rows]}


class Edit(BaseModel):
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    genre: str | None = None
    year: int | None = None
    track_no: int | None = None
    disc_no: int | None = None
    duration: int | None = None


@router.patch("/api/tracks/{track_id}")
async def edit(track_id: str, body: Edit, _=Depends(require_auth)):
    changes = {k: v.strip()[:300] if isinstance(v, str) else v for k, v in body.model_dump(exclude_unset=True).items()}
    if "title" in changes and not changes["title"]:
        raise HTTPException(400, "Title cannot be empty")
    if not await store.edit_track(track_id, changes):
        raise HTTPException(404, "Track not found")
    await _refresh()
    return {"ok": True}


async def _refresh() -> None:
    try:
        await canon.rebuild()
    except RuntimeError as e:
        #----- The change is saved; the catalogue catches up when storage is back
        LOGGER.warning(str(e))


class Hidden(BaseModel):
    hidden: bool


#----- Hidden tracks stay in the database so a rescan does not bring them back
@router.put("/api/tracks/{track_id}/hidden")
async def hide(track_id: str, body: Hidden, _=Depends(require_auth)):
    if not await store.get_track(track_id):
        raise HTTPException(404, "Track not found")
    await store.set_fields(track_id, hidden=body.hidden)
    await _refresh()
    return {"ok": True}


class Switches(BaseModel):
    enabled: bool | None = None
    auto_index: bool | None = None


@router.put("/api/settings")
async def music_switches(body: Switches, request: Request, _=Depends(require_auth)):
    await store.set_config(**body.model_dump(exclude_none=True))
    return await _state(request)


class Channel(BaseModel):
    chat_id: str


@router.post("/api/channels")
async def add_channel(body: Channel, request: Request, _=Depends(require_auth)):
    try:
        chat_id = int(body.chat_id.strip())
    except ValueError:
        raise HTTPException(400, "Enter the numeric channel ID, for example -1001234567890")
    try:
        chat = await tg.bot.get_chat(chat_id)
        member = await tg.bot.get_chat_member(chat.id, "me")
    except Exception as e:
        raise HTTPException(400, f"The bot cannot access this channel: {e}")
    if member.status.name not in ("ADMINISTRATOR", "OWNER"):
        raise HTTPException(400, "Make the bot an admin of this channel first")
    cfg = await store.get_config()
    if chat.id not in cfg["channels"]:
        names = {**(cfg.get("names") or {}), str(chat.id): chat.title or str(chat.id)}
        await store.set_config(channels=[*cfg["channels"], chat.id], names=names)
    return await _state(request)


@router.delete("/api/channels/{chat_id}")
async def remove_channel(chat_id: int, request: Request, _=Depends(require_auth)):
    await scanner.forget(chat_id)
    cfg = await store.get_config()
    await store.clear_tracks(chat_id)
    await store.set_config(channels=[c for c in cfg["channels"] if c != chat_id])
    return await _state(request)


class Scan(BaseModel):
    channels: list[str] = []
    mode: str = "scan"


@router.get("/api/scan")
async def scan_status(_=Depends(require_auth)):
    return await scanner.status()


@router.post("/api/scan")
async def scan_start(body: Scan, _=Depends(require_auth)):
    known = {str(c): c for c in (await store.get_config())["channels"]}
    if body.mode not in ("scan", "rescan") or any(c not in known for c in body.channels):
        raise HTTPException(400, "Unknown channel or mode")
    try:
        await scanner.start([known[c] for c in body.channels], body.mode)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    return await scanner.status()


@router.post("/api/scan/cancel")
async def scan_cancel(_=Depends(require_auth)):
    await scanner.cancel()
    return await scanner.status()


@router.post("/api/key")
async def new_key(request: Request, _=Depends(require_auth)):
    await store.rotate_key()
    return await _state(request)


@router.delete("/api/key")
async def drop_key(request: Request, _=Depends(require_auth)):
    await store.revoke_key()
    return await _state(request)


@router.post("/api/password")
async def new_password(request: Request, _=Depends(require_auth)):
    await store.set_config(app_password=secrets.token_urlsafe(18))
    return await _state(request)


@router.delete("/api/password")
async def drop_password(request: Request, _=Depends(require_auth)):
    await store.set_config(app_password="")
    return await _state(request)


#----- Artist library: reads the stored catalogue, never the raw tracks -----

SHELVES = {"album": "Albums", "single": "Singles", "ep": "EPs"}
FIELD = {"album": "albums", "single": "singles", "ep": "eps"}


def _col(name: str):
    return db.tracking[name]


async def _ready() -> None:
    try:
        await canon.fresh()
    except RuntimeError as e:
        raise HTTPException(503, str(e))


def _offset(cursor: str) -> int:
    return int(cursor) if cursor.isdigit() else 0


def _next(offset: int, limit: int, total: int):
    return str(offset + limit) if offset + limit < total else None


async def _doc(name: str, key: str, what: str) -> dict:
    found = await _col(name).find_one({"_id": key})
    if not found:
        raise HTTPException(404, f"{what} not found")
    return found


def _card(g: dict) -> dict:
    return {"id": g["_id"], "title": g["title"], "type": g["type"], "secondary": g["secondary"], "date": g["date"],
            "cover": g["cover"], "image": g["image"], "tracks": g["tracks"], "available": g["available"]}


@router.get("/api/artists")
async def artists(q: str = "", cursor: str = "", limit: int = 40, sort: str = "name_asc", _=Depends(require_auth)):
    await _ready()
    mongo = {"$and": [{"search": {"$regex": re.escape(w)}} for w in normalize(q).split()[:8]]} if normalize(q) else {}
    offset, limit = _offset(cursor), max(1, min(limit, 100))
    total = await _col("music_artists").count_documents(mongo)
    rows = await _col("music_artists").find(mongo).sort(
        [("sort", -1 if sort == "name_desc" else 1), ("_id", 1)]).skip(offset).limit(limit).to_list(limit)
    return {"total": total, "next_cursor": _next(offset, limit, total), "items": [
        {"id": a["_id"], "name": a["name"], "image": a["image"], "album_count": a["albums"],
         "single_count": a["singles"], "ep_count": a["eps"]} for a in rows]}


async def _releases(artist_id: str, kind: str, offset: int, limit: int) -> dict:
    mongo = {"artist_ids": artist_id, "type": kind}
    total = await _col("music_release_groups").count_documents(mongo)
    rows = await _col("music_release_groups").find(mongo).sort(
        [("date", -1), ("title", 1), ("_id", 1)]).skip(offset).limit(limit).to_list(limit)
    return {"total": total, "next_cursor": _next(offset, limit, total), "items": [_card(g) for g in rows]}


@router.get("/api/artists/{artist_id}")
async def artist_page(artist_id: str, _=Depends(require_auth)):
    await _ready()
    found = await _doc("music_artists", artist_id, "Artist")
    shelves = [{"type": kind, "title": title, **await _releases(artist_id, kind, 0, 12)}
               for kind, title in SHELVES.items() if found[FIELD[kind]]]
    return {"id": artist_id, "name": found["name"], "image": found["image"], "shelves": shelves,
            "unsorted": found["unsorted"]}


@router.get("/api/artists/{artist_id}/releases")
async def artist_releases(artist_id: str, type: str = "album", cursor: str = "", limit: int = 24,
                          _=Depends(require_auth)):
    if type not in (*SHELVES, "unknown"):
        raise HTTPException(400, "Unknown release type")
    return await _releases(artist_id, type, _offset(cursor), max(1, min(limit, 60)))


@router.get("/api/library/recordings/{recording_id}")
async def recording(recording_id: str, _=Depends(require_auth)):
    files = await _col("music_recording_assets").find({"recording_id": recording_id}).to_list(None)
    if not files:
        raise HTTPException(404, "Recording not found")
    return {"versions": [{"id": f["_id"], "format": f["format"], "bit_depth": f["bit_depth"],
                          "sample_rate": f["sample_rate"]} for f in sorted(files, key=canon._quality, reverse=True)]}


@router.get("/api/releases/{group_id}")
async def release_page(group_id: str, edition: str = "", _=Depends(require_auth)):
    await _ready()
    group = await _doc("music_release_groups", group_id, "Release")
    editions = {e["_id"]: e for e in await _col("music_releases").find({"group_id": group_id}).to_list(None)}
    chosen = editions.get(edition) or editions.get(group["default_edition"]) or next(iter(editions.values()))
    wanted = [r["recording_id"] for r in chosen["tracks"] if r["recording_id"]]
    files: dict = {}
    for f in await _col("music_recording_assets").find({"recording_id": {"$in": wanted}}).to_list(None):
        files.setdefault(f["recording_id"], []).append(
            {k: f.get(k) for k in ("format", "bit_depth", "sample_rate")})
    owners = await _col("music_artists").find({"_id": {"$in": group["artist_ids"]}}).to_list(None)
    return {**_card(group), "edition": chosen["_id"],
            "editions": [{"id": e["_id"], "title": e["title"], "date": e["date"], "tracks": len(e["tracks"])}
                         for e in editions.values()],
            "artists": [{"id": a["_id"], "name": a["name"]} for a in owners],
            "rows": [{"disc_no": r["disc"], "track_no": r["no"], "title": r["title"], "artist": r["credits"],
                      "duration": r["duration"], "available": bool(files.get(r["recording_id"])),
                      "versions": files.get(r["recording_id"], [])} for r in chosen["tracks"]]}


class ReleaseEdit(BaseModel):
    title: str | None = None
    release_type: str | None = None


async def _assets(group_id: str) -> list:
    return [a["_id"] for a in await _col("music_recording_assets").find({"group_id": group_id}).to_list(None)]


@router.patch("/api/releases/{release_id}")
async def edit_release(release_id: str, body: ReleaseEdit, _=Depends(require_auth)):
    group = await _doc("music_release_groups", release_id, "Release")
    changes = {}
    if body.title and body.title.strip() and body.title.strip() != group["title"]:
        changes["album"] = body.title.strip()[:300]
    if body.release_type:
        if body.release_type not in (*SHELVES, "other"):
            raise HTTPException(400, "Unknown release type")
        changes["release_type"] = body.release_type
    ids = await _assets(release_id)
    if changes:
        for tid in ids:
            await store.edit_track(tid, changes)
        await _refresh()
    linked = await _col("music_recording_assets").find_one({"_id": {"$in": ids}})
    return {"id": linked["group_id"] if linked and linked["group_id"] else release_id}


class Name(BaseModel):
    name: str


@router.put("/api/artists/{artist_id}/name")
async def rename(artist_id: str, body: Name, _=Depends(require_auth)):
    found = await _doc("music_artists", artist_id, "Artist")
    name = body.name.strip()[:200]
    if not normalize(name):
        raise HTTPException(400, "Enter a name")
    keys = [normalize(a) for a in found["aliases"]]
    await store.rename_artist(keys, name)
    await _refresh()
    new = await _col("music_artists").find_one({"search": {"$regex": re.escape(keys[0])}, "name": name})
    return {"id": new["_id"] if new else artist_id}


@router.post("/api/catalogue/rebuild")
async def rebuild_catalogue(_=Depends(require_auth)):
    try:
        await canon.rebuild()
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    return {"ok": True}


#----- Covers: small copies for cards, cached by the browser -----

_art_gate = asyncio.Semaphore(4)


def _shrink(data: bytes) -> bytes:
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = 40_000_000
    image = Image.open(io.BytesIO(data))
    image.thumbnail((320, 320))
    out = io.BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=82)
    return out.getvalue()


@router.get("/api/art/{album_id}")
async def art(album_id: str, request: Request, size: str = "", _=Depends(require_auth)):
    async with _art_gate:
        found = await store.get_art(f"thumb:{album_id}") if size == "thumb" else None
        if not found:
            found = await store.get_art(album_id)
            if not found:
                raise HTTPException(404, "No cover")
            if size == "thumb":
                try:
                    small = await asyncio.to_thread(_shrink, bytes(found["data"]))
                    found = {"mime": "image/jpeg", "data": small}
                    await store.save_art(f"thumb:{album_id}", "image/jpeg", small)
                except Exception as e:
                    LOGGER.warning(f"Thumbnail for {album_id} failed: {e}")
    data = bytes(found["data"])
    headers = {"ETag": f'"{hashlib.sha1(data).hexdigest()[:16]}"', "Cache-Control": "private, max-age=604800"}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=found["mime"], headers=headers)


#----- Metadata review -----

@router.get("/api/metadata")
async def metadata_state(_=Depends(require_auth)):
    cfg, tracks, done = await store.get_config(), await store.ready_tracks(), await store.resolutions()
    groups = resolver.clusters(tracks)
    review, counts = [], {"resolved": 0, "needs_review": 0, "unmatched": 0, "failed": 0, "waiting": 0}
    for key, items in groups.items():
        doc = done.get(key)
        state = "waiting" if resolver.due(doc, items) else doc["status"]
        counts[state] += 1
        unsupported = state == "resolved" and doc["type"] == "other"
        if state in ("needs_review", "unmatched", "failed") or unsupported:
            review.append({"key": key, "album": items[0].get("album") or "(no album tag)",
                           "artist": items[0].get("album_artist") or items[0].get("artist"), "tracks": len(items),
                           "status": state, "reason": "Unsupported release type" if unsupported else doc.get("reason", ""),
                           "candidates": [{k: c[k] for k in ("group_id", "title", "type", "date", "score")} |
                                          {"artist": ", ".join(a["name"] for a in c["artists"])}
                                          for c in doc.get("candidates", [])]})
    seen = await store.artist_info()
    artists = {"identified": sum(bool(i.get("artist_id")) for i in seen.values()),
               "not_found": sum(i["status"] == "unmatched" for i in seen.values()),
               "waiting": len(await discovery.waiting()),
               "matched": sum(d.get("source") == "ytmusic" for d in done.values()),
               "choose": [{"key": k, "name": i["name"], "candidates": i["candidates"]}
                          for k, i in seen.items() if i["status"] == "ambiguous"][:30]}
    return {"discovery": {"enabled": bool(cfg.get("discovery_enabled")), "provider": youtube.status(), **artists},
            "enabled": bool(cfg.get("metadata_enabled")), "contact": cfg.get("metadata_contact", ""),
            "catalogue": (await canon.state()).get("counts", {}), "counts": counts, "total": len(groups),
            "provider": musicbrainz.status(), "review": sorted(review, key=lambda r: r["album"].casefold())[:100]}


class Metadata(BaseModel):
    enabled: bool | None = None
    contact: str | None = None
    discovery: bool | None = None


@router.put("/api/metadata")
async def metadata_settings(body: Metadata, _=Depends(require_auth)):
    values = {}
    if body.contact is not None:
        contact = body.contact.strip()
        if contact and (not contact.isascii() or not contact.isprintable() or len(contact) > 200
                        or not ("@" in contact or contact.startswith("http"))):
            raise HTTPException(400, "Enter an email address or a web address")
        values["metadata_contact"] = contact
    if body.enabled is not None:
        if body.enabled and not values.get("metadata_contact", (await store.get_config()).get("metadata_contact")):
            raise HTTPException(400, "MusicBrainz requires a contact address first")
        values["metadata_enabled"] = body.enabled
    if body.discovery is not None:
        values["discovery_enabled"] = body.discovery
    if values:
        await store.set_config(**values)
    return {"ok": True}


class Choice(BaseModel):
    key: str = ""
    group_id: str = ""
    link: str = ""


@router.post("/api/metadata/{action}")
async def metadata_action(action: str, body: Choice, _=Depends(require_auth)):
    if action == "artist":
        try:
            await discovery.choose(body.key, body.group_id)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}
    if action == "retry-all":
        await store.clear_resolutions()
        await store.reset_artist_info()
        return {"ok": True}
    items = resolver.clusters(await store.ready_tracks()).get(body.key)
    if not items:
        raise HTTPException(404, "That release is no longer in the library")
    if action == "retry":
        await store.clear_resolutions(body.key)
        return {"ok": True}
    if action == "reject":
        await resolver.save(body.key, items, {"status": "unmatched", "reason": "Kept as tagged", "candidates": []},
                            "", manual=True)
        return {"ok": True}
    if action != "accept":
        raise HTTPException(404, "Unknown action")
    contact = (await store.get_config()).get("metadata_contact")
    if not contact:
        raise HTTPException(400, "Set a contact address first")
    pasted = resolver.UUID.search(body.link.lower())
    try:
        if pasted and "release-group" in body.link:
            found = await resolver.from_group(items, pasted.group(0), contact)
        elif pasted:
            found = await resolver.from_release(items, pasted.group(0), contact)
        elif resolver.UUID.fullmatch(body.group_id):
            found = await resolver.from_group(items, body.group_id, contact)
        else:
            raise HTTPException(400, "Paste a MusicBrainz release link")
    except Unavailable as e:
        raise HTTPException(503, str(e))
    if not found:
        raise HTTPException(400, "MusicBrainz has no such release")
    await resolver.save(body.key, items, {"status": "resolved", **found}, contact, manual=True)
    await _refresh()
    return {"ok": True}


#----- Covers for BitChord: it loads images without any login, so the link is signed -----

ART_LIFETIME = 30 * 86400


@router.get("/art/{album_id}")
async def signed_art(album_id: str, exp: int = 0, sig: str = ""):
    cfg = await store.get_config()
    if not (cfg["enabled"] and signing.valid(cfg["signing_secret"], "art:" + album_id, exp, sig)):
        raise HTTPException(403, "Link expired or invalid")
    found = await store.get_art(album_id)
    if not found:
        raise HTTPException(404, "No cover")
    return Response(bytes(found["data"]), media_type=found["mime"], headers={"Cache-Control": "private, max-age=86400"})


#----- BitChord addon (private key in the path) -----

async def addon_access(key: str) -> dict:
    cfg = await store.get_config()
    ok = cfg["addon_key"] and hmac.compare_digest(key.encode(), cfg["addon_key"].encode())
    if not (cfg["enabled"] and ok):
        raise HTTPException(404, "Not found")
    return cfg


@router.get("/a/{key}/manifest.json")
async def manifest(cfg: dict = Depends(addon_access)):
    return {
        "id": "private.qelvion", "name": "Qelvion", "version": "1.0.0",
        "description": "Private Telegram music library",
        "resources": ["search", "stream"], "allowDownloads": 1,
    }


@router.get("/a/{key}/search")
async def addon_search(request: Request, q: str = "", cfg: dict = Depends(addon_access)):
    found, art = await store.search(q), await store.art_ids()
    #----- A day-rounded expiry keeps a cover's address stable, so the app can cache it
    exp = (int(time.time()) // 86400) * 86400 + ART_LIFETIME
    out = []
    for t in found:
        row = {"id": t["id"], "title": t["title"], "artist": t["artist"], "album": t["album"],
               "duration": t["duration"], "format": t["format"]}
        if t["album_id"] in art:
            sig = signing.sign(cfg["signing_secret"], "art:" + t["album_id"], exp)
            row["artworkURL"] = f"{_public_base(request)}/art/{t['album_id']}?exp={exp}&sig={sig}"
        out.append(row)
    return {"tracks": out}


@router.get("/a/{key}/stream/{track_id}")
async def addon_stream(track_id: str, request: Request, cfg: dict = Depends(addon_access)):
    t = await store.get_track(track_id)
    if not t or t["status"] != "ready":
        raise HTTPException(404, "Track not found")
    exp = int(time.time()) + signing.LIFETIME
    sig = signing.sign(cfg["signing_secret"], track_id, exp)
    out = {
        "url": f"{_public_base(request)}/m/{track_id}.{t['format']}?exp={exp}&sig={sig}",
        "format": t["format"], "codec": t["format"], "manifest": "none", "encrypted": False,
    }
    #----- Unknown values are left out rather than guessed
    if t.get("sample_rate"):
        out["sampleRate"] = t["sample_rate"]
    if t.get("bit_depth"):
        out["bitDepth"] = t["bit_depth"]
    return out


#----- Audio (signed link, because the player sends no auth headers) -----

@router.api_route("/m/{track_id}.{ext}", methods=["GET", "HEAD"])
async def media(track_id: str, ext: str, request: Request, exp: int = 0, sig: str = ""):
    cfg = await store.get_config()
    if not (cfg["enabled"] and signing.valid(cfg["signing_secret"], track_id, exp, sig)):
        raise HTTPException(403, "Link expired or invalid")
    t = await store.get_track(track_id)
    if not t or t["status"] == "hidden":
        raise HTTPException(404, "Track not found")
    return await streamer.serve(request, t)
