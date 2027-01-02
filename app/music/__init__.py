"""The music library: indexing, addon API and Subsonic API."""
from pyrogram import filters
from pyrogram.handlers import DeletedMessagesHandler, MessageHandler

import asyncio

from app.music import canon, discovery, indexer, jobs, live, resolver, scanner, store
from app.telegram.clients import tg

_tasks: list = []
PROJECTORS = 3


async def init_music() -> None:
    await store.ensure_indexes()
    await canon.ensure_indexes()
    await jobs.ensure_indexes()
    tg.bot.add_handler(MessageHandler(live.on_upload, filters.channel & (filters.audio | filters.document)))
    tg.bot.add_handler(DeletedMessagesHandler(live.on_deleted))
    #----- Existing tracks are queued in batches the first time; playback does not wait for this
    await canon.start_if_small()
    await scanner.resume()
    workers = [indexer.retry_loop(), resolver.loop(), discovery.loop(), jobs.worker("backfill", canon.backfill),
               *(jobs.worker("asset", canon.project) for _ in range(PROJECTORS))]
    #----- Kept so the tasks are not garbage collected
    _tasks.extend(asyncio.create_task(w) for w in workers)
