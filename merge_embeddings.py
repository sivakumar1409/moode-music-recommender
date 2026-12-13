#!/usr/bin/env python3
"""Add the embeddings from another embeddings.sqlite to this machine's one. Nothing already here is changed or removed.

The typical use: embed the NAS on a fast computer, then bring the result to the Pi:

    python merge_embeddings.py ~/nas-embed-data/embeddings.sqlite            # into this machine's data folder
    python merge_embeddings.py FILE.sqlite --into /path/to/other/embeddings.sqlite --model clap

Only rows for songs not yet embedded here (same model) are added. A song is its name (for a drive: "@Nas/album/file.wav"),
so both machines must have scanned the drive under the same name.
"""
import argparse
import re
import sqlite3
import sys
import unicodedata
from pathlib import Path

import config
import store


def merge(src, dest, model=None):
    """Returns (added, already_there, other_models_skipped). `src` is opened read-only."""
    sconn = sqlite3.connect(f"file:{Path(src).resolve()}?mode=ro", uri=True, timeout=30)
    try:
        if sconn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise SystemExit(f"{src} is damaged (quick_check failed); nothing was merged")
        want = "WHERE model=?" if model else ""
        args = (model,) if model else ()
        rows = sconn.execute(f"SELECT model, rel_path, dim, vec FROM emb {want}", args).fetchall()
        total = sconn.execute("SELECT COUNT(*) FROM emb").fetchone()[0]
    finally:
        sconn.close()
    dconn = store.open_emb(dest)
    added = there = 0
    try:
        for m, rel, dim, vec in rows:
            if dconn.execute("SELECT 1 FROM emb WHERE model=? AND rel_path=?", (m, rel)).fetchone():
                there += 1
                continue
            dconn.execute("INSERT INTO emb(model, rel_path, dim, vec) VALUES (?,?,?,?)", (m, rel, dim, vec))
            added += 1
            if added % 500 == 0:
                dconn.commit()
        for m, info in sqlite3.connect(f"file:{Path(src).resolve()}?mode=ro", uri=True).execute(
                "SELECT model, info FROM models" if _has(src, "models") else "SELECT 1, 1 WHERE 0"):
            dconn.execute("INSERT OR IGNORE INTO models(model, info) VALUES (?,?)", (m, info))
        dconn.commit()
    finally:
        dconn.close()
    return added, there, total - len(rows)


def _leaf(rel):
    """Album folder + file name, the part two layouts of the same music share ("Monishaa En Monalisa/Track No04.wav")."""
    parts = rel.replace("\\", "/").rsplit("/", 2)
    key = "/".join(parts[-2:]) if len(parts) >= 2 else rel
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", key)).strip().casefold()


def merge_by_name(src_emb, src_lib, dest_emb, dest_lib, model="clap", tol=2.0):
    """Bring embeddings over from a machine where the same songs live under different folders.
    A song matches when its album folder + file name are the same and the lengths agree within `tol` seconds.
    -> (added, no_match, already_there, ambiguous_skipped). Songs already embedded here are never touched."""
    sl = sqlite3.connect(f"file:{Path(src_lib).resolve()}?mode=ro", uri=True)
    dur = {r[0]: r[1] or 0.0 for r in sl.execute("SELECT rel_path, duration FROM tracks")}
    sl.close()
    dl = sqlite3.connect(f"file:{Path(dest_lib).resolve()}?mode=ro", uri=True)
    by_leaf = {}
    for rel, d in dl.execute("SELECT rel_path, duration FROM tracks"):
        by_leaf.setdefault(_leaf(rel), []).append((rel, d or 0.0))
    dl.close()
    se = sqlite3.connect(f"file:{Path(src_emb).resolve()}?mode=ro", uri=True, timeout=30)
    rows = se.execute("SELECT model, rel_path, dim, vec FROM emb WHERE model=?", (model,)).fetchall()
    se.close()
    de = store.open_emb(dest_emb)
    have = {r[0] for r in de.execute("SELECT rel_path FROM emb WHERE model=?", (model,))}
    added = nomatch = there = ambiguous = 0
    for m, rel, dim, vec in rows:
        cands = [(r, d) for r, d in by_leaf.get(_leaf(rel), []) if abs(d - dur.get(rel, 0.0)) <= tol]
        if not cands:
            nomatch += 1
            continue
        if len({r for r, _ in cands}) > 3:                  # too many look-alikes: not sure which is meant
            ambiguous += 1
            continue
        hit = False
        for r, _ in cands:
            if r in have:
                continue
            de.execute("INSERT INTO emb(model, rel_path, dim, vec) VALUES (?,?,?,?)", (m, r, dim, vec))
            have.add(r)
            added += 1
            hit = True
        if not hit:
            there += 1
        if added % 500 == 0:
            de.commit()
    de.commit()
    de.close()
    return added, nomatch, there, ambiguous


def _has(path, table):
    c = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    try:
        return bool(c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone())
    finally:
        c.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path, help="the embeddings.sqlite to take songs from")
    ap.add_argument("--into", type=Path, default=config.EMB_DB_PATH, help="default: this machine's embeddings.sqlite")
    ap.add_argument("--model", help="only this model (e.g. clap)")
    ap.add_argument("--library", type=Path, help="match by album folder + file name: the library.sqlite that belongs to the source "
                    "(use when the same songs have different folder paths on the two machines)")
    a = ap.parse_args()
    if not a.source.is_file():
        sys.exit(f"not found: {a.source}")
    if a.source.resolve() == Path(a.into).resolve():
        sys.exit("source and destination are the same file")
    if a.library:
        added, nomatch, there, amb = merge_by_name(a.source, a.library, a.into, config.DB_PATH, a.model or "clap")
        print(f"added {added} songs by album folder + file name; {there} were already embedded here; "
              f"{nomatch} had no matching song here" + (f"; {amb} were too ambiguous to match" if amb else ""))
        return
    added, there, skipped = merge(a.source, a.into, a.model)
    print(f"added {added} songs to {a.into}; {there} were already there"
          + (f"; {skipped} rows of other models left out" if skipped else ""))


if __name__ == "__main__":
    main()
