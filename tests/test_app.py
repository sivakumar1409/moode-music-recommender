#!/usr/bin/env python3
"""The all-in-one program (musicrec_app.py) against a simulated moOde: one process, one port.

Checks that the recommender API, the control page and the moOde helper all work from the same server, that the
helper asks the recommender directly (no second server exists), and that the control page reports them.
Needs the real library index in MUSICREC_DATA (embeddings are faked, in a temporary file).

  MUSICREC_DATA=$PWD/data python tests/test_app.py
"""
import argparse
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_queue_logic as t  # noqa: E402  (sets up a temporary embeddings file and the fake MPD)

import config  # noqa: E402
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
    code, body = call("/")
    check(code == 200 and b"Music recommender" in body, "the control page is served on the same port")
    code, _ = call("/api/embed/start", {})
    check(code == 403, "the page's start/stop calls refuse requests that do not come from the page")

    print("control page status")
    code, body = call("/api/status")
    s = json.loads(body)
    check(s["server"]["running"] and s["server"]["ok"], "status: recommender running with songs loaded")
    wait_for(lambda: json.loads(call("/api/status")[1])["helper"]["ok"], "helper reported as connected")
    check(s["library"]["songs"] > 1000, "status: library counts present")
    check(s["embedder"]["running"] is False, "status: embedder idle")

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
    mpd.play(1)                                                # SKIP the victim after 0 seconds
    wait_for(lambda: float(state.rec.bias[row]) < -0.2, "the skip is learned within seconds (no restart, no 30 s wait)")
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

    print("reload from the page")
    code, body = call("/api/reload", {}, {"X-Requested-With": "musicrec-ui"})
    check(code == 200 and json.loads(body)["ok"], "the page's reload button works in-process")

    print(f"\nall {len(t.passed)} checks passed")


if __name__ == "__main__":
    main()
