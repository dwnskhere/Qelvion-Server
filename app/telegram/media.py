"""File downloads over one cached media connection per client and data centre.

Asking Telegram to authorise a new connection for every file (auth.ExportAuthorization)
quickly triggers FLOOD_WAIT, so a connection is authorised once and then reused.
"""
import asyncio
import time

from pyrogram import raw
from pyrogram.errors import AuthBytesInvalid, FileReferenceExpired, FloodWait
from pyrogram.file_id import FileId
from pyrogram.session import Auth, Session

from app.logger import LOGGER

CHUNK = 1024 * 1024
_locks: dict = {}
_blocked: dict = {}


def _media(message):
    return message.audio or message.document


def wait_left(client, message) -> int:
    """Seconds this client must still wait before it can open a connection for the file."""
    if not _blocked:
        return 0
    dc = FileId.decode(_media(message).file_id).dc_id
    return max(0, int(_blocked.get((id(client), dc), 0) - time.time()))


async def session(client, dc: int):
    existing = client.media_sessions.get(dc)
    if existing:
        return existing
    key = (id(client), dc)
    async with _locks.setdefault(key, asyncio.Lock()):
        existing = client.media_sessions.get(dc)
        if existing:
            return existing
        left = int(_blocked.get(key, 0) - time.time())
        if left > 0:
            #----- Do not ask again while Telegram's wait is running
            raise FloodWait(value=left)
        test_mode = await client.storage.test_mode()
        home = await client.storage.dc_id()
        auth_key = await Auth(client, dc, test_mode).create() if dc != home else await client.storage.auth_key()
        new = Session(client, dc, auth_key, test_mode, is_media=True)
        try:
            await new.start()
            if dc != home:
                for _ in range(6):
                    exported = await client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc))
                    try:
                        await new.invoke(raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes))
                        break
                    except AuthBytesInvalid:
                        await asyncio.sleep(0.5)
                else:
                    raise ConnectionError(f"Could not authorise a connection to DC {dc}")
        except BaseException as e:
            if isinstance(e, FloodWait):
                _blocked[key] = time.time() + int(e.value)
                LOGGER.warning(f"Telegram asked to wait {e.value}s before connecting to DC {dc}")
            try:
                await new.stop()
            except Exception:
                pass
            raise
        client.media_sessions[dc] = new
        return new


async def fetch(client, message, index: int) -> bytes:
    """The 1 MiB piece number `index` of the message's file."""
    file = FileId.decode(_media(message).file_id)
    location = raw.types.InputDocumentFileLocation(
        id=file.media_id, access_hash=file.access_hash, file_reference=file.file_reference, thumb_size="")
    connection = await session(client, file.dc_id)
    reply = await connection.invoke(raw.functions.upload.GetFile(location=location, offset=index * CHUNK, limit=CHUNK),
                                    sleep_threshold=30)
    return reply.bytes


async def chunks(client, message, first: int, count: int):
    for index in range(first, first + count):
        try:
            data = await fetch(client, message, index)
        except FileReferenceExpired:
            message = await client.get_messages(message.chat.id, message.id)
            data = await fetch(client, message, index)
        if not data:
            return
        yield data
