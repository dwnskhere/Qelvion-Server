"""Provider pacing and cooldowns shared by every process that uses the same tracking database."""
import asyncio
import time

from app.core.database import db


def _col():
    return db.tracking["music_provider_state"]


async def state(provider: str) -> dict:
    return await _col().find_one({"_id": provider}) or {}


async def reserve(provider: str, interval: float) -> None:
    """Wait until this caller owns the next request slot."""
    await _col().update_one({"_id": provider}, {"$setOnInsert": {"next_at": 0.0, "cooldown_until": 0.0}}, upsert=True)
    while True:
        seen = (await state(provider)).get("next_at", 0.0)
        now = time.time()
        if seen > now:
            await asyncio.sleep(seen - now)
            continue
        taken = await _col().update_one({"_id": provider, "next_at": seen}, {"$set": {"next_at": now + interval}})
        if taken.modified_count or interval <= 0:
            return


async def cooldown(provider: str, until: float) -> None:
    await _col().update_one({"_id": provider}, {"$set": {"cooldown_until": until}}, upsert=True)
