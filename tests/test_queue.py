from conftest import CHAT, run

from app.core.database import db
from app.music import canon, jobs, rates, store
from test_library import add, find, rebuild


def test_one_change_touches_only_its_own_entries(signed_in, monkeypatch):
    for n in range(1, 6):
        add(n, f"Song {n}", f"Artist {n}", f"Album {n}", release_type="album")
    rebuild()

    async def never(*a, **k):
        raise AssertionError("the catalogue must not load the whole library")

    monkeypatch.setattr(store, "ready_tracks", never)
    before = {d["_id"]: d for d in run(db.tracking["cat_artists"].find({}).to_list(None))}
    add(6, "Song 6", "Artist 1", "Album 1", release_type="album")
    rebuild()
    after = {d["_id"]: d for d in run(db.tracking["cat_artists"].find({}).to_list(None))}
    changed = [k for k in after if after[k] != before.get(k)]
    assert len(changed) == 1 and after[changed[0]]["name"] == "Artist 1"
    assert after.keys() == before.keys()


def test_projection_is_idempotent(signed_in):
    tid = add(1, "One", "A", "LP", release_type="album")
    rebuild()
    first = find(signed_in.client, "artists")["items"]
    run(canon.project(tid))
    run(canon.project(tid))
    assert find(signed_in.client, "artists")["items"] == first and first[0]["release_count"] == 1


def test_jobs_are_single_leased_and_retried(env, monkeypatch):
    run(jobs.enqueue("match", "k"))
    run(jobs.enqueue("match", "k"))
    assert run(db.tracking["music_jobs"].count_documents({})) == 1
    job = run(jobs.claim("match"))
    assert job and run(jobs.claim("match")) is None
    #----- Queued again while running: finishing the old turn must not lose the new one
    run(jobs.enqueue("match", "k"))
    run(jobs.complete(job))
    assert run(db.tracking["music_jobs"].count_documents({"status": "queued"})) == 1
    job = run(jobs.claim("match"))
    monkeypatch.setattr(jobs.time, "time", lambda: job["locked_until"] + 1)
    assert run(jobs.claim("match"))["_id"] == job["_id"]
    run(jobs.retry(job, "boom", delay=100))
    assert run(jobs.claim("match")) is None


def test_backfill_queues_existing_tracks_in_batches(signed_in, monkeypatch):
    monkeypatch.setattr(canon, "BATCH", 2)
    for n in range(1, 6):
        add(n, f"Song {n}", "A", "LP", release_type="album")
    for name in ("music_jobs", "music_asset_registry", "cat_files", "cat_state"):
        run(db.tracking[name].delete_many({}))
    run(canon.start_backfill())

    async def drain():
        while await jobs.run_one("backfill", canon.backfill):
            pass

    run(drain())
    rebuild()
    assert run(canon.state())["files"] == 5 and not run(canon.state())["backfilling"]
    assert run(db.tracking["music_asset_registry"].count_documents({"chat_id": CHAT})) == 5


def test_one_request_slot_is_given_once(env, monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        await db.tracking["music_provider_state"].update_one({"_id": "p"}, {"$set": {"next_at": 0.0}})

    monkeypatch.setattr(rates.asyncio, "sleep", sleep)
    run(rates.reserve("p", 5))
    run(rates.reserve("p", 5))
    assert len(waits) == 1 and 4 < waits[0] <= 5


def test_a_large_library_waits_for_you(signed_in, monkeypatch):
    add(1, "Song", "A", "LP")
    monkeypatch.setattr(canon, "AUTO_BACKFILL", 0)
    run(canon.start_if_small())
    assert not run(canon.state())["started"]
    assert signed_in.client.post("/api/catalogue/rebuild").status_code == 200
    assert run(canon.state())["started"]
