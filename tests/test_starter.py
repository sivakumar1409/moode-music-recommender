#!/usr/bin/env python3
"""The song picked when Play is pressed with nothing queued (server.State.starter): from what you like most right
now, or at random while nothing has been learned. Needs no library or embeddings: a small stand-in is used."""
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def state(bias, seed=1):
    n = len(bias)
    names = [f"Album/{i:03d} Song {i}.flac" for i in range(n)]
    class Groups(SimpleNamespace):
        def __len__(self):
            return len(self.best_path)
    g = Groups(best_path=names, title=[f"Song {i}" for i in range(n)], artist=["A"] * n, album=["Album"] * n)
    rec = SimpleNamespace(g=g, bias=np.asarray(bias, dtype=np.float32), rng=np.random.default_rng(seed))
    s = SimpleNamespace(lock=threading.Lock(), rec=rec, index={server.nfc(p): i for i, p in enumerate(names)})
    return s, names


def pick(s, exclude=()):
    code, out = server.State.starter(s, exclude)
    return code, out


def main():
    print("nothing loaded")
    s, _ = state([0.0] * 5)
    s.rec = None
    code, out = pick(s)
    check(code == 503 and "not been analysed" in out["message"], "no embeddings yet: a clear reason, no song")

    print("nothing learned yet: random")
    s, names = state([0.0] * 30)
    seen = set()
    for _ in range(300):
        code, out = pick(s)
        assert code == 200
        seen.add(out["tracks"][0]["rel_path"])
        check_how = out["how"]
    check(check_how == "random", "no learned offsets: the pick is marked random")
    check(len(seen) > 20, "and it varies over the whole library")
    check(out["tracks"][0]["title"].startswith("Song "), "the answer carries title, artist and album for the page")

    print("learned taste: from the top")
    bias = [0.0] * 100
    for i in range(100):
        bias[i] = 0.5 - i * 0.01                               # song 0 likes most; songs 50.. are below zero
    s, names = state(bias)
    seen = set()
    for _ in range(400):
        code, out = pick(s)
        seen.add(names.index(out["tracks"][0]["rel_path"]))
    check(out["how"] == "taste", "learned offsets: the pick is marked taste")
    check(max(seen) < 40, "only from the 40 most liked songs")
    check(len(seen) > 20, "not always the same one")
    check(all(bias[i] > 0 for i in seen), "never a song with a negative offset")

    print("only a few liked songs")
    bias = [-0.3] * 50
    bias[7] = bias[12] = 0.2
    s, names = state(bias)
    got = {names.index(pick(s)[1]["tracks"][0]["rel_path"]) for _ in range(100)}
    check(got == {7, 12}, "fewer than 40 liked songs: only those")

    print("leaving out what was just played")
    s, names = state([0.0] * 6)
    recent = names[:5]
    got = {pick(s, recent)[1]["tracks"][0]["rel_path"] for _ in range(60)}
    check(got == {names[5]}, "recently played songs are not picked while others exist")
    code, out = pick(s, names)
    check(code == 200 and out["tracks"], "if everything was played recently, any song is allowed rather than none")
    bias = [0.1] * 6
    s, names = state(bias)
    got = {pick(s, names[:3])[1]["tracks"][0]["rel_path"] for _ in range(80)}
    check(got <= set(names[3:]), "also when picking by taste")
    check(pick(s, ["not/in/library.flac", "ÄÖ.flac"])[0] == 200, "unknown paths in the list are ignored")

    print("an empty library")
    s, _ = state([])
    check(pick(s)[0] == 404, "no songs at all: a clear answer, no crash")

    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
