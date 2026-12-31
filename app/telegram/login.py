"""Sign the Userbot in from the web panel: phone, code, then password if the account has one."""
import time

from pyrogram.errors import SessionPasswordNeeded

from app.telegram import clients

_pending: dict = {}


async def _drop() -> None:
    client = _pending.pop("client", None)
    _pending.clear()
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass


async def send_code(phone: str) -> None:
    await _drop()
    client = clients.make("login", no_updates=True)
    await client.connect()
    sent = await client.send_code(phone)
    _pending.update(client=client, phone=phone, hash=sent.phone_code_hash, at=time.time())


async def _finish() -> None:
    session = await _pending["client"].export_session_string()
    await _drop()
    await clients.save_userbot(session)


def _check() -> None:
    if not _pending or time.time() - _pending["at"] > 600:
        raise ValueError("Start again with your phone number")


async def sign_in(code: str) -> bool:
    """False means the account needs its two-step password."""
    _check()
    try:
        await _pending["client"].sign_in(_pending["phone"], _pending["hash"], code.replace(" ", ""))
    except SessionPasswordNeeded:
        return False
    await _finish()
    return True


async def password(value: str) -> None:
    _check()
    await _pending["client"].check_password(value)
    await _finish()
