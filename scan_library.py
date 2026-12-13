#!/usr/bin/env python3
"""Index the music library into data/library.sqlite.

Incremental: only new or changed files are read, so the Raspberry Pi can re-run this
whenever you add songs. Copies of the same song in different formats (FLAC + MP3 + WAV)
are merged into one "group" so each song is embedded and recommended once.
"""
import argparse
import json
import os
import re
import subprocess
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import config
import drives
import store

try:
    import mutagen
except ImportError:  # the ffprobe fallback still works
    mutagen = None


def norm_title(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"^\s*\d{1,3}\s*[-_.)]*\s*", "", s)      # leading track number
    s = re.sub(r"[\(\[].*?[\)\]]", " ", s)                # (remastered), [FLAC] ...
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    # CD rips often have placeholder names ("Track 9"); those say nothing about which song it is,
    # so they must never be used to merge files.
    if re.fullmatch(r"(audio\s*)?(track|title|song|untitled|unknown)?\s*(no)?\s*\d*", s):
        return ""
    return s


def first(v):
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return str(v).strip() if v not in (None, "") else None


def ffprobe_info(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60).stdout
        fmt = json.loads(out).get("format", {})
        tags = {k.lower(): v for k, v in fmt.get("tags", {}).items()}
        return float(fmt.get("duration") or 0), tags
    except Exception:
        return 0.0, {}


def read_one(args):
    root, rel, db_rel = args          # rel = path inside the drive; db_rel = the song's name in the index
    path = root / rel
    try:
        st = path.stat()
    except OSError:                    # moved or deleted while the scan was running, or a name the share cannot serve
        return None
    duration, tags = 0.0, {}
    if mutagen is not None and path.suffix.lower() not in (".dff", ".dsf"):
        try:
            f = mutagen.File(path, easy=True)
            if f is not None:
                duration = float(getattr(f.info, "length", 0) or 0)
                tags = {k.lower(): v for k, v in (f.tags or {}).items()}
        except Exception:
            pass
    if not duration or not tags:
        d2, t2 = ffprobe_info(path)
        duration = duration or d2
        tags = tags or t2
    stem = Path(rel).stem
    title = first(tags.get("title")) or stem
    return dict(
        rel_path=db_rel, fmt=path.suffix.lower().lstrip("."), size=st.st_size, mtime=st.st_mtime,
        duration=duration, title=title, artist=first(tags.get("artist")) or first(tags.get("albumartist")),
        album=first(tags.get("album")) or Path(rel).parent.name, genre=first(tags.get("genre")),
        year=first(tags.get("date")) or first(tags.get("year")),
        dup_key=norm_title(title) or norm_title(stem) or db_rel,
    )


def assign_groups(conn):
    """Merge copies of the same song: same normalised title and duration within a tolerance."""
    raw = conn.execute("SELECT rel_path, title, duration, fmt FROM tracks").fetchall()
    # recomputed every time, so improving norm_title() needs no rescan
    rows = [(rel, norm_title(title) or norm_title(Path(rel).stem) or rel, dur, fmt) for rel, title, dur, fmt in raw]
    conn.executemany("UPDATE tracks SET dup_key=? WHERE rel_path=?", [(r[1], r[0]) for r in rows])
    by_key = {}
    for r in rows:
        by_key.setdefault(r[1], []).append(r)
    gid, assign = 0, {}
    for key, members in by_key.items():
        members.sort(key=lambda m: m[2] or 0)
        cluster, last = [], None
        for m in members:
            if last is not None and abs((m[2] or 0) - last) > config.DUP_DURATION_TOLERANCE:
                gid += 1
                cluster = []
            cluster.append(m)
            assign[m[0]] = (gid, cluster)
            last = m[2] or 0
        gid += 1
    groups = {}
    for rel, (g, _) in assign.items():
        groups.setdefault(g, []).append(rel)
    fmt = {r[0]: r[3] for r in rows}
    updates = []
    for g, rels in groups.items():
        rep = min(rels, key=lambda p: (config.EMBED_RANK.get(fmt[p], 99), p))
        best = min(rels, key=lambda p: (config.PLAY_RANK.get(fmt[p], 99), p))
        for p in rels:
            updates.append((g, int(p == rep), int(p == best), p))
    conn.executemany("UPDATE tracks SET group_id=?, is_rep=?, is_best=? WHERE rel_path=?", updates)
    conn.commit()
    return len(groups)


def walk_root(root, rid, known, min_age):
    """-> (every audio file in this drive as index names, [(root, inner path, index name)] still to read, too_new)"""
    on_disk, todo, too_new = set(), [], 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.startswith(".") or Path(fn).suffix.lower() not in config.AUDIO_EXTS:
                continue
            rel = (Path(dirpath) / fn).relative_to(root)
            db_rel = drives.make_rel(rid, str(rel))
            on_disk.add(db_rel)
            try:
                st = (root / rel).stat()
            except OSError:
                continue
            if known.get(db_rel) != (st.st_size, st.st_mtime):
                if time.time() - st.st_mtime < min_age:
                    too_new += 1                       # picked up on a later run, once it has settled
                    continue
                todo.append((root, rel, db_rel))
    return on_disk, todo, too_new


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=config.DEFAULT_LIBRARY, help="main library folder on this machine")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--min-age", type=float, default=0,
                    help="ignore files modified in the last N seconds (they may still be copying or downloading)")
    ap.add_argument("--prune", action="store_true", help="drop index rows whose files no longer exist, right away")
    args = ap.parse_args()
    root = args.root
    now = time.time()
    st = drives.settings()

    conn = store.open_lib()
    known = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT rel_path, size, mtime FROM tracks")}
    known_by_root = {}
    for rel in known:
        known_by_root.setdefault(drives.root_of(rel), []).append(rel)

    # which drives to look at: the main library, the ones seen before, and any new one that is mounted now
    wanted = {}                                                       # id -> path
    if root is not None and (root.is_dir() or known_by_root.get("")):
        wanted[""] = root
    for rid, path in drives.load_roots(conn).items():
        if rid:
            wanted[rid] = path
    for path, rid in drives.candidates(root):
        if any(os.path.realpath(path) == os.path.realpath(p) for p in wanted.values()):
            continue                                                  # already known
        if rid in wanted:
            if drives.is_online(wanted[rid]):                         # same name, another drive: give it its own id
                n = 2
                while f"{rid}-{n}" in wanted:
                    n += 1
                rid = f"{rid}-{n}"
            # else: the same drive back under another mount point; it keeps its id and songs
        wanted[rid] = path
    if not wanted:
        if root is None:
            print("no main library folder is set and no drives are mounted yet: nothing to index")
            return
        raise SystemExit(f"Library folder not found: {root}")

    on_disk_all, todo, too_new = set(), [], 0
    status = {}                                                       # id -> online?
    for rid, path in wanted.items():
        label = "main library" if not rid else f"drive '{rid}'"
        if not drives.is_online(path, primary=(rid == "")):
            status[rid] = False
            if rid == "" or rid in drives.load_roots(conn):
                print(f"{label} ({path}) is not available right now; its songs are skipped until it is back")
            continue
        found, t, tn = walk_root(Path(path), rid, known, args.min_age)
        if not found and (known_by_root.get(rid) or rid):
            # mounted but showing no music at all: a half-mounted share, not a deleted library
            status[rid] = False
            if known_by_root.get(rid) or rid in drives.load_roots(conn):
                print(f"{label} ({path}) shows no audio files; treating it as away, nothing is deleted")
            continue
        status[rid] = True
        drives.register(conn, rid, path, now, primary=(rid == ""))
        on_disk_all |= found
        todo += t
        too_new += tn
        gone = [p for p in known_by_root.get(rid, []) if p not in found]
        if args.prune:
            conn.executemany("DELETE FROM tracks WHERE rel_path=?", [(p,) for p in gone])
            if gone:
                print(f"pruned {len(gone)} missing files from the {label}")
        else:
            conn.executemany("UPDATE tracks SET gone_since=COALESCE(gone_since, ?) WHERE rel_path=?",
                             [(now, p) for p in gone])
            if gone:
                print(f"{len(gone)} files are gone from the {label}; they are skipped and dropped after "
                      f"{st['missing_days']:g} days")
        back = [p for p in found if p in known]
        conn.executemany("UPDATE tracks SET gone_since=NULL WHERE rel_path=? AND gone_since IS NOT NULL",
                         [(p,) for p in back])
        print(f"{label}: {len(found)} audio files")
    for rid, ok in status.items():
        drives.mark_status(conn, rid, ok, now)
    print(f"{len(on_disk_all)} audio files on disk, {len(todo)} new or changed"
          + (f", {too_new} too recent to read yet" if too_new else ""))

    cols = "rel_path fmt size mtime duration title artist album genre year dup_key".split()
    with ThreadPoolExecutor(args.workers) as ex:
        skipped = 0
        for i, rec in enumerate(ex.map(read_one, todo), 1):
            if rec is None:
                skipped += 1
                continue
            conn.execute(f"INSERT OR REPLACE INTO tracks({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                         [rec[c] for c in cols])
            if i % 500 == 0:
                conn.commit()
                print(f"  read {i}/{len(todo)}", flush=True)
        if skipped:
            print(f"  {skipped} files could not be read (moved or deleted during the scan?); the next scan tries them again")
    purged = drives.purge(conn, now, st["missing_days"])
    if any(purged.values()):
        print("dropped from the index after being away too long: " + ", ".join(f"{k} {v}" for k, v in purged.items()
                                                                              if v))
    conn.execute("INSERT OR REPLACE INTO meta VALUES('last_root', ?)", (str(root or ""),))
    n_groups = assign_groups(conn)
    n_tracks = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    print(f"index: {n_tracks} files -> {n_groups} distinct songs")
    for fmt, n in conn.execute("SELECT fmt, COUNT(*) FROM tracks GROUP BY fmt ORDER BY 2 DESC"):
        print(f"  {fmt:5s} {n}")


if __name__ == "__main__":
    main()
