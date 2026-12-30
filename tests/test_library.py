import subprocess

import mutagen
from conftest import CHAT, run

from app.music import catalog, parser, store


def add(msg_id, title, artist, album="", **extra):
    track = {"id": store.track_id(CHAT, msg_id), "chat_id": CHAT, "msg_id": msg_id, "title": title, "artist": artist,
             "album": album, "album_artist": "", "duration": 200, "format": "flac", "size": 10, **extra}
    run(store.upsert_track(track))
    return track["id"]


def artists(client, q=""):
    return {a["name"]: a for a in client.get("/api/artists", params={"q": q}).json()["artists"]}


def shelves(client, artist):
    page = client.get(f"/api/artists/{artists(client)[artist]['id']}").json()
    return {s["type"]: s["releases"] for s in page["shelves"]}


def test_release_types_from_tags():
    assert parser.release_type(["album", "soundtrack"]) == "soundtrack"
    assert parser.release_type(["Album; Compilation"]) == "other"
    assert parser.release_type(["album"], "1") == "other"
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


def test_shelves_and_soundtracks(signed_in):
    c = signed_in.client
    add(1, "A1", "Arijit", "First", release_type="album", release_date="2020-01-01")
    add(2, "S1", "Arijit", "Hit", release_type="single")
    add(3, "E1", "Arijit", "Short", release_type="ep")
    add(4, "Loose", "Arijit")
    add(5, "Song one", "Arijit", "Film", release_type="soundtrack")
    add(6, "Song two", "Shreya", "Film", release_type="soundtrack")
    mine = shelves(c, "Arijit")
    assert set(mine) == {"album", "single", "ep", "soundtrack", "other"}
    film = shelves(c, "Shreya")["soundtrack"][0]
    #----- One film stays one release although its singers differ
    assert film["tracks"] == 2 and film["id"] == mine["soundtrack"][0]["id"]
    assert [t["title"] for t in c.get(f"/api/releases/{film['id']}").json()["tracks"]] == ["Song one", "Song two"]


def test_names_are_not_split_or_guessed(signed_in):
    add(1, "x", "Simon & Garfunkel", "LP")
    add(2, "y", "Earth, Wind & Fire", "LP2")
    add(3, "z", "A, B", "LP3", artists=["A", "B"])
    assert set(artists(signed_in.client)) == {"Simon & Garfunkel", "Earth, Wind & Fire", "A", "B"}
    #----- Same MusicBrainz id joins spellings; two ids keep equal names apart
    lib = catalog.build([
        {"title": "1", "artist": "AR Rahman", "album": "p", "mb_artist_ids": ["r"]},
        {"title": "2", "artist": "A. R. Rahman", "album": "q", "mb_artist_ids": ["r"]},
        {"title": "3", "artist": "Nirvana", "album": "m", "mb_artist_ids": ["n1"]},
        {"title": "4", "artist": "Nirvana", "album": "n", "mb_artist_ids": ["n2"]}], {})
    assert len(lib["artists"]) == 3


def test_manual_fixes_survive_rescan(signed_in):
    c = signed_in.client
    add(1, "t", "Arjit", "Alb")
    release = shelves(c, "Arjit")["other"][0]
    new = c.patch(f"/api/releases/{release['id']}", json={"release_type": "album", "title": "Album"}).json()["id"]
    assert c.get(f"/api/releases/{new}").json()["type"] == "album"
    c.put(f"/api/artists/{artists(c)['Arjit']['id']}/name", json={"name": "Arijit"})
    add(1, "t", "Arjit", "Alb")
    assert shelves(c, "Arijit")["album"][0]["title"] == "Album"
    assert "Arijit" in artists(c, "arjit")
    assert c.patch(f"/api/releases/{new}", json={"release_type": "bogus"}).status_code in (400, 404)


def test_addon_artwork_link(signed_in):
    c = signed_in.client
    add(1, "Tum Hi Ho", "Arijit", "Aashiqui")
    run(store.save_art(run(store.get_track(store.track_id(CHAT, 1)))["album_id"], "image/jpeg", b"JPEG"))
    key = c.post("/api/key").json()["manifest_url"].split("/a/")[1].split("/")[0]
    url = c.get(f"/a/{key}/search", params={"q": "tum hi ho"}).json()["tracks"][0]["artworkURL"]
    c.cookies.clear()
    assert c.get(url).content == b"JPEG"
    assert c.get(url + "0").status_code == 403
    assert c.get("/api/artists").status_code == 401
