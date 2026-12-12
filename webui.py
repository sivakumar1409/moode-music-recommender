#!/usr/bin/env python3
"""A small control page for the recommender, next to moOde's own page (default http://<pi>:8780).

Shows whether the recommendation server, the moOde helper and the embedder are running, what the player is
doing, how many songs are embedded and waiting, and the embedder's log. Buttons start and stop the embedder
by hand, and make the server reload its data.

Settings (environment): MUSICREC_UI_HOST (0.0.0.0), MUSICREC_UI_PORT (8780), plus the usual MUSICREC_PORT, MPD_HOST,
MPD_PORT, MPD_PASSWORD, MUSICREC_MODEL.

There is no password: anyone on your network who opens the page can start or stop the embedder, and that is all
they can do. Set MUSICREC_UI_HOST=127.0.0.1 to keep it to the machine itself.

Starting: on the Pi the embedder is started as the systemd service (so it gets the same low-priority and memory
limits as the scheduled run). Without systemd, or without the sudo rule install.sh adds, it is started directly.
Stopping ends the embedder at once; every embedded song was already saved, so the next run carries on.
"""
import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import store

ROOT = config.ROOT
PORT = int(os.environ.get("MUSICREC_UI_PORT", "8780"))
HOST = os.environ.get("MUSICREC_UI_HOST", "0.0.0.0")
MODEL = os.environ.get("MUSICREC_MODEL", "clap")
REC_URL = f"http://127.0.0.1:{os.environ.get('MUSICREC_PORT', '8765')}"
SYSTEMCTL = os.path.realpath(shutil.which("systemctl")) if shutil.which("systemctl") else None
HAVE_SYSTEMD = bool(SYSTEMCTL) and os.path.isdir("/run/systemd/system")
UNIT, UNIT_FORCE = "musicrec-update.service", "musicrec-update-force.service"
SCRIPTS = ("update.py", "embed.py", "scan_library.py")
LOG_FILE = config.DATA / "update.log"
LOCK_FILE = config.DATA / "update.lock"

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
    pat = re.compile(r"python\S*\s+(\S*/)?(%s)(\s|$)" % "|".join(re.escape(s) for s in scripts))
    found = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and pat.search(parts[2]) and int(parts[0]) != os.getpid():
            found.append((int(parts[0]), int(parts[1])))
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
    try:
        with urllib.request.urlopen(REC_URL + "/health", timeout=2) as r:
            h = json.load(r)
        return {"running": True, "ok": bool(h.get("ok")), "songs": h.get("songs", 0), "model": h.get("model")}
    except Exception as e:
        return {"running": False, "error": str(e)}


def status():
    lines, mtime = tail(LOG_FILE)
    timer_line = ""
    if HAVE_SYSTEMD:
        timer_line = run([SYSTEMCTL, "list-timers", "musicrec-update.timer", "--no-legend", "--no-pager"])[1]
    helper_pids = find_procs("moode_helper.py")
    return {
        "time": time.strftime("%H:%M:%S"),
        "server": server_info(),
        "helper": {"running": bool(helper_pids) or unit_active("musicrec-helper.service") == "active",
                   "unit": unit_active("musicrec-helper.service")},
        "embedder": {"running": embedder_running(), "log": lines, "log_age": int(time.time() - mtime) if mtime else None,
                     "timer": unit_active("musicrec-update.timer"), "timer_line": " ".join(timer_line.split())},
        "player": player_info(),
        "library": library_counts(),
        "recent": recent_plays(),
        "model": MODEL,
        "systemd": HAVE_SYSTEMD,
    }


# ------------------------------------------------------------------------------------------------ actions
def start_embedding(force):
    if embedder_running():
        return False, "The embedder is already running."
    if HAVE_SYSTEMD:
        unit = UNIT_FORCE if force else UNIT
        rc, _ = run(["sudo", "-n", SYSTEMCTL, "start", "--no-block", unit], timeout=15)
        if rc == 0:
            log_line(f"started from the control page ({'ignoring the player' if force else 'only while nothing plays'})")
            return True, "Started. It skips itself if music is playing" + (" (not with 'run anyway')." if force else ".")
    cmd = [sys.executable, "update.py"] + (["--force"] if force else [])
    p = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    threading.Thread(target=p.wait, daemon=True).start()          # collect the exit status, no zombie
    log_line("started from the control page (directly, without the service limits)")
    return True, "Started" + ("" if not HAVE_SYSTEMD else " directly, without the service's CPU and memory limits (run install.sh again to fix).")


def stop_embedding():
    stopped = False
    if HAVE_SYSTEMD:
        for unit in (UNIT, UNIT_FORCE):
            if run([SYSTEMCTL, "is-active", unit])[1] in ("active", "activating"):
                stopped |= run(["sudo", "-n", SYSTEMCTL, "stop", unit], timeout=30)[0] == 0
    procs = find_procs(*SCRIPTS)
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
        log_line("stopped from the control page; songs already embedded are kept")
        return True, "Stopped. Everything embedded so far is saved."
    return False, "Nothing was running" if not embedder_running() else "Could not stop it (not allowed to)."


def reload_server():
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
<title>Music recommender</title>
<style>
:root{--bg:#fff;--fg:#1c1c1e;--mut:#6b6b70;--card:#f4f4f6;--bd:#dcdce0;--ok:#1a7f37;--bad:#c62828;--warn:#b26a00;--btn:#1c1c1e;--btnfg:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#161618;--fg:#ececf0;--mut:#9a9aa2;--card:#222226;--bd:#38383e;--ok:#4cc26a;--bad:#ff6b6b;--warn:#f0a63a;--btn:#ececf0;--btnfg:#161618}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:18px 14px 40px}h1{font-size:19px;margin:0 0 2px}.sub{color:var(--mut);font-size:13px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:12px 14px;margin-bottom:12px}
.card h2{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--mut);margin:0 0 8px;font-weight:600}
.row{display:flex;justify-content:space-between;gap:12px;padding:3px 0}.row span:last-child{text-align:right}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:7px;background:var(--mut)}.ok{background:var(--ok)}.bad{background:var(--bad)}.warn{background:var(--warn)}
.mut{color:var(--mut)}button{font:inherit;border:0;border-radius:8px;padding:8px 14px;background:var(--btn);color:var(--btnfg);cursor:pointer}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--bd)}button:disabled{opacity:.4;cursor:default}
.btns{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}label{font-size:13px;color:var(--mut);display:flex;gap:6px;align-items:center}
pre{margin:8px 0 0;background:var(--bg);border:1px solid var(--bd);border-radius:8px;padding:8px 10px;font:12px/1.4 ui-monospace,Menlo,monospace;max-height:240px;overflow:auto;white-space:pre-wrap;word-break:break-word}
#msg{min-height:20px;font-size:13px;margin:4px 0;color:var(--mut)}
</style></head><body><main>
<h1>Music recommender</h1><div class="sub">Control page · refreshes every 3 seconds · <span id="t"></span></div>
<div class="card"><h2>Running now</h2><div id="svc"></div></div>
<div class="card"><h2>Player</h2><div id="player"></div></div>
<div class="card"><h2>Library</h2><div id="lib"></div></div>
<div class="card"><h2>Embedder</h2><div id="emb"></div>
 <div class="btns"><button id="go">Start embedding</button><button id="stop" class="sec">Stop embedding</button>
 <button id="reload" class="sec">Reload recommender data</button></div>
 <label><input type="checkbox" id="force"> Run even while music is playing (and don't stop when a song starts)</label>
 <div id="msg"></div><pre id="log"></pre></div>
<div class="card"><h2>Recent plays</h2><div id="recent"></div></div>
</main><script>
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
  row('Recommendation server',sv.running?(sv.ok?n(sv.songs)+' songs loaded':'running, no embeddings yet'):'not running',sv.running&&sv.ok?'ok':(sv.running?'warn':'bad')),
  row('moOde helper',h.running?'running':'not running',h.running?'ok':'bad'),
  row('Embedder',em.running?'working now':'idle',em.running?'warn':'ok'),
  row('Scheduled run (every 2 h)',s.systemd?(em.timer==='active'?'on':'off ('+(em.timer||'not installed')+')'):'n/a here',em.timer==='active'?'ok':'warn')]);
 const p=s.player;
 if(!p.configured)fill('player',[row('moOde','MPD_HOST is not set','warn')]);
 else if(!p.ok)fill('player',[row('moOde at '+p.host,'cannot connect: '+p.error,'bad')]);
 else fill('player',[row('State',p.state,p.state==='play'?'ok':'warn'),row('Song',(p.title||'-')+(p.artist?' · '+p.artist:'')),row('Queue',p.queue+' songs'+(p.position?', playing #'+p.position:''))]);
 const l=s.library;
 fill('lib',l.error?[row('Index',l.error,'bad')]:[row('Songs in the library',n(l.songs)),row('Embedded ('+s.model+')',n(l.embedded)),row('Waiting to be embedded',n(l.waiting),l.waiting?'warn':'ok'),row('Unreadable files skipped',n(l.unreadable))]);
 $('go').disabled=em.running;$('stop').disabled=!em.running;
 const lg=$('log'),atEnd=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-8;lg.textContent=em.log.join('\n')||'(no log yet)';if(atEnd)lg.scrollTop=lg.scrollHeight;
 fill('recent',s.recent.length?s.recent.map(r=>row(r.song,r.when+' · '+r.outcome+' · '+r.by)):[row('Nothing played yet','')]);
}
async function act(path,body){$('msg').textContent='…';
 try{const r=await fetch(path,{method:'POST',headers:{'X-Requested-With':'musicrec-ui','Content-Type':'application/json'},body:JSON.stringify(body||{})});
  const j=await r.json();$('msg').textContent=j.message||''}catch(e){$('msg').textContent='request failed: '+e}
 setTimeout(refresh,800)}
$('go').onclick=()=>act('/api/embed/start',{force:$('force').checked});
$('stop').onclick=()=>act('/api/embed/stop');
$('reload').onclick=()=>act('/api/reload');
refresh();setInterval(refresh,3000);
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html")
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
        if self.path == "/api/embed/start":
            ok, msg = start_embedding(bool(body.get("force")))
        elif self.path == "/api/embed/stop":
            ok, msg = stop_embedding()
        elif self.path == "/api/reload":
            ok, msg = reload_server()
        else:
            return self._send(404, {"error": "not_found"})
        self._send(200, {"ok": ok, "message": msg})


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"control page on http://{HOST}:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
