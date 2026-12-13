#!/usr/bin/env python3
"""Compute audio embeddings for every distinct song and store them in data/embeddings.sqlite.

Resumable (Ctrl-C any time, run again to continue) and incremental (only songs without an
embedding for the chosen model are processed). The order is a fixed seeded shuffle, so
`--limit 500` embeds the SAME 500 songs for every model, which makes benchmarking fair.

  python embed.py --model mert95 --limit 20      # smoke test
  python embed.py --model mert95 --limit 500     # benchmark sample
  python embed.py --model clap   --limit 500
  python embed.py --model mert95                 # whole library
"""
import argparse
import collections
import json
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

import audio
import config
import drives
import store


class Embedder:
    """Wraps one model. embed(windows) -> one L2-normalised vector for a track."""

    def __init__(self, name):
        import torch
        import transformers
        self.torch = torch
        self.name = name
        self.spec = config.MODELS[name]
        self.sr = self.spec["sr"]
        torch.set_num_threads(int(os.environ.get("OMP_NUM_THREADS") or os.cpu_count() or 4))
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        hf = self.spec["hf"]
        if self.spec["kind"] == "mert":
            from transformers import AutoModel, Wav2Vec2FeatureExtractor
            self.proc = Wav2Vec2FeatureExtractor.from_pretrained(hf, trust_remote_code=True)
            self.model = AutoModel.from_pretrained(hf, trust_remote_code=True)
        else:
            from transformers import ClapModel, ClapProcessor
            self.proc = ClapProcessor.from_pretrained(hf)
            self.model = ClapModel.from_pretrained(hf)
        self.model.eval().to(self.device)
        self.info = {"model": name, "hf": hf, "sr": self.sr, "window_seconds": config.WINDOW_SECONDS,
                     "window_positions": list(config.WINDOW_POSITIONS), "torch": torch.__version__,
                     "transformers": transformers.__version__}

    def embed(self, windows):
        torch = self.torch
        with torch.no_grad():
            if self.spec["kind"] == "mert":
                inp = self.proc(windows, sampling_rate=self.sr, return_tensors="pt", padding=True)
                inp = {k: v.to(self.device) for k, v in inp.items()}
                out = self.model(**inp, output_hidden_states=True)
                hs = torch.stack(out.hidden_states)            # layers, batch, time, dim
                v = hs.mean(dim=(0, 2))                         # average over layers and time -> batch, dim
            else:
                try:
                    inp = self.proc(audios=windows, sampling_rate=self.sr, return_tensors="pt")
                except TypeError:                               # newer transformers renamed the argument
                    inp = self.proc(audio=windows, sampling_rate=self.sr, return_tensors="pt")
                inp = {k: v.to(self.device) for k, v in inp.items()}
                v = self.model.get_audio_features(**inp)
        v = v.mean(dim=0).float().cpu().numpy()                 # average the windows of this track
        return v / (np.linalg.norm(v) + 1e-9)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True, choices=sorted(config.MODELS))
    ap.add_argument("--limit", type=int, default=0, help="only the first N songs of the fixed shuffled order")
    ap.add_argument("--albums", type=int, default=0, help="embed N whole albums instead of a random sample (for benchmarking)")
    ap.add_argument("--root", type=str, default=str(config.DEFAULT_LIBRARY or ""), help="main library folder on this machine (empty: only drives)")
    ap.add_argument("--decode-workers", type=int, default=3)
    args = ap.parse_args()

    lib, emb = store.open_lib(), store.open_emb()
    rows = lib.execute("SELECT group_id, rel_path, duration, album FROM tracks WHERE is_rep=1 ORDER BY group_id").fetchall()
    if not rows:
        raise SystemExit("Library index is empty. Run scan_library.py first.")
    if args.albums:
        # whole albums, so that "same-album neighbours" is a meaningful test. Same albums for every model.
        by_album = {}
        for r in rows:
            by_album.setdefault(r[3], []).append(r[:3])
        good = sorted(a for a, m in by_album.items()
                      if a and 6 <= len(m) <= 30 and not a.lower().startswith(("unknown", "random", "audio", "track")))
        random.Random(99).shuffle(good)
        reps = [m for a in good[:args.albums] for m in by_album[a]]
        print(f"{min(args.albums, len(good))} albums chosen from {len(good)} eligible")
    else:
        reps = [r[:3] for r in rows]
        random.Random(1234).shuffle(reps)
        if args.limit:
            reps = reps[:args.limit]
    # a song counts as done if ANY copy of it already has an embedding for this model; files that failed to
    # decode before (and have not changed since) are left out; a good copy is used if the usual one is damaged
    need = store.pending(lib, emb, args.model)
    todo = [(r[0], *need[r[0]]) for r in reps if r[0] in need]
    print(f"{len(reps)} songs selected, {len(todo)} still to embed with '{args.model}'")
    if not todo:
        return

    from pathlib import Path
    roots = drives.load_roots(lib)                             # every drive we index; "" is the main library
    if args.root:
        roots[""] = Path(args.root)
    t0 = time.time()
    embedder = Embedder(args.model)
    emb.execute("INSERT OR REPLACE INTO models VALUES(?,?)", (args.model, json.dumps(embedder.info)))
    print(f"model loaded in {time.time() - t0:.0f}s on {embedder.device}")

    def decode(item):
        gid, rel, dur = item
        try:
            return item, audio.load_windows(drives.resolve(rel, roots), dur, embedder.sr), None
        except Exception as e:  # unreadable file: skip it, keep going
            return item, None, str(e)

    failed, t0 = 0, time.time()
    with ThreadPoolExecutor(args.decode_workers) as ex:
        queue = collections.deque()
        it = iter(todo)
        for _ in range(args.decode_workers * 2):               # bounded prefetch keeps memory small
            nxt = next(it, None)
            if nxt:
                queue.append(ex.submit(decode, nxt))
        i = 0
        while queue:
            (gid, rel, dur), windows, err = queue.popleft().result()
            nxt = next(it, None)
            if nxt:
                queue.append(ex.submit(decode, nxt))
            i += 1
            if err:
                failed += 1
                if "timed out" not in err:                      # a timeout is the share being slow, not a bad file: try again next time
                    store.mark_failed(lib, emb, rel, err)       # not retried until the file changes
                print(f"  skip {rel}: {err}", flush=True)
                continue
            t_song = time.time()
            store.save_vec(emb, args.model, rel, embedder.embed(windows))
            emb.commit()                                       # saved song by song: update.py may stop this process
            print(f"  [{i}/{len(todo)}] {time.time() - t_song:4.1f}s  {rel[-70:]}", flush=True)
            if i % 5 == 0:
                rate = i / (time.time() - t0)
                print(f"  {i}/{len(todo)}  {rate:.2f} songs/s  ~{(len(todo) - i) / rate / 60:.0f} min left", flush=True)
    emb.commit()
    print(f"done: {len(todo) - failed} embedded, {failed} failed, {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
