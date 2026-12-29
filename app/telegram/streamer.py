"""Serve a Telegram file over HTTP with Range support."""
import re
import time
from collections import OrderedDict

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from app.logger import LOGGER
from app.telegram.clients import tg

CHUNK = 1024 * 1024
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


async def _pick(chat_id: int, msg_id: int):
    pool = [tg.bot, *tg.helpers]
    #----- Least busy first; a helper without channel access falls through to the next
    for number in sorted(range(len(pool)), key=lambda n: tg.load.get(n, 0)):
        try:
            return number, pool[number], await _message(number, pool[number], chat_id, msg_id)
        except Exception as e:
            LOGGER.warning(f"Client {number} cannot read {chat_id}/{msg_id}: {e}")
    raise HTTPException(404, "File is not available on Telegram")


async def serve(request: Request, track: dict) -> Response:
    size = track.get("size") or 0
    if not size:
        raise HTTPException(404, "Empty file")
    start, end, partial = parse_range(request.headers.get("range"), size)
    number, client, message = await _pick(track["chat_id"], track["msg_id"])
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1), "Cache-Control": "private"}
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    status = 206 if partial else 200
    media_type = MIME.get(track.get("format"), "application/octet-stream")
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type=media_type)

    async def body():
        first = start // CHUNK
        skip, left = start - first * CHUNK, end - start + 1
        stream_id = object()
        tg.load[number] = tg.load.get(number, 0) + 1
        active[stream_id] = f"{track['artist']} - {track['title']}"
        try:
            async for chunk in client.stream_media(message, offset=first, limit=end // CHUNK - first + 1):
                piece = chunk[skip:skip + left]
                skip = 0
                left -= len(piece)
                yield piece
                if left <= 0:
                    break
        finally:
            tg.load[number] -= 1
            active.pop(stream_id, None)

    return StreamingResponse(body(), status_code=status, headers=headers, media_type=media_type)
