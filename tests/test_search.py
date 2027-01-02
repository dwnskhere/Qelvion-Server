from conftest import CHAT, run

from app.music import canon, store
from app.music.providers import musicbrainz
from test_library import add, find


def seed():
    add(1, "Kun Faya Kun", "A. R. Rahman", "Rockstar", album_artist="A. R. Rahman", release_type="album", track_no=1)
    add(2, "Sadda Haq", "Mohit Chauhan", "Rockstar", album_artist="A. R. Rahman", release_type="album", track_no=2)


def test_a_song_is_found_in_every_mode(signed_in, monkeypatch):
    async def never(*a, **k):
        raise AssertionError("search must not call a provider")

    monkeypatch.setattr(musicbrainz, "get", never)
    seed()
    c = signed_in.client
    assert [i["title"] for i in find(c, "songs", "kun faya kun")["items"]] == ["Kun Faya Kun"]
    assert [i["title"] for i in find(c, "albums", "kun faya kun")["items"]] == ["Rockstar"]
    assert "A. R. Rahman" in [i["name"] for i in find(c, "artists", "kun faya kun")["items"]]
    assert find(c, "songs", "rahman")["total"] == 2 and find(c, "songs", "FAYA rockstar")["total"] == 1


def test_no_results_bad_mode_and_auth(signed_in):
    seed()
    c = signed_in.client
    body = find(c, "songs", "zz-no-such-song")
    assert (body["total"], body["items"], body["has_more"]) == (0, [], False)
    assert find(c, "songs", "!!!")["total"] == 0
    assert c.get("/api/library/search", params={"mode": "playlists"}).status_code == 422
    assert c.get("/api/library/search", params={"q": "x" * 121}).status_code == 422
    c.cookies.clear()
    assert c.get("/api/library/search").status_code == 401


def test_pagination(signed_in):
    for n in range(65):
        add(n + 1, f"Song {n:02d}", "Test Artist", f"Album {n:02d}", release_type="album")
    c = signed_in.client
    first, second = find(c, "songs", limit=50), find(c, "songs", limit=50, page=1)
    assert (len(first["items"]), len(second["items"]), first["has_more"], second["has_more"]) == (50, 15, True, False)
    assert not {i["recording_id"] for i in first["items"]} & {i["recording_id"] for i in second["items"]}


def test_exact_title_ranks_first(signed_in):
    add(1, "Rockstar Reprise", "A", "x")
    add(2, "Rockstar", "B", "y")
    add(3, "Other", "C", "Rockstar Nights")
    assert [i["title"] for i in find(signed_in.client, "songs", "rockstar")["items"]] == \
        ["Rockstar", "Rockstar Reprise", "Other"]


def test_copies_are_one_song_with_versions(signed_in):
    add(1, "Same", "A", "LP", format="mp3", track_no=1)
    add(2, "Same", "A", "LP", format="flac", bit_depth=24, sample_rate=96000, track_no=1)
    add(3, "Same", "Someone Else", "Another LP")
    c = signed_in.client
    songs = find(c, "songs", "same")["items"]
    assert len(songs) == 2
    both = next(s for s in songs if s["asset_count"] == 2)
    assert both["format"] == "FLAC" and both["codec"] is None
    versions = c.get(f"/api/library/recordings/{both['recording_id']}").json()["versions"]
    assert [v["format"] for v in versions] == ["flac", "mp3"]


def test_hidden_and_deleted_files_leave_the_library(signed_in):
    seed()
    c = signed_in.client
    first = store.track_id(CHAT, 1)
    assert c.put(f"/api/tracks/{first}/hidden", json={"hidden": True}).status_code == 200
    assert c.get("/api/library/search", params={"mode": "songs"}).json()["total"] == 1
    run(store.delete_messages(CHAT, [2]))
    run(canon.rebuild())
    assert c.get("/api/library/search", params={"mode": "songs"}).json()["total"] == 0
    assert c.get("/api/library/search", params={"mode": "artists"}).json()["total"] == 0


def test_a_slow_first_build_does_not_hang_the_request(signed_in, monkeypatch):
    import asyncio

    seed()

    async def slow():
        await asyncio.sleep(1)

    monkeypatch.setattr(canon, "_rebuild", slow)
    monkeypatch.setattr(canon, "PATIENCE", 0.05)
    monkeypatch.setattr(canon, "_task", None)
    reply = signed_in.client.get("/api/library/search")
    assert reply.status_code == 503 and "prepared" in reply.json()["detail"]
