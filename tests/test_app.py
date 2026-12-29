import hashlib
import os
import shutil
import subprocess
from pathlib import Path

from conftest import CHAT, run

from app.core.database import db
from app.logger import redact
from app.music import indexer, store

DATA = os.urandom(2 * 1024 * 1024 + 5000)


def add(env, msg_id=1, name="Arijit Singh - Tum Hi Ho.mp3", size=None):
    data = DATA[:size] if size else DATA
    env.tg.add(msg_id, name, data)
    message = env.tg.message(msg_id)
    message.document.title = None
    track = {"id": store.track_id(CHAT, msg_id), "chat_id": CHAT, "msg_id": msg_id, "title": f"Song {msg_id}",
             "artist": "Artist", "album": "Album", "duration": 200, "format": "mp3", "size": len(data), "status": "ready"}
    run(store.upsert_track(track))
    return track["id"]


def test_admin_only(env):
    c = env.client
    assert c.get("/", follow_redirects=False).status_code == 303
    for method, path in [("get", "/api/state"), ("post", "/api/key"), ("post", "/api/restart"),
                         ("get", "/api/backup"), ("post", "/api/telegram/session")]:
        assert getattr(c, method)(path).status_code == 401
    assert c.post("/login", data={"username": "admin", "password": "no"}).status_code == 401
    for _ in range(20):
        c.post("/login", data={"username": "admin", "password": "no"})
    assert c.post("/login", data={"username": "admin", "password": "correct-horse"}).status_code == 429


def test_password_change_ends_other_sessions(signed_in):
    from fastapi.testclient import TestClient

    other = TestClient(signed_in.client.app)
    other.post("/login", data={"username": "admin", "password": "correct-horse"})
    body = {"current_password": "correct-horse", "new_password": "another-password"}
    assert signed_in.client.put("/api/system", json=body).status_code == 200
    assert signed_in.client.get("/api/state").status_code == 200
    assert other.get("/api/state").status_code == 401


def test_secrets_are_encrypted_and_redacted(signed_in):
    state = signed_in.client.post("/api/password").json()
    raw = run(db.tracking["music_config"].find_one({"_id": "config"}))
    assert state["app_password"] and state["app_password"] not in str(raw)
    line = redact("/a/" + "k" * 43 + "/search?t=abc&sig=def mongodb://u:pw@host")
    assert "kkkk" not in line and "abc" not in line and "def" not in line and "pw" not in line


def test_streaming_is_byte_exact(signed_in):
    c = signed_in.client
    tid = add(signed_in)
    key = c.post("/api/key").json()["manifest_url"].split("/a/")[1].split("/")[0]
    url = c.get(f"/a/{key}/stream/{tid}").json()["url"]
    assert c.get(url).content == DATA
    mib = 1024 * 1024
    for start, end in [(0, 0), (10, 99), (mib - 3, mib + 3), (2 * mib, len(DATA) - 1), (5, 2 * mib + 5)]:
        reply = c.get(url, headers={"Range": f"bytes={start}-{end}"})
        assert reply.status_code == 206 and reply.content == DATA[start:end + 1]
    assert c.get(url, headers={"Range": "bytes=-100"}).content == DATA[-100:]
    assert c.get(url, headers={"Range": f"bytes={len(DATA)}-"}).status_code == 416
    assert c.head(url).headers["content-length"] == str(len(DATA))
    assert c.get(url + "0").status_code == 403


def test_subsonic(signed_in):
    c = signed_in.client
    tid = add(signed_in, size=1000)
    password = c.post("/api/password").json()["app_password"]
    auth = {"u": "admin", "s": "x", "t": hashlib.md5((password + "x").encode()).hexdigest(), "f": "json"}

    def call(name, **extra):
        return c.get(f"/rest/{name}", params={**auth, **extra})

    assert call("ping.view").json()["subsonic-response"]["status"] == "ok"
    artist = call("getArtists").json()["subsonic-response"]["artists"]["index"][0]["artist"][0]
    album = call("getArtist", id=artist["id"]).json()["subsonic-response"]["artist"]["album"][0]
    assert call("getAlbum", id=album["id"]).json()["subsonic-response"]["album"]["song"][0]["id"] == tid
    assert call("stream", id=tid).content == DATA[:1000]
    call("star", id=tid)
    call("scrobble", id=tid)
    song = call("getSong", id=tid).json()["subsonic-response"]["song"]
    assert song["starred"] and song["playCount"] == 1


def test_full_storage_rolls_over_and_drains(signed_in, monkeypatch):
    first, second = list(db.storages)
    full = set()

    async def size(sid):
        return 9999.0 if sid in full else 0.0

    monkeypatch.setattr(db, "size_mb", size)
    one = add(signed_in, 1, size=10)
    full.add(first)
    two = add(signed_in, 2, size=10)
    count = lambda sid: run(db.storages[sid]["db"]["music_tracks"].count_documents({}))
    assert db.active == second and count(first) == 1 and count(second) == 1
    assert len(run(store.ready_tracks())) == 2
    full.clear()
    assert signed_in.client.post(f"/api/storage/{first}/drain").status_code == 200
    assert count(first) == 0 and count(second) == 2 and run(store.get_track(one)) and run(store.get_track(two))
    full.update({first, second})
    try:
        add(signed_in, 3, size=10)
        raise AssertionError("expected StorageFull")
    except RuntimeError as e:
        assert "full" in str(e)


def test_add_storage_from_panel(signed_in):
    assert signed_in.client.post("/api/storage", json={"uri": "mongodb://h/s3"}).status_code == 200
    assert len(db.storages) == 3
    assert signed_in.client.post("/api/storage", json={"uri": "mongodb://h/s3"}).status_code == 400
    assert signed_in.client.post("/api/storage", json={"uri": "mongodb://h/track"}).status_code == 400
    sid = list(db.storages)[-1]
    assert signed_in.client.post(f"/api/storage/{sid}/remove").status_code == 200


def test_offline_storage_blocks_possible_duplicates(signed_in, monkeypatch):
    add(signed_in, 1, size=10)
    broken = list(db.storages.values())[1]
    broken["db"], broken["online"] = None, False
    assert len(run(store.ready_tracks())) == 1
    try:
        add(signed_in, 2, size=10)
        raise AssertionError("expected StorageOffline")
    except RuntimeError:
        pass


def test_edits_survive_loss_of_storage(signed_in):
    tid = add(signed_in, size=10)
    run(store.edit_track(tid, {"title": "My title"}))
    run(store.add_play(tid))
    for entry in db.storages.values():
        run(entry["db"]["music_tracks"].delete_many({}))
    add(signed_in, size=10)
    track = run(store.get_track(tid))
    assert track["title"] == "My title" and track["plays"] == 1


def test_backup_restore_and_tools(signed_in):
    c = signed_in.client
    add(signed_in, 1, size=10)
    add(signed_in, 2, size=10)
    run(store.set_config(channels=[CHAT]))
    backup = c.get("/api/backup").content
    run(store.set_config(channels=[]))
    assert c.post("/api/restore", content=backup).status_code == 200
    assert run(store.get_config())["channels"] == [CHAT]
    assert c.post("/api/restore", content=b"{}").status_code == 400
    del signed_in.tg.files[2]
    assert c.post("/api/tools/missing").json()["message"] == "Removed 1 missing files"
    assert run(store.count()) == 1
    assert c.post("/api/tools/duplicates").status_code == 200
    assert c.get("/api/logs").status_code == 200
    assert c.get("/api/system").status_code == 200
    assert "Qelvion" in c.get("/").text


def test_updater_installs_good_and_refuses_broken(tmp_path):
    root = Path(__file__).resolve().parent.parent
    origin, server = tmp_path / "origin", tmp_path / "server"
    ignore = shutil.ignore_patterns(".venv", "__pycache__", ".git", "config.env")
    shutil.copytree(root, origin, ignore=ignore)
    shutil.copytree(root, server, ignore=ignore)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=origin, check=True,
                       capture_output=True)

    def update():
        import sys

        subprocess.run([sys.executable, "update.py"], cwd=server, check=True,
                       env={**os.environ, "UPSTREAM_REPO": origin.as_uri(), "UPSTREAM_BRANCH": "master"})
        return (server / "app" / "version.py").read_text()

    (origin / "app" / "version.py").write_text('VERSION = "9.9.9"\n')
    git("init", "-q", "-b", "master")
    git("add", "-A")
    git("commit", "-qm", "one")
    assert "9.9.9" in update()
    (origin / "app" / "version.py").write_text("VERSION = (\n")
    git("commit", "-qam", "broken")
    assert "9.9.9" in update()
