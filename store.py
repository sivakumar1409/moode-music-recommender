"""SQLite helpers: the library index, the embeddings store, and a group-level view for the recommender."""
import sqlite3
from dataclasses import dataclass

import numpy as np

import config
import drives

LIB_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks(
  rel_path TEXT PRIMARY KEY,   -- path relative to the library root (or '@drive/path' on another drive): the stable identity
  fmt TEXT, size INTEGER, mtime REAL, duration REAL,
  title TEXT, artist TEXT, album TEXT, genre TEXT, year TEXT,
  dup_key TEXT, group_id INTEGER,
  is_rep INTEGER DEFAULT 0,    -- the copy we embed
  is_best INTEGER DEFAULT 0,   -- the copy we would play
  gone_since REAL              -- set when the file vanished from a drive that is still there
);
CREATE INDEX IF NOT EXISTS idx_tracks_group ON tracks(group_id);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""

EMB_SCHEMA = """
CREATE TABLE IF NOT EXISTS emb(
  model TEXT, rel_path TEXT, dim INTEGER, vec BLOB,
  PRIMARY KEY(model, rel_path)
);
CREATE TABLE IF NOT EXISTS models(model TEXT PRIMARY KEY, info TEXT);
-- files that could not be decoded; retried only if the file changes (size or mtime)
CREATE TABLE IF NOT EXISTS failed(rel_path TEXT PRIMARY KEY, size INTEGER, mtime REAL, reason TEXT);
"""


def open_lib(path=None):
    path = path or config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)       # another process (the updater) may be writing
    conn.executescript(LIB_SCHEMA)
    drives.ensure_schema(conn)                    # the 'roots' table, and the gone_since column of older databases
    return conn


def open_emb(path=None):
    path = path or config.EMB_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.executescript(EMB_SCHEMA)
    return conn


def save_vec(conn, model, rel_path, vec):
    vec = np.asarray(vec, dtype=np.float32)
    conn.execute("INSERT OR REPLACE INTO emb(model, rel_path, dim, vec) VALUES (?,?,?,?)",
                 (model, rel_path, int(vec.shape[0]), vec.tobytes()))


def embedded_paths(conn, model):
    return {r[0] for r in conn.execute("SELECT rel_path FROM emb WHERE model=?", (model,))}


def mark_failed(lib_conn, emb_conn, rel_path, reason):
    row = lib_conn.execute("SELECT size, mtime FROM tracks WHERE rel_path=?", (rel_path,)).fetchone()
    if row:
        emb_conn.execute("INSERT OR REPLACE INTO failed VALUES(?,?,?,?)", (rel_path, row[0], row[1], reason[:300]))
        emb_conn.commit()


def pending(lib_conn, emb_conn, model):
    """Songs that still need an embedding for `model`: {group_id: (rel_path, duration)}.

    A song counts as done if ANY copy of it is embedded. For the rest, the cheapest-to-read copy that has not
    already failed to decode is chosen, so one damaged file does not block a song that has a good copy.
    """
    have = embedded_paths(emb_conn, model)
    bad = {r[0]: (r[1], r[2]) for r in emb_conn.execute("SELECT rel_path, size, mtime FROM failed")}
    offline = drives.offline_ids(lib_conn)
    groups = {}
    for gid, rel, dur, fmt, size, mtime, gone in lib_conn.execute(
            "SELECT group_id, rel_path, duration, fmt, size, mtime, gone_since FROM tracks"):
        g = groups.setdefault(gid, {"done": False, "cands": []})
        if rel in have:
            g["done"] = True
        elif gone is not None or drives.root_of(rel) in offline:
            continue                                  # cannot be read right now (drive away, or file gone)
        elif bad.get(rel) != (size, mtime):
            g["cands"].append((config.EMBED_RANK.get(fmt, 99), rel, dur))
    return {gid: (min(g["cands"])[1], min(g["cands"])[2])
            for gid, g in groups.items() if not g["done"] and g["cands"]}


@dataclass
class Groups:
    """One row per distinct song (all file copies of a song are merged into one group)."""
    model: str
    gid: np.ndarray        # (n,) group ids
    X: np.ndarray          # (n, d) L2-normalised embeddings
    best_path: list        # rel_path of the copy to play
    title: list
    artist: list
    album: list
    genre: list

    def __len__(self):
        return len(self.gid)

    def label(self, i):
        return f"{self.title[i] or '?'} | {self.artist[i] or '?'} | {self.album[i] or '?'}"


def load_groups(model, lib_conn=None, emb_conn=None, offline=None):
    """`offline`: ids of drives to leave out (default: the ones the library index says are missing). Songs whose
    file is gone, or that live only on an offline drive, are not part of the result."""
    lib_conn = lib_conn or open_lib()
    emb_conn = emb_conn or open_emb()
    vecs = {p: np.frombuffer(b, dtype=np.float32) for p, b in
            emb_conn.execute("SELECT rel_path, vec FROM emb WHERE model=?", (model,))}
    offline = drives.offline_ids(lib_conn) if offline is None else offline
    everything = lib_conn.execute(
        "SELECT group_id, rel_path, is_rep, is_best, title, artist, album, genre, fmt, gone_since FROM tracks "
        "ORDER BY group_id").fetchall()
    by_group, here = {}, {}
    for r in everything:
        by_group.setdefault(r[0], []).append(r)
        if r[9] is None and drives.root_of(r[1]) not in offline:
            here.setdefault(r[0], []).append(r)
    gids, X, best, title, artist, album, genre = [], [], [], [], [], [], []
    for gid, members in here.items():
        # any copy that has an embedding represents the whole song, even one on a drive that is away right now
        with_vec = sorted((m for m in by_group[gid] if m[1] in vecs), key=lambda m: -m[2])
        if not with_vec:
            continue
        bm = max(members, key=lambda m: (m[3], -config.PLAY_RANK.get(m[8], 99)))   # best copy that is here now
        gids.append(gid)
        X.append(vecs[with_vec[0][1]])
        best.append(bm[1])
        title.append(bm[4]); artist.append(bm[5]); album.append(bm[6]); genre.append(bm[7])
    if not X:
        raise SystemExit(f"No songs with embeddings for model '{model}' are available right now (run embed.py, or check the drives).")
    X = np.vstack(X).astype(np.float32)
    X /= np.linalg.norm(X, axis=1, keepdims=True) + 1e-9
    return Groups(model, np.array(gids), X, best, title, artist, album, genre)
