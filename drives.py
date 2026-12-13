"""Music on more than one drive: the main library folder plus every drive or share that is mounted on the machine.

  * The main library (MUSICREC_LIBRARY) keeps plain paths as song names, exactly as before ("root id" = "").
  * Every other drive found by `detect()` is a "root" with an id (its folder name, e.g. "MYUSB"); its songs are named
    "@MYUSB/<path inside the drive>", so the same path on two drives can never clash.
  * A root is "online" while its folder is a healthy, non-empty (and, by default, really mounted) folder. Songs on an
    offline root are skipped by the recommender and never deleted straight away. If a root stays offline for
    MUSICREC_MISSING_DAYS (30) its songs are dropped from the index; embeddings are kept, so a drive that comes back
    later is recognised without embedding again.

Settings (environment): MUSICREC_AUTO_DRIVES (1), MUSICREC_DRIVE_DIRS ("/media:/mnt/NAS:/mnt"),
MUSICREC_REQUIRE_MOUNT (1: a folder only counts as a drive if it is a mount point), MUSICREC_MISSING_DAYS (30).
"""
import os
import re
import time
from pathlib import Path

import config

ROOTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS roots(
  id TEXT PRIMARY KEY,         -- '' for the main library, otherwise the drive's folder name
  path TEXT, kind TEXT,        -- kind: primary | usb | nas | other
  first_seen REAL, last_seen REAL, missing_since REAL
);
"""


def settings():
    e = os.environ.get
    return {
        "auto": e("MUSICREC_AUTO_DRIVES", "1").strip().lower() not in ("0", "no", "false", "off", ""),
        "dirs": [d for d in e("MUSICREC_DRIVE_DIRS", "/media:/mnt/NAS:/mnt").split(":") if d],
        "require_mount": e("MUSICREC_REQUIRE_MOUNT", "1").strip().lower() not in ("0", "no", "false", "off"),
        "missing_days": float(e("MUSICREC_MISSING_DAYS", "30")),
        # drives named by hand: MUSICREC_EXTRA_DRIVES="Nas=/Volumes/media/music;Usb1=/Volumes/Usb1"  (id=folder, ';' between)
        "extra": [tuple(x.split("=", 1)) for x in e("MUSICREC_EXTRA_DRIVES", "").split(";") if "=" in x],
    }


def ensure_schema(conn):
    conn.executescript(ROOTS_SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(tracks)")}
    if "gone_since" not in have:                       # a file that vanished from a healthy drive (kept for a while)
        conn.execute("ALTER TABLE tracks ADD COLUMN gone_since REAL")
    conn.commit()


# ------------------------------------------------------------------------------------------------ names
def root_of(rel):
    """'@MYUSB/a/b.flac' -> 'MYUSB';  'a/b.flac' (main library) -> ''."""
    if rel and rel.startswith("@") and "/" in rel:
        return rel[1:rel.index("/")]
    return ""


def split_rel(rel):
    """-> (root id, path inside that root)"""
    if rel and rel.startswith("@") and "/" in rel:
        i = rel.index("/")
        return rel[1:i], rel[i + 1:]
    return "", rel


def make_rel(root_id, inner):
    return f"@{root_id}/{inner}" if root_id else inner


def resolve(rel, roots):
    """Path of a song on this machine. `roots` = {id: Path}, with '' for the main library."""
    rid, inner = split_rel(rel)
    base = roots.get(rid)
    return (base / inner) if base is not None else None


def load_roots(conn):
    """{id: Path} of every root we know about (online or not)."""
    out = {}
    try:
        for rid, path in conn.execute("SELECT id, path FROM roots"):
            out[rid] = Path(path)
    except Exception:
        pass
    return out


def offline_ids(conn):
    try:
        return {r[0] for r in conn.execute("SELECT id FROM roots WHERE missing_since IS NOT NULL")}
    except Exception:
        return set()


def unavailable(rel, offline, gone=()):
    return root_of(rel) in offline or rel in gone


# ------------------------------------------------------------------------------------------------ probing
def is_online(path, primary=False):
    """True if the folder is there, has something in it and (for an auto-detected drive) is really mounted.
    A share that is offline usually leaves an empty folder behind: that must never look like 'all songs deleted'."""
    p = str(path)
    try:
        if not os.path.isdir(p):
            return False
        named = any(os.path.realpath(f.strip()) == os.path.realpath(p) for _, f in settings()["extra"])
        if not primary and not named and settings()["require_mount"] and not os.path.ismount(p):
            return False
        with os.scandir(p) as it:
            return next(it, None) is not None
    except OSError:
        return False


def kind_of(path):
    p = str(path)
    if p.startswith("/media/"):
        return "usb"
    if p.startswith("/mnt/NAS/"):
        return "nas"
    return "other"


def player_prefix(rid, conn_or_kinds):
    """moOde's name for a root's folder: USB/<name> or NAS/<name>; None if it has no such name (then the helper
    relies on matching by album folder and file name)."""
    kinds = conn_or_kinds if isinstance(conn_or_kinds, dict) else kinds_of(conn_or_kinds)
    k = kinds.get(rid)
    return f"USB/{rid}" if k == "usb" else f"NAS/{rid}" if k == "nas" else None


def kinds_of(conn):
    try:
        return {rid: kind for rid, kind in conn.execute("SELECT id, kind FROM roots")}
    except Exception:
        return {}


def _clean_id(name):
    return re.sub(r"[/@\s]+", "_", name).strip("_.") or "drive"


def candidates(primary_root):
    """Folders that look like a drive or share: [(Path, id)], never the main library or anything inside/around it."""
    s = settings()
    prim = os.path.realpath(str(primary_root)) if primary_root else None
    out, seen = [], set()
    for rid, folder in s["extra"]:                       # drives named by hand always count (no mount-point check)
        rid, folder = _clean_id(rid.strip()), folder.strip()
        rp = os.path.realpath(folder)
        if rid and os.path.isdir(folder) and rp not in seen and not (prim and rp == prim):
            seen.add(rp)
            out.append((Path(folder), rid))
    if not s["auto"]:
        return out
    parents = {os.path.realpath(d) for d in s["dirs"]}
    for d in s["dirs"]:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            p = os.path.join(d, name)
            rp = os.path.realpath(p)
            if name.startswith(".") or name == "lost+found" or not os.path.isdir(p) or rp in parents or rp in seen:
                continue
            if prim and (rp == prim or prim.startswith(rp + os.sep) or rp.startswith(prim + os.sep)):
                continue                                # the main library is already indexed
            if any(rp.startswith(o + os.sep) or o.startswith(rp + os.sep) for o in seen):
                continue                                # one drive inside another
            if s["require_mount"] and not os.path.ismount(p):
                continue                                # an empty mount-point folder of a share that is offline
            seen.add(rp)
            out.append((Path(p), _clean_id(name)))
    return out


def register(conn, rid, path, now=None, primary=False):
    now = now or time.time()
    conn.execute("INSERT OR IGNORE INTO roots(id, path, kind, first_seen) VALUES(?,?,?,?)",
                 (rid, str(path), "primary" if primary else kind_of(path), now))
    kind = "primary" if primary else kind_of(path)
    conn.execute("UPDATE roots SET path=?, kind=? WHERE id=? AND (path != ? OR kind != ?)",
                 (str(path), kind, rid, str(path), kind))


def mark_status(conn, rid, online, now=None):
    now = now or time.time()
    if online:      # written only when something changes, so watchers that follow the file's date are not woken up
        conn.execute("UPDATE roots SET last_seen=?, missing_since=NULL WHERE id=? AND "
                     "(missing_since IS NOT NULL OR last_seen IS NULL OR last_seen < ?)", (now, rid, now - 6 * 3600))
    else:
        conn.execute("UPDATE roots SET missing_since=COALESCE(missing_since, ?) WHERE id=?", (now, rid))
    conn.commit()


def purge(conn, now, days):
    """Drop what has been unavailable for more than `days`: files gone from a drive that is still there, and every
    song of a drive that has stayed away. Embeddings are kept on purpose, so nothing needs embedding again if the
    drive returns."""
    cutoff = now - days * 86400
    out = {"files": 0, "drives": 0, "drive files": 0}
    out["files"] = conn.execute("DELETE FROM tracks WHERE gone_since IS NOT NULL AND gone_since < ?", (cutoff,)).rowcount
    for rid, in conn.execute("SELECT id FROM roots WHERE id != '' AND missing_since IS NOT NULL AND missing_since < ?",
                             (cutoff,)).fetchall():
        out["drive files"] += conn.execute("DELETE FROM tracks WHERE substr(rel_path, 1, ?) = ?",
                                           (len(rid) + 2, f"@{rid}/")).rowcount
        conn.execute("DELETE FROM roots WHERE id=?", (rid,))
        out["drives"] += 1
    conn.commit()
    return out


def refresh_status(conn, primary_root=None, now=None):
    """Probe every known root and record when it was last seen / since when it has been missing. Cheap (one
    directory listing each). Returns the set of offline ids."""
    now = now or time.time()
    ensure_schema(conn)
    if primary_root is not None:
        register(conn, "", primary_root, now, primary=True)
    off = set()
    for rid, path in conn.execute("SELECT id, path FROM roots").fetchall():
        online = is_online(path, primary=(rid == ""))
        mark_status(conn, rid, online, now)
        if not online:
            off.add(rid)
    return off


def overview(conn):
    """For the control page: [{id, path, kind, online, songs, since}]"""
    out = []
    try:
        rows = conn.execute("SELECT id, path, kind, last_seen, missing_since FROM roots ORDER BY id").fetchall()
        counts = {}
        for (rel,) in conn.execute("SELECT rel_path FROM tracks"):
            rid = root_of(rel)
            counts[rid] = counts.get(rid, 0) + 1
    except Exception:
        return []
    for rid, path, kind, seen, missing in rows:
        out.append({"id": rid or "(main library)", "path": path, "kind": kind, "online": missing is None,
                    "files": counts.get(rid, 0), "last_seen": seen, "missing_since": missing})
    return out
