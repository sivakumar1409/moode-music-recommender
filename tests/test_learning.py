#!/usr/bin/env python3
"""Tests of the learning layer (taste.py) on a small made-up library: three clusters of songs ("sound worlds"),
each with a few artists, and a fake play log. No real data or player needed.

  python tests/test_learning.py
"""
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import taste  # noqa: E402
from recommender import Recommender  # noqa: E402

TMP = Path(tempfile.mkdtemp())
config.DATA = TMP
passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


# ---------------------------------------------------------------------------- a small library: 3 sound worlds
rng = np.random.default_rng(7)
N_PER, D = 60, 24
centres = np.eye(D)[:3] * 3.0
X = np.vstack([c + rng.normal(size=(N_PER, D)) * 0.9 for c in centres])
X = (X / np.linalg.norm(X, axis=1, keepdims=True)).astype(np.float32)
N = len(X)
world = np.repeat([0, 1, 2], N_PER)
artists = [f"artist{w}{i % 6}" for w, i in zip(world, range(N))]          # 6 artists per world
titles = [f"song{i}" for i in range(N)]
rels = [f"lib/w{w}/song{i}.mp3" for w, i in zip(world, range(N))]
index = {taste.nfc(r): i for i, r in enumerate(rels)}
NOW = time.time()
DAY = 86400


def write_plays(rows):
    """rows: (days_ago, song index, outcome, played seconds, duration, hour, weekday)"""
    path = TMP / "plays.sqlite"
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE plays(id INTEGER PRIMARY KEY, started REAL, rel_path TEXT, added_by TEXT,
        prev_rel_path TEXT, duration REAL, played REAL, outcome TEXT, hour INTEGER, weekday INTEGER, end_reason TEXT)""")
    for days, i, outcome, played, dur, hour, wd, *why in rows:
        db.execute("INSERT INTO plays(started, rel_path, added_by, duration, played, outcome, hour, weekday, end_reason) "
                   "VALUES(?,?,?,?,?,?,?,?,?)", (NOW - days * DAY, rels[i], "recommender", dur, played, outcome, hour, wd, why[0] if why else None))
    db.commit()
    db.close()


def learn(rows, **override):
    write_plays(rows)
    if override:
        import json
        (TMP / "taste.json").write_text(json.dumps(override))
    else:
        (TMP / "taste.json").unlink(missing_ok=True)
    return taste.Taste().compute(X, artists, titles, index, now=NOW)


def early(i, days=0.1):
    return (days, i, "skipped", 6, 200, 12, 2)


def finish(i, days=1, hour=12, wd=2):
    return (days, i, "finished", 198, 200, hour, wd)


def main():
    print("nothing to learn from")
    b = learn([])
    check(not b.any(), "an empty play log changes nothing")
    t = taste.Taste(TMP / "nonexistent.sqlite")
    check(not t.compute(X, artists, titles, index).any(), "a missing play log changes nothing")

    print("what counts as a skip")
    s = taste.settings()
    check(taste.classify("skipped", 10, 200, s) == "early", "skipped after 10 s of a 200 s song: early skip")
    check(taste.classify("skipped", 31, 200, s) == "late", "skipped after 31 s: late skip")
    check(taste.classify("skipped", 5, 20, s) == "late", "a 20 s song: early means under 4 s (20%), so 5 s is a later skip")
    check(taste.classify("skipped", 170, 200, s) == "mostly", "skipped at 85%: counts as played (half a finish)")
    check(taste.classify("stopped", 50, 200, s) is None and taste.classify(None, 0, 0, s) is None,
          "stopped or still playing: ignored")

    print("more / less like this")
    b = learn([(0.1, 5, "skipped", 150, 200, 12, 2, "disliked")])
    check(b[5] == b.min() and b[5] < -0.2, "'less like this' counts as an early skip, even when most of the song was heard")
    b = learn([(0.1, 5, "skipped", 6, 200, 12, 2, "liked")])
    check(b[5] >= 0 and b[5] == b.max(), "'more like this' counts as a finished song, even after an early skip")

    print("the song itself")
    b = learn([early(5)])
    check(abs(b[5] - -0.25) < 0.01 or b[5] < -0.25, "an early skip pushes the song down by about 0.25 (plus its neighbours' share)")
    check(b[5] == b.min(), "the skipped song is the most pushed down of all")
    b2 = learn([early(5), early(5, days=0.2), early(5, days=0.3)])
    check(b2[5] >= -0.50 - 0.21, "repeated skips stop at the cap (-0.50, plus up to -0.20 neighbours of itself)")
    b = learn([(0.1, 5, "skipped", 90, 200, 12, 2)])
    check(-0.09 < b[5] < -0.03, "a late skip is a weak push (about -0.05)")
    b = learn([(0.1, 5, "stopped", 50, 200, 12, 2), (0.1, 6, "skipped", 190, 200, 12, 2)])
    check(b[5] == 0, "stopping (pausing) teaches nothing")
    fresh, old = learn([early(5, days=0.1)])[5], learn([early(5, days=21)])[5]
    check(0.4 < old / fresh < 0.6, "after 21 days a skip counts half as much")
    gone = learn([early(5, days=100)])
    check(not gone.any(), "plays older than 90 days are not used")

    print("its closest neighbours")
    b = learn([early(5)])
    sim = X @ X[5]
    sim[5] = -9
    near = np.argsort(-sim)[:30]
    far = [i for i in np.argsort(sim)[:101] if i != 5][:100]
    check(all(b[near] < 0) and b[near[0]] <= b[near[-1]], "the 30 nearest songs are pushed down, the nearest most")
    check(-0.07 < b[near[0]] < 0 and abs(b[far]).max() < 1e-6, "by at most about 0.06, and far-away songs not at all")
    b3 = learn([early(i) for i in near[:15]])
    check(b3[np.argsort(sim)[:50]].min() >= -0.65, "many skips in one area stay within the caps")

    print("it changes what is recommended")
    from types import SimpleNamespace

    class G(SimpleNamespace):
        def __len__(self):
            return N

    g = G(X=X, artist=artists, title=titles, album=[""] * N, best_path=rels, gid=np.arange(N), genre=[""] * N)
    rec = Recommender(g, explore=0)
    start = 0
    before = [i for i, _ in rec.next(start, [], k=40)]
    victim = before[0]
    rec.bias = learn([early(victim)])
    after = [i for i, _ in rec.next(start, [], k=40)]
    check(victim not in after[:10], "the song you skipped drops out of the top 10 (this made-up library is spread wider than yours:"
                                    " on real songs it falls much further, see below)")
    nb = [int(i) for i in np.argsort(-(X @ X[victim]))[1:6]]
    check(all(rec.bias[i] < 0 for i in nb), "and the songs that sound like it carry a smaller push down too")

    print("the artist")
    a0 = [i for i in range(N) if artists[i] == "artist00"]
    rows = [early(a0[0]), early(a0[1], 0.2), early(a0[2], 0.3), finish(a0[3])]
    b = learn(rows)
    others_art = [i for i in range(N) if artists[i] == "artist11"]
    base = learn([early(a0[0])])
    check(b[a0[5]] < base[a0[5]] - 0.04, "an artist you mostly skip (3 of 4) is pushed down for all their songs")
    check(abs(b[others_art]).max() < 0.2 and b[a0[5]] > -0.2, "other artists are not touched by it, and the push is mild")
    rows = [finish(a0[i], days=i + 1) for i in range(6)]
    b = learn(rows, taste_weight=0, favourite=0)
    check(b[a0[10] if len(a0) > 10 else a0[8]] > 0.03, "an artist you finish (6 of 6) gets a small lift (up to +0.04)")

    print("the album folder (a film's soundtrack)")
    w1 = [i for i in range(N) if world[i] == 1]
    base = learn([early(w1[0])], neighbour_skip=0, artist_skip=0)
    b = learn([early(w1[0]), early(w1[1], 0.2), early(w1[2], 0.3), finish(w1[3])], neighbour_skip=0, artist_skip=0,
              song_early_skip=0, song_late_skip=0)
    check(b[w1[20]] < -0.02 and abs(b[[i for i in range(N) if world[i] == 0]]).max() < 1e-6,
          "a folder you mostly skip is pushed down (up to -0.05); other folders are not touched")
    untagged = [i for i in range(N)]
    t2 = taste.Taste()
    b = t2.compute(X, [""] * N, titles, index, now=NOW)
    check(not t2.info["artists"], "songs with no artist tag are left out of the artist rule")

    print("favourites, taste, time of day")
    b = learn([finish(5, days=1), finish(5, days=2), finish(5, days=3)], taste_weight=0)
    check(0.012 < b[5] < 0.03, "a song finished 3 times: +0.02")
    b = learn([finish(5, days=1), finish(5, days=2), early(5, days=3), finish(5, days=4)], taste_weight=0)
    check(b[5] < 0.012, "no favourite bonus when you also skipped it")
    rows = [finish(int(i), days=1 + (k % 20)) for k, i in enumerate(rng.choice(np.arange(0, N_PER), 25, replace=False))]
    b = learn(rows, favourite=0, artist_like=0, album_like=0, time_weight=0)
    check(b[:N_PER].mean() > b[N_PER:].mean() + 0.01, "after 25 finishes in one sound world, that world is favoured over the others")
    rows = [early(int(i), days=0.5 + (k % 10) * 0.1) for k, i in enumerate(rng.choice(np.arange(N_PER, 2 * N_PER), 12, replace=False))]
    b = learn(rows, song_early_skip=0, song_late_skip=0, neighbour_skip=0, artist_skip=0, album_skip=0)
    check(b[N_PER:2 * N_PER].mean() < b[2 * N_PER:].mean() - 0.002, "after skipping 12 songs of one world, that world is slightly disliked (a gentle effect: it fades in over ~50 plays)")
    rows = [finish(int(i), days=1 + k, hour=8, wd=1) for k, i in enumerate(rng.choice(np.arange(2 * N_PER, N), 14, replace=False))]
    lt = time.localtime(NOW)
    rows_now = [finish(int(i), days=1 + k, hour=lt.tm_hour, wd=5 if lt.tm_wday >= 5 else 1)
                for k, i in enumerate(rng.choice(np.arange(2 * N_PER, N), 14, replace=False))]
    quiet = learn(rows_now, favourite=0, artist_like=0, album_like=0, taste_weight=0, time_weight=0)
    timed = learn(rows_now, favourite=0, artist_like=0, album_like=0, taste_weight=0)
    check(not quiet.any() and timed[2 * N_PER:].mean() > timed[:2 * N_PER].mean(), "what you play at this hour on this kind of day gets a small lift")
    offhours = learn([finish(int(i), days=1 + k, hour=(lt.tm_hour + 12) % 24, wd=lt.tm_wday)
                      for k, i in enumerate(rng.choice(np.arange(2 * N_PER, N), 14, replace=False))],
                     favourite=0, artist_like=0, album_like=0, taste_weight=0)
    check(not offhours.any(), "plays at a very different hour do not count for now")

    print("switch off")
    b = learn([early(5)], enabled=False)
    check(not b.any(), "with learning off, nothing is changed")
    check(taste.Taste().info["enabled"] in (True, False), "info is available")
    taste.set_enabled(True)
    check(taste.settings()["enabled"] is True, "the switch is stored in data/taste.json")
    (TMP / "taste.json").unlink(missing_ok=True)

    print("size of the effects (for the record)")
    b = learn([early(5)])
    print(f"      skipped song {b[5]:+.3f}; nearest neighbour {b[near[0]]:+.3f}; 30th neighbour {b[near[29]]:+.3f}")

    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
