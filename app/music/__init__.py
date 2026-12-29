"""The music library: indexing, addon API and Subsonic API."""
from pyrogram import filters
from pyrogram.handlers import DeletedMessagesHandler, MessageHandler

from app.music import live, scanner, store
from app.telegram.clients import tg


async def init_music() -> None:
    await store.ensure_indexes()
    tg.bot.add_handler(MessageHandler(live.on_upload, filters.channel & (filters.audio | filters.document)))
    tg.bot.add_handler(DeletedMessagesHandler(live.on_deleted))
    await scanner.resume_all()
