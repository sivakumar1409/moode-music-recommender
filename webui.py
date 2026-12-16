#!/usr/bin/env python3
"""A small control page for the recommender, next to moOde's own page (default http://<pi>:8780).

Shows whether the recommendation server, the moOde helper and the embedder are running, what the player is
doing, how many songs are embedded and waiting, and the embedder's log. Buttons start and stop the embedder
by hand, and make the server reload its data.

Day to day this page is served by musicrec_app.py, together with the recommender and the moOde helper. Run on its
own (python webui.py) it only needs the recommender to be up elsewhere. Settings (environment):
MUSICREC_UI_HOST (0.0.0.0), MUSICREC_UI_PORT (8781, standalone only), plus the usual MUSICREC_PORT, MPD_HOST,
MPD_PORT, MPD_PASSWORD, MUSICREC_MODEL.

There is no password: anyone on your network who opens the page can start or stop the embedder, and that is all
they can do. Set MUSICREC_UI_HOST=127.0.0.1 to keep it to the machine itself.

There is ONE embedder (update.py) shared by the schedule and this page: whoever starts it first runs, and while it
runs the page shows it (who started it, how far it is) and can stop it, whichever way it was started. On the Pi
the Start button runs the same systemd service as the timer (same low-priority and memory limits); without
systemd, or without the sudo rule install.sh adds, it is started directly. Stopping ends it at once; every
embedded song was already saved, so the next run carries on.
"""
import fcntl
import gzip
import hashlib
import json
import os
import queue as pyqueue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import backup_data
import config
import drives
import eventlog
import logsetup
import player as player_mod
import selfupdate
import store

ROOT = config.ROOT
PORT = int(os.environ.get("MUSICREC_UI_PORT", "8781"))      # only used when this file is run on its own
HOST = os.environ.get("MUSICREC_UI_HOST", "0.0.0.0")
MODEL = os.environ.get("MUSICREC_MODEL", "clap")
REC_URL = f"http://127.0.0.1:{os.environ.get('MUSICREC_PORT', '8780')}"
SYSTEMCTL = os.path.realpath(shutil.which("systemctl")) if shutil.which("systemctl") else None
HAVE_SYSTEMD = bool(SYSTEMCTL) and os.path.isdir("/run/systemd/system")
UNIT = "musicrec-update.service"       # the ONE embedder: the 2-hourly timer and the Start button both run this
SCRIPTS = ("update.py", "embed.py", "scan_library.py")
LOG_FILE = config.DATA / "update.log"
LOCK_FILE = config.DATA / "update.lock"
STATE_FILE = config.DATA / "update.state.json"
REQUEST_FILE = config.DATA / "update.request"

_cache = {"at": 0.0, "val": None}
_cache_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------ helpers
def run(cmd, timeout=5):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def unit_active(name):
    return run([SYSTEMCTL, "is-active", name])[1] if HAVE_SYSTEMD else ""


def find_procs(*scripts):
    """[(pid, pgid)] of running python processes whose command line runs one of the scripts."""
    rc, out = run(["ps", "-axo", "pid=,pgid=,command="])
    # the command must START with python (so a shell whose command line merely mentions a script is never matched)
    pat = re.compile(r"^\S*python\S*\s+(?:-\S+\s+)*(?:\S*/)?(?:%s)(?:\s|$)" % "|".join(re.escape(s) for s in scripts))
    found = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and pat.search(parts[2]) and int(parts[0]) != os.getpid():
            found.append((int(parts[0]), int(parts[1])))
    return found


def process_tree(root):
    """[(pid, pgid)] of a process and everything it started (the scan, the embedding, ffmpeg ...)."""
    rc, out = run(["ps", "-axo", "pid=,ppid=,pgid="])
    rows = [tuple(map(int, line.split())) for line in out.splitlines() if len(line.split()) == 3]
    kids, found, todo = {}, [], [root]
    for pid, ppid, pgid in rows:
        kids.setdefault(ppid, []).append((pid, pgid))
    group_of = {pid: pgid for pid, _, pgid in rows}
    while todo:
        pid = todo.pop()
        if pid in group_of:
            found.append((pid, group_of[pid]))
        todo += [k for k, _ in kids.get(pid, [])]
    return found


def embedder_running():
    """update.py holds a lock for as long as it runs (it is also what stops two runs overlapping)."""
    try:
        config.DATA.mkdir(parents=True, exist_ok=True)
        with open(LOCK_FILE, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
    except OSError:
        pass
    return False


def run_info():
    """What the running embedder is doing, from the file it keeps while it runs (None when idle or unreadable)."""
    try:
        d = json.loads(STATE_FILE.read_text())
        d["running_for"] = int(time.time() - d["started"])
        return d
    except (OSError, ValueError, KeyError):
        return None


def tail(path, lines=30):
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - 16384))
            text = f.read().decode("utf-8", "replace")
        return text.splitlines()[-lines:], path.stat().st_mtime
    except OSError:
        return [], 0


def ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def log_line(msg):
    try:
        logsetup.rotate_by_day(LOG_FILE)
        with open(LOG_FILE, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
    except OSError:
        pass


# ------------------------------------------------------------------------------------------------ status
def library_counts():
    """The pending count walks the whole index, so it is cached for a few seconds."""
    with _cache_lock:
        if time.time() - _cache["at"] < 10 and _cache["val"] is not None:
            return _cache["val"]
    val = {}
    try:
        lib, emb = ro(config.DB_PATH), ro(config.EMB_DB_PATH)
        val["songs"] = lib.execute("SELECT COUNT(DISTINCT group_id) FROM tracks").fetchone()[0]
        val["files"] = lib.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        val["waiting"] = len(store.pending(lib, emb, MODEL))
        val["embedded"] = emb.execute("SELECT COUNT(*) FROM emb WHERE model=?", (MODEL,)).fetchone()[0]
        val["unreadable"] = emb.execute("SELECT COUNT(*) FROM failed").fetchone()[0]
        lib.close()
        emb.close()
    except Exception as e:
        val["error"] = str(e)
    with _cache_lock:
        _cache.update(at=time.time(), val=val)
    return val


def drive_info():
    try:
        lib = ro(config.DB_PATH)
        try:
            return drives.overview(lib)
        finally:
            lib.close()
    except Exception:
        return []


def player_info():
    host = os.environ.get("MPD_HOST", "").strip()
    if not host:
        return {"configured": False}
    try:
        from mpd import MPDClient
        c = MPDClient()
        c.timeout = 2
        c.connect(host, int(os.environ.get("MPD_PORT", "6600")))
        if os.environ.get("MPD_PASSWORD"):
            c.password(os.environ["MPD_PASSWORD"])
        st, song = c.status(), c.currentsong()
        c.disconnect()
        return {"configured": True, "ok": True, "host": host, "state": st.get("state"),
                "title": song.get("title") or os.path.basename(song.get("file", "")),
                "artist": song.get("artist", ""), "queue": int(st.get("playlistlength", 0)),
                "position": int(st["song"]) + 1 if "song" in st else None}
    except Exception as e:
        return {"configured": True, "ok": False, "host": host, "error": str(e)}


def recent_plays(n=6):
    try:
        db = ro(config.DATA / "plays.sqlite")
        rows = db.execute("SELECT started, rel_path, added_by, outcome FROM plays ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        db.close()
        return [{"when": time.strftime("%d %b %H:%M", time.localtime(t)), "song": os.path.basename(rel),
                 "by": by, "outcome": out or "playing"} for t, rel, by, out in rows]
    except Exception:
        return []


def server_info():
    """How the recommender is doing. musicrec_app.py replaces this with a direct look (HOOKS below)."""
    try:
        with urllib.request.urlopen(REC_URL + "/health", timeout=2) as r:
            h = json.load(r)
        return {"running": True, "ok": bool(h.get("ok")), "songs": h.get("songs", 0), "model": h.get("model")}
    except Exception as e:
        return {"running": False, "error": str(e)}


def helper_info():
    pids = find_procs("moode_helper.py")
    running = bool(pids) or unit_active("musicrec-helper.service") == "active"
    return {"running": running, "ok": running, "detail": "running" if running else "not running"}


# musicrec_app.py runs the recommender and the helper inside this same process and plugs in direct versions of
# these three, so the page needs no HTTP round trip to itself and no process lookup.
UI_DIR = Path(__file__).resolve().parent / "ui"
_static_cache = {}
ASSETS = {"/favicon.ico": ("icons/favicon.ico", "image/x-icon"), "/favicon.svg": ("icons/favicon.svg", "image/svg+xml"),
          "/favicon-32.png": ("icons/favicon-32.png", "image/png"), "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
          "/icon-192.png": ("icons/icon-192.png", "image/png"), "/icon-512.png": ("icons/icon-512.png", "image/png"),
          "/maskable-512.png": ("icons/maskable-512.png", "image/png"), "/site.webmanifest": ("site.webmanifest", "application/manifest+json")}
HOOKS = {"server": server_info, "helper": helper_info, "reload": None, "learning": None, "learning_toggle": None,
         "player": None, "sysmon": None, "playlists": None, "playlist_toggle": None}


def status():
    lines, mtime = tail(LOG_FILE)
    timer_line = ""
    if HAVE_SYSTEMD:
        timer_line = run([SYSTEMCTL, "list-timers", "musicrec-update.timer", "--no-legend", "--no-pager"])[1]
    return {
        "time": time.strftime("%H:%M:%S"),
        "server": HOOKS["server"](),
        "helper": HOOKS["helper"](),
        "embedder": {"running": embedder_running(), "run": run_info(), "log": lines, "log_age": int(time.time() - mtime) if mtime else None,
                     "timer": unit_active("musicrec-update.timer"), "timer_line": " ".join(timer_line.split())},
        "learning": HOOKS["learning"]() if HOOKS["learning"] else None,
        "playlists": HOOKS["playlists"]() if HOOKS["playlists"] else None,
        "data": eventlog.get().counts(),
        "drives": drive_info(),
        "download": {"listening": sum(backup_data.sizes().values()), "all": sum(backup_data.sizes(True).values())},
        "player": player_info(),
        "library": library_counts(),
        "recent": recent_plays(),
        "model": MODEL,
        "systemd": HAVE_SYSTEMD,
    }


# ------------------------------------------------------------------------------------------------ actions
FORCE_WARNING = ("WARNING: running while music plays will very likely break the music. Embedding reads huge audio files over "
                 "the network from the NAS and uses the CPU the player needs, so playback can stutter, drop out or stop, "
                 "and the Pi can heat up and slow down. With this option it does not stop when a song starts, and a full "
                 "run takes hours, so the breaks can last that long. Better: let the scheduled run do it (it only runs "
                 "when nothing plays), or embed on a faster computer and merge the result.")


def start_embedding(force, ack=False):
    """Start THE embedder (there is only one: a run that is already going, scheduled or manual, blocks a new one).
    'force' (run while music plays) is only done after the person has seen the warning and ticked the box."""
    if force and not ack:
        return False, FORCE_WARNING + " Tick \"I understand\" to go ahead."
    if embedder_running():
        info = run_info() or {}
        return False, f"The embedder is already running (started by {info.get('trigger', 'someone else')}). Only one runs at a time."
    try:                                                   # tells update.py that this run is manual, and whether to force
        REQUEST_FILE.write_text(json.dumps({"trigger": "control page", "force": force, "ack": bool(force and ack), "at": time.time()}))
    except OSError:
        pass
    note = " (ignoring the player)" if force else ". It skips itself if music is playing."
    if HAVE_SYSTEMD:
        rc, _ = run(["sudo", "-n", SYSTEMCTL, "start", "--no-block", UNIT], timeout=15)
        if rc == 0:
            return True, "Started" + note
    cmd = [sys.executable, "update.py"] + (["--force", "--yes"] if force else [])
    p = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    threading.Thread(target=p.wait, daemon=True).start()          # collect the exit status, no zombie
    return True, "Started" + note + ("" if not HAVE_SYSTEMD else " (without the service's CPU and memory limits: run install.sh again to fix)")


def stop_embedding():
    stopped = False
    if HAVE_SYSTEMD:
        if run([SYSTEMCTL, "is-active", UNIT])[1] in ("active", "activating"):
            stopped |= run(["sudo", "-n", SYSTEMCTL, "stop", UNIT], timeout=30)[0] == 0
    procs = find_procs(*SCRIPTS)
    info = run_info()
    if info and info.get("pid"):
        procs += process_tree(int(info["pid"]))        # whatever the run started, whatever those programs are called
    own = os.getpgrp()
    for pid, pgid in procs:
        try:
            if pgid != own:
                os.killpg(pgid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
            stopped = True
        except OSError:
            pass
    if stopped:
        try:
            STATE_FILE.unlink()
        except OSError:
            pass
        log_line("stopped from the control page; songs already embedded are kept")
        return True, "Stopped. Everything embedded so far is saved."
    return False, "Nothing was running" if not embedder_running() else "Could not stop it (not allowed to)."


def set_learning(on):
    if not HOOKS["learning_toggle"]:
        return False, "Learning runs inside musicrec_app.py; it is not available on this page on its own."
    HOOKS["learning_toggle"](on)
    return True, "Learning is on." if on else "Learning is off: songs are ranked by sound alone again."


def set_playlist(name, on):
    if not HOOKS["playlist_toggle"]:
        return False, "Playlists are read inside musicrec_app.py; they are not available on this page on its own."
    return HOOKS["playlist_toggle"](name, on)


def reload_server():
    if HOOKS["reload"]:
        return HOOKS["reload"]()
    try:
        req = urllib.request.Request(REC_URL + "/reload", b"{}", {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30):
            pass
        return True, "The recommendation server reloaded its data."
    except Exception as e:
        return False, f"Could not reach the recommendation server ({e})"


# ------------------------------------------------------------------------------------------------ page
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Deeper moOde · Recommender</title>
<script>try{var t=localStorage.getItem("theme");if(t==="light"||t==="dark")document.documentElement.setAttribute("data-theme",t)}catch(e){}</script>
<style>
:root{--bg:#F4F1EA;--fg:#121417;--mut:#5F5849;--card:#FBF9F5;--bd:#D9D2C3;--ok:#23706E;--bad:#A8322A;--warn:#7A5529;--brass:#B8864B;--btn:#23706E;--btnfg:#fff;--warnbg:#F6E6E3;color-scheme:light;
 --sans:Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--brand:Manrope,Inter,system-ui,sans-serif;--mono:"IBM Plex Mono",ui-monospace,Menlo,monospace}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#121417;--fg:#F4F1EA;--mut:#A39B8B;--card:#1A1D21;--bd:#30353B;--ok:#4CC3A0;--bad:#FF8A80;--warn:#D9B27E;--brass:#D9B27E;--btn:#3FA9A6;--btnfg:#0E1114;--warnbg:#3a1f1d;color-scheme:dark}}
:root[data-theme=dark]{--bg:#121417;--fg:#F4F1EA;--mut:#A39B8B;--card:#1A1D21;--bd:#30353B;--ok:#4CC3A0;--bad:#FF8A80;--warn:#D9B27E;--brass:#D9B27E;--btn:#3FA9A6;--btnfg:#0E1114;--warnbg:#3a1f1d;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 var(--sans)}
main{max-width:760px;margin:0 auto;padding:18px 14px 40px}h1{font:600 20px/1.2 var(--brand);letter-spacing:.01em;margin:0 0 2px}.sub{color:var(--mut);font-size:13px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:12px 14px;margin-bottom:12px}
.card h2{font:600 12px/1.2 var(--brand);letter-spacing:.08em;text-transform:uppercase;color:var(--warn);margin:0 0 8px}
.row{display:flex;justify-content:space-between;gap:12px;padding:3px 0}.row span:last-child{text-align:right;font-family:var(--mono);font-size:13px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:7px;background:var(--mut)}.ok{background:var(--ok)}.bad{background:var(--bad)}.warn{background:var(--brass)}
.mut{color:var(--mut)}button{font:inherit;border:0;border-radius:10px;padding:8px 14px;background:var(--btn);color:var(--btnfg);cursor:pointer}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--bd)}button:disabled{opacity:.4;cursor:default}
button:focus-visible,input:focus-visible{outline:2px solid var(--brass);outline-offset:2px}
.btns{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}label{font-size:13px;color:var(--mut);display:flex;gap:6px;align-items:center}
.bar{height:8px;background:var(--bd);border-radius:4px;overflow:hidden;margin:6px 0}.bar i{display:block;height:100%;width:0;background:var(--brass);transition:width .5s}
pre{margin:8px 0 0;background:var(--bg);border:1px solid var(--bd);border-radius:8px;padding:8px 10px;font:12px/1.4 var(--mono);max-height:240px;overflow:auto;white-space:pre-wrap;word-break:break-word}
.lg{display:inline-flex;background:var(--plate);padding:calc(52.8px*var(--platek));border-radius:22%;flex:none}.lg svg{height:52.8px;width:39.6px;display:block}
:root{--plate:transparent;--platek:0}@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--plate:#F4F1EA;--platek:.14}}:root[data-theme=dark]{--plate:#F4F1EA;--platek:.14}
.hd{display:flex;align-items:center;gap:10px;margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--bd)}.hd .lk{display:flex;flex-direction:column}
.hd .lk b{font:600 22px/1 var(--brand);letter-spacing:.01em}.hd .lk i{font:300 11px/1 var(--brand);font-style:normal;letter-spacing:.08em;color:var(--warn);margin-top:6px}
.hd .pn{font:600 16px/1.1 var(--brand);padding-left:16px;margin-left:6px;border-left:1px solid var(--bd)}.hd .pn small{display:block;font:500 11px/1.2 var(--sans);color:var(--mut);margin-top:4px}
footer{margin-top:22px;text-align:center;color:var(--mut);font-size:12px}
.emb .hd,.emb footer{display:none}.emb main{padding-top:10px}
@media(max-width:480px){.lg{padding:calc(44px*var(--platek))}.lg svg{height:44px;width:33px}.hd{flex-wrap:wrap}.hd .pn{flex-basis:100%;border-left:0;padding:0;margin:0}}
#msg{min-height:20px;font-size:13px;margin:4px 0;color:var(--mut)}
#fw{border:2px solid var(--bad);background:var(--warnbg);border-radius:8px;padding:10px 12px;margin:8px 0;font-size:.92em;line-height:1.45}
</style></head><body><main>
<div class="hd"><span class="lg"><svg viewBox="0 -20 120 160" role="img" aria-label="Listen Deeper"><path d="M40 4 Q60 -5 80 4" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round"/><path d="M30 -6 Q60 -17 90 -6" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round" stroke-opacity="0.55"/><path d="M40 116 Q60 125 80 116" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round"/><path d="M30 126 Q60 137 90 126" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round" stroke-opacity="0.55"/><polygon points="26,18 94,18 64,58 56,58" fill="#121417"/><ellipse cx="60" cy="18" rx="34" ry="7" fill="#121417"/><ellipse cx="60" cy="18" rx="28" ry="4" fill="none" stroke="#F4F1EA" stroke-opacity="0.35" stroke-width="1"/><polygon points="56,62 64,62 94,102 26,102" fill="#B8864B"/><ellipse cx="60" cy="102" rx="34" ry="7" fill="#B8864B"/><rect x="51" y="55" width="18" height="10" rx="2" fill="#7A5529"/><path d="M52 60 Q36 68 22 80" fill="none" stroke="#121417" stroke-width="1.5"/><circle cx="22" cy="80" r="5" fill="#121417"/><path d="M68 60 Q84 54 99 42" fill="none" stroke="#121417" stroke-width="1.5"/><circle cx="99" cy="42" r="5" fill="#121417"/></svg></span><span class="lk"><b>Listen Deeper</b><i>by Avis Labs</i></span><span class="pn">Deeper moOde<small>Recommender · control page</small></span></div>
<div class="sub">Refreshes every 3 seconds · <span id="t"></span></div>
<div class="card"><h2>Running now</h2><div id="svc"></div></div>
<div class="card"><h2>Player</h2><div id="player"></div></div>
<div class="card"><h2>Library</h2><div id="lib"></div></div>
<div class="card"><h2>Drives</h2><div id="drv"></div></div>
<div class="card"><h2>Your data</h2><div id="dat"></div>
 <div class="btns"><button id="dl1" class="sec">Download listening data (.zip)</button><button id="dl2" class="sec">Download everything (.zip)</button></div>
 <div style="opacity:.7;font-size:.85em;margin-top:8px">Listening data: every play, skip and recommendation (databases and spreadsheets). Everything adds the library index and the embeddings. Nothing is ever overwritten when the program is reinstalled.</div></div>
<div class="card"><h2>Embedder</h2><div id="emb"></div><div class="bar" id="barw" hidden><i id="bar"></i></div>
 <div class="btns"><button id="go">Start embedding</button><button id="stop" class="sec">Stop embedding</button>
 <button id="reload" class="sec">Reload recommender data</button></div>
 <label><input type="checkbox" id="force"> Run even while music is playing (and don't stop when a song starts)</label>
 <div id="fw" hidden>
  <b style="color:var(--bad)">⚠ The music will very likely break up.</b>
  <ul style="margin:6px 0 6px 18px;padding:0">
   <li>Embedding reads whole audio files (WAV and FLAC are huge) over the network from the NAS. Music coming from the same NAS and network can <b>stutter, drop out or stop</b>.</li>
   <li>It also uses the CPU the player needs. The Pi can heat up and slow itself down, and these pages can freeze for moments.</li>
   <li>With this option it <b>does not stop when a song starts</b>. A full run takes hours, so the breaks can last that long.</li>
  </ul>
  <div style="opacity:.85">Better: leave it to the scheduled run (it only runs when nothing plays and stops the moment a song starts), or embed on a faster computer and merge the result.</div>
  <label style="display:block;margin-top:8px"><input type="checkbox" id="ack"> I understand that playback will break while this runs</label></div>
 <div id="msg"></div><pre id="log"></pre></div>
<div class="card"><h2>Learning</h2><div id="learn"></div>
 <div class="btns"><button id="lt" class="sec">Turn learning off</button></div></div>
<div class="card"><h2>Your playlists</h2>
 <div style="opacity:.75;font-size:.88em;margin-bottom:6px">Playlists you tick count as your taste: their songs get a small lift, and the recommender learns what you like from them, even before you have played much. Radio stations and songs outside the library are ignored. Nothing here changes your playlists.</div>
 <div id="pls"></div><div id="plmsg" style="min-height:1.2em"></div></div>
<div class="card"><h2>Recent plays</h2><div id="recent"></div></div>
<footer>© Avis Labs. Listen Deeper is a brand of Avis Labs.</footer></main><script>
if(window.top!==window.self)document.documentElement.classList.add("emb");
const $=id=>document.getElementById(id);
function row(label,val,cls){const r=document.createElement('div');r.className='row';const a=document.createElement('span');
 if(cls){const d=document.createElement('i');d.className='dot '+cls;a.appendChild(d)}a.appendChild(document.createTextNode(label));
 const b=document.createElement('span');b.textContent=val;b.className='mut';r.append(a,b);return r}
function fill(id,rows){const e=$(id);e.replaceChildren(...rows)}
function n(x){return (x??0).toLocaleString()}
async function refresh(){
 let s;try{s=await (await fetch('/api/status')).json()}catch(e){$('t').textContent='control page not reachable';return}
 $('t').textContent=s.time;
 const sv=s.server,h=s.helper,em=s.embedder;
 fill('svc',[
  row('Recommender',sv.running?(sv.ok?n(sv.songs)+' songs loaded':'running, no embeddings yet'):'not running',sv.running&&sv.ok?'ok':(sv.running?'warn':'bad')),
  row('moOde helper',h.detail||(h.running?'running':'not running'),h.ok?'ok':(h.running?'warn':'bad')),
  row('Embedder',em.running?'working now':'idle',em.running?'warn':'ok'),
  row('Scheduled run (every 2 h)',s.systemd?(em.timer==='active'?'on':'off ('+(em.timer||'not installed')+')'):'n/a here',em.timer==='active'?'ok':'warn')]);
 const p=s.player;
 if(!p.configured)fill('player',[row('moOde','MPD_HOST is not set','warn')]);
 else if(!p.ok)fill('player',[row('moOde at '+p.host,'cannot connect: '+p.error,'bad')]);
 else fill('player',[row('State',p.state,p.state==='play'?'ok':'warn'),row('Song',(p.title||'-')+(p.artist?' · '+p.artist:'')),row('Queue',p.queue+' songs'+(p.position?', playing #'+p.position:''))]);
 const l=s.library;
 fill('lib',l.error?[row('Index',l.error,'bad')]:[row('Songs in the library',n(l.songs)),row('Embedded ('+s.model+')',n(l.embedded)),row('Waiting to be embedded',n(l.waiting),l.waiting?'warn':'ok'),row('Unreadable files skipped',n(l.unreadable))]);
 const r=em.run;
 if(em.running){
  const by=r?r.trigger:'unknown';const mins=r?Math.floor(r.running_for/60):0;
  const rows=[row('Status','running (started by '+by+(r&&r.force?', ignoring the player':'')+', '+mins+' min ago)','warn')];
  if(r&&r.phase)rows.push(row('Step',r.phase==='embedding'&&r.total?'embedding '+n(r.done||0)+' of '+n(r.total)+' songs':r.phase));
  if(r&&r.left)rows.push(row('Estimated time left',r.left+' ('+(r.rate||0).toFixed(1)+' songs/s)'));
  fill('emb',rows);
  const pct=r&&r.total?Math.min(100,100*(r.done||0)/r.total):0;$('barw').hidden=!(r&&r.total);$('bar').style.width=pct+'%';
 }else{fill('emb',[row('Status','idle'+(s.systemd?' · next scheduled run: '+(em.timer==='active'?(em.timer_line||'on'):'timer is off'):''),'ok')]);$('barw').hidden=true}
 $('go').disabled=em.running;$('stop').disabled=!em.running;
 const lg=$('log'),atEnd=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-8;lg.textContent=em.log.join('\n')||'(no log yet)';if(atEnd)lg.scrollTop=lg.scrollHeight;
 const dv=s.drives||[];
 fill('drv',dv.length?dv.map(d=>row(d.id+' ('+d.kind+')',(d.online?'online':'away since '+new Date(d.missing_since*1000).toLocaleDateString())+' · '+d.files+' files',d.online?'ok':'warn')):[row('Drives','only the main library so far')]);
 const mb=b=>(b/1e6).toFixed(1)+' MB';
 if(s.download){fill('dat',[row('Listening data',mb(s.download.listening)),row('Everything',mb(s.download.all))]);$('dl1').textContent='Download listening data ('+mb(s.download.listening)+')';$('dl2').textContent='Download everything ('+mb(s.download.all)+')'}
 const ln=s.learning;
 if(!ln){fill('learn',[row('Learning','not available here')]);$('lt').hidden=true}
 else{$('lt').hidden=false;$('lt').textContent=ln.enabled?'Turn learning off':'Turn learning on';window.learningOn=ln.enabled;
  const rows=[row('Learning',ln.enabled?'on':'off',ln.enabled?'ok':'warn'),
   row('Heard in the last 90 days',n(ln.finishes||0)+' finished · '+n(ln.early_skips||0)+' skipped early · '+n(ln.late_skips||0)+' skipped later')];
  if(ln.enabled){
   rows.push(row('Your taste / time of day',(ln.taste?'learning':'needs more plays')+' / '+(ln.time_of_day?'learning':'needs more plays')));
   (ln.penalised||[]).forEach(p=>rows.push(row('Pushed down: '+p.title,(p.artist?p.artist+' · ':'')+p.offset)));
   (ln.artists||[]).forEach(a=>rows.push(row('Artist: '+a.artist,(a.offset>0?'+':'')+a.offset)));
   if(ln.favourites)rows.push(row('Favourites boosted',n(ln.favourites)+' songs'))}
  const dt=s.data;
  if(dt&&dt.events)rows.push(row('Listening record kept',n(dt.events)+' events · '+n(dt.picks)+' recommendations · '+(dt.bytes/1048576).toFixed(1)+' MB'+(dt.since?' · since '+new Date(dt.since*1000).toLocaleDateString():'')));
  fill('learn',rows)}
 renderPlaylists(s.playlists);
 fill('recent',s.recent.length?s.recent.map(r=>row(r.song,r.when+' · '+r.outcome+' · '+r.by)):[row('Nothing played yet','')]);
}
let plSig='';
function renderPlaylists(p){const el=$('pls');
 if(!p){plSig='';el.innerHTML='';const d=document.createElement('div');d.className='row';d.textContent='Not available here (the player is not set up).';el.appendChild(d);return}
 const sig=JSON.stringify(p);if(sig===plSig)return;plSig=sig;el.innerHTML='';
 if(p.loading){el.appendChild(row('Reading the playlists…',''));return}
 if(!p.items.length){el.appendChild(row('No saved playlists','create one in moOde and it shows up here'));return}
 p.items.forEach(it=>{const r=document.createElement('label');r.className='row';r.style.cursor='pointer';
  const a=document.createElement('span');const cb=document.createElement('input');cb.type='checkbox';cb.checked=it.on;cb.disabled=!it.songs;cb.style.marginRight='8px';
  cb.setAttribute('aria-label',it.name+' counts as my taste');
  cb.onchange=async()=>{cb.disabled=true;$('plmsg').textContent='…';
   try{const x=await fetch('/api/playlists',{method:'POST',headers:{'X-Requested-With':'musicrec-ui','Content-Type':'application/json'},body:JSON.stringify({name:it.name,on:cb.checked})});
    const j=await x.json();$('plmsg').textContent=j.message||''}catch(e){$('plmsg').textContent='request failed: '+e}
   plSig='';setTimeout(refresh,300)};
  a.appendChild(cb);a.appendChild(document.createTextNode(it.name));r.appendChild(a);
  const b=document.createElement('span');b.textContent=it.songs+' song'+(it.songs===1?'':'s')+(it.streams?' · '+it.streams+' radio':'');r.appendChild(b);el.appendChild(r)})}
async function act(path,body){$('msg').textContent='…';
 try{const r=await fetch(path,{method:'POST',headers:{'X-Requested-With':'musicrec-ui','Content-Type':'application/json'},body:JSON.stringify(body||{})});
  const j=await r.json();$('msg').textContent=j.message||''}catch(e){$('msg').textContent='request failed: '+e}
 setTimeout(refresh,800)}
function syncForce(){const f=$('force').checked;$('fw').hidden=!f;if(!f)$('ack').checked=false;$('go').disabled=f&&!$('ack').checked;$('go').textContent=f?'Start anyway (music may break up)':'Start embedding'}
$('force').onchange=$('ack').onchange=syncForce;syncForce();
$('go').onclick=()=>act('/api/embed/start',{force:$('force').checked,ack:$('ack').checked});
$('stop').onclick=()=>act('/api/embed/stop');
$('reload').onclick=()=>act('/api/reload');
$('dl1').onclick=()=>{location.href='/api/download?what=listening'};$('dl2').onclick=()=>{location.href='/api/download?what=all'};
$('lt').onclick=()=>act('/api/learning',{enabled:!window.learningOn});
refresh();setInterval(refresh,3000);
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        """A page that went away before the answer was sent (it closed the tab, or gave up on a slow picture) is
        normal: no long error trace in the service log."""
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _download(self, what):
        """The collected data as one zip (consistent copies, made while the program keeps running)."""
        folder = config.DATA / ".download"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"musicrec-{what}-{time.strftime('%Y-%m-%d')}.zip"
        tmp = folder / f"{os.getpid()}-{threading.get_ident()}-{name}"
        try:
            backup_data.make_zip(tmp, everything=(what == "all"))
            size = tmp.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            with open(tmp, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionError):
            pass                                                  # the browser stopped the download
        except Exception as e:
            log_line(f"download failed: {e}")
            try:
                self._send(500, {"message": f"could not make the download: {e}"})
            except OSError:
                pass
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _static(self, name, ctype="text/html; charset=utf-8"):
        """The page app (ui/<name>): loaded once, then cached by the browser (ETag), gzip when the browser accepts it."""
        f = UI_DIR / name
        try:
            st = f.stat()
        except OSError:
            return self._send(404, {"error": "not_found"})
        hit = _static_cache.get(name)
        if not hit or hit[0] != st.st_mtime_ns:
            raw = f.read_bytes()
            hit = _static_cache[name] = (st.st_mtime_ns, raw, gzip.compress(raw, 6),
                                         '"' + hashlib.sha1(raw).hexdigest()[:16] + '"')
        _, raw, gz, etag = hit
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "") and not ctype.startswith("image/png")
        body = gz if use_gz else raw
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")           # always checked, but a 304 costs nothing
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(body)

    def _stream(self):
        """Server-sent events: the page hears about every change (status, queue, playlists) the moment it happens."""
        pl = HOOKS["player"]
        if pl is None:
            return self._send(503, {"message": "the player is not set up (MPD_HOST is empty)"})
        q = pl.hub.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            def write(event, data):
                self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()
            try:
                write("hello", pl.state())
            except Exception:
                write("offline", {"connected": False})
            while True:
                try:
                    event, data = q.get(timeout=15)
                except pyqueue.Empty:
                    self.wfile.write(b": keepalive\n\n")                # also notices a page that went away
                    self.wfile.flush()
                    continue
                write(event, data)
        except (BrokenPipeError, ConnectionError, OSError):
            pass
        finally:
            pl.hub.unsubscribe(q)

    def _player(self, method, body=None):
        url = urllib.parse.urlparse(self.path)
        name = url.path[len("/api/player/"):]
        code, payload, ctype = player_mod.handle(HOOKS["player"], method, name, url.query, body or {})
        if isinstance(payload, bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(payload)
            return
        self._send(code, payload, ctype)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/api/player/stream":
            return self._stream()
        if url.path.startswith("/api/player/"):
            return self._player("GET")
        if url.path == "/api/version":                          # the installed version number (VERSION file)
            return self._send(200, {"name": "Deeper moOde", "version": selfupdate.installed()})
        if url.path == "/api/selfupdate":                       # what is installed, what is new on GitHub, update progress
            q = urllib.parse.parse_qs(url.query)
            return self._send(200, selfupdate.status(refresh=q.get("refresh", ["0"])[0] == "1"))
        if url.path == "/api/system":                           # CPU, memory, temperature (sysmon.py)
            sm = HOOKS.get("sysmon")
            if sm is None:
                return self._send(200, {"ok": False, "reason": "the system monitor is not running"})
            want = urllib.parse.parse_qs(url.query).get("history", ["1"])[0] != "0"
            return self._send(200, sm.snapshot(want))
        if url.path in ("/", "/index.html"):
            return self._static("app.html")
        if url.path in ASSETS:                                   # icons and the web manifest (Listen Deeper brand kit)
            name, ctype = ASSETS[url.path]
            return self._static(name, ctype)
        if url.path == "/status":
            return self._send(200, PAGE, "text/html")
        if url.path == "/api/download":
            what = urllib.parse.parse_qs(url.query).get("what", ["listening"])[0]
            return self._download("all" if what == "all" else "listening")
        if self.path == "/api/status":
            return self._send(200, status())
        self._send(404, {"error": "not_found"})

    def do_POST(self):
        if self.headers.get("X-Requested-With") != "musicrec-ui":      # a page on another site cannot set this
            return self._send(403, {"message": "forbidden"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            body = {}
        if self.path.startswith("/api/player/"):
            return self._player("POST", body if isinstance(body, dict) else {})
        if self.path == "/api/selfupdate/start":
            ok, msg = selfupdate.start(embedder_running())
            return self._send(200 if ok else 409, {"ok": ok, "message": msg})
        if self.path == "/api/embed/start":
            ok, msg = start_embedding(bool(body.get("force")), bool(body.get("ack")))
        elif self.path == "/api/embed/stop":
            ok, msg = stop_embedding()
        elif self.path == "/api/reload":
            ok, msg = reload_server()
        elif self.path == "/api/learning":
            ok, msg = set_learning(bool(body.get("enabled")))
        elif self.path == "/api/playlists":
            ok, msg = set_playlist(str(body.get("name") or ""), bool(body.get("on")))
        else:
            return self._send(404, {"error": "not_found"})
        self._send(200, {"ok": ok, "message": msg})


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"control page on http://{HOST}:{PORT}  (run musicrec_app.py instead for the whole program)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
