import subprocess

import mutagen
from conftest import CHAT, run

from app.music import canon, jobs, parser, store


def add(msg_id, title, artist, album="", **extra):
    track = {"id": store.track_id(CHAT, msg_id), "chat_id": CHAT, "msg_id": msg_id, "title": title, "artist": artist,
             "album": album, "album_artist": "", "duration": 200, "format": "flac", "size": 10, **extra}
    run(store.upsert_track(track))
    return track["id"]


def rebuild():
    async def drain():
        while await jobs.run_one("asset", canon.project):
            pass

    run(drain())


def find(client, mode="artists", q="", **extra):
    rebuild()
    return client.get("/api/library/search", params={"mode": mode, "q": q, **extra}).json()


def artists(client, q=""):
    return {a["name"]: a for a in find(client, q=q, limit=100)["items"]}


def shelves(client, artist):
    rebuild()
    page = client.get(f"/api/artists/{artists(client)[artist]['id']}").json()
    return {s["type"]: s["items"] for s in page["shelves"]}


def test_release_types_from_tags():
    assert parser.release_type(["album", "soundtrack"]) == "soundtrack"
    assert parser.release_type(["Album; Compilation"]) == "album"
    assert parser.release_type(["compilation"]) == "other"
    assert parser.release_type(["EP"]) == "ep" and parser.release_type(["album", "live"]) == "album"
    assert parser.release_type([]) is None


def test_tags_from_real_files(tmp_path):
    for ext in ("flac", "mp3", "m4a", "ogg"):
        path = tmp_path / f"a.{ext}"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=1", str(path)], check=True)
        f = mutagen.File(path, easy=True)
        f["title"], f["artist"], f["album"], f["date"] = "T", "A", "B", "2013-04-02"
        kind = "musicbrainz_albumtype" if ext in ("mp3", "m4a") else "releasetype"
        f[kind] = ["ep"]
        f["musicbrainz_artistid"] = ["id-1"]
        f.save()
        tags = parser.read_tags(path.read_bytes())
        assert (tags["release_type"], tags["date"], tags["year"]) == ("ep", "2013-04-02", "2013"), (ext, tags)
        assert tags["mb_artist_ids"] == ["id-1"], ext
    f = mutagen.File(tmp_path / "a.flac")
    f["artist"] = ["One", "Two"]
    f.save()
    tags = parser.read_tags((tmp_path / "a.flac").read_bytes())
    assert tags["artists"] == ["One", "Two"] and tags["artist"] == "One, Two"


def test_three_shelves_and_soundtrack_is_an_album(signed_in):
    c = signed_in.client
    add(1, "A1", "Arijit", "First", release_type="album", release_date="2020-01-01")
    add(2, "S1", "Arijit", "Hit", release_type="single")
    add(3, "E1", "Arijit", "Short", release_type="ep")
    add(4, "Unknown kind", "Arijit", "Mystery")
    add(5, "Song one", "Arijit", "Film", release_type="soundtrack", year=2013, track_no=1)
    add(6, "Song two", "Shreya", "Film", release_type="soundtrack", year=2013, track_no=2)
    mine = shelves(c, "Arijit")
    assert set(mine) == {"album", "single", "ep"}
    assert [r["title"] for r in mine["album"]] == ["First"]
    assert c.get(f"/api/artists/{artists(c)['Arijit']['id']}").json()["unsorted"] >= 1
    #----- Different singers, no album artist: still one release, owned by neither
    films = find(c, "albums", "film")["items"]
    assert len(films) == 1 and films[0]["track_count"] == 2 and films[0]["artists"] == []
    assert films[0]["secondary_types"] == ["soundtrack"]


def test_singers_do_not_split_an_album(signed_in):
    c = signed_in.client
    add(1, "one", "A", "LP", release_type="album", track_no=1, artists=["A", "Guest"])
    add(2, "two", "A", "LP", release_type="album", track_no=2, artists=["A"])
    albums = find(c, "albums")["items"]
    assert len(albums) == 1 and albums[0]["artists"] == ["A"]
    assert set(artists(c)) == {"A", "Guest"}


def test_names_are_not_split_or_guessed(signed_in):
    add(1, "x", "Simon & Garfunkel", "LP")
    add(2, "y", "Earth, Wind & Fire", "LP2")
    assert set(artists(signed_in.client)) == {"Simon & Garfunkel", "Earth, Wind & Fire"}


def test_provider_ids_join_spellings_and_separate_namesakes(signed_in):
    c = signed_in.client
    add(1, "1", "AR Rahman", "p", mb_artist_ids=["r"])
    add(2, "2", "A. R. Rahman", "q", mb_artist_ids=["r"])
    add(3, "3", "Nirvana", "m", mb_artist_ids=["n1"])
    add(4, "4", "Nirvana", "n", mb_artist_ids=["n2"])
    assert find(c)["total_estimate"] == 3


def test_ids_survive_rebuilds_and_manual_fixes(signed_in):
    c = signed_in.client
    add(1, "t", "Arjit", "Alb")
    first = artists(c)["Arjit"]["id"]
    rebuild()
    assert artists(c)["Arjit"]["id"] == first
    unknown = run(store.get_track(store.track_id(CHAT, 1)))
    assert unknown and find(c, "albums")["total_estimate"] == 0
    rid = find(c, "songs")["items"][0]["album_id"]
    new = c.patch(f"/api/releases/{rid}", json={"release_type": "album", "title": "Album"}).json()["id"]
    assert c.get(f"/api/releases/{new}").json()["type"] == "album"
    c.put(f"/api/artists/{artists(c)['Arjit']['id']}/name", json={"name": "Arijit"})
    add(1, "t", "Arjit", "Alb")
    assert shelves(c, "Arijit")["album"][0]["title"] == "Album"
    assert "Arijit" in artists(c, "arjit")


def test_addon_artwork_link(signed_in):
    c = signed_in.client
    add(1, "Tum Hi Ho", "Arijit", "Aashiqui")
    run(store.save_art(run(store.get_track(store.track_id(CHAT, 1)))["album_id"], "image/jpeg", b"JPEG"))
    rebuild()
    key = c.post("/api/key").json()["manifest_url"].split("/a/")[1].split("/")[0]
    url = c.get(f"/a/{key}/search", params={"q": "tum hi ho"}).json()["tracks"][0]["artworkURL"]
    c.cookies.clear()
    assert c.get(url).content == b"JPEG"
    assert c.get(url + "0").status_code == 403
    assert c.get("/api/library/search").status_code == 401
