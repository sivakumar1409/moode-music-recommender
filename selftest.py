#!/usr/bin/env python3
"""Checks that need no AI model.

  python selftest.py decode   # can ffmpeg read windows from a mix of your real files (all formats)?
  python selftest.py fake     # fake embeddings -> exercise compare_models.py and recommender.py end to end
"""
import os
import random
import subprocess
import sys
import time
import zlib
from pathlib import Path

import numpy as np

import config

if len(sys.argv) > 1 and sys.argv[1] == "fake":
    os.environ["MUSICREC_EMB_DB"] = str(config.DATA / "selftest_emb.sqlite")
    config.EMB_DB_PATH = Path(os.environ["MUSICREC_EMB_DB"])

import audio
import store
from recommender import Recommender


def decode(root, per_format=3):
    lib = store.open_lib()
    rows = lib.execute("SELECT rel_path, fmt, duration FROM tracks WHERE is_rep=1").fetchall()
    rnd = random.Random(7)
    by_fmt = {}
    for r in rows:
        by_fmt.setdefault(r[1], []).append(r)
    ok = bad = 0
    for fmt, items in sorted(by_fmt.items()):
        for rel, _, dur in rnd.sample(items, min(per_format, len(items))):
            t = time.time()
            try:
                w = audio.load_windows(root / rel, dur, 24000)
                ok += 1
                print(f"ok   {fmt:5s} {len(w)} windows {time.time() - t:5.2f}s  {rel[-60:]}")
            except Exception as e:
                bad += 1
                print(f"FAIL {fmt:5s} {e}")
    print(f"\n{ok} decoded, {bad} failed")


def fake():
    lib = store.open_lib()
    emb = store.open_emb()
    emb.execute("DELETE FROM emb")
    reps = lib.execute("SELECT rel_path, album FROM tracks WHERE is_rep=1").fetchall()
    for model, noise in (("fakeA", 0.6), ("fakeB", 1.4)):
        rng = np.random.default_rng(1)
        for rel, album in reps:
            center = np.random.default_rng(zlib.crc32((album or rel).encode())).normal(size=64)
            store.save_vec(emb, model, rel, center + noise * rng.normal(size=64))
    emb.commit()
    print(f"fake embeddings for {len(reps)} songs written to {config.EMB_DB_PATH}")
    subprocess.run([sys.executable, "compare_models.py", "fakeA", "fakeB"], check=True)
    g = store.load_groups("fakeA")
    rec = Recommender(g, seed=0)
    cur = int(np.random.default_rng(3).integers(len(g)))
    print(f"\nnow playing: {g.label(cur)}\nsuggestions:")
    hist = []
    for _ in range(5):
        (i, s), *_ = rec.next(cur, hist, k=5)
        print(f"  {s:6.3f}  {g.label(i)}")
        hist.append(cur)
        cur = i
    config.EMB_DB_PATH.unlink()
    print("\nselftest ok (fake database removed)")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "decode":
        decode(Path(os.environ.get("MUSICREC_LIBRARY", config.DEFAULT_LIBRARY)))
    elif mode == "fake":
        fake()
    else:
        print(__doc__)
