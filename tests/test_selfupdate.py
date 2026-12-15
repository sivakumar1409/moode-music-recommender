#!/usr/bin/env python3
"""Version numbers and the self-update: versioning.py (semver, newest release), deploy/selfupdate.sh (download, check, back up,
install, roll back) and selfupdate.py (what the page shows). The script is run for real against archives built here
(file:// instead of GitHub, a fake GitHub API, a stub instead of install.sh)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


def make_archive(name, marker, version, drop=()):
    """A git repo with the files the updater insists on, archived like GitHub does for a tag."""
    r = TMP / ("repo-" + name)
    r.mkdir()
    for f in ("install.sh", "musicrec_app.py", "webui.py", "update.py"):
        if f not in drop:
            (r / f).write_text(f"# {f}\n")
    (r / "MARKER").write_text(marker)
    (r / "VERSION").write_text(version + "\n")
    (r / "deploy").mkdir()
    (r / "deploy" / "selfupdate.sh").write_text("#!/bin/sh\n")
    sh("git", "init", "-q", cwd=r)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A", cwd=r)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name, cwd=r)
    tgz = TMP / (name + ".tgz")
    assert sh("git", "archive", "--format=tar.gz", "--prefix=moode-music-recommender-%s/" % version, "-o", str(tgz), "HEAD", cwd=r).returncode == 0
    return tgz


def new_project(version="0.9.0"):
    p = TMP / "project"
    sh("rm", "-rf", str(p))
    (p / "data").mkdir(parents=True)
    (p / ".venv" / "bin").mkdir(parents=True)
    (p / "install.sh").write_text("# OLD\n")
    (p / "MARKER").write_text("old")
    (p / "data" / "embeddings.sqlite").write_text("precious")
    (p / "musicrec.env").write_text('MUSICREC_PORT="8780"\nMPD_HOST="moode.local"\n')
    (p / ".venv" / "bin" / "python").write_text("venv")
    (p / "versioning.py").write_text((ROOT / "versioning.py").read_text())     # the script asks it which release is newest
    (p / "VERSION").write_text(version + "\n" if version else json.dumps({"sha": "a" * 40, "ref": "main", "at": 1}))
    return p


def run_update(p, url, install="true", tag="", extra_env=None):
    env = dict(os.environ, MUSICREC_UPDATE_URL=url, MUSICREC_UPDATE_INSTALL=install, MUSICREC_DATA=str(p / "data"))
    env.pop("MUSICREC_UPDATE_TAG", None)
    if tag:
        env["MUSICREC_UPDATE_TAG"] = tag
    env.update(extra_env or {})
    if not shutil.which("flock"):          # macOS has no flock: a stand-in that locks file descriptor 9 the same way
        shim = TMP / "shim"
        shim.mkdir(exist_ok=True)
        (shim / "flock").write_text('#!/bin/sh\nexec python3 -c "import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)"\n')
        (shim / "flock").chmod(0o755)
        env["PATH"] = str(shim) + os.pathsep + env.get("PATH", "")
    r = subprocess.run(["bash", str(ROOT / "deploy" / "selfupdate.sh"), "nobody", str(p)], env=env, capture_output=True, text=True, timeout=60)
    st = json.loads((p / "data" / "selfupdate.json").read_text())
    return r, st


class FakeGitHub(BaseHTTPRequestHandler):
    routes = {}

    def do_GET(self):
        code, body = self.routes.get(self.path, (404, {"message": "Not Found"}))
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


def main():
    import versioning as vz

    print("version numbers")
    check(vz.parse("v1.2.3") == (1, 2, 3, "") and vz.parse("1.2.3-beta.1") == (1, 2, 3, "beta.1") and vz.parse("1.2") is None and vz.parse("main") is None, "numbers are read, other text is not a version")
    check(vz.compare("1.10.0", "1.9.0") == 1 and vz.compare("1.2.0", "1.2.0") == 0 and vz.compare("0.9.9", "1.0.0") == -1, "they compare as numbers (1.10 is newer than 1.9)")
    check(vz.compare("1.2.0-beta.1", "1.2.0") == -1 and vz.compare("v2.0.0", "1.99.99") == 1, "a pre-release is older than its release; a leading v is ignored")
    (TMP / "v1").write_text("1.4.2\n"); (TMP / "v2").write_text(json.dumps({"sha": "a" * 40})); (TMP / "v3").write_text("")
    check(vz.read(TMP / "v1") == "1.4.2" and vz.read(TMP / "v2") is None and vz.read(TMP / "v3") is None and vz.read(TMP / "nope") is None, "VERSION files: a number, the old commit format, empty and missing are told apart")
    check(vz.read(ROOT / "VERSION") is not None, "the repository has a VERSION file with a valid number: " + str(vz.read(ROOT / "VERSION")))

    print("finding the newest release")
    gh = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
    gh.daemon_threads = True
    threading.Thread(target=gh.serve_forever, daemon=True).start()
    vz.API = f"http://127.0.0.1:{gh.server_address[1]}"
    repo = vz.REPO
    FakeGitHub.routes = {f"/repos/{repo}/releases/latest": (200, {"tag_name": "v1.3.0", "body": "- faster\n- fixes", "published_at": "2026-12-14T00:00:00Z", "html_url": "https://x/y"})}
    r = vz.latest()
    check(r["tag"] == "v1.3.0" and r["version"] == "1.3.0" and "faster" in r["notes"] and r["date"].startswith("2026"), "a GitHub Release gives the tag, version, notes and date")
    FakeGitHub.routes = {f"/repos/{repo}/tags?per_page=100": (200, [{"name": "v1.2.0"}, {"name": "v1.10.0"}, {"name": "v1.9.0"}, {"name": "v2.0.0-beta.1"}, {"name": "nightly"}])}
    r = vz.latest()
    check(r.get("tag") == "v1.10.0", "with only plain tags the highest number wins (not the alphabetical last; pre-releases and odd tags are ignored)")
    FakeGitHub.routes = {f"/repos/{repo}/tags?per_page=100": (200, [])}
    check("No release" in vz.latest().get("error", ""), "no release yet: said in words")
    FakeGitHub.routes = {f"/repos/{repo}/releases/latest": (403, {})}
    check("limiting" in vz.latest().get("error", ""), "GitHub's rate limit is explained")
    out = subprocess.run([sys.executable, str(ROOT / "versioning.py"), "latest"], capture_output=True, text=True, env=dict(os.environ, MUSICREC_UPDATE_API=vz.API))
    check(out.returncode == 1 and "limiting" in out.stderr, "the command line form fails with the reason")
    FakeGitHub.routes = {f"/repos/{repo}/releases/latest": (200, {"tag_name": "v1.3.0", "body": "", "published_at": "", "html_url": ""})}

    print("a good update")
    tgz1 = make_archive("one", "new-one", "1.0.0")
    p = new_project()
    r, st = run_update(p, "file://" + str(tgz1), tag="v1.0.0")
    check(r.returncode == 0 and st["ok"] is True and st["phase"] == "done", f"it finishes and says so: {st['message']}")
    check((p / "MARKER").read_text() == "new-one" and (p / "install.sh").read_text() == "# install.sh\n", "the new code is in place")
    check((p / "data" / "embeddings.sqlite").read_text() == "precious", "data/ is untouched")
    check("MPD_HOST" in (p / "musicrec.env").read_text() and (p / ".venv" / "bin" / "python").exists(), "settings and the Python environment are untouched")
    check((p / "VERSION").read_text().strip() == "1.0.0", "the installed version is the release's number")
    check(st["from"] == "0.9.0" and st["to"] == "1.0.0" and "1.0.0" in st["message"], "the state says from which version to which")
    check((p / "data" / "previous-code.tgz").exists(), "the previous code was saved first")
    check(sh("tar", "-xzOf", str(p / "data" / "previous-code.tgz"), "./MARKER").stdout == "old", "and it is the code that was installed before")
    check("updated 0.9.0 -> 1.0.0" in (p / "data" / "selfupdate.log").read_text(), "it is logged")

    print("asking GitHub which release is newest")
    tgz13 = make_archive("one-three", "new-13", "1.3.0")
    p = new_project()
    r, st = run_update(p, "file://" + str(tgz13), extra_env={"MUSICREC_UPDATE_API": vz.API})
    check(st["ok"] is True and (p / "VERSION").read_text().strip() == "1.3.0" and st["ref"] == "v1.3.0", "without a given tag the script asks GitHub and installs the newest release (1.3.0)")
    FakeGitHub.routes = {f"/repos/{repo}/tags?per_page=100": (200, [])}
    p = new_project()
    r, st = run_update(p, "file://" + str(tgz13), extra_env={"MUSICREC_UPDATE_API": vz.API})
    check(st["ok"] is False and "No release" in st["message"] and (p / "MARKER").read_text() == "old", "no release published: nothing is touched and it says why")
    FakeGitHub.routes = {f"/repos/{repo}/releases/latest": (200, {"tag_name": "v1.3.0", "body": "", "published_at": "", "html_url": ""})}

    print("already up to date, or newer than the release")
    p = new_project("1.0.0")
    before = (p / "data").stat().st_mtime
    r, st = run_update(p, "file://" + str(tgz1), tag="v1.0.0")
    check(st["ok"] is True and "up to date" in st["message"] and (p / "MARKER").read_text() == "old" and not (p / "data" / "previous-code.tgz").exists(), "the same version again changes nothing (and no needless backup)")
    p = new_project("2.0.0")
    r, st = run_update(p, "file://" + str(tgz1), tag="v1.0.0")
    check(st["ok"] is True and "newer" in st["message"] and (p / "MARKER").read_text() == "old", "a copy that is newer than the release is never downgraded")
    p = new_project(None)
    r, st = run_update(p, "file://" + str(tgz1), tag="v1.0.0")
    check(st["ok"] is True and (p / "VERSION").read_text().strip() == "1.0.0" and st["from"] == "unknown", "a copy from before version numbers (VERSION in the old format) is updated")

    print("the release is not what its tag says")
    p = new_project()
    r, st = run_update(p, "file://" + str(tgz1), tag="v1.5.0")
    check(st["ok"] is False and "not tagged correctly" in st["message"] and (p / "MARKER").read_text() == "old", "an archive whose VERSION differs from the tag is refused")

    print("the installer fails: back to the old code")
    p = new_project("1.0.0")
    tgz2 = make_archive("two", "new-two", "1.1.0")
    r, st = run_update(p, "file://" + str(tgz2), install="false", tag="v1.1.0")
    check(st["ok"] is False and st["phase"] == "failed" and "restored" in st["message"], f"failure is reported with the reason: {st['message']}")
    check((p / "MARKER").read_text() == "old" and (p / "VERSION").read_text().strip() == "1.0.0", "the code that worked before is back, with its version number")
    check((p / "data" / "embeddings.sqlite").read_text() == "precious", "data still untouched")

    print("bad downloads change nothing")
    bad = make_archive("bad", "bad", "1.0.0", drop=("webui.py",))
    p = new_project()
    r, st = run_update(p, "file://" + str(bad), tag="v1.0.0")
    check(st["ok"] is False and "missing webui.py" in st["message"] and (p / "MARKER").read_text() == "old", "an archive that lacks a core file is refused")
    junk = TMP / "junk.tgz"
    junk.write_text("this is not an archive")
    r, st = run_update(p, "file://" + str(junk), tag="v1.0.0")
    check(st["ok"] is False and "not a valid archive" in st["message"] and (p / "MARKER").read_text() == "old", "a file that is not an archive is refused")
    r, st = run_update(p, "file://" + str(TMP / "nothing-here.tgz"), tag="v1.0.0")
    check(st["ok"] is False and "download failed" in st["message"] and (p / "MARKER").read_text() == "old", "a failed download is reported")

    print("only one at a time")
    p = new_project()
    import fcntl
    lock = open(p / "data" / "selfupdate.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    env = dict(os.environ, MUSICREC_UPDATE_URL="file://" + str(tgz1), MUSICREC_UPDATE_TAG="v1.0.0", MUSICREC_UPDATE_INSTALL="true", MUSICREC_DATA=str(p / "data"))
    r = subprocess.run(["bash", str(ROOT / "deploy" / "selfupdate.sh"), "nobody", str(p)], env=env, capture_output=True, text=True, timeout=30)
    check("already running" in r.stdout and (p / "MARKER").read_text() == "old", "a second update while one runs does nothing")
    lock.close()

    print("what the page shows")
    import config
    import selfupdate as su
    config.DATA = TMP / "pydata"
    config.DATA.mkdir(exist_ok=True)
    pv = TMP / "pageversion"
    su.VERSION_FILE = pv
    pv.write_text("1.0.0\n")
    fake = {"tag": "v1.1.0", "version": "1.1.0", "notes": "- things", "date": "2026-12-14T00:00:00Z", "url": ""}
    su.latest = lambda force=False: fake
    s = su.status()
    check(s["update_available"] is True and s["installed"] == "1.0.0" and "ref" not in s, "a newer release: an update is available")
    fake.update(tag="v1.0.0", version="1.0.0")
    check(abs(su.status()["now"] - time.time()) < 5, "the status carries this machine's time (the page judges how old the last run is with it)")
    check(su.status()["update_available"] is False, "same version: up to date")
    fake.update(tag="v0.9.0", version="0.9.0")
    check(su.status()["update_available"] is False, "an older release is not an update")
    fake.update(tag="v1.10.0", version="1.10.0")
    check(su.status()["update_available"] is True, "1.10.0 is newer than 1.0.0")
    pv.write_text(json.dumps({"sha": "a" * 40}))
    check(su.status()["update_available"] is True and su.status()["installed"] is None, "installed before version numbers: unknown, the page offers the newest release")
    su.latest = lambda force=False: {"error": "No release has been published yet."}
    check(su.status()["update_available"] is None, "no release yet: no claim either way")
    pv.write_text("1.0.0\n")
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
    j = json.loads(urllib.request.urlopen(base + "/api/version").read())
    check(j["version"] == "1.0.0" and j["name"] == "Deeper moOde", "/api/version gives the installed number")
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
