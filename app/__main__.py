import asyncio
import sys

import uvicorn

from app import config
from app.logger import LOGGER

RESTART = 42


async def main() -> int:
    problems = config.problems()
    if problems:
        for problem in problems:
            LOGGER.error(problem)
        return 1

    from app.core.database import db
    from app.core.settings import settings
    from app.music import init_music
    from app.telegram import clients
    from app.web import admin
    from app.web.main import create_app

    await db.connect()
    await settings.load()
    await clients.start_bot()
    await init_music()

    #----- Access logs are off: request URLs carry keys and passwords
    server = uvicorn.Server(uvicorn.Config(create_app(), host="0.0.0.0", port=config.PORT, access_log=False,
                                           log_config=None, timeout_graceful_shutdown=10))
    restart = False

    def request_restart():
        nonlocal restart
        restart, server.should_exit = True, True

    admin.control["restart"] = request_restart
    LOGGER.info(f"Qelvion is listening on port {config.PORT}")
    try:
        await server.serve()
    finally:
        await clients.stop_all()
    return RESTART if restart else 0


if __name__ == "__main__":
    #----- Pyrogram binds to the current loop, so run on the default one
    sys.exit(asyncio.get_event_loop().run_until_complete(main()))
