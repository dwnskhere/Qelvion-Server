"""Serve a Telegram file over HTTP with Range support."""
import re
import time
from collections import OrderedDict

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pyrogram.errors import FloodWait

from app.logger import LOGGER
from app.telegram import media
from app.telegram.clients import tg

CHUNK = media.CHUNK
MIME = {"flac": "audio/flac", "mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac",
        "ogg": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav"}
#----- Messages expire on Telegram's side, so they are cached only briefly
_messages: OrderedDict = OrderedDict()
active: dict = {}


def parse_range(header: str, size: int):
    """(start, end, partial). Raises 416 for a range that cannot be served."""
    found = re.fullmatch(r"bytes=(\d*)-(\d*)", (header or "").strip())
    if not found or found.groups() == ("", ""):
        return 0, size - 1, False
    first, last = found.groups()
    if first:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    else:
        start, end = max(size - int(last), 0), size - 1
    if start > end or start >= size:
        raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})
    return start, end, True


async def _message(number: int, client, chat_id: int, msg_id: int):
    key = (number, chat_id, msg_id)
    cached = _messages.get(key)
    if cached and cached[0] > time.time():
        return cached[1]
    message = await client.get_messages(chat_id, msg_id)
    if not message or message.empty or not (message.audio or message.document):
        raise LookupError("file is gone")
    _messages[key] = (time.time() + 600, message)
    while len(_messages) > 200:
        _messages.popitem(last=False)
    return message


async def _pick(chat_id: int, msg_id: int, first: int):
    """A client that can actually deliver the file, with its first piece already fetched."""
    pool = [tg.bot, *tg.helpers]
    wait = 0
    #----- Least busy first; one that lacks access or must wait falls through to the next
    for number in sorted(range(len(pool)), key=lambda n: tg.load.get(n, 0)):
        client = pool[number]
        try:
            message = await _message(number, client, chat_id, msg_id)
            return number, client, message, await media.fetch(client, message, first)
        except FloodWait as e:
            wait = min(wait or int(e.value), int(e.value))
        except Exception as e:
            _messages.pop((number, chat_id, msg_id), None)
            LOGGER.warning(f"Client {number} cannot read {chat_id}/{msg_id}: {e}")
    if wait:
        raise HTTPException(503, f"Telegram asked to wait {wait}s. A helper bot avoids this",
                            headers={"Retry-After": str(wait)})
    raise HTTPException(404, "File is not available on Telegram")


async def serve(request: Request, track: dict) -> Response:
    size = track.get("size") or 0
    if not size:
        raise HTTPException(404, "Empty file")
    start, end, partial = parse_range(request.headers.get("range"), size)
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1), "Cache-Control": "private"}
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    status = 206 if partial else 200
    media_type = MIME.get(track.get("format"), "application/octet-stream")
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type=media_type)

    first = start // CHUNK
    #----- Fetched before the headers go out, so a failure still gets a proper status
    number, client, message, head = await _pick(track["chat_id"], track["msg_id"], first)

    async def body():
        skip, left = start - first * CHUNK, end - start + 1
        stream_id = object()
        tg.load[number] = tg.load.get(number, 0) + 1
        active[stream_id] = f"{track['artist']} - {track['title']}"
        try:
            piece = head[skip:skip + left]
            left -= len(piece)
            yield piece
            if left > 0:
                async for chunk in media.chunks(client, message, first + 1, end // CHUNK - first):
                    piece = chunk[:left]
                    left -= len(piece)
                    yield piece
                    if left <= 0:
                        break
        finally:
            tg.load[number] -= 1
            active.pop(stream_id, None)

    return StreamingResponse(body(), status_code=status, headers=headers, media_type=media_type)
