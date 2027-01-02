"""Durable work queue in the tracking database: one job per (kind, key), claimed with a lease."""
import asyncio
import os
import random
import secrets
import time

from pymongo import ReturnDocument

from app.core.database import db
from app.logger import LOGGER

LEASE = 180
MAX_ATTEMPTS = 8
WORKER = f"{os.getpid()}-{secrets.token_hex(3)}"


def _col():
    return db.tracking["music_jobs"]


async def ensure_indexes() -> None:
    await _col().create_index([("kind", 1), ("status", 1), ("priority", -1), ("run_after", 1)])
    await _col().create_index([("kind", 1), ("status", 1), ("locked_until", 1)])


async def enqueue(kind: str, key: str, delay: float = 0, priority: int = 50, again: bool = True) -> None:
    """again=False leaves an existing job as it is (no new generation, no reset of its retry time)."""
    now = time.time()
    fields = {"kind": kind, "key": key, "status": "queued", "run_after": now + delay, "priority": priority,
              "attempts": 0}
    if again:
        update = {"$set": fields, "$inc": {"gen": 1}}
    else:
        update = {"$setOnInsert": {**fields, "gen": 1}}
    await _col().update_one({"_id": f"{kind}:{key}"}, update, upsert=True)


async def claim(kind: str):
    now = time.time()
    take = {"$set": {"status": "running", "locked_by": WORKER, "locked_until": now + LEASE}, "$inc": {"attempts": 1}}
    for query in ({"kind": kind, "status": "queued", "run_after": {"$lte": now}},
                  #----- A job whose worker died is picked up again when its lease runs out
                  {"kind": kind, "status": "running", "locked_until": {"$lte": now}}):
        job = await _col().find_one_and_update(query, take, sort=[("priority", -1), ("run_after", 1)],
                                               return_document=ReturnDocument.AFTER)
        if job:
            return job
    return None


async def heartbeat(job: dict) -> None:
    await _col().update_one({"_id": job["_id"], "locked_by": WORKER}, {"$set": {"locked_until": time.time() + LEASE}})


async def complete(job: dict) -> None:
    #----- If it was queued again meanwhile, the new generation stays
    await _col().delete_one({"_id": job["_id"], "gen": job["gen"], "locked_by": WORKER})


async def retry(job: dict, error: str, delay: float = None) -> None:
    """With a delay the provider is to blame and the job waits; without one it counts towards failing."""
    mine = {"_id": job["_id"], "gen": job["gen"], "locked_by": WORKER}
    if delay is None:
        delay = min(30 * 2 ** job["attempts"], 3600) + random.random() * 10
        status = "failed" if job["attempts"] >= MAX_ATTEMPTS else "queued"
        await _col().update_one(mine, {"$set": {"status": status, "run_after": time.time() + delay,
                                                "error": error[:300]}})
    else:
        await _col().update_one(mine, {"$set": {"status": "queued", "run_after": time.time() + delay,
                                                "attempts": 0, "error": error[:300]}})


async def run_one(kind: str, handler) -> bool:
    job = await claim(kind)
    if not job:
        return False
    try:
        again = await handler(job["key"], lambda: heartbeat(job))
        if again:
            await enqueue(kind, job["key"], priority=job["priority"])
        else:
            await complete(job)
    except Exception as e:
        wait = getattr(e, "wait", None)
        LOGGER.warning(f"Job {job['_id'][:80]}: {e}")
        await retry(job, f"{type(e).__name__}: {e}", wait)
    return True


async def worker(kind: str, handler, enabled=None) -> None:
    while True:
        busy = False
        try:
            if not enabled or await enabled():
                busy = await run_one(kind, handler)
        except Exception as e:
            LOGGER.warning(f"{kind} worker: {e}")
        await asyncio.sleep(0 if busy else 2)


async def summary() -> dict:
    out = {}
    for kind in ("asset", "backfill", "match", "discover"):
        out[kind] = {s: await _col().count_documents({"kind": kind, "status": s})
                     for s in ("queued", "running", "failed")}
    return out


async def retry_failed() -> None:
    await _col().update_many({"status": "failed"}, {"$set": {"status": "queued", "attempts": 0, "run_after": 0}})
