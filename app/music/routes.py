import hmac
import os
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.core.settings import settings
from app.music import catalog, discovery, resolver, scanner, signing, store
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
    return {"ok": True}


class Hidden(BaseModel):
    hidden: bool


#----- Hidden tracks stay in the database so a rescan does not bring them back
@router.put("/api/tracks/{track_id}/hidden")
async def hide(track_id: str, body: Hidden, _=Depends(require_auth)):
    if not await store.get_track(track_id):
        raise HTTPException(404, "Track not found")
    await store.set_fields(track_id, status="hidden" if body.hidden else "needs_review")
    if not body.hidden:
        await store.edit_track(track_id, {})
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


@router.get("/api/art/{album_id}")
async def art(album_id: str, _=Depends(require_auth)):
    found = await store.get_art(album_id)
    if not found:
        raise HTTPException(404, "No cover")
    return Response(bytes(found["data"]), media_type=found["mime"])


#----- Artist library -----

@router.get("/api/artists")
async def artists(q: str = "", _=Depends(require_auth)):
    lib, shown = await catalog.load(), await _shelf_types()
    words = normalize(q).split()
    out = []
    for a in lib["artists"].values():
        #----- Original spellings stay searchable after a rename
        haystack = " ".join([normalize(a["name"]), *a["keys"]])
        if all(w in haystack for w in words):
            releases = [lib["releases"][r] for r in a["releases"] if lib["releases"][r]["type"] in shown]
            if not releases:
                continue
            out.append({"id": a["id"], "name": a["name"], "releases": len(releases), "image": a["image"]})
    return {"artists": sorted(out, key=lambda a: a["name"].casefold())}


async def _shelf_types() -> list:
    show = (await store.get_config()).get("show_unidentified", True)
    return [kind for kind, _ in catalog.SHELVES if show or kind != "other"]


def _find(items: dict, key: str, what: str) -> dict:
    if key not in items:
        raise HTTPException(404, f"{what} not found")
    return items[key]


@router.get("/api/artists/{artist_id}")
async def artist_page(artist_id: str, _=Depends(require_auth)):
    lib, art, shown = await catalog.load(), await store.art_ids(), await _shelf_types()
    found = _find(lib["artists"], artist_id, "Artist")
    mine = catalog.newest_first([lib["releases"][r] for r in found["releases"]])
    shelves = [{"type": kind, "title": title, "releases": [catalog.card(r, art) for r in mine if r["type"] == kind]}
               for kind, title in catalog.SHELVES if kind in shown]
    return {"id": artist_id, "name": found["name"], "image": found["image"], "shelves": [s for s in shelves if s["releases"]]}


@router.get("/api/releases/{release_id}")
async def release_page(release_id: str, _=Depends(require_auth)):
    lib, art = await catalog.load(), await store.art_ids()
    release = _find(lib["releases"], release_id, "Release")
    fields = ("id", "title", "artist", "disc_no", "track_no", "duration", "format", "bit_depth", "sample_rate")
    rows = [{**{f: t.get(f) for f in fields}, "available": True} for t in release["tracks"]]
    matched = next((t["resolution"] for t in release["tracks"] if t.get("resolution")), None)
    if matched:
        #----- Songs on the release that you do not have are listed, and marked
        have = {(t.get("disc_no") or 1, t.get("track_no")) for t in release["tracks"]}
        rows += [{"title": r["title"], "artist": ", ".join(a["name"] for a in r["artists"]), "disc_no": r["disc"],
                  "track_no": r["no"], "duration": r["duration"], "available": False}
                 for r in matched["tracklist"] if (r["disc"], r["no"]) not in have]
        rows.sort(key=lambda r: (r.get("disc_no") or 1, r.get("track_no") or 10_000))
    return {**catalog.card(release, art),
            "artists": [{"id": a, "name": lib["artists"][a]["name"]} for a in release["owners"]],
            "source": matched.get("source", "musicbrainz") if matched else None, "tracks": rows}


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
            "show_unidentified": cfg.get("show_unidentified", True), "counts": counts, "total": len(groups),
            "provider": musicbrainz.status(), "review": sorted(review, key=lambda r: r["album"].casefold())[:100]}


class Metadata(BaseModel):
    enabled: bool | None = None
    contact: str | None = None
    show_unidentified: bool | None = None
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
    if body.show_unidentified is not None:
        values["show_unidentified"] = body.show_unidentified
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
    return {"ok": True}


class ReleaseEdit(BaseModel):
    title: str | None = None
    release_type: str | None = None


@router.patch("/api/releases/{release_id}")
async def edit_release(release_id: str, body: ReleaseEdit, _=Depends(require_auth)):
    release = _find((await catalog.load())["releases"], release_id, "Release")
    changes = {}
    if body.title and body.title.strip() and body.title.strip() != release["title"]:
        changes["album"] = body.title.strip()[:300]
    if body.release_type:
        if body.release_type not in dict(catalog.SHELVES):
            raise HTTPException(400, "Unknown release type")
        changes["release_type"] = body.release_type
    ids = [t["id"] for t in release["tracks"]]
    if changes:
        for tid in ids:
            await store.edit_track(tid, changes)
    #----- Title or type can move a release to a new id
    after = (await catalog.load())["releases"]
    new = next((r["id"] for r in after.values() if any(t["id"] in ids for t in r["tracks"])), release_id)
    return {"id": new}


class Name(BaseModel):
    name: str


@router.put("/api/artists/{artist_id}/name")
async def rename(artist_id: str, body: Name, _=Depends(require_auth)):
    found = _find((await catalog.load())["artists"], artist_id, "Artist")
    name = body.name.strip()[:200]
    if not normalize(name):
        raise HTTPException(400, "Enter a name")
    await store.rename_artist(list(found["keys"]), name)
    after = (await catalog.load())["artists"]
    new = next((a["id"] for a in after.values() if found["keys"] & a["keys"]), artist_id)
    return {"id": new}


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
