#!/usr/bin/env python3
"""Compare two embedding models on the songs both have embedded.

Two views:
 1. Agreement: how many of each song's 10 nearest neighbours the two models share.
 2. Tag coherence (a proxy for quality): how often a song's neighbours share its album / artist / genre.
    In film music, the same album usually means the same composer and mood, so higher is better.
    This is a rough proxy only. The real test is replaying your own listening history (see README).

  python compare_models.py mert95 clap
"""
import argparse

import numpy as np

import store

K = 10


def neighbours(X, k=K, chunk=2000):
    out = np.zeros((len(X), k), dtype=np.int32)
    for s in range(0, len(X), chunk):
        sim = X[s:s + chunk] @ X.T
        sim[np.arange(sim.shape[0]), np.arange(s, s + sim.shape[0])] = -np.inf   # exclude self
        idx = np.argpartition(-sim, k, axis=1)[:, :k]
        order = np.take_along_axis(sim, idx, axis=1).argsort(axis=1)[:, ::-1]
        out[s:s + chunk] = np.take_along_axis(idx, order, axis=1)
    return out


def coherence(nb, labels):
    labels = np.array([l if l else None for l in labels], dtype=object)
    scores = []
    for i, row in enumerate(nb):
        if labels[i] is None:
            continue
        scores.append(np.mean([labels[j] == labels[i] for j in row]))
    return float(np.mean(scores)) if scores else float("nan")


def chance(labels):
    """Probability that two random different songs share a label (what a model with no skill would score)."""
    from collections import Counter
    counts = Counter(l for l in labels if l)
    n = len(labels)
    return sum(c * (c - 1) for c in counts.values()) / (n * (n - 1)) if n > 1 else float("nan")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model_a")
    ap.add_argument("model_b")
    args = ap.parse_args()

    ga, gb = store.load_groups(args.model_a), store.load_groups(args.model_b)
    common = sorted(set(ga.gid.tolist()) & set(gb.gid.tolist()))
    if len(common) < 50:
        raise SystemExit(f"Only {len(common)} songs have both embeddings. Embed at least ~200 with each model.")
    ia = {g: i for i, g in enumerate(ga.gid.tolist())}
    ib = {g: i for i, g in enumerate(gb.gid.tolist())}
    ra = [ia[g] for g in common]
    rb = [ib[g] for g in common]
    XA, XB = ga.X[ra], gb.X[rb]
    nA, nB = neighbours(XA), neighbours(XB)
    overlap = np.mean([len(set(a) & set(b)) / K for a, b in zip(nA, nB)])
    print(f"songs compared: {len(common)}")
    print(f"neighbour agreement@{K}: {overlap:.2f}  (1.0 = identical neighbour lists)\n")
    print(f"{'tag coherence@' + str(K):24s}{args.model_a:>12s}{args.model_b:>12s}{'chance':>10s}")
    for name in ("album", "artist", "genre"):
        la = [getattr(ga, name)[i] for i in ra]
        print(f"{'same ' + name:24s}{coherence(nA, la):12.3f}{coherence(nB, la):12.3f}{chance(la):10.3f}")
    print("\nOnly scores clearly above 'chance' mean anything. With a random sample of songs, album/artist scores")
    print("stay near zero; embed whole albums for a real test:  python embed.py --model <m> --albums 40")
    print("\nIf the two models score within a few points of each other, use the smaller/faster one everywhere.")


if __name__ == "__main__":
    main()
