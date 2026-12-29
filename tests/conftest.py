import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.update(API_ID="1", API_HASH="x", BOT_TOKEN="1:x", SECRET_KEY="test-secret-key-0123456789",
                  ADMIN_PASSWORD="correct-horse", BASE_URL="",
                  DATABASE="mongodb://h/track,mongodb://h/s1,mongodb://h/s2")

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from app.core.database import db
from app.core.settings import settings
from app.telegram import streamer
from app.telegram.clients import tg
from app.web import auth
from app.web.main import create_app

run = asyncio.new_event_loop().run_until_complete
CHAT = -100123


class FakeTelegram:
    def __init__(self):
        self.files = {}

    def add(self, msg_id, name, data):
        self.files[msg_id] = (name, data)

    def message(self, msg_id):
        if msg_id not in self.files:
            return types.SimpleNamespace(id=msg_id, empty=True, audio=None, document=None)
        name, data = self.files[msg_id]
        doc = types.SimpleNamespace(file_name=name, mime_type="audio/x", file_size=len(data))
        return types.SimpleNamespace(id=msg_id, empty=False, audio=None, document=doc,
                                     chat=types.SimpleNamespace(id=CHAT))

    async def get_messages(self, chat_id, ids):
        return [self.message(i) for i in ids] if isinstance(ids, list) else self.message(ids)

    async def stream_media(self, message, limit=0, offset=0):
        data = self.files[message.id][1]
        chunks = [data[i:i + streamer.CHUNK] for i in range(0, len(data), streamer.CHUNK)]
        for chunk in chunks[offset:offset + limit if limit else None]:
            yield chunk


@pytest.fixture
def env(monkeypatch):
    mongo = AsyncMongoMockClient()
    monkeypatch.setattr(db, "_client", lambda uri: {"qelvion": mongo[uri.rsplit("/", 1)[1]]})
    db.storages, db.active = {}, ""
    settings.password_hash = settings.base_url = ""
    auth._failures.clear()
    streamer._messages.clear()
    tg.bot, tg.helpers, tg.userbot, tg.load = FakeTelegram(), [], None, {}

    async def setup():
        #----- mongomock has no ping command
        import mongomock_motor

        async def command(self, *a, **k):
            if a and a[0] == "dbStats":
                return {"dataSize": 0}
            return {"ok": 1}

        monkeypatch.setattr(mongomock_motor.AsyncMongoMockDatabase, "command", command, raising=False)
        await db.connect()
        await settings.load()

    run(setup())
    return types.SimpleNamespace(tg=tg.bot, client=TestClient(create_app()), mongo=mongo)


@pytest.fixture
def signed_in(env):
    reply = env.client.post("/login", data={"username": "admin", "password": "correct-horse"}, follow_redirects=False)
    assert reply.status_code == 303
    return env
