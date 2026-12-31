"""Sign-in, app settings, maintenance tools, logs, backup and restart."""
import time

from bson import json_util
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel

from app.core import crypto
from app.core.database import db, masked
from app.core.settings import settings
from app.logger import BUFFER, LOGGER
from app.music import indexer, store
from app.music.text import normalize
from app.telegram import clients, login, streamer
from app.telegram.clients import tg
from app.version import VERSION
from app.web.auth import client_ip, failed, require_auth, too_many
from app.web.themes import get_all_themes, get_theme, theme_key

public = APIRouter()
api = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])
BACKUP = ("settings", "state", "storages", "music_config", "music_user", "music_playlists", "music_artist_names", "music_resolutions", "music_artist_info")
control = {"restart": None}


def _login_page(request: Request, error: str = "", status: int = 200):
    from app.music.routes import templates

    return templates.TemplateResponse(request, "login.html", {"theme": get_theme(theme_key(request)), "error": error},
                                      status_code=status)


@public.get("/login")
async def login_page(request: Request):
    return _login_page(request)


@public.post("/login")
async def sign_in(request: Request, username: str = Form(""), password: str = Form("")):
    ip = client_ip(request)
    if too_many(ip):
        return _login_page(request, "Too many attempts. Try again in a few minutes", 429)
    if username != settings.username or not crypto.verify_password(password, settings.password_hash):
        failed(ip)
        return _login_page(request, "Wrong username or password", 401)
    request.session.clear()
    request.session["admin"] = settings.password_hash[-16:]
    return RedirectResponse("/", status_code=303)


@public.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@public.get("/health")
async def health():
    return {"ok": True}


#----- Settings -----

@api.get("/system")
async def system():
    storages = []
    for sid, s in list(db.storages.items()):
        storages.append({"id": sid, "address": masked(s["uri"]), "online": s["online"], "env": s["env"],
                         "active": sid == db.active, "size_mb": round(await db.size_mb(sid), 1) if s["online"] else None})
    return {"version": VERSION, "username": settings.username, "base_url": settings.base_url,
            "themes": sorted(get_all_themes()), "storages": storages, "limit_mb": db.limit_mb,
            "userbot": tg.userbot is not None, "helpers": len(tg.helpers), "streams": list(streamer.active.values())}


class General(BaseModel):
    base_url: str | None = None
    username: str | None = None
    current_password: str = ""
    new_password: str = ""


@api.put("/system")
async def save_general(body: General, request: Request):
    values = {}
    if body.base_url is not None:
        url = body.base_url.strip().rstrip("/")
        if url and not url.startswith(("http://", "https://")):
            raise HTTPException(400, "The base URL must start with http:// or https://")
        values["base_url"] = url
    if body.new_password or (body.username and body.username != settings.username):
        if not crypto.verify_password(body.current_password, settings.password_hash):
            raise HTTPException(400, "Current password is wrong")
        if body.username:
            values["username"] = body.username.strip()
        if body.new_password:
            if len(body.new_password) < 8:
                raise HTTPException(400, "Use 8 or more characters")
            values["password_hash"] = crypto.hash_password(body.new_password)
    if values:
        await settings.save(**values)
        request.session["admin"] = settings.password_hash[-16:]
    return {"ok": True}


class Storage(BaseModel):
    uri: str = ""
    limit_mb: int | None = None


@api.post("/storage")
async def add_storage(body: Storage):
    try:
        await db.add_storage(body.uri.strip())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "Could not connect to that database")
    return {"ok": True}


@api.put("/storage")
async def storage_limit(body: Storage):
    if body.limit_mb:
        await db.set_limit(body.limit_mb)
    return {"ok": True}


@api.post("/storage/{sid}/{action}")
async def storage_action(sid: str, action: str):
    if sid not in db.storages:
        raise HTTPException(404, "Unknown storage")
    try:
        if action == "drain":
            return {"message": f"Moved {await store.drain(sid)} records"}
        if action == "remove":
            await db.remove_storage(sid)
            return {"message": "Storage removed"}
        if action == "activate":
            await db.set_active(sid)
            return {"message": "Now the active storage"}
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
    raise HTTPException(404, "Unknown action")


class Telegram(BaseModel):
    value: str = ""


@api.post("/telegram/{step}")
async def telegram(step: str, body: Telegram):
    value = body.value.strip()
    try:
        if step == "phone":
            await login.send_code(value)
            return {"message": "Code sent. Enter it below"}
        if step == "code":
            done = await login.sign_in(value)
            return {"message": "Userbot connected" if done else "Now enter your two-step password"}
        if step == "password":
            await login.password(body.value)
            return {"message": "Userbot connected"}
        if step == "session":
            await clients.save_userbot(value)
            return {"message": "Userbot connected"}
        if step == "logout":
            await clients.stop_userbot(forget=True)
            return {"message": "Userbot removed"}
        if step == "helpers":
            await clients.set_helpers(value.split())
            return {"message": f"{len(tg.helpers)} helper bots running"}
    except Exception as e:
        LOGGER.warning(f"Telegram {step} failed: {type(e).__name__}")
        raise HTTPException(400, str(e)[:200])
    raise HTTPException(404, "Unknown step")


#----- Tools -----

@api.post("/tools/{name}")
async def tool(name: str):
    if name == "duplicates":
        groups: dict = {}
        for t in await store.ready_tracks():
            groups.setdefault((normalize(t["title"]), normalize(t["artist"]), round((t.get("duration") or 0) / 3)), []).append(t)
        lines = [f"{g[0]['artist']} - {g[0]['title']}: {len(g)} copies ({', '.join(t['format'] for t in g)})"
                 for g in groups.values() if len(g) > 1]
        return {"message": f"{len(lines)} duplicate sets", "lines": lines[:200]}
    if name in ("missing", "covers"):
        by_chat: dict = {}
        for ref in await store.all_refs():
            by_chat.setdefault(ref["chat_id"], []).append(ref)
        done = 0
        for chat_id, refs in by_chat.items():
            for i in range(0, len(refs), 200):
                batch = {r["msg_id"]: r for r in refs[i:i + 200]}
                try:
                    messages = await tg.bot.get_messages(chat_id, list(batch))
                    for message in messages:
                        #----- Only Telegram saying "empty" counts as deleted; errors never delete
                        if name == "missing" and message.empty:
                            await store.delete_messages(chat_id, [message.id])
                            done += 1
                        elif name == "covers" and not message.empty:
                            track = await store.get_track(batch[message.id]["id"])
                            if track and not await store.get_art(track["album_id"]):
                                await indexer.index_message(tg.bot, message)
                                done += 1
                except Exception as e:
                    raise HTTPException(400, f"Stopped after {done}: {str(e)[:150]}")
        return {"message": f"Removed {done} missing files" if name == "missing" else f"Checked covers for {done} tracks"}
    raise HTTPException(404, "Unknown tool")


@api.get("/logs")
async def logs():
    return {"lines": list(BUFFER)}


@api.get("/backup")
async def backup():
    data = {name: await db.tracking[name].find({}).to_list(None) for name in BACKUP}
    return Response(json_util.dumps({"app": "qelvion", "created": int(time.time()), "data": data}),
                    media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="qelvion-backup.json"'})


@api.post("/restore")
async def restore(request: Request):
    try:
        payload = json_util.loads((await request.body()).decode())
        assert payload["app"] == "qelvion"
        items = [(name, doc) for name in BACKUP for doc in payload["data"].get(name, [])]
        assert all("_id" in doc for _, doc in items)
    except Exception:
        raise HTTPException(400, "This is not a Qelvion backup")
    for name, doc in items:
        await db.tracking[name].replace_one({"_id": doc["_id"]}, doc, upsert=True)
    await settings.load()
    return {"message": "Restored. Restart to apply Telegram and storage settings"}


@api.post("/restart")
async def restart():
    if not control["restart"]:
        raise HTTPException(400, "Restart is not available")
    control["restart"]()
    return {"message": "Restarting and checking for updates"}
