import json
import time
import uuid

import httpx
import pytest
from conftest import run

from app.core.database import db
from app.music import canon, providers, rates, resolver, store
from test_library import add, rebuild, shelves

GROUP, RELEASE, ARTIST = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
CREDIT = [{"name": "Mithoon", "artist": {"id": ARTIST, "name": "Mithoon"}}]
SONGS = ["Tum Hi Ho", "Sunn Raha Hai", "Chahun Main Ya Naa"]


def group(**extra):
    return {"id": GROUP, "title": "Aashiqui 2", "primary-type": "Album", "secondary-types": ["Soundtrack"],
            "first-release-date": "2013-04-03", "artist-credit": CREDIT, **extra}


def release():
    tracks = [{"position": i + 1, "title": t, "length": 200000,
               "recording": {"id": str(uuid.UUID(int=10 + i))}} for i, t in enumerate(SONGS)]
    return {"id": RELEASE, "date": "2013-04-03", "status": "Official", "release-group": group(),
            "artist-credit": CREDIT, "media": [{"position": 1, "track-count": 3, "tracks": tracks}]}


class Server:
    def __init__(self, monkeypatch, groups=None, status=200):
        self.calls, self.status, self.groups = [], status, groups or [group()]
        monkeypatch.setattr(providers, "INTERVAL", 0)
        mb = providers.musicbrainz
        monkeypatch.setattr(mb, "transport", httpx.MockTransport(self.reply))
        mb.open_until, mb.failures = 0, 0

    def reply(self, request):
        url = str(request.url)
        self.calls.append(url)
        assert request.headers["user-agent"].startswith("Qelvion/")
        if "coverartarchive" in url:
            return httpx.Response(200, content=b"\xff\xd8\xffCOVER")
        if self.status != 200:
            return httpx.Response(self.status, headers={"retry-after": "30"})
        if request.url.path.endswith("/release-group"):
            data = {"release-groups": self.groups}
        elif request.url.path.endswith("/release"):
            data = {"releases": [{"id": RELEASE, "status": "Official", "media": [{"track-count": 3}]}]}
        else:
            data = release()
        return httpx.Response(200, content=json.dumps(data))


def album(artist="Mithoon", songs=SONGS[:2], **extra):
    return [add(i + 1, title, artist, "Aashiqui 2", album_artist=artist, **extra) for i, title in enumerate(songs)]


def work():
    rebuild()
    while run(resolver.run_one("me@example.com")):
        pass
    rebuild()


def only():
    return list(run(store.resolutions()).values())[0]


def test_confident_match_fills_the_library(signed_in, monkeypatch):
    server = Server(monkeypatch)
    ids = album()
    before = [run(store.get_track(i)) for i in ids]
    work()
    assert only()["status"] == "resolved" and (only()["type"], only()["secondary"]) == ("album", ["soundtrack"])
    release_card = shelves(signed_in.client, "Mithoon")["album"][0]
    assert release_card["date"] == "2013-04-03" and release_card["cover"] == "rg-" + GROUP
    page = signed_in.client.get(f"/api/releases/{release_card['id']}").json()
    assert [(t["title"], t["available"]) for t in page["rows"]] == [(SONGS[0], True), (SONGS[1], True), (SONGS[2], False)]
    #----- Tracks are never rewritten, and nothing is asked twice
    assert [run(store.get_track(i)) for i in ids] == before
    calls = len(server.calls)
    work()
    assert len(server.calls) == calls


def test_ambiguity_goes_to_review_and_your_choice_stays(signed_in, monkeypatch):
    twin = group(id=str(uuid.UUID(int=9)))
    Server(monkeypatch, groups=[group(), twin])
    album()
    work()
    assert only()["status"] == "needs_review"
    c = signed_in.client
    c.put("/api/metadata", json={"contact": "me@example.com"})
    item = c.get("/api/metadata").json()["review"][0]
    assert len(item["candidates"]) == 2
    assert c.post("/api/metadata/accept", json={"key": item["key"], "group_id": GROUP}).status_code == 200
    c.post("/api/metadata/retry-all", json={})
    assert only()["manual"] and only()["status"] == "resolved"


def test_wrong_artist_is_not_accepted(signed_in, monkeypatch):
    Server(monkeypatch)
    album(artist="Somebody Else")
    work()
    assert only()["status"] != "resolved"


def test_outage_changes_nothing(signed_in, monkeypatch):
    server = Server(monkeypatch, status=503)
    album()
    rebuild()
    run(resolver.run_one("me@example.com"))
    assert run(store.resolutions()) == {} and len(run(store.ready_tracks())) == 2
    #----- The job is kept for later, and the pause is recorded for every process
    job = run(db.tracking["music_jobs"].find_one({"kind": "match"}))
    assert job["status"] == "queued" and job["run_after"] > time.time() + 20
    assert run(rates.state("musicbrainz"))["cooldown_until"] > time.time()
    with pytest.raises(providers.Unavailable):
        run(providers.musicbrainz.get("release/x", "me@example.com"))
    assert len(server.calls) == 1


def test_own_edits_beat_the_match(signed_in, monkeypatch):
    Server(monkeypatch)
    ids = album()
    for i in ids:
        run(store.edit_track(i, {"album": "My title", "release_type": "album"}))
    run(store.save_resolution({"key": list(canon.clusters(run(store.ready_tracks())))[0], "status": "resolved",
                               "group_id": GROUP, "title": "Theirs", "type": "single", "date": "",
                               "artists": [{"id": ARTIST, "name": "Mithoon"}], "tracklist": [], "matches": {}}))
    assert shelves(signed_in.client, "Mithoon")["album"][0]["title"] == "My title"


def test_versions_are_different_recordings():
    listing = [{"title": "Song (Live)", "disc": 1, "no": 1, "duration": 200}]
    assert resolver.match_tracks([{"id": "a", "title": "Song", "duration": 200}], listing) == {}


def test_settings_need_a_safe_contact(signed_in):
    c = signed_in.client
    assert c.put("/api/metadata", json={"enabled": True}).status_code == 400
    assert c.put("/api/metadata", json={"contact": "bad\r\nX: y@z"}).status_code == 400
    assert c.put("/api/metadata", json={"contact": "me@example.com", "enabled": True}).status_code == 200
