"""Main bot, optional helper bots (streaming) and optional Userbot (history scan)."""
from pyrogram import Client

from app import config
from app.core import crypto
from app.core.database import db
from app.logger import LOGGER


class Telegram:
    bot: Client = None
    userbot: Client = None
    helpers: list = []
    load: dict = {}


tg = Telegram()


def make(name: str, **kwargs) -> Client:
    return Client(name, api_id=config.API_ID, api_hash=config.API_HASH, in_memory=True,
                  max_concurrent_transmissions=8, **kwargs)


async def _secrets() -> dict:
    return await db.tracking["settings"].find_one({"_id": "telegram"}) or {}


async def _save(**values) -> None:
    await db.tracking["settings"].update_one({"_id": "telegram"}, {"$set": values}, upsert=True)


async def start_bot() -> None:
    tg.bot = make("bot", bot_token=config.BOT_TOKEN)
    await tg.bot.start()
    await start_helpers()
    await start_userbot()


async def start_helpers() -> None:
    for old in tg.helpers:
        await old.stop()
    tg.helpers = []
    for number, stored in enumerate((await _secrets()).get("helpers", [])):
        try:
            client = make(f"helper{number}", bot_token=crypto.decrypt(stored), no_updates=True)
            await client.start()
            tg.helpers.append(client)
        except Exception as e:
            LOGGER.error(f"Helper bot {number + 1} failed: {e}")


async def set_helpers(tokens: list) -> None:
    await _save(helpers=[crypto.encrypt(t.strip()) for t in tokens if t.strip()])
    await start_helpers()


async def start_userbot() -> None:
    session = crypto.decrypt((await _secrets()).get("userbot", ""))
    if not session:
        return
    try:
        client = make("userbot", session_string=session, no_updates=True)
        await client.start()
        tg.userbot = client
    except Exception as e:
        LOGGER.error(f"Userbot failed to start: {e}")


async def save_userbot(session: str) -> None:
    await stop_userbot()
    await _save(userbot=crypto.encrypt(session))
    await start_userbot()
    if not tg.userbot:
        raise RuntimeError("That session could not be started")


async def stop_userbot(forget: bool = False) -> None:
    if tg.userbot:
        await tg.userbot.stop()
        tg.userbot = None
    if forget:
        await _save(userbot="")


async def stop_all() -> None:
    for client in (tg.userbot, *tg.helpers, tg.bot):
        if client:
            try:
                await client.stop()
            except Exception:
                pass
