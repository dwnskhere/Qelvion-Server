"""The music library: indexing, addon API and Subsonic API."""
from pyrogram import filters
from pyrogram.handlers import DeletedMessagesHandler, MessageHandler

import asyncio

from app.music import canon, discovery, indexer, live, resolver, scanner, store
from app.music.providers import musicbrainz
from app.music.ytmusic import youtube
from app.telegram.clients import tg


_tasks: list = []


async def init_music() -> None:
    await store.ensure_indexes()
    await canon.ensure_indexes()
    await musicbrainz.load()
    await youtube.load()
    tg.bot.add_handler(MessageHandler(live.on_upload, filters.channel & (filters.audio | filters.document)))
    tg.bot.add_handler(DeletedMessagesHandler(live.on_deleted))
    await scanner.resume()
    #----- Kept so the task is not garbage collected
    _tasks.append(asyncio.create_task(indexer.retry_loop()))
    _tasks.append(asyncio.create_task(resolver.loop()))
    _tasks.append(asyncio.create_task(discovery.loop()))
    _tasks.append(asyncio.create_task(canon.loop()))
