#!/usr/bin/env python3
"""Next-song recommender over your own library.

score(candidate) = w_cur  * similarity to the song playing now
                 + w_sess * similarity to the recent session (recency-weighted average)
                 - artist_penalty if the same artist played in the last few songs
                 + a little random exploration
Songs played in the last `exclude_recent` picks are never suggested again.

The learned layer (from your skips and plays) plugs in later via `bias`, a per-song score offset.

  python recommender.py --model clap search "kannamma"
  python recommender.py --model clap similar "kannamma" -k 10
  python recommender.py --model clap next "kannamma" --recent "song a" "song b"
"""
import argparse

import numpy as np

import store
from taste import NO_ARTIST


class Recommender:
    def __init__(self, groups, w_cur=0.6, w_sess=0.4, artist_window=3, artist_penalty=0.08,
                 exclude_recent=30, explore=0.02, seed=None):
        self.g = groups
        self.w_cur, self.w_sess = w_cur, w_sess
        self.artist_window, self.artist_penalty = artist_window, artist_penalty
        self.exclude_recent, self.explore = exclude_recent, explore
        self.rng = np.random.default_rng(seed)
        self.bias = np.zeros(len(groups), dtype=np.float32)   # filled by the learned layer later

    def find(self, text):
        t = text.lower()
        return [i for i in range(len(self.g)) if t in " ".join(
            str(x or "") for x in (self.g.title[i], self.g.artist[i], self.g.album[i], self.g.best_path[i])).lower()]

    def next(self, current, recent=(), k=10, exclude=(), explain=None):
        """current / recent are indices into the group list; `exclude` are indices never to suggest.
        Returns [(index, score)]. If `explain` is a list, the 20 best candidates are appended to it as dicts with
        their score split into its parts (for the event log)."""
        X = self.g.X
        history = [*recent, current]
        sim_cur = X @ X[current]
        weights = 0.7 ** np.arange(len(history))[::-1]         # newest song counts most
        centroid = (X[history] * weights[:, None]).sum(0)
        centroid /= np.linalg.norm(centroid) + 1e-9
        sim_sess = X @ centroid
        score = self.w_cur * sim_cur + self.w_sess * sim_sess + self.bias
        parts = {"artist": np.zeros(len(score)), "noise": np.zeros(len(score))}
        recent_artists = {self.g.artist[i] for i in history[-self.artist_window:]
                          if (self.g.artist[i] or "").strip().lower() not in NO_ARTIST}
        if recent_artists:
            same = np.array([a in recent_artists for a in self.g.artist])      # placeholders never match
            parts["artist"] = -self.artist_penalty * same
            score = score - self.artist_penalty * same
        if self.explore:
            parts["noise"] = self.explore * self.rng.gumbel(size=len(score))
            score = score + parts["noise"]
        score[history[-self.exclude_recent:]] = -np.inf
        if len(exclude):
            score[list(exclude)] = -np.inf
        top = np.argpartition(-score, min(k, len(score) - 1))[:k]
        top = top[np.argsort(-score[top])]
        if explain is not None:
            n = min(20, len(score) - 1)
            best = np.argpartition(-score, n)[:n + 1]
            for i in best[np.argsort(-score[best])][:20]:
                if np.isfinite(score[i]):
                    explain.append({"row": int(i), "score": float(score[i]), "cur": float(self.w_cur * sim_cur[i]),
                                    "sess": float(self.w_sess * sim_sess[i]), "artist": float(parts["artist"][i]),
                                    "bias": float(self.bias[i]), "noise": float(parts["noise"][i])})
        return [(int(i), float(score[i])) for i in top if np.isfinite(score[i])]

    def similar(self, i, k=10):
        sim = self.g.X @ self.g.X[i]
        sim[i] = -np.inf
        top = np.argpartition(-sim, k)[:k]
        top = top[np.argsort(-sim[top])]
        return [(int(j), float(sim[j])) for j in top]


def pick(rec, text):
    hits = rec.find(text)
    if not hits:
        raise SystemExit(f"No embedded song matches '{text}'")
    return hits[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("text")
    s = sub.add_parser("similar"); s.add_argument("text"); s.add_argument("-k", type=int, default=10)
    s = sub.add_parser("next"); s.add_argument("text"); s.add_argument("-k", type=int, default=10)
    s.add_argument("--recent", nargs="*", default=[])
    args = ap.parse_args()

    rec = Recommender(store.load_groups(args.model))
    if args.cmd == "search":
        for i in rec.find(args.text)[:25]:
            print(f"{rec.g.label(i)}\n    {rec.g.best_path[i]}")
        return
    cur = pick(rec, args.text)
    print(f"from: {rec.g.label(cur)}\n")
    if args.cmd == "similar":
        results = rec.similar(cur, args.k)
    else:
        results = rec.next(cur, [pick(rec, t) for t in args.recent], args.k)
    for i, sc in results:
        print(f"{sc:6.3f}  {rec.g.label(i)}")


if __name__ == "__main__":
    main()
