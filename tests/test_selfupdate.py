#!/usr/bin/env python3
"""The self-update: deploy/selfupdate.sh (download, check, back up, install, roll back) and selfupdate.py (what the page shows).
The script is run for real against archives built here (file:// instead of GitHub, a stub instead of install.sh)."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="selfupd-"))
os.environ.update(MUSICREC_DATA=str(TMP / "pydata"), MUSICREC_ENV="/nonexistent")
sys.path.insert(0, str(ROOT))
passed = []


def check(c, m):
    print(("  ok   " if c else "  FAIL ") + m)
    if not c:
        raise AssertionError(m)
    passed.append(m)


def sh(*a, **kw):
    return subprocess.run(a, capture_output=True, text=True, cwd=kw.pop("cwd", None), **kw)


def make_archive(name, marker, drop=()):
    """A git repo with the files the updater insists on, archived like GitHub does (the commit id rides in the header)."""
    r = TMP / ("repo-" + name)
    r.mkdir()
    for f in ("install.sh", "musicrec_app.py", "webui.py", "update.py"):
        if f not in drop:
            (r / f).write_text(f"# {f}\n")
    (r / "MARKER").write_text(marker)
    (r / "deploy").mkdir()
    (r / "deploy" / "selfupdate.sh").write_text("#!/bin/sh\n")
    sh("git", "init", "-q", cwd=r)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A", cwd=r)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name, cwd=r)
    sha = sh("git", "rev-parse", "HEAD", cwd=r).stdout.strip()
    tgz = TMP / (name + ".tgz")
    assert sh("git", "archive", "--format=tar.gz", "--prefix=moode-music-recommender-main/", "-o", str(tgz), "HEAD", cwd=r).returncode == 0
    return tgz, sha


def new_project():
    p = TMP / "project"
    sh("rm", "-rf", str(p))
    (p / "data").mkdir(parents=True)
    (p / ".venv" / "bin").mkdir(parents=True)
    (p / "install.sh").write_text("# OLD\n")
    (p / "MARKER").write_text("old")
    (p / "data" / "embeddings.sqlite").write_text("precious")
    (p / "musicrec.env").write_text('MUSICREC_PORT="8780"\nMPD_HOST="moode.local"\n')
    (p / ".venv" / "bin" / "python").write_text("venv")
    (p / "VERSION").write_text(json.dumps({"sha": "a" * 40, "ref": "main", "at": 1}))
    return p


def run_update(p, url, install="true", extra_env=None):
    env = dict(os.environ, MUSICREC_UPDATE_URL=url, MUSICREC_UPDATE_INSTALL=install, MUSICREC_DATA=str(p / "data"))
    env.pop("MUSICREC_UPDATE_REF", None)
    env.update(extra_env or {})
    r = subprocess.run(["bash", str(ROOT / "deploy" / "selfupdate.sh"), "nobody", str(p)], env=env, capture_output=True, text=True, timeout=60)
    st = json.loads((p / "data" / "selfupdate.json").read_text())
    return r, st


def main():
    print("a good update")
    tgz1, sha1 = make_archive("one", "new-one")
    p = new_project()
    r, st = run_update(p, "file://" + str(tgz1))
    check(r.returncode == 0 and st["ok"] is True and st["phase"] == "done", f"it finishes and says so: {st['message']}")
    check((p / "MARKER").read_text() == "new-one" and (p / "install.sh").read_text() == "# install.sh\n", "the new code is in place")
    check((p / "data" / "embeddings.sqlite").read_text() == "precious", "data/ is untouched")
    check("MPD_HOST" in (p / "musicrec.env").read_text() and (p / ".venv" / "bin" / "python").exists(), "settings and the Python environment are untouched")
    v = json.loads((p / "VERSION").read_text())
    check(v["sha"] == sha1 and v["ref"] == "main", f"the installed version is recorded ({v['sha'][:7]})")
    check(st["from"] == "a" * 40 and st["to"] == sha1, "the state says from which version to which")
    check((p / "data" / "previous-code.tgz").exists(), "the previous code was saved first")
    old = sh("tar", "-xzOf", str(p / "data" / "previous-code.tgz"), "./MARKER").stdout
    check(old == "old", "and it is the code that was installed before")
    check("updated" in (p / "data" / "selfupdate.log").read_text(), "it is logged")

    print("already up to date")
    before = (p / "data" / "previous-code.tgz").stat().st_mtime
    r, st = run_update(p, "file://" + str(tgz1))
    check(st["ok"] is True and "up to date" in st["message"], "the same version again changes nothing")
    check((p / "data" / "previous-code.tgz").stat().st_mtime == before, "(and no needless backup)")

    print("the installer fails: back to the old code")
    tgz2, sha2 = make_archive("two", "new-two")
    r, st = run_update(p, "file://" + str(tgz2), install="false")
    check(st["ok"] is False and st["phase"] == "failed" and "restored" in st["message"], f"failure is reported with the reason: {st['message']}")
    check((p / "MARKER").read_text() == "new-one", "the code that worked before is back")
    check(json.loads((p / "VERSION").read_text())["sha"] == sha1, "and the recorded version did not change")
    check((p / "data" / "embeddings.sqlite").read_text() == "precious", "data still untouched")

    print("bad downloads change nothing")
    bad, _ = make_archive("bad", "bad", drop=("webui.py",))
    p = new_project()
    r, st = run_update(p, "file://" + str(bad))
    check(st["ok"] is False and "missing webui.py" in st["message"] and (p / "MARKER").read_text() == "old", "an archive that lacks a core file is refused")
    junk = TMP / "junk.tgz"
    junk.write_text("this is not an archive")
    r, st = run_update(p, "file://" + str(junk))
    check(st["ok"] is False and "not a valid archive" in st["message"] and (p / "MARKER").read_text() == "old", "a file that is not an archive is refused")
    r, st = run_update(p, "file://" + str(TMP / "nothing-here.tgz"))
    check(st["ok"] is False and "download failed" in st["message"] and (p / "MARKER").read_text() == "old", "a failed download is reported")

    print("only one at a time")
    p = new_project()
    import fcntl
    lock = open(p / "data" / "selfupdate.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    env = dict(os.environ, MUSICREC_UPDATE_URL="file://" + str(tgz1), MUSICREC_UPDATE_INSTALL="true", MUSICREC_DATA=str(p / "data"))
    r = subprocess.run(["bash", str(ROOT / "deploy" / "selfupdate.sh"), "nobody", str(p)], env=env, capture_output=True, text=True, timeout=30)
    check("already running" in r.stdout and (p / "MARKER").read_text() == "old", "a second update while one runs does nothing")
    lock.close()

    print("what the page shows")
    import config
    import selfupdate as su
    config.DATA = TMP / "pydata"
    config.DATA.mkdir(exist_ok=True)
    su.VERSION_FILE = TMP / "project" / "VERSION"
    fake = {"sha": "b" * 40, "message": "Add things", "date": "2026-12-14T00:00:00Z", "ref": "main"}
    su.latest = lambda force=False: fake
    s = su.status()
    check(s["update_available"] is True and s["installed"]["sha"] == "a" * 40 and s["ref"] == "main", "newer commit on GitHub: an update is available")
    fake["sha"] = "a" * 40
    check(su.status()["update_available"] is False, "same commit: up to date")
    su.VERSION_FILE = TMP / "no-version"
    check(su.status()["update_available"] is None and su.status()["installed"] is None, "installed before the updater: version unknown, the page offers the update")
    su.VERSION_FILE = TMP / "project" / "VERSION"
    os.environ["MUSICREC_UPDATE_REF"] = "player-ui"
    check(su.status()["other_branch"] is True, "installed from another branch than the update branch: flagged")
    del os.environ["MUSICREC_UPDATE_REF"]
    (config.DATA / "selfupdate.json").write_text(json.dumps({"phase": "installing", "message": "x", "started": 1, "updated": time.time()}))
    check(su.status()["running"] is True and su.last_run()["phase"] == "installing", "a fresh unfinished state means it is running")
    (config.DATA / "selfupdate.json").write_text(json.dumps({"phase": "installing", "message": "x", "started": 1, "updated": time.time() - 7200}))
    check(su.status()["running"] is False and su.last_run()["ok"] is False, "an old unfinished state is a run that died, not 'running'")
    ok, msg = su.start(embedder_running=True)
    check(not ok, "starting is refused here (no service setup / embedder running)")
    su.SYSTEMCTL = "/bin/true"
    orig_isdir = os.path.isdir
    os.path.isdir = lambda x: True if x == "/run/systemd/system" else orig_isdir(x)
    ok, msg = su.start(embedder_running=True)
    check(not ok and "embedder is running" in msg, "an update is not started while the embedder runs")
    (config.DATA / "selfupdate.json").write_text(json.dumps({"phase": "installing", "message": "x", "started": 1, "updated": time.time()}))
    ok, msg = su.start()
    check(not ok and "already running" in msg, "nor a second one while one runs")
    (config.DATA / "selfupdate.json").unlink()
    os.path.isdir = orig_isdir

    print("through the web server")
    import webui
    srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    j = json.loads(urllib.request.urlopen(base + "/api/selfupdate").read())
    check("installed" in j and "latest" in j and "update_available" in j, "/api/selfupdate answers")
    req = urllib.request.Request(base + "/api/selfupdate/start", b"{}", {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    check(code == 403, "starting an update refuses requests that do not come from the page")
    req = urllib.request.Request(base + "/api/selfupdate/start", b"{}", {"Content-Type": "application/json", "X-Requested-With": "musicrec-ui"})
    try:
        urllib.request.urlopen(req)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    check(code in (200, 409), "and from the page it is handled (refused with a reason where there is no service)")
    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
