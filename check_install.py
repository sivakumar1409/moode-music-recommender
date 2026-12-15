#!/usr/bin/env python3
"""Checks that everything needed is installed and working. Run after install.sh, or any time something seems off:

  musicrec check              (or: .venv/bin/python check_install.py)
  musicrec check --quick      skip the slow model check (a few minutes on a Pi)

Every line starts with PASS, WARN or FAIL. Exit code is 1 if anything FAILed.
Also: --detect-prefix prints the folder name moOde uses for your library (used by install.sh).
"""
import argparse
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import drives
import config                                           # loads musicrec.env, so this sees the same settings as the services

os.environ["HF_HUB_OFFLINE"] = "1"                       # the services never download anything; prove that works
os.environ.setdefault("HF_HOME", str(config.ROOT / "hf_cache"))
MODEL = os.environ.get("MUSICREC_MODEL", "clap")
levels = []


def report(level, msg, hint=None):
    levels.append(level)
    print(f"{level:5s} {msg}")
    if hint:
        print(f"      -> {hint}")


def sample_rels(n=5, best_only=True):
    """A few songs from the index (or, if there is no index yet, straight from the library folder)."""
    import store
    conn = store.open_lib()
    rows = [r[0] for r in conn.execute("SELECT rel_path FROM tracks WHERE rel_path NOT LIKE '@%'" + (" AND is_best=1" if best_only else ""))]
    if rows:
        return random.Random(5).sample(rows, min(n, len(rows)))
    out = []
    for dp, dn, fn in (os.walk(config.DEFAULT_LIBRARY) if config.DEFAULT_LIBRARY else []):
        out += [str((Path(dp) / f).relative_to(config.DEFAULT_LIBRARY)) for f in fn
                if Path(f).suffix.lower() in config.AUDIO_EXTS and not f.startswith(".")]
        if len(out) >= 50:
            break
    return random.Random(5).sample(out, min(n, len(out)))


def mpd_client():
    from mpd import MPDClient
    c = MPDClient()
    c.timeout = 15
    c.connect(os.environ.get("MPD_HOST", "localhost"), int(os.environ.get("MPD_PORT", "6600")))
    if os.environ.get("MPD_PASSWORD"):
        c.password(os.environ["MPD_PASSWORD"])
    return c


def detect_prefix(c, rels):
    """Find which folder name MPD uses for the library by searching for a few known files."""
    found = set()
    for rel in rels:
        for hit in c.search("file", rel):
            uri = hit.get("file", "")
            if uri == rel:
                found.add("")
            elif uri.endswith("/" + rel):
                found.add(uri[:-len(rel) - 1])
    return found.pop() if len(found) == 1 else None


def check_packages():
    for mod in ("numpy", "mutagen", "mpd", "torch", "transformers"):
        try:
            m = __import__(mod)
            report("PASS", f"python package {mod} {getattr(m, '__version__', '')}".strip())
        except Exception as e:
            report("FAIL", f"python package {mod} cannot be imported ({e})", "re-run install.sh")
    for tool in ("ffmpeg", "ffprobe"):
        report("PASS" if shutil.which(tool) else "FAIL", f"{tool} {'found' if shutil.which(tool) else 'missing'}",
               None if shutil.which(tool) else "sudo apt install ffmpeg")


def check_library():
    lib = config.DEFAULT_LIBRARY
    if lib is None:
        report("PASS", "no main music folder set: music on mounted drives (USB, NAS) is found automatically")
    elif not lib.is_dir():
        return report("FAIL", f"music folder not found: {lib}", "set MUSICREC_LIBRARY in musicrec.env")
    else:
        report("PASS", f"music folder readable: {lib}")
    import store
    lc, ec = store.open_lib(), store.open_emb()
    tracks = lc.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    songs = lc.execute("SELECT COUNT(DISTINCT group_id) FROM tracks").fetchone()[0]
    if not tracks:
        return report("WARN", "library index is empty", "copy data/ from the Mac, or run: musicrec update")
    report("PASS", f"library index: {tracks} files, {songs} distinct songs")
    n = ec.execute("SELECT COUNT(*) FROM emb WHERE model=?", (MODEL,)).fetchone()[0]
    pend = len(store.pending(lc, ec, MODEL))
    if n == 0:
        report("WARN", f"no '{MODEL}' embeddings yet", "copy data/ from the Mac (fast), or run: musicrec update (slow)")
    else:
        report("PASS" if pend == 0 else "WARN", f"{n} songs embedded, {pend} still waiting",
               None if pend == 0 else "the scheduled job will embed them; or run: musicrec update")


def check_model(quick):
    if quick:
        return report("WARN", "model check skipped (--quick)")
    try:
        import numpy as np
        import audio
        import embed
        import store
        t0 = time.time()
        emb = embed.Embedder(MODEL)
        report("PASS", f"model '{MODEL}' loads offline from the local copy ({time.time() - t0:.0f}s)")
        rng = np.random.default_rng(0)
        windows = [(rng.normal(size=int(config.WINDOW_SECONDS * emb.sr)) * 0.05).astype("float32") for _ in range(3)]
        t0 = time.time()
        v = emb.embed(windows)
        per_song = time.time() - t0
        ok = v.ndim == 1 and abs(float((v ** 2).sum()) - 1) < 1e-3
        report("PASS" if ok else "FAIL", f"model produces a {v.shape[0]}-number embedding in {per_song:.1f}s per song (model only)")
    except Exception as e:
        return report("FAIL", f"model check failed: {e}", "run install.sh again (it downloads the model)")
    # does THIS machine produce the same numbers the Mac stored? (different library versions could differ)
    try:
        lc, ec = store.open_lib(), store.open_emb()
        roots = drives.load_roots(lc)
        if config.DEFAULT_LIBRARY:
            roots[""] = config.DEFAULT_LIBRARY
        for rel, blob in ec.execute("SELECT rel_path, vec FROM emb WHERE model=? LIMIT 20", (MODEL,)):
            path = drives.resolve(rel, roots)
            if path is not None and path.is_file():
                dur = (lc.execute("SELECT duration FROM tracks WHERE rel_path=?", (rel,)).fetchone() or [0])[0]
                t0 = time.time()
                mine = emb.embed(audio.load_windows(path, dur, emb.sr))
                theirs = np.frombuffer(blob, dtype=np.float32)
                cos = float(mine @ (theirs / np.linalg.norm(theirs)))
                level = "PASS" if cos > 0.98 else ("WARN" if cos > 0.9 else "FAIL")
                report(level, f"re-embedding a stored song gives the same result (similarity {cos:.4f}, "
                              f"{time.time() - t0:.0f}s in total per song)",
                       None if level == "PASS" else "embeddings from different library versions are mixed; "
                                                    "re-embed everything on one machine")
                return
        report("WARN", "consistency check skipped: no embedded song found in the music folder")
    except Exception as e:
        report("WARN", f"consistency check could not run: {e}")


def check_server():
    port = os.environ.get("MUSICREC_PORT", "8780")
    try:
        import json
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
            h = json.load(r)
        report("PASS" if h.get("ok") else "WARN", f"the musicrec program is up ({h.get('songs', 0)} songs loaded)",
               None if h.get("ok") else "it has no embeddings yet; it loads them by itself once they exist")
    except Exception:
        report("WARN", "the musicrec program is not answering", "sudo systemctl status musicrec")


def check_mpd():
    host = os.environ.get("MPD_HOST")
    if not host:
        return report("WARN", "MPD_HOST not set; the moOde helper is not configured")
    prefix = os.environ.get("MPD_PREFIX", "").strip("/")
    try:
        c = mpd_client()
        report("PASS", f"connected to moOde's MPD at {host}")
    except Exception as e:
        return report("FAIL", f"cannot connect to MPD at {host}: {e}",
                      "check MPD_HOST / MPD_PORT; in moOde, MPD must accept connections from other machines")
    rels = sample_rels(5)
    if not rels:
        return report("WARN", "no songs available to test the folder name")
    ok = 0
    for rel in rels:
        uri = f"{prefix}/{rel}" if prefix else rel
        try:
            ok += uri in {e["file"] for e in c.lsinfo(os.path.dirname(uri)) if "file" in e}
        except Exception:
            pass
    if ok >= len(rels) - 1:
        report("PASS", f"moOde finds {ok} of {len(rels)} sample songs under MPD_PREFIX='{prefix}'")
    else:
        guess = detect_prefix(c, rels)
        report("FAIL", f"moOde finds only {ok} of {len(rels)} sample songs under MPD_PREFIX='{prefix}'",
               f"it looks like the right value is MPD_PREFIX=\"{guess}\" (edit musicrec.env, then: sudo systemctl restart musicrec)"
               if guess is not None else "set MPD_PREFIX to the library's folder name as shown in moOde, e.g. NAS/Music")


def check_services():
    if not shutil.which("systemctl"):
        return
    for unit, want in (("musicrec", True), ("musicrec-update.timer", False)):
        state = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
        report("PASS" if state == "active" else "WARN", f"service {unit}: {state}",
               None if state == "active" else (f"sudo systemctl enable --now {unit}"))


def check_alias():
    """The address with no port number (http://deeper.local/): the web server rule, then the name announcement."""
    name = os.environ.get("MUSICREC_ALIAS", "deeper").strip()
    if not name:
        return
    if not shutil.which("nginx"):
        return report("WARN", f"http://{name}.local/ is not set up: moOde's web server (nginx) was not found",
                      "the player is still at http://<this Pi>:" + os.environ.get("MUSICREC_PORT", "8780") + "/")
    try:
        req = urllib.request.Request("http://127.0.0.1/health", headers={"Host": f"{name}.local"})
        with urllib.request.urlopen(req, timeout=5) as r:
            ok = b'"ok"' in r.read()
    except Exception:
        ok = False
    report("PASS" if ok else "WARN", f"the web server sends {name}.local to the player" if ok else
           f"the web server does not send {name}.local to the player",
           None if ok else "re-run the installer (it rewrites the rule), or: sudo bash deploy/alias.sh setup " + name + " "
           + os.environ.get("MUSICREC_PORT", "8780"))
    if shutil.which("systemctl"):
        state = subprocess.run(["systemctl", "is-active", "musicrec-alias"], capture_output=True, text=True).stdout.strip()
        report("PASS" if state == "active" else "WARN", f"service musicrec-alias (announces {name}.local): {state}",
               None if state == "active" else "sudo apt install avahi-utils, then re-run the installer")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--detect-prefix", action="store_true")
    args = ap.parse_args()
    if args.detect_prefix:
        try:
            p = detect_prefix(mpd_client(), sample_rels(5))
        except Exception as e:
            print(f"PREFIX_ERROR {e}")
            return 1
        print("PREFIX_NOT_FOUND" if p is None else f"PREFIX={p}")
        return 0
    check_packages()
    check_library()
    check_model(args.quick)
    check_server()
    check_mpd()
    check_services()
    check_alias()
    print(f"\n{levels.count('PASS')} passed, {levels.count('WARN')} warnings, {levels.count('FAIL')} failed")
    return 1 if "FAIL" in levels else 0


if __name__ == "__main__":
    sys.exit(main())
