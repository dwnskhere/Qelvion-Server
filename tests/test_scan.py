import asyncio
import types

from conftest import CHAT, flood, run

from app.music import indexer, scanner, store
from app.telegram import media

from test_app import DATA


def files(env, ids):
    for i in ids:
        env.tg.add(i, f"Artist - Song {i}.flac", DATA[:2000])


def scan(mode="scan"):
    async def go():
        await scanner.start([CHAT], mode)
        await scanner._task

    run(go())
    return run(scanner.status())


def fresh(monkeypatch):
    scanner.job.clear()
    scanner._task = None
    monkeypatch.setattr(scanner, "BATCH_DELAY", 0)


def test_bot_scans_without_a_user_session(signed_in, monkeypatch):
    fresh(monkeypatch)
    files(signed_in, [1, 2, 450])
    result = scan()
    assert signed_in.tg is not None and result["status"] == "completed"
    assert result["counters"]["indexed"] == 3 and result["current_name"] == "Hindi FLAC"
    assert run(store.count()) == 3
    assert scan()["counters"]["processed"] == 0
    assert scan("rescan")["counters"]["indexed"] == 3 and run(store.count()) == 3


def test_flood_wait_never_loses_a_track(signed_in, monkeypatch):
    fresh(monkeypatch)
    files(signed_in, [1])
    flood["seconds"] = 2461
    assert scan()["counters"]["errors"] == 0
    track = run(store.get_track(store.track_id(CHAT, 1)))
    assert track["tags_pending"] and track["tag_attempts"] == 0
    flood["seconds"] = 0
    run(indexer.retry_pending())
    assert not run(store.get_track(track["id"]))["tags_pending"]


def test_channel_names_and_scan_api(signed_in, monkeypatch):
    fresh(monkeypatch)
    run(store.set_config(channels=[CHAT]))
    c = signed_in.client
    assert c.get("/api/state").json()["channels"] == [{"id": str(CHAT), "name": "Hindi FLAC", "tracks": 0}]
    assert c.post("/api/scan", json={"channels": ["-100999"]}).status_code == 400
    assert c.get("/api/scan").json()["status"] == "idle"
    page = c.get("/").text
    assert 'id="rail"' in page and 'id="dock"' in page and "Channel Scanner" in page


def test_one_authorisation_per_data_centre(monkeypatch):
    exports = []

    class Session:
        def __init__(self, *a, **k):
            pass

        async def start(self):
            pass

        async def stop(self):
            pass

        async def invoke(self, query, **kwargs):
            return True

    class Auth:
        def __init__(self, *a):
            pass

        async def create(self):
            return b"key"

    class Storage:
        async def test_mode(self):
            return False

        async def dc_id(self):
            return 5

    async def invoke(query):
        exports.append(1)
        return types.SimpleNamespace(id=1, bytes=b"x")

    monkeypatch.setattr(media, "Session", Session)
    monkeypatch.setattr(media, "Auth", Auth)
    client = types.SimpleNamespace(media_sessions={}, storage=Storage(), invoke=invoke)

    async def many():
        return await asyncio.gather(*(media.session(client, 4) for _ in range(50)))

    assert len(set(map(id, run(many())))) == 1 and len(exports) == 1
