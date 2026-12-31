"""Channel history scan by the bot, following TGStremio's scan manager.

Bots cannot list history, but can fetch messages by id. A silent probe message gives the
newest id (it is deleted at once); without post rights the scan stops after a long empty run.
"""
import asyncio
import time

from pyrogram.errors import FloodWait

from app.logger import LOGGER
from app.music import indexer, parser, store
from app.telegram.clients import tg

BATCH_SIZE = 200
MAX_EMPTY_BATCHES = 10
MAX_ID = 1_000_000
BATCH_DELAY = 0.5
CONCURRENCY = 3
_task = None
job: dict = {}


def _blank() -> dict:
    return {"status": "idle", "mode": "scan", "selected": [], "pending": [], "cursors": {}, "current": "",
            "current_name": "", "current_id": 0, "target_id": 0, "started": 0, "finished": 0, "error": "",
            "counters": dict.fromkeys(("processed", "indexed", "duplicate", "non_audio", "errors"), 0)}


def running() -> bool:
    return bool(_task and not _task.done())


async def status() -> dict:
    if not job:
        job.update(_blank(), **await store.scan_job())
    elapsed = int((job["finished"] or time.time()) - job["started"]) if job["started"] else 0
    return {**job, "elapsed": elapsed}


async def start(channels: list, mode: str = "scan") -> None:
    global _task
    await status()
    if running():
        raise RuntimeError("A scan is already running")
    if not channels:
        raise RuntimeError("Select at least one channel")
    keys = [str(c) for c in channels]
    resuming = mode == "scan" and job["status"] in ("cancelled", "error", "running") and job["pending"]
    if mode == "rescan":
        for chat_id in channels:
            #----- Edits, stars and play counts are kept and come back with the files
            await store.clear_tracks(chat_id)
            job["cursors"].pop(str(chat_id), None)
    if resuming:
        job["pending"] += [k for k in keys if k not in job["pending"]]
    else:
        job.update(pending=keys, counters=_blank()["counters"])
    job.update(status="running", mode=mode, selected=list(job["pending"]), error="", started=time.time(), finished=0)
    await store.save_scan_job(job)
    _task = asyncio.create_task(_run())


async def cancel() -> None:
    if running():
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
        job.update(status="cancelled", finished=time.time())
        await store.save_scan_job(job)


async def forget(chat_id: int) -> None:
    await cancel()
    await status()
    job["pending"] = [k for k in job["pending"] if k != str(chat_id)]
    job["cursors"].pop(str(chat_id), None)
    await store.save_scan_job(job)


#----- A scan cut off by a restart carries on
async def resume() -> None:
    await status()
    if job["status"] == "running" and job["pending"]:
        await start([int(k) for k in job["pending"]])


async def _patiently(call):
    while True:
        try:
            return await call()
        except FloodWait as e:
            LOGGER.info(f"Scan: waiting {e.value}s for Telegram")
            await asyncio.sleep(int(e.value) + 1)


async def _probe(chat_id: int):
    probe = None
    try:
        probe = await _patiently(lambda: tg.bot.send_message(chat_id, "\U0001F504", disable_notification=True))
    except Exception as e:
        LOGGER.warning(f"Scan: cannot post a probe in {chat_id}: {e}")
    if probe:
        try:
            await tg.bot.delete_messages(chat_id, probe.id)
        except Exception as e:
            LOGGER.warning(f"Scan: delete message {probe.id} in {chat_id} by hand: {e}")
    return probe.id if probe else 0


async def _handle(chat_id: int, message, gate) -> None:
    counters = job["counters"]
    async with gate:
        try:
            if not parser.audio_media(message):
                counters["non_audio"] += 1
            else:
                old = await store.get_track(store.track_id(chat_id, message.id))
                if old and not old.get("tags_pending"):
                    counters["duplicate"] += 1
                else:
                    await indexer.index_message(tg.bot, message)
                    counters["indexed"] += 1
        except Exception as e:
            counters["errors"] += 1
            LOGGER.error(f"Scan: message {message.id} failed: {e}")
            raise
        counters["processed"] += 1


async def _scan_channel(chat_id: int) -> None:
    chat = await _patiently(lambda: tg.bot.get_chat(chat_id))
    job.update(current=str(chat_id), current_name=chat.title or str(chat_id))
    last = await _probe(chat_id)
    job["target_id"] = last
    current = job["cursors"].get(str(chat_id), 1)
    empty = 0
    while current < MAX_ID and (current <= last if last else empty < MAX_EMPTY_BATCHES):
        upper = min(current + BATCH_SIZE, last + 1 if last else MAX_ID)
        ids = list(range(current, upper))
        messages = await _patiently(lambda: tg.bot.get_messages(chat_id, ids))
        found = [m for m in messages if m and not m.empty]
        gate = asyncio.Semaphore(CONCURRENCY)
        #----- A failed save stops here, so the cursor never skips a file
        await asyncio.gather(*(_handle(chat_id, m, gate) for m in found))
        empty = 0 if found else empty + 1
        current = upper
        job["cursors"][str(chat_id)] = current
        job["current_id"] = current - 1
        await store.save_scan_job(job)
        await asyncio.sleep(BATCH_DELAY)


async def _run() -> None:
    try:
        while job["pending"]:
            await _scan_channel(int(job["pending"][0]))
            job["pending"].pop(0)
            await store.save_scan_job(job)
        job["status"] = "completed"
    except Exception as e:
        LOGGER.error(f"Scan stopped: {e}")
        job.update(status="error", error=str(e)[:300])
    job["finished"] = time.time()
    await store.save_scan_job(job)
