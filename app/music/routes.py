import asyncio
import hashlib
import hmac
import io
import os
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
from app.music import canon, discovery, jobs, library_search, resolver, scanner, signing, store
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
    names = await _names(cfg)
    counts = await canon.state()
    #----- Strings: channel ids are too long to trust to every JSON client as numbers
    channels = [{"id": str(c), "name": names.get(str(c), str(c)),
                 "tracks": await _col("music_asset_registry").count_documents({"chat_id": c})}
                for c in cfg["channels"]]
    return {
        "enabled": cfg["enabled"], "auto_index": cfg["auto_index"], "channels": channels,
        "manifest_url": f"{base}/a/{key}/manifest.json" if key else "",
        "subsonic_url": base,
        "username": settings.username, "app_password": cfg["app_password"],
        "counts": {"tracks": await store.count("ready"), "albums": counts["releases"], "artists": counts["artists"],
                   "review": await store.count("needs_review")},
    }


@router.get("/api/state")
async def state(request: Request, _=Depends(require_auth)):
    return await _state(request)


@router.get("/api/library/search")
async def library(q: str = Query("", max_length=160), mode: Literal["artists", "albums", "songs"] = "artists",
                  cursor: str = Query("", max_length=600), limit: int = Query(30, ge=1, le=100),
                  _=Depends(require_auth)):
    try:
        return await library_search.search(q, mode, cursor, limit)
    except ValueError as e:
        raise HTTPException(400, str(e))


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
    await _refresh([track_id])
    return {"ok": True}


async def _refresh(ids) -> None:
    """Show a change at once. The queued job repeats it harmlessly if this is interrupted."""
    try:
        for tid in list(ids)[:200]:
            await canon.project(tid)
    except RuntimeError as e:
        LOGGER.warning(str(e))


class Hidden(BaseModel):
    hidden: bool


#----- Hidden tracks stay in the database so a rescan does not bring them back
@router.put("/api/tracks/{track_id}/hidden")
async def hide(track_id: str, body: Hidden, _=Depends(require_auth)):
    if not await store.get_track(track_id):
        raise HTTPException(404, "Track not found")
    await store.set_fields(track_id, hidden=body.hidden)
    await _refresh([track_id])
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


async def _doc(name: str, key: str, what: str) -> dict:
    found = await _col(name).find_one({"_id": key})
    if not found:
        raise HTTPException(404, f"{what} not found")
    return found


def _card(g: dict) -> dict:
    return {"id": g["_id"], "title": g["title"], "type": g["type"], "secondary": g["secondary"], "date": g["date"],
            "cover": g["cover"], "image": g["image"], "tracks": g["tracks"], "available": g["available"]}


async def _releases(artist_id: str, kind: str, cursor: str, limit: int) -> dict:
    mongo = {"owner_ids": artist_id, "type": kind}
    total = await _col(canon.GROUPS).count_documents(mongo)
    if cursor:
        try:
            date, ident = library_search.decode(cursor)
        except ValueError as e:
            raise HTTPException(400, str(e))
        mongo = {"$and": [mongo, {"$or": [{"date": {"$lt": date}}, {"date": date, "_id": {"$gt": ident}}]}]}
    rows = await _col(canon.GROUPS).find(mongo, {"terms": 0}).sort(
        [("date", -1), ("_id", 1)]).limit(limit + 1).to_list(limit + 1)
    more, rows = len(rows) > limit, rows[:limit]
    after = library_search.encode([rows[-1]["date"], rows[-1]["_id"]]) if more else None
    return {"total": total, "next_cursor": after, "items": [_card(g) for g in rows]}


@router.get("/api/artists/{artist_id}")
async def artist_page(artist_id: str, _=Depends(require_auth)):
    found = await _doc(canon.ARTISTS, artist_id, "Artist")
    shelves = [{"type": kind, "title": title, **await _releases(artist_id, kind, "", 12)}
               for kind, title in SHELVES.items() if found[FIELD[kind]]]
    return {"id": artist_id, "name": found["name"], "image": found["image"], "shelves": shelves,
            "unsorted": found["unsorted"]}


@router.get("/api/artists/{artist_id}/releases")
async def artist_releases(artist_id: str, type: str = "album", cursor: str = "", limit: int = 24,
                          _=Depends(require_auth)):
    if type not in (*SHELVES, "unknown"):
        raise HTTPException(400, "Unknown release type")
    return await _releases(artist_id, type, cursor, max(1, min(limit, 60)))


@router.get("/api/library/recordings/{recording_id}")
async def recording(recording_id: str, _=Depends(require_auth)):
    files = await _col(canon.FILES).find({"recording_id": recording_id}).limit(100).to_list(100)
    if not files:
        raise HTTPException(404, "Recording not found")
    return {"versions": [{"id": f["_id"], "format": f["format"], "bit_depth": f["bit_depth"],
                          "sample_rate": f["sample_rate"]} for f in sorted(files, key=canon.quality, reverse=True)]}


@router.get("/api/releases/{group_id}")
async def release_page(group_id: str, edition: str = "", _=Depends(require_auth)):
    group = await _doc(canon.GROUPS, group_id, "Release")
    editions = await _col(canon.EDITIONS).find({"group_id": group_id}).to_list(50)
    chosen = next((e for e in editions if e["edition"] == edition), editions[0] if editions else None)
    files = await _col(canon.FILES).find({"group_id": group_id}).limit(3000).to_list(3000)
    rows: dict = {}
    if chosen:
        for r in chosen["tracklist"]:
            rows[(r["disc"], r["no"], "")] = {"disc_no": r["disc"], "track_no": r["no"], "title": r["title"],
                                             "artist": ", ".join(a["name"] for a in r["artists"]),
                                             "duration": r["duration"], "versions": []}
    for f in sorted(files, key=canon.quality, reverse=True):
        key = (f["disc"], f["no"], "")
        if not chosen or key not in rows:
            key = (f["disc"], f["no"], normalize(f["title"]))
        row = rows.setdefault(key, {"disc_no": f["disc"], "track_no": f["no"], "title": f["title"],
                                    "artist": f["credits"], "duration": f["duration"], "versions": []})
        row["versions"].append({k: f.get(k) for k in ("format", "bit_depth", "sample_rate")})
    ordered = sorted(rows.values(), key=lambda r: (r["disc_no"] or 1, r["track_no"] or 10_000, r["title"].casefold()))
    owners = await _col(canon.ARTISTS).find({"_id": {"$in": group["owner_ids"]}}).to_list(None)
    return {**_card(group), "edition": chosen["edition"] if chosen else "",
            "editions": [{"id": e["edition"], "title": e["title"], "date": e["date"], "tracks": len(e["tracklist"])}
                         for e in editions],
            "artists": [{"id": a["_id"], "name": a["name"]} for a in owners],
            "rows": [{**r, "available": bool(r["versions"])} for r in ordered]}


class ReleaseEdit(BaseModel):
    title: str | None = None
    release_type: str | None = None


@router.patch("/api/releases/{release_id}")
async def edit_release(release_id: str, body: ReleaseEdit, _=Depends(require_auth)):
    group = await _doc(canon.GROUPS, release_id, "Release")
    changes = {}
    if body.title and body.title.strip() and body.title.strip() != group["title"]:
        changes["album"] = body.title.strip()[:300]
    if body.release_type:
        if body.release_type not in (*SHELVES, "other"):
            raise HTTPException(400, "Unknown release type")
        changes["release_type"] = body.release_type
    rows = await _col(canon.FILES).find({"group_id": release_id}, {"_id": 1}).limit(500).to_list(500)
    ids = [r["_id"] for r in rows]
    if changes:
        for tid in ids:
            await store.edit_track(tid, changes)
        await _refresh(ids)
    linked = await _col(canon.FILES).find_one({"_id": {"$in": ids}})
    return {"id": linked["group_id"] if linked and linked["group_id"] else release_id}


class Name(BaseModel):
    name: str


@router.put("/api/artists/{artist_id}/name")
async def rename(artist_id: str, body: Name, _=Depends(require_auth)):
    found = await _doc(canon.ARTISTS, artist_id, "Artist")
    name = body.name.strip()[:200]
    if not normalize(name):
        raise HTTPException(400, "Enter a name")
    await store.rename_artist(list(dict.fromkeys(normalize(a) for a in found["aliases"])), name)
    done, last = [], ""
    while True:
        #----- Every file of the artist is queued; the first ones are applied before answering
        rows = await _col(canon.FILES).find(
            {"$and": [{"$or": [{"artist_ids": artist_id}, {"owner_ids": artist_id}]}, {"_id": {"$gt": last}}]},
            {"_id": 1}).sort("_id", 1).limit(500).to_list(500)
        if not rows:
            break
        last = rows[-1]["_id"]
        await store.changed([r["_id"] for r in rows], priority=80)
        done = done or [r["_id"] for r in rows]
    await _refresh(done)
    record = await _col(canon.FILES).find_one({"_id": {"$in": done}})
    ids = (record["owner_ids"] + record["artist_ids"]) if record else []
    new = await _col(canon.ARTISTS).find_one({"_id": {"$in": ids}, "name": name})
    return {"id": new["_id"] if new else artist_id}


#----- Catalogue administration -----

@router.get("/api/admin/catalogue/status")
async def catalogue_status(_=Depends(require_auth)):
    return {**await canon.state(), "jobs": await jobs.summary()}


@router.post("/api/catalogue/rebuild")
async def rebuild_catalogue(_=Depends(require_auth)):
    await jobs.retry_failed()
    await canon.start_backfill(restart=True)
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
    cfg, res = await store.get_config(), _col("music_resolutions")
    counts = {s: await res.count_documents({"status": s}) for s in ("resolved", "needs_review", "unmatched", "failed")}
    queued = await jobs.summary()
    counts["waiting"] = queued["match"]["queued"] + queued["match"]["running"]
    counts["failed"] += queued["match"]["failed"]
    rows = await res.find({"$or": [{"status": {"$in": ["needs_review", "failed"]}},
                                   {"status": "unmatched", "manual": {"$ne": True}}]}, {"_id": 0, "tracklist": 0}
                          ).limit(50).to_list(50)
    review = [{"key": d["key"], **d.get("label", {"album": d["key"], "artist": "", "tracks": 0}), "status": d["status"],
               "reason": d.get("reason", ""),
               "candidates": [{k: c[k] for k in ("group_id", "title", "type", "date", "score")} |
                              {"artist": ", ".join(a["name"] for a in c["artists"])} for c in d.get("candidates", [])]}
              for d in rows]
    info = _col("music_artist_info")
    choose = await info.find({"status": "ambiguous"}).limit(30).to_list(30)
    artists = {"identified": await info.count_documents({"artist_id": {"$gt": ""}}),
               "not_found": await info.count_documents({"status": "unmatched"}),
               "waiting": queued["discover"]["queued"] + queued["discover"]["running"],
               "matched": await res.count_documents({"source": "ytmusic"}),
               "choose": [{"key": i["key"], "name": i["name"], "candidates": i["candidates"]} for i in choose]}
    return {"discovery": {"enabled": bool(cfg.get("discovery_enabled")), "provider": youtube.status(), **artists},
            "enabled": bool(cfg.get("metadata_enabled")), "contact": cfg.get("metadata_contact", ""),
            "catalogue": await canon.state(), "counts": counts, "provider": musicbrainz.status(), "review": review}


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
        await jobs.retry_failed()
        await canon.start_backfill(restart=True)
        return {"ok": True}
    items = await resolver.cluster_items(body.key)
    if not items:
        raise HTTPException(404, "That release is no longer in the library")
    if action == "retry":
        await store.clear_resolutions(body.key)
        await jobs.enqueue("match", body.key, priority=90)
        await store.changed([t["id"] for t in items])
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
    await _refresh([t["id"] for t in items])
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


async def _addon_tracks(q: str, limit: int = 30) -> list:
    hits = (await library_search.search(q, "songs", "", limit))["items"] if q.strip() else []
    if hits:
        tracks = [await store.get_track(h["playback_asset_id"]) for h in hits]
        return [t for t in tracks if t and t["status"] == "ready"]
    #----- While the catalogue is still being filled, fall back to searching the tracks
    return await store.search(q, limit) if (await canon.state())["backfilling"] else []


@router.get("/a/{key}/search")
async def addon_search(request: Request, q: str = "", cfg: dict = Depends(addon_access)):
    found = await _addon_tracks(q)
    art = await store.art_among([t["album_id"] for t in found])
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
