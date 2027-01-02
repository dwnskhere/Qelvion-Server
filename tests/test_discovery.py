import inspect

import pytest
from conftest import run

from app.core.database import db
from app.music import discovery, providers, resolver, store, ytmusic
from test_library import add, artists, rebuild, shelves
from test_resolver import Server

SONGS = {"MPalbum": ("Aashiqui 2", "Album", ["Tum Hi Ho", "Sunn Raha Hai"]),
         "MPsingle": ("Kesariya", "Single", ["Kesariya"]),
         "MPep": ("Night", "EP", ["Night One", "Night Two"])}


class Client:
    def __init__(self, names=("Arijit Singh",), fail=False):
        self.calls, self.names, self.fail = [], names, fail

    def search(self, query, filter, limit):
        self.calls.append("search")
        if self.fail:
            raise KeyError("layout changed")
        return [{"artist": n, "browseId": f"UC{i}", "thumbnails": [{"url": "https://img.example/a.jpg"}]}
                for i, n in enumerate(self.names)]

    def get_artist(self, artist_id):
        self.calls.append("artist")
        rows = [{"browseId": k, "title": v[0], "year": "2020"} for k, v in SONGS.items()]
        return {"name": "Arijit Singh", "thumbnails": [{"url": "https://img.example/p.jpg"}],
                "albums": {"results": rows[:1]}, "singles": {"results": rows[1:]}}

    def get_album(self, release_id):
        self.calls.append("album")
        title, kind, songs = SONGS[release_id]
        return {"title": title, "type": kind, "year": "2020", "artists": [{"name": "Arijit Singh"}],
                "tracks": [{"title": s, "trackNumber": i + 1, "duration_seconds": 200,
                            "artists": [{"name": "Arijit Singh"}]} for i, s in enumerate(songs)]}


@pytest.fixture
def yt(signed_in, monkeypatch):
    y = ytmusic.youtube
    monkeypatch.setattr(ytmusic, "INTERVAL", 0)

    def use(**kwargs):
        client = Client(**kwargs)
        monkeypatch.setattr(y, "factory", lambda: client)
        y._client, y.open_until, y.failures = None, 0, 0
        return client

    return use


def work():
    rebuild()
    while run(discovery.run_one()):
        pass
    rebuild()


def test_one_artist_lookup_matches_everything(signed_in, yt):
    client = yt()
    #----- No album tags at all
    for i, title in enumerate(["Tum Hi Ho", "Sunn Raha Hai", "Kesariya", "Night One"]):
        add(i + 1, title, "Arijit Singh")
    work()
    assert client.calls.count("search") == 1 and client.calls.count("artist") == 1
    found = shelves(signed_in.client, "Arijit Singh")
    assert [len(found[k]) for k in ("album", "single", "ep")] == [1, 1, 1]
    assert found["album"][0]["tracks"] == 2
    assert artists(signed_in.client)["Arijit Singh"]["image_url"] == "https://img.example/p.jpg"
    calls = len(client.calls)
    work()
    assert len(client.calls) == calls


def test_two_artists_with_one_name_wait_for_you(signed_in, yt):
    yt(names=("Arijit Singh", "Arijit Singh"))
    add(1, "Kesariya", "Arijit Singh")
    work()
    assert run(store.resolutions()) == {}
    c = signed_in.client
    choice = c.get("/api/metadata").json()["discovery"]["choose"][0]
    assert c.post("/api/metadata/artist", json={"key": choice["key"], "group_id": "UC1"}).status_code == 200
    work()
    assert list(run(store.resolutions()).values())[0]["source"] == "ytmusic"


def test_name_alone_is_not_enough(signed_in, yt):
    yt()
    add(1, "Something Unrelated", "Arijit Singh")
    work()
    assert run(store.resolutions()) == {} and run(store.artist_info())["arijit singh"]["status"] == "unmatched"


def test_musicbrainz_outage_does_not_stop_discovery(signed_in, yt, monkeypatch):
    yt()
    Server(monkeypatch, status=503)
    add(1, "Kesariya", "Arijit Singh", "Kesariya")
    rebuild()
    run(resolver.run_one("me@example.com"))
    assert providers.musicbrainz.status()["paused_for"] > 0
    work()
    doc = list(run(store.resolutions()).values())[0]
    assert doc["type"] == "single"
    #----- When MusicBrainz is back and knows nothing better, the match stays
    run(db.tracking["music_provider_state"].delete_many({}))
    run(db.tracking["music_jobs"].update_many({"kind": "match"}, {"$set": {"run_after": 0}}))
    Server(monkeypatch, groups=[{"id": "x", "title": "Zzz"}])
    run(resolver.run_one("me@example.com"))
    doc = list(run(store.resolutions()).values())[0]
    assert doc["source"] == "ytmusic" and doc["checked"]


def test_youtube_failure_changes_nothing(signed_in, yt):
    yt(fail=True)
    add(1, "Kesariya", "Arijit Singh")
    rebuild()
    run(discovery.run_one())
    assert run(store.resolutions()) == {} and ytmusic.youtube.status()["paused_for"] > 0
    assert run(store.artist_info()) == {}
    assert run(db.tracking["music_jobs"].find_one({"kind": "discover"}))["status"] == "queued"


def test_off_by_default_and_no_account(signed_in):
    assert signed_in.client.get("/api/metadata").json()["discovery"]["enabled"] is False
    source = inspect.getsource(ytmusic.YouTubeMusic._build)
    assert "YTMusic(requests_session=session)" in source and "auth=" not in source and "proxies" not in source
