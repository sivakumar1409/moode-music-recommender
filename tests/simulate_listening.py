#!/usr/bin/env python3
"""Simulate weeks of listening on your real embedded library, with and without the learning layer.

A made-up listener has hidden tastes (liked / neutral / disliked sound worlds, favourite and hated artists and album
folders, plus per-song whims). Each session he picks a start song, and the recommender keeps two songs queued ahead
(as the moOde helper does). He finishes songs he likes and skips the ones he does not (early or late). Every play is
written to a scratch plays.sqlite and the learning layer re-learns after each one, exactly like the helper does.

Nothing in your real data folder is touched (embeddings and library are only read).

  python tests/simulate_listening.py --days 21 --seeds 6
  python tests/simulate_listening.py --days 28 --seeds 4 --noise 0.8
"""
import argparse
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import store  # noqa: E402
import taste  # noqa: E402
from recommender import Recommender  # noqa: E402

DAY = 86400
MAX_CONTEXT = 10
QUEUE_AHEAD = 2


def sigmoid(x):
    return 1 / (1 + np.exp(-x))


def load_library(model):
    lib, emb = store.open_lib(), store.open_emb()
    g = store.load_groups(model, lib, emb)
    row_of = {int(x): i for i, x in enumerate(g.gid)}
    index = {taste.nfc(p): row_of[gid] for p, gid in lib.execute("SELECT rel_path, group_id FROM tracks")
             if gid in row_of}
    lib.close()
    emb.close()
    return g, index


def kmeans(X, k, rng, iters=25):
    C = X[rng.choice(len(X), k, replace=False)].copy()
    for _ in range(iters):
        lab = np.argmax(X @ C.T, axis=1)
        for c in range(k):
            m = X[lab == c]
            if len(m):
                v = m.mean(0)
                C[c] = v / (np.linalg.norm(v) + 1e-9)
    return np.argmax(X @ C.T, axis=1)


class Listener:
    """Hidden tastes. affinity > 0 means he likes it."""

    def __init__(self, g, rng, noise, k=10):
        n = len(g)
        self.rng = rng
        self.k = k
        self.cluster = kmeans(g.X, k, rng)
        kinds = np.array([1.0] * 3 + [0.0] * 3 + [-1.0] * (k - 6))
        rng.shuffle(kinds)
        self.cluster_aff = kinds
        art = {a: rng.normal(0, 0.45) for a in set(g.artist) if (a or "").strip().lower() not in taste.NO_ARTIST}
        folder = [Path(p).parent.name.lower() for p in g.best_path]
        alb = {f: rng.normal(0, 0.3) for f in set(folder)}
        self.aff = np.array([1.6 * kinds[self.cluster[i]] + art.get(g.artist[i], 0.0) + alb[folder[i]]
                             + rng.normal(0, noise) for i in range(n)])
        self.dur = np.clip(rng.normal(270, 70, n), 90, 600)

    def outcome(self, i):
        """-> ('finished'|'skipped', seconds played, whether it is an early skip)"""
        a, d, r = self.aff[i], self.dur[i], self.rng
        if r.random() < 0.97 * sigmoid(2.2 * a - 0.2):
            return "finished", float(d), False
        if r.random() < 0.75:
            return "skipped", float(r.uniform(2, 22)), True
        return "skipped", float(d * r.uniform(0.3, 0.8)), False


class Sim:
    def __init__(self, g, index, listener, learning, days, seed, tmp):
        self.g, self.index, self.L, self.learning = g, index, listener, learning
        self.rng = np.random.default_rng(seed + 1000)
        self.rec = Recommender(g, seed=seed)
        self.taste = taste.Taste()
        self.days = days
        config.DATA = tmp
        taste.set_enabled(learning)
        self.db = sqlite3.connect(tmp / "plays.sqlite")
        self.db.execute("""CREATE TABLE plays(id INTEGER PRIMARY KEY, started REAL, rel_path TEXT, added_by TEXT,
            prev_rel_path TEXT, duration REAL, played REAL, outcome TEXT, hour INTEGER, weekday INTEGER)""")
        self.log = []                        # (day, song, outcome, early, by)
        self.t0 = time.time() - days * DAY
        self.relearn_s = 0.0

    def relearn(self, now):
        t = time.perf_counter()
        self.rec.bias = self.taste.compute(self.g.X, self.g.artist, self.g.title, self.index, now=now)
        self.relearn_s += time.perf_counter() - t

    def record(self, i, outcome, played, now, prev, by):
        lt = time.localtime(now)
        self.db.execute("INSERT INTO plays(started, rel_path, added_by, prev_rel_path, duration, played, outcome, hour, "
                        "weekday) VALUES(?,?,?,?,?,?,?,?,?)",
                        (now, self.g.best_path[i], by, prev, float(self.L.dur[i]), played, outcome, lt.tm_hour, lt.tm_wday))
        self.db.commit()

    def pick(self, history, queue, played_recent, skipped):
        ctx = (history + queue)[-MAX_CONTEXT:] or played_recent[-1:]     # all skipped so far: lean on the last song
        excl = set(played_recent[-30:]) | set(queue) | skipped
        res = self.rec.next(ctx[-1], ctx[:-1], k=1, exclude=list(excl))
        return int(res[0][0])

    def top_up(self, history, queue, played_recent, skipped):
        while len(queue) < QUEUE_AHEAD:
            queue.append(self.pick(history, queue, played_recent, skipped))

    def session(self, now):
        L, X = self.L, self.g.X
        liked = np.where(L.aff > 0.8)[0]
        start = int(self.rng.choice(liked))
        n_songs = int(np.clip(self.rng.geometric(1 / 14), 4, 45))
        history, queue, played_recent, skipped = [], [], [], set()
        prev = None
        cur, by = start, "user"
        for _ in range(n_songs):
            oc, played, early = L.outcome(cur)
            self.record(cur, oc, played, now, None if prev is None else self.g.best_path[prev], by)
            self.log.append((int((now - self.t0) // DAY), cur, oc, early, by))
            played_recent.append(cur)
            if early:
                skipped.add(cur)
            else:
                history.append(cur)
            prev = cur
            now += played + 3
            if self.learning:
                self.relearn(now)
            if early:                                         # the helper swaps out queued songs that sound alike
                near = set(np.argsort(-(X @ X[cur]))[1:31].tolist())
                for q in [q for q in queue if q in near][:2]:
                    queue.remove(q)
            self.top_up(history, queue, played_recent, skipped)
            cur, by = queue.pop(0), "recommender"
            self.top_up(history, queue, played_recent, skipped)
        return now

    def run(self):
        for d in range(self.days):
            day_start = self.t0 + d * DAY
            n_sessions = int(self.rng.choice([1, 2, 2, 3]))
            hours = sorted(self.rng.choice([7, 8, 13, 19, 20, 21, 22], n_sessions, replace=False))
            for h in hours:
                self.session(day_start + int(h) * 3600 + float(self.rng.uniform(0, 1800)))
        self.db.close()


def summarise(sim, days):
    L = sim.L
    weeks = []
    for w in range(0, days, 7):
        rows = [r for r in sim.log if w <= r[0] < w + 7 and r[4] == "recommender"]
        if not rows:
            continue
        songs = np.array([r[1] for r in rows])
        weeks.append({
            "week": w // 7 + 1, "plays": len(rows),
            "finish": float(np.mean([r[2] == "finished" for r in rows])),
            "early_skip": float(np.mean([r[3] for r in rows])),
            "mean_affinity": float(L.aff[songs].mean()),
            "from_disliked_worlds": float(np.mean(L.cluster_aff[L.cluster[songs]] < 0)),
            "distinct_songs": int(len(set(songs.tolist()))),
            "top_world_share": float(np.bincount(L.cluster[songs], minlength=L.k).max() / len(songs)),
        })
    return weeks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="clap")
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--seeds", type=int, default=6)
    ap.add_argument("--noise", type=float, default=0.35, help="how whimsical his song-by-song taste is")
    ap.add_argument("--out", default=None, help="write the full results as JSON here")
    a = ap.parse_args()

    real_data = config.DATA
    g, index = load_library(a.model)
    print(f"library: {len(g)} songs; simulating {a.days} days x {a.seeds} listeners (noise {a.noise}); "
          f"real data folder untouched: {real_data}", flush=True)
    results = {"off": [], "on": []}
    for seed in range(a.seeds):
        for arm, learning in (("off", False), ("on", True)):
            tmp = Path(tempfile.mkdtemp(prefix="simlisten-"))
            L = Listener(g, np.random.default_rng(seed), a.noise)            # same person in both arms
            sim = Sim(g, index, L, learning, a.days, seed, tmp)
            t = time.time()
            sim.run()
            results[arm].append({"seed": seed, "weeks": summarise(sim, a.days), "plays": len(sim.log),
                                 "seconds": round(time.time() - t, 1),
                                 "relearn_ms": round(1000 * sim.relearn_s / max(len(sim.log), 1), 1)})
            print(f"  seed {seed} learning {arm:3s}: {len(sim.log)} plays, {time.time() - t:.0f}s "
                  f"(re-learn {results[arm][-1]['relearn_ms']} ms per play)", flush=True)
    config.DATA = real_data

    print("\nAverages over listeners, songs the recommender chose (his own start songs are left out):")
    keys = [("finish", "finished"), ("early_skip", "early skips"), ("mean_affinity", "how much he likes them"),
            ("from_disliked_worlds", "from worlds he dislikes"), ("top_world_share", "share of the biggest world")]
    nweeks = min(len(r["weeks"]) for arm in results.values() for r in arm)
    print(f"{'':28s}" + "".join(f"  wk{w + 1:<2d} off   on " for w in range(nweeks)))
    for key, label in keys:
        line = f"{label:28s}"
        for w in range(nweeks):
            off = np.mean([r["weeks"][w][key] for r in results["off"]])
            on = np.mean([r["weeks"][w][key] for r in results["on"]])
            fmt = "{:6.2f}{:6.2f}" if key == "mean_affinity" else "{:6.0%}{:6.0%}"
            line += "  " + fmt.format(off, on)
        print(line)
    wins = sum(np.mean([w["finish"] for w in on["weeks"][1:]]) > np.mean([w["finish"] for w in off["weeks"][1:]])
               for on, off in zip(results["on"], results["off"]))
    print(f"\nlearning finished more songs after week 1 for {wins} of {a.seeds} listeners")
    if a.out:
        Path(a.out).write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
