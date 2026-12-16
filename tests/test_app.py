#!/usr/bin/env python3
"""The all-in-one program (musicrec_app.py) against a simulated moOde: one process, one port.

Checks that the recommender API, the control page and the moOde helper all work from the same server, that the
helper asks the recommender directly (no second server exists), and that the control page reports them.
Needs the real library index in MUSICREC_DATA (embeddings are faked, in a temporary file).

  MUSICREC_DATA=$PWD/data python tests/test_app.py
"""
import argparse
import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_queue_logic as t  # noqa: E402  (sets up a temporary embeddings file and the fake MPD)

import config  # noqa: E402
import eventlog  # noqa: E402
import moode_helper  # noqa: E402
import musicrec_app  # noqa: E402
import store  # noqa: E402

check, wait_for, settle, upcoming = t.check, t.wait_for, t.settle, t.upcoming


def main():
    lib, emb = store.open_lib(), store.open_emb()
    reps = lib.execute("SELECT rel_path FROM tracks WHERE is_rep=1").fetchall()
    assert len(reps) > 1000, "needs the real library index in MUSICREC_DATA"
    rng = np.random.default_rng(1)
    for (rel,) in reps:
        store.save_vec(emb, "faketest", rel, rng.normal(size=32))
    emb.commit()
    all_rels = [r[0] for r in lib.execute("SELECT rel_path FROM tracks").fetchall()]
    start = [r[0] for r in reps[:5]]

    mpd = t.FakeMPD({f"{t.PREFIX}/{r}" for r in all_rels})
    mpd_port = t.serve_mpd(mpd)
    config.DATA = t.TMP                                  # keep this test's play log out of your real data folder

    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)       # any free port
    ap.add_argument("--model", default="faketest")
    moode_helper.add_args(ap, mpd_host_default="")
    args = ap.parse_args(["--mpd-host", "127.0.0.1", "--mpd-port", str(mpd_port), "--mpd-prefix", t.PREFIX,
                          "--poll", "0.05"])
    srv, state, helper = musicrec_app.build(args)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(path, body=None, headers=None):
        req = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    print("one port serves everything")
    code, body = call("/health")
    check(code == 200 and json.loads(body)["songs"] > 1000, "/health reports the loaded songs")
    code, body = call("/next", {"context": start[:2], "k": 2})
    check(code == 200 and len(json.loads(body)["tracks"]) == 2, "/next answers on the same port")
    code, body = call("/status")
    check(code == 200 and b"Listen Deeper" in body and b"Recommender" in body, "the control page is served on the same port")
    code, body = call("/")
    check(code == 200 and b"Deeper moOde" in body, "and the player page is the home page")
    code, _ = call("/api/embed/start", {})
    check(code == 403, "the page's start/stop calls refuse requests that do not come from the page")

    print("control page status")
    code, body = call("/api/status")
    s = json.loads(body)
    check(s["server"]["running"] and s["server"]["ok"], "status: recommender running with songs loaded")
    wait_for(lambda: json.loads(call("/api/status")[1])["helper"]["ok"], "helper reported as connected")
    check(s["library"]["songs"] > 1000, "status: library counts present")
    check(s["embedder"]["running"] is False, "status: embedder idle")
    code, body = call("/api/system")
    sysd = json.loads(body)
    check(code == 200 and "ok" in sysd and "hist" in sysd, "/api/system answers (CPU, memory, temperature)")
    check("hist" not in json.loads(call("/api/system?history=0")[1]), "and ?history=0 leaves the graph data out")

    print("the helper asks the recommender directly")
    check(helper.suggest == state.suggest, "helper calls the recommender in-process, not over HTTP")
    mpd.add(f"{t.PREFIX}/{start[0]}")
    mpd.play(0)
    wait_for(lambda: len(mpd.queue) == 3, "2 songs queued after the first starts")
    settle()
    check(upcoming(mpd) == 2, "exactly 2 ahead")
    mpd.play(1)
    wait_for(lambda: len(mpd.queue) == 4, "one more queued when the second-last song starts")
    check(helper.status_text == "connected", "helper status text says connected")

    print("the listening record (events.sqlite)")
    ev_path = eventlog.get().path

    def events(*types):
        db = sqlite3.connect(f"file:{ev_path}?mode=ro", uri=True)
        q = "SELECT id, ts, session, type, songid, rel_path, pos, elapsed, duration, data FROM events"
        if types:
            q += " WHERE type IN (%s)" % ",".join("?" * len(types))
        rows = [dict(zip(("id", "ts", "session", "type", "songid", "rel", "pos", "elapsed", "duration", "data"), r),
                     data=json.loads(r[9]) if r[9] else {}) for r in db.execute(q + " ORDER BY id", types)]
        db.close()
        return rows

    song_a, song_b, other = reps[600][0], reps[601][0], reps[500][0]     # fresh songs: none skipped before
    mpd.reset([f"{t.PREFIX}/{song_a}", f"{t.PREFIX}/{song_b}"])
    mpd.play(0)
    wait_for(lambda: [e for e in events("play_start") if e["rel"] == song_a], "the first song's start is recorded")
    ps = [e for e in events("play_start") if e["rel"] == song_a][-1]
    wait_for(lambda: [e for e in events("queue_add") if e["id"] > ps["id"]], "the recommender's own addition is recorded")
    check(ps["data"]["added_by"] == "other" and ps["pos"] == 0 and ps["data"]["audio"] == "44100:16:2",
          "play_start: song, queue position, who queued it, audio format")
    check(ps["session"] is not None and events("session_start"), "events are grouped into a listening session")
    qa = [e for e in events("queue_add") if e["id"] > ps["id"]][0]
    db = sqlite3.connect(f"file:{ev_path}?mode=ro", uri=True)
    pk = db.execute("SELECT algo_id, context, chosen, candidates, source FROM picks WHERE id=?", (qa["data"]["pick_id"],)).fetchone()
    cands = json.loads(pk[3])
    check(pk[4] == "helper" and json.loads(pk[2]) == [qa["rel"]] and song_a in json.loads(pk[1]),
          "each queued song is tied to the recommendation that chose it (its context and its choice)")
    check(len(cands) == 20 and {"rel", "score", "cur", "sess", "artist", "bias", "noise"} <= set(cands[0]),
          "a recommendation keeps its 20 best candidates with the score split into its parts")
    check(abs(cands[0]["score"] - (cands[0]["cur"] + cands[0]["sess"] + cands[0]["artist"] + cands[0]["bias"] + cands[0]["noise"])) < 1e-3,
          "and the parts add up to the score")
    check(db.execute("SELECT COUNT(*) FROM algo WHERE id=?", (pk[0],)).fetchone()[0] == 1,
          "the settings in force are stored too")
    db.close()

    mpd.state = "pause"
    wait_for(lambda: events("pause"), "pause is recorded")
    time.sleep(0.4)
    mpd.state = "play"
    wait_for(lambda: events("resume"), "resume is recorded")
    mpd.elapsed = 120
    wait_for(lambda: events("seek"), "a jump inside the song is recorded as a seek")
    sk = events("seek")[-1]
    check(sk["data"]["to"] == 120.0, "with where it jumped to")
    mpd.volume = 30
    mpd.repeat = "1"
    wait_for(lambda: events("volume") and events("mode_change"), "volume and play-mode changes are recorded")
    mpd.add(f"{t.PREFIX}/{other}")                              # you add a song yourself
    wait_for(lambda: [e for e in events("queue_add_user") if e["rel"] == other], "a song you queue yourself is recorded")
    ours = [q for q in mpd.queue if q["id"] in {str(i) for i in helper.added_ids}][-1]
    with mpd.lock:                                              # you delete a song the recommender queued
        mpd.queue.remove(ours)
        mpd.version += 1
    wait_for(lambda: [e for e in events("queue_remove_user") if e["songid"] == ours["id"]],
             "a recommended song you remove before it plays is recorded")
    check([e for e in events("queue_remove_user") if e["songid"] == ours["id"]][-1]["data"]["ours"] is True,
          "and marked as one the recommender had queued")
    mpd.play(1, elapsed=3)                                       # skip song A after about 0 seconds of it
    wait_for(lambda: [e for e in events("play_end") if e["rel"] == song_a], "the end of a song is recorded")
    pe = [e for e in events("play_end") if e["rel"] == song_a][-1]
    check(pe["data"]["outcome"] == "skipped" and pe["data"]["end_reason"] == "skipped_next" and pe["elapsed"] == 120,
          "play_end: skipped by pressing next, at the position it had reached")
    check(pe["data"]["early_skip"] is False, "a song you had skipped ahead in does not count as an early skip")
    check(pe["data"]["pauses"] == 1 and pe["data"]["pause_seconds"] >= 0.3 and pe["data"]["seeks"] == 1,
          "with the number of pauses, seconds paused and seeks during that song")
    row = helper.playlog.db.execute("SELECT end_reason, pauses, seeks, pick_id, via, session FROM plays WHERE rel_path=? "
                                    "ORDER BY id DESC LIMIT 1", (song_a,)).fetchone()
    check(row[0] == "skipped_next" and row[1] == 1 and row[2] == 1 and row[5] is not None,
          "the play log (plays.sqlite) carries the same details")
    wait_for(lambda: [e for e in events("play_start") if e["id"] > pe["id"]], "the next song start is recorded")
    nxt = [e for e in events("play_start") if e["id"] > pe["id"]][0]
    check(nxt["data"]["via"] == "user", "the next song is marked as started by you (a skip), not by the song ending")
    mpd.repeat = "0"
    mpd.volume = 50

    print("learning from a skip, immediately")
    pool = [r[0] for r in reps[:400]]
    victim = start[3]
    row = state.index[victim]
    mpd.reset([f"{t.PREFIX}/{victim}", f"{t.PREFIX}/{start[1]}"])
    mpd.play(0)
    wait_for(lambda: len(mpd.queue) == 3, "queue filled behind the song that is about to be skipped")
    nbr = state.nearest_of(victim, [r for r in pool if r != victim])[0]
    mpd.add(f"{t.PREFIX}/{nbr}")                               # a song the recommender queued, very like the victim
    helper.added_ids.append(mpd.queue[-1]["id"])
    before_bias = float(state.rec.bias[row])
    wait_for(lambda: helper.cur and helper.cur["rel"] == victim, "the helper has seen the victim start playing")
    mpd.play(1)                                                # SKIP the victim after 0 seconds
    try:
        wait_for(lambda: float(state.rec.bias[row]) < -0.2, "the skip is learned within seconds (no restart, no 30 s wait)")
    except AssertionError:
        print("DEBUG helper:", helper.status_text, "skipped:", list(helper.skipped)[-3:], "queue:", [q["id"] for q in mpd.queue],
              "pos", mpd.pos, "state", mpd.state, "cur:", helper.cur and helper.cur["rel"][-30:])
        print("DEBUG last events:", [(e["type"], (e["rel"] or "")[-20:]) for e in events()[-8:]])
        raise
    check(before_bias == 0.0, "nothing was held against that song before the skip")
    check(victim in helper.skipped and victim not in list(helper.history), "a skipped song is kept out of the listening context")
    wait_for(lambda: f"{t.PREFIX}/{nbr}" not in mpd.files(), "a queued song that sounds like the skipped one was taken out")
    wait_for(lambda: upcoming(mpd) == 2, "and the queue was topped up again")
    check(f"{t.PREFIX}/{victim}" not in mpd.files()[mpd.pos:], "the skipped song is not queued again")
    code, body = call("/api/status")
    ln = json.loads(body)["learning"]
    check(ln["early_skips"] >= 1 and ln["penalised"], "the control page reports what it learned")
    code, body = call("/api/learning", {"enabled": False}, {"X-Requested-With": "musicrec-ui"})
    check(json.loads(body)["ok"] and float(state.rec.bias[row]) == 0.0, "learning can be switched off from the page")
    call("/api/learning", {"enabled": True}, {"X-Requested-With": "musicrec-ui"})
    check(float(state.rec.bias[row]) < -0.2, "and back on")

    print("saved playlists as taste")
    pl_songs = [reps[610 + k][0] for k in range(5)]
    mpd.playlists = {"My best": [f"{t.PREFIX}/{r}" for r in pl_songs] + ["http://radio.example/stream"],
                     "Default Playlist": ["http://radio.example/stream"]}
    state.playlist_src.get(force=True)
    code, body = call("/api/status")
    pls = json.loads(body)["playlists"]
    check([(i["name"], i["songs"], i["streams"], i["on"]) for i in pls["items"]] ==
          [("Default Playlist", 0, 1, False), ("My best", 5, 1, True)],
          "the control page lists the saved playlists: songs in the library, radio entries, which count")
    prow = state.index[pl_songs[0]]
    hdr = {"X-Requested-With": "musicrec-ui"}
    code, body = call("/api/playlists", {"name": "My best", "on": False}, hdr)
    check(json.loads(body)["ok"], "a playlist can be switched off from the page")
    off_bias = float(state.rec.bias[prow])
    code, body = call("/api/playlists", {"name": "My best", "on": True}, hdr)
    check(json.loads(body)["ok"] and float(state.rec.bias[prow]) >= off_bias + 0.015,
          "and on again: its songs are lifted at once, no restart")
    code, body = call("/api/playlists", {"name": "no such list", "on": True}, hdr)
    check(not json.loads(body)["ok"], "an unknown playlist is refused")
    code, body = call("/api/playlists", {"name": "My best", "on": False})
    check(code in (400, 403), "switching needs the page's header like every other change")
    call("/api/playlists", {"name": "My best", "on": True}, hdr)

    print("reload from the page")
    code, body = call("/api/reload", {}, {"X-Requested-With": "musicrec-ui"})
    check(code == 200 and json.loads(body)["ok"], "the page's reload button works in-process")

    print(f"\nall {len(t.passed)} checks passed")


if __name__ == "__main__":
    main()
