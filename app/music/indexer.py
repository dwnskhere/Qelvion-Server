"""Turn one Telegram message into a library track. Shared by live uploads and the scanner."""
import asyncio

from app.logger import LOGGER
from app.music import parser, store
from app.telegram import media as telegram_media
from app.telegram.clients import tg

MAX_CHUNKS = 3
MAX_ATTEMPTS = 5


async def _file_head(client, message) -> bytes:
    #----- Read 1 MiB pieces until the FLAC metadata (cover included) is complete
    head = b""
    async for chunk in telegram_media.chunks(client, message, 0, MAX_CHUNKS):
        head += chunk
        if parser.flac_header_size(head) <= len(head):
            break
    return head


async def index_message(client, message):
    media = parser.audio_media(message)
    if not media:
        return None
    tid = store.track_id(message.chat.id, message.id)
    old = await store.get_track(tid)
    head, tags, error = b"", {}, None
    try:
        head = await _file_head(client, message)
        tags = parser.read_tags(head)
    except Exception as e:
        #----- The track is still saved; its tags are read again later
        error = e
        LOGGER.warning(f"Music: tags of message {message.id} postponed: {e}")
    if error and old and not old.get("tags_pending"):
        return old
    track = parser.build_track(media, tags, message.chat.id, message.id, tid)
    track["tags_pending"] = bool(error)
    waiting = type(error).__name__ == "FloodWait"
    track["tag_attempts"] = (old or {}).get("tag_attempts", 0) + (1 if error and not waiting else 0)
    await store.upsert_track(track)
    saved = await store.get_track(tid)
    art = parser.read_art(head)
    if art and not await store.get_art(saved["album_id"]):
        await store.save_art(saved["album_id"], *art)
    return saved


async def retry_pending(limit: int = 20) -> None:
    for track in (await store.pending(MAX_ATTEMPTS))[:limit]:
        message = await tg.bot.get_messages(track["chat_id"], track["msg_id"])
        if not message or message.empty:
            await store.delete_messages(track["chat_id"], [track["msg_id"]])
            continue
        saved = await index_message(tg.bot, message)
        if saved and saved.get("tags_pending") and telegram_media.wait_left(tg.bot, message):
            return
        await asyncio.sleep(1)


async def retry_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await retry_pending()
        except Exception as e:
            LOGGER.warning(f"Music: retrying tags failed: {e}")
