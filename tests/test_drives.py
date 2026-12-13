#!/usr/bin/env python3
"""Tests of the multi-drive support (drives.py + scan + store + server + helper names), with tiny real wav files
in a scratch folder. Nothing outside the scratch folder is touched.

  python tests/test_drives.py
"""
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="drives-"))
os.environ.update(MUSICREC_DATA=str(TMP / "data"), MUSICREC_DB=str(TMP / "data" / "library.sqlite"),
                  MUSICREC_EMB_DB=str(TMP / "data" / "embeddings.sqlite"), MUSICREC_REQUIRE_MOUNT="0",
                  MUSICREC_DRIVE_DIRS=str(TMP / "media"), MUSICREC_LIBRARY=str(TMP / "main"),
                  MUSICREC_ENV="/nonexistent", MUSICREC_AUTO_DRIVES="1")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import numpy as np  # noqa: E402
import config  # noqa: E402
import drives  # noqa: E402
import store  # noqa: E402

passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def wav(path, seconds, tone):
    path.parent.mkdir(parents=True, exist_ok=True)
    w = wave.open(str(path), "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
    w.writeframes(b"".join(struct.pack("<h", (i * tone) % 2000 - 1000) for i in range(8000 * seconds)))
    w.close()


def scan():
    r = subprocess.run([sys.executable, str(ROOT / "scan_library.py"), "--root", str(TMP / "main")],
                       capture_output=True, text=True, cwd=ROOT, env=os.environ.copy())
    if r.returncode:
        raise AssertionError("scan failed: " + r.stdout + r.stderr)
    return r.stdout


def lib():
    return store.open_lib()


def embed_all():
    """stand-in for embed.py: a vector for every song's designated copy that has none yet"""
    L, E = lib(), store.open_emb()
    n = 0
    for gid, (rel, _dur) in store.pending(L, E, "fake").items():
        v = np.random.default_rng(gid).normal(size=16).astype(np.float32)
        store.save_vec(E, "fake", rel, v / np.linalg.norm(v))
        n += 1
    E.commit()
    return n


def titles(g):
    return sorted(g.title)


def main():
    (TMP / "away").mkdir()
    print("finding and indexing drives")
    wav(TMP / "main/Album A/01 - One.wav", 3, 3)
    wav(TMP / "main/Album A/02 - Two.wav", 4, 5)
    wav(TMP / "media/USB1/Album B/01 - Three.wav", 5, 7)
    wav(TMP / "media/USB1/Album A/01 - One.wav", 3, 3)            # the same song as on the main library
    (TMP / "media/EMPTY").mkdir(parents=True)
    out = scan()
    L = lib()
    rels = sorted(r[0] for r in L.execute("SELECT rel_path FROM tracks"))
    check(rels == ["@USB1/Album A/01 - One.wav", "@USB1/Album B/01 - Three.wav", "Album A/01 - One.wav",
                   "Album A/02 - Two.wav"], "songs on the main library keep plain names, other drives get '@drive/'")
    roots = {r[0]: r[1:] for r in L.execute("SELECT id, path, kind, missing_since FROM roots")}
    check(set(roots) == {"", "USB1"} and roots["USB1"][2] is None, "the drive is registered, and online")
    check("EMPTY" not in roots, "a mount with no music is not registered")
    check(L.execute("SELECT COUNT(DISTINCT group_id) FROM tracks").fetchone()[0] == 3,
          "the same song on two drives is merged into one")
    check(drives.resolve("@USB1/Album B/01 - Three.wav", drives.load_roots(L)) ==
          TMP / "media/USB1/Album B/01 - Three.wav", "a song name resolves to its file on the right drive")
    check(embed_all() == 3, "one embedding per song (not per copy)")
    g = store.load_groups("fake")
    check(len(g) == 3, "all three songs are recommendable")
    check(embed_all() == 0, "a second run has nothing to embed")

    print("a drive is unplugged")
    shutil.move(TMP / "media/USB1", TMP / "away/USB1")
    L = lib()
    off = drives.refresh_status(L, TMP / "main")
    check(off == {"USB1"}, "noticed within one probe")
    g = store.load_groups("fake")
    check(len(g) == 2 and all(not p.startswith("@USB1/") for p in g.best_path),
          "its songs are skipped; the song that also exists on the main library stays, playing the copy that is there")
    out = scan()
    check("not available" in out, "the scan says the drive is away")
    L = lib()
    check(L.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 4, "nothing was deleted from the index")
    wav(TMP / "main/Album C/01 - Four.wav", 3, 11)
    scan()
    check(set(store.pending(lib(), store.open_emb(), "fake")) and embed_all() == 1,
          "new songs on the main library are still picked up while the drive is away")

    print("the drive comes back")
    shutil.move(TMP / "away/USB1", TMP / "media/USB1")
    off = drives.refresh_status(lib(), TMP / "main")
    check(off == set(), "noticed within one probe")
    g = store.load_groups("fake")
    check(len(g) == 4, "its songs are back at once")
    scan()
    check(store.pending(lib(), store.open_emb(), "fake") == {}, "and nothing needed embedding again")

    print("a share that mounts empty")
    shutil.rmtree(TMP / "media/USB1")
    (TMP / "media/USB1").mkdir()
    out = scan()
    check("treating it as away" in out or "not available" in out, "an empty folder is not read as 'everything deleted'")
    check(lib().execute("SELECT COUNT(*) FROM tracks WHERE rel_path LIKE '@USB1/%'").fetchone()[0] == 2,
          "the index still holds its songs")
    check("USB1" in drives.offline_ids(lib()), "the drive counts as away")
    shutil.rmtree(TMP / "media/USB1")
    wav(TMP / "media/USB1/Album B/01 - Three.wav", 5, 7)
    wav(TMP / "media/USB1/Album A/01 - One.wav", 3, 3)
    scan()
    check("USB1" not in drives.offline_ids(lib()), "back when the music is back")

    print("a file deleted from a drive that is still there")
    (TMP / "main/Album A/02 - Two.wav").unlink()
    out = scan()
    L = lib()
    check(L.execute("SELECT gone_since FROM tracks WHERE rel_path='Album A/02 - Two.wav'").fetchone()[0] is not None,
          "it is marked as gone, not deleted yet")
    check("02 - Two" not in titles(store.load_groups("fake")), "and skipped by the recommender")
    emb_before = store.open_emb().execute("SELECT COUNT(*) FROM emb").fetchone()[0]
    L.execute("UPDATE tracks SET gone_since=? WHERE rel_path='Album A/02 - Two.wav'", (time.time() - 31 * 86400,))
    L.commit()
    scan()
    check(lib().execute("SELECT COUNT(*) FROM tracks WHERE rel_path='Album A/02 - Two.wav'").fetchone()[0] == 0,
          "after 30 days it is dropped from the index")
    check(store.open_emb().execute("SELECT COUNT(*) FROM emb").fetchone()[0] == emb_before,
          "its embedding is kept")

    print("a drive away for too long")
    shutil.move(TMP / "media/USB1", TMP / "away/USB1")
    drives.refresh_status(lib(), TMP / "main")
    L = lib()
    L.execute("UPDATE roots SET missing_since=? WHERE id='USB1'", (time.time() - 31 * 86400,))
    L.commit()
    out = scan()
    L = lib()
    check(L.execute("SELECT COUNT(*) FROM tracks WHERE rel_path LIKE '@USB1/%'").fetchone()[0] == 0 and
          L.execute("SELECT COUNT(*) FROM roots WHERE id='USB1'").fetchone()[0] == 0,
          "after 30 days its songs and the drive are dropped")
    check(store.open_emb().execute("SELECT COUNT(*) FROM emb").fetchone()[0] == emb_before,
          "embeddings are still kept")
    shutil.move(TMP / "away/USB1", TMP / "media/USB1")
    scan()
    check(lib().execute("SELECT COUNT(*) FROM tracks WHERE rel_path LIKE '@USB1/%'").fetchone()[0] == 2 and
          store.pending(lib(), store.open_emb(), "fake") == {},
          "if it comes back later it is indexed again, with no re-embedding")

    print("the main library itself goes away (a NAS that is down)")
    shutil.move(TMP / "main", TMP / "main.away")
    (TMP / "main").mkdir()                                       # the empty mount point a down share leaves behind
    out = scan()
    check(lib().execute("SELECT COUNT(*) FROM tracks WHERE rel_path NOT LIKE '@%'").fetchone()[0] >= 2 and
          "" in drives.offline_ids(lib()), "its songs stay in the index, marked away")
    g = store.load_groups("fake")
    check(len(g) == 2 and all(x.startswith("@USB1/") for x in g.best_path),
          "the recommender only offers what can play: the songs that have a copy on the other drive")
    shutil.rmtree(TMP / "main")
    shutil.move(TMP / "main.away", TMP / "main")
    scan()
    check("" not in drives.offline_ids(lib()), "and it is back when the share is back")

    print("switching it off, and the drive list")
    cands = drives.candidates(TMP / "main")
    check([i for _, i in cands] == ["EMPTY", "USB1"], "folders under the drive directories are candidates, the main library is not")
    os.environ["MUSICREC_REQUIRE_MOUNT"] = "1"
    check(drives.candidates(TMP / "main") == [], "by default a folder must be a real mount point (a down share's empty folder is not)")
    os.environ["MUSICREC_REQUIRE_MOUNT"] = "0"
    os.environ["MUSICREC_AUTO_DRIVES"] = "0"
    check(drives.candidates(TMP / "main") == [], "MUSICREC_AUTO_DRIVES=0 turns the search off")
    os.environ["MUSICREC_AUTO_DRIVES"] = "1"
    ov = drives.overview(lib())
    check({o["id"] for o in ov} == {"(main library)", "USB1"} and all(o["online"] for o in ov),
          "the control page gets one line per drive")

    print("the helper's names for drives in moOde")
    L = lib()
    L.execute("UPDATE roots SET kind='usb' WHERE id='USB1'")
    L.commit()
    import moode_helper as mh
    dn = mh.DriveNames()
    check(dn.to_rel("USB/USB1/Album B/01 - Three.wav") == "@USB1/Album B/01 - Three.wav", "moOde path -> our name")
    check(dn.to_uri("@USB1/Album B/01 - Three.wav") == "USB/USB1/Album B/01 - Three.wav", "our name -> moOde path")
    check(dn.to_rel("NAS/Nas/x/y.flac") is None and dn.to_uri("Album A/01 - One.wav") is None,
          "paths of the main library are left to the normal prefix rule")

    print("the running program notices a drive within a probe")
    import server
    st = server.State("fake")
    st.reload()
    n_all = len(st.rec.g)
    shutil.move(TMP / "media/USB1", TMP / "away/USB1")
    st.check_drives()
    check(st.offline == {"USB1"}, "the server sees the drive is away")
    check(st.reload() is True and len(st.rec.g) < n_all, "and reloads without its songs")
    shutil.move(TMP / "away/USB1", TMP / "media/USB1")
    st.check_drives()
    st.reload()
    check(len(st.rec.g) == n_all, "and takes them back when it returns")
    print("no main library at all (only drives)")
    nl = TMP / "nolib"
    wav(nl / "media/USB9/Album Z/01 - Zed.wav", 3, 13)
    env = dict(os.environ, MUSICREC_DATA=str(nl / "data"), MUSICREC_DB=str(nl / "data" / "library.sqlite"),
               MUSICREC_EMB_DB=str(nl / "data" / "embeddings.sqlite"), MUSICREC_LIBRARY="",
               MUSICREC_DRIVE_DIRS=str(nl / "media"))
    r = subprocess.run([sys.executable, str(ROOT / "scan_library.py")], capture_output=True, text=True, cwd=ROOT, env=env)
    check(r.returncode == 0, "the scan runs with no main library" + ("" if r.returncode == 0 else ": " + r.stderr[-200:]))
    db = sqlite3.connect(nl / "data" / "library.sqlite")
    check([x[0] for x in db.execute("SELECT rel_path FROM tracks")] == ["@USB9/Album Z/01 - Zed.wav"],
          "the songs on the drive are indexed")
    check({x[0] for x in db.execute("SELECT id FROM roots")} == {"USB9"}, "and there is no main library root")
    shutil.rmtree(nl / "media")
    (nl / "media").mkdir()
    r = subprocess.run([sys.executable, str(ROOT / "scan_library.py")], capture_output=True, text=True, cwd=ROOT, env=env)
    check(r.returncode == 0, "with nothing mounted the scan still ends cleanly")
    r = subprocess.run([sys.executable, "-c", "import config;print(config.DEFAULT_LIBRARY)"], capture_output=True, text=True,
                       cwd=ROOT, env=env)
    check(r.stdout.strip() == "None", "an empty MUSICREC_LIBRARY means no main library (not the current folder)")
    print("a drive named by hand (no mount point, auto-detection off)")
    nm = TMP / "named"
    wav(nm / "share/deep/Album Y/01 - Why.wav", 3, 21)
    env = dict(os.environ, MUSICREC_DATA=str(nm / "data"), MUSICREC_DB=str(nm / "data" / "library.sqlite"),
               MUSICREC_EMB_DB=str(nm / "data" / "embeddings.sqlite"), MUSICREC_LIBRARY="", MUSICREC_AUTO_DRIVES="0",
               MUSICREC_EXTRA_DRIVES=f"Nas={nm / 'share/deep'}")
    r = subprocess.run([sys.executable, str(ROOT / "scan_library.py")], capture_output=True, text=True, cwd=ROOT, env=env)
    check(r.returncode == 0, "the scan runs" + ("" if r.returncode == 0 else ": " + r.stderr[-200:]))
    db = sqlite3.connect(nm / "data" / "library.sqlite")
    check([x[0] for x in db.execute("SELECT rel_path FROM tracks")] == ["@Nas/Album Y/01 - Why.wav"],
          "its songs are named @Nas/... like the Pi's")
    check(db.execute("SELECT missing_since FROM roots WHERE id='Nas'").fetchone()[0] is None, "and it counts as online")
    print("a file that vanishes during the scan")
    import scan_library
    check(scan_library.read_one((TMP, "no/such/file.wav", "@x/no/such/file.wav")) is None,
          "is skipped instead of stopping the scan")
    print(f"\nall {len(passed)} checks passed")
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
