"""Room correction helper: plays the two test clips of Calibrate Stereo through moOde, so a measurement goes through the
real player, DAC and amplifier. The measuring itself is done by Calibrate Stereo (`cstereo`) on the computer with the microphone.

  GET  /api/room/state               what is playing, how far, and what to look out for
  GET  /api/room/file/<name>         the clips, for an MPD that cannot be given a file (see _add)
  POST /api/room/play    {clip}      "level" or "sweep"
  POST /api/room/stop
  POST /api/room/finish  {resume}    put everything back; resume: carry on with the song that was interrupted

The first play starts a "session": the song that was playing is remembered, and random, repeat, single, consume, crossfade and
ReplayGain (each would spoil a measurement) are noted and switched off, and so are outputs that send the music over the network. The session ends with Finish, when something else
is played, or after 30 minutes without a clip; then the clip leaves the queue and the settings come back. The note is a file, so
this also works after a restart. During a session the recommender is on hold: an interrupted song is not a skip, nothing is
queued behind a clip, and nothing is recalculated. update.py sees the note and does not scan or embed either.
"""
import json
import logging
import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from mpd import CommandError, MPDClient
from mpd import ConnectionError as MPDConnectionError

import config
import covers
from player import PlayerError, num

log = logging.getLogger("musicrec.room")
FOLDER = config.ROOT / "assets" / "room"
PATH = "/api/room/file/"
IDLE_SECONDS = 1800
RATE = "48000"
# MPD outputs that send the music over the network. MPD only works a short way ahead of its slowest output, so with moOde's "HTTP Server"
# on, the DAC ran dry in the middle of a sweep ("Decoder is too slow") on a Pi that was otherwise idle. They are off during a session.
NETWORK_OUTPUTS = ("httpd", "shout")
# MPD gets a real file wherever that is possible, so that the network plays no part: from memory over its local socket, else from a folder in
# MPD's music folder that install.sh makes for this program (moOde has no local socket, and only root can write there).
SHM = Path("/dev/shm")
SUBDIR = "room-correction-clips"
SOCKETS = ("/run/mpd/socket", "/var/run/mpd/socket")
LIBRARY_SECONDS = 8.0
LOAD_SECONDS = 3.0                      # paused at the start so that MPD fills its buffer before anything is heard

# parts: (from, to, what is heard), in seconds. The clips are made by calibrate-stereo (stereo_app/measure.py) and must stay the
# same: it looks for these exact signals in the recording. The sweep has 6 s of extra silence in front: MPD can run dry for a moment
# just after it starts ("Decoder is too slow; playing silence"), and between the markers that would spoil the measurement.
CLIPS = {
    "level": {"file": "1_level_check_left_then_right.flac", "title": "Level check: left, then right", "duration": 34.0,
              "parts": [(1.0, 16.0, "Left speaker"), (18.0, 33.0, "Right speaker")]},
    "sweep": {"file": "2_stereo_sweep_48k.flac", "title": "Stereo sweep", "duration": 37.3,
              "parts": [(7.5, 7.75, "Start marker"), (8.75, 19.7, "Left speaker"), (22.2, 33.1, "Right speaker"), (35.6, 35.9, "End marker")]},
}


class Room:
    def __init__(self, player, helper=None, port=8780, note=None, moode_web=None, state=None):
        self.background = state             # server.State: its background work stops too
        self.player, self.helper, self.port = player, helper, port
        self.note = note or config.DATA / "roomcorrection.json"
        self.moode_web = moode_web
        self.lock = threading.RLock()
        self.clip = None                    # the clip last started
        self.status, self.message = "idle", ""          # idle | loading | playing | paused | done | stopped | error
        self.started = self.last = time.time()
        self.cdsp, self.cdsp_at, self.cdsp_busy = None, 0.0, False
        self.wake = threading.Event()
        self.source = None                  # memory | library | network: where MPD reads the clip from
        self.turn = 0                       # counts the plays, so a late start never touches a newer one
        self.saved = self._read_note()      # a session that was open when the program stopped
        self._hold(self.saved is not None)

    def start(self):
        threading.Thread(target=self._watch, name="room", daemon=True).start()
        return self

    # ---- the note of what to put back
    def _read_note(self):
        try:
            d = json.loads(self.note.read_text())
            return d if isinstance(d, dict) and isinstance(d.get("modes"), dict) else None
        except (OSError, ValueError):
            return None

    def _write_note(self, d):
        tmp = self.note.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(self.note)

    def _hold(self, on):
        if self.helper is not None:
            self.helper.hold = bool(on)
        if self.background is not None:
            self.background.quiet = bool(on)

    # ---- where MPD finds the clips
    def base_url(self):
        """This program's address as MPD sees it: the local machine, or the address used to reach the player."""
        host = self.player.host
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((host, self.player.port))                # nothing is sent: this only picks the interface
                ip = s.getsockname()[0]
        except OSError:
            ip = "127.0.0.1"
        return f"http://{ip}:{self.port}"

    @staticmethod
    def _ours(entry):
        uri = str((entry or {}).get("file", ""))
        return PATH in uri or f"{SUBDIR}/" in uri and uri.rsplit("/", 1)[-1] in {v["file"] for v in CLIPS.values()}

    def _mpd_is_here(self):
        """MPD runs on this machine: the address used to reach it is also our own."""
        try:
            with socket.create_connection((self.player.host, self.player.port), timeout=3) as s:
                return s.getsockname()[0] == s.getpeername()[0]
        except OSError:
            return False

    @staticmethod
    def _copy(folder, name):
        """The clip in `folder`, readable for MPD's own user."""
        if not folder.is_dir():
            folder.mkdir()
            folder.chmod(0o755)
        to = folder / name
        src = FOLDER / name
        if not to.is_file() or to.read_bytes() != src.read_bytes():
            tmp = folder / f".{name}.tmp"
            shutil.copyfile(src, tmp)
            tmp.chmod(0o644)
            tmp.replace(to)
        return to

    def _add_from_memory(self, name):
        """MPD plays files from outside its library only for programs that use its local socket. -> song id"""
        for path in SOCKETS:
            if not Path(path).is_socket():
                continue
            c = MPDClient()
            c.timeout = 10
            try:
                c.connect(path)
                if self.player.password:
                    c.password(self.player.password)
                return c.addid("file://" + str(self._copy(SHM / SUBDIR, name)))
            finally:
                try:
                    c.disconnect()
                except Exception:
                    pass
        raise OSError("MPD has no local socket")

    def _library_folder(self):
        return Path(covers._mpd_music_dir()) / SUBDIR

    def _add_from_library(self, c, name):
        """Through the music library: the clips are in it only while the session is open. -> song id"""
        top = self._library_folder()
        if not top.is_dir() or not os.access(top, os.W_OK):
            raise OSError(f"cannot write to {top}")
        self._copy(top, name)
        c.update(SUBDIR)
        end = time.time() + LIBRARY_SECONDS
        while True:
            try:
                return c.addid(f"{SUBDIR}/{name}")
            except CommandError:                                   # not read in yet
                if time.time() > end:
                    raise
                time.sleep(0.3)

    def _clean_up(self, c):
        """Remove the copies: only the clips' own names. The library folder stays, empty, for the next time."""
        for folder, library in ((SHM / SUBDIR, False), (self._library_folder(), True)):
            if not folder.is_dir():
                continue
            try:
                for v in CLIPS.values():
                    (folder / v["file"]).unlink(missing_ok=True)
                if not library:
                    folder.rmdir()
            except OSError as e:
                log.warning("could not remove %s: %s", folder, e)
            if library:
                self._try(c.update, SUBDIR)

    def _add(self, c, name):
        """-> (song id, where MPD reads the clip from)"""
        ways = [("network", lambda: c.addid(self.base_url() + PATH + name))]
        if self._mpd_is_here():
            ways = [("memory", lambda: self._add_from_memory(name)), ("library", lambda: self._add_from_library(c, name))] + ways
        for i, (how, add) in enumerate(ways):
            try:
                new = add()
                return int(new["id"] if isinstance(new, dict) else new), how
            except (CommandError, MPDConnectionError, OSError) as e:
                if i == len(ways) - 1:
                    raise
                log.info("not playing from %s: %s", how, e)

    # ---- MPD steps
    @staticmethod
    def _try(fn, *a):
        try:
            return fn(*a)
        except CommandError as e:                                  # an option this player does not have
            log.debug("not supported: %s", e)
            return None

    def _snapshot(self, c):
        st, cur = c.status(), c.currentsong()
        gain = self._try(c.replay_gain_status)
        if isinstance(gain, dict):
            gain = gain.get("replay_gain_mode")
        return {"at": time.time(), "was": st.get("state", "stop"), "songid": st.get("songid"), "elapsed": num(st.get("elapsed")),
                "title": str((cur or {}).get("title") or (cur or {}).get("file", "").rsplit("/", 1)[-1]),
                "modes": {"random": st.get("random", "0"), "repeat": st.get("repeat", "0"), "single": st.get("single", "0"),
                          "consume": st.get("consume", "0"), "crossfade": st.get("xfade", "0"), "replay_gain_mode": gain}}

    @staticmethod
    def _network_outputs(c):
        """The enabled network outputs, as [id, name]. None when nothing else is on: then one of them is what the person hears."""
        on = [o for o in c.outputs() if str(o.get("outputenabled")) == "1"]
        net = [[str(o["outputid"]), o.get("outputname", "")] for o in on if o.get("plugin") in NETWORK_OUTPUTS]
        return net if len(net) < len(on) else []

    def _outputs_off(self, c):
        """Every time a clip starts, because moOde may have switched one on again."""
        net = self._try(self._network_outputs, c) or []
        known = self.saved.setdefault("outputs", [])
        new = [o for o in net if o not in known]
        if new:
            known += new
            self._write_note(self.saved)                           # first, so a crash from here on can be undone
        for o in net:
            self._try(c.disableoutput, o[0])
            log.info("output %s is off during the session", o[1])

    def _outputs_back(self, c, outputs):
        now = {str(o.get("outputid")): o.get("outputname", "") for o in (self._try(c.outputs) or [])} if outputs else {}
        for i, name in outputs:
            if now.get(i) == name:
                self._try(c.enableoutput, i)

    def _set_modes(self, c, modes):
        for name in ("consume", "random", "repeat", "single", "crossfade", "replay_gain_mode"):
            if modes.get(name) is not None:
                self._try(getattr(c, name), modes[name])

    def _remove_clips(self, c):
        for e in c.playlistinfo():
            if self._ours(e):
                self._try(c.deleteid, int(e["id"]))

    def play(self, clip):
        if clip not in CLIPS:
            raise PlayerError("unknown clip")
        info = CLIPS[clip]
        if not (FOLDER / info["file"]).is_file():
            raise PlayerError("the test clips are missing from this installation (assets/room)", 500)

        def run(c):
            if self.saved is None:
                snap = self._snapshot(c)
                self._write_note(snap)                             # first, so a crash from here on can be undone
                self.saved = snap
            self._hold(True)
            self._set_modes(c, {"consume": 0, "random": 0, "repeat": 0, "single": 1, "crossfade": 0, "replay_gain_mode": "off"})
            c.stop()
            self._outputs_off(c)
            self._remove_clips(c)
            self._try(c.clearerror)
            new, self.source = self._add(c, info["file"])
            self._try(c.addtagid, new, "Title", info["title"])
            self._try(c.addtagid, new, "Artist", "Room correction")
            c.playid(new)
            c.pause(1)
        with self.lock:
            try:
                self.player._do(run)
            except PlayerError as e:
                try:
                    self.finish(False)
                except PlayerError:                                # the player is gone: the note stays, for later
                    pass
                raise PlayerError(f"the clip could not be played: {e}", e.code)
            except OSError as e:
                self._hold(self.saved is not None)
                raise PlayerError(f"could not save the player's settings first, so nothing was played ({e})", 500)
            self.clip, self.status, self.message = clip, "loading", ""
            self.started = self.last = time.time()
            self.turn += 1
            threading.Thread(target=self._go, args=(self.turn,), daemon=True).start()
        self.wake.set()
        log.info("playing %s from %s", clip, self.source)
        return self.state()

    def _go(self, turn):
        """The buffer had time to fill: let the clip sound, unless it was stopped or another one was started."""
        time.sleep(LOAD_SECONDS)
        with self.lock:
            if turn != self.turn or self.status != "loading":
                return
            try:
                self.player._do(lambda c: c.pause(0) if self._ours(c.currentsong()) else None)
                self.status, self.started = "playing", time.time()
            except PlayerError as e:
                self.status, self.message = "error", f"the clip could not be started: {e}"

    def stop(self):
        def run(c):
            if self._ours(c.currentsong()):
                c.stop()
        with self.lock:
            self.player._do(run)
            if self.status in ("loading", "playing", "paused"):
                self.status = "stopped"
        return self.state()

    def finish(self, resume=False, leave_playing=False):
        """End the session: clips out of the queue, settings back. leave_playing: something else is on, do not touch it."""
        with self.lock:
            s = self.saved
            if s is None:
                return self.state()
            resumed = []

            def run(c):
                if not leave_playing and self._ours(c.currentsong()):
                    c.stop()
                self._remove_clips(c)
                self._clean_up(c)
                self._set_modes(c, s["modes"])
                self._outputs_back(c, s.get("outputs") or [])
                if resume and not leave_playing and s.get("songid") is not None:
                    if any(str(e.get("id")) == str(s["songid"]) for e in c.playlistinfo()):
                        c.seekid(int(s["songid"]), f"{num(s.get('elapsed')):.2f}")
                        resumed.append(True)
            self.player._do(run)
            self.saved = None
            try:
                self.note.unlink()
            except OSError:
                pass
            self._hold(False)
            self.clip, self.status = None, "idle"
            self.message = "The song that was playing is no longer in the queue." if resume and not leave_playing and not resumed else ""
        log.info("session ended, settings restored%s", " and music resumed" if resumed else "")
        return self.state()

    # ---- keeping track
    def _look(self):
        """-> MPD status; updates what the clip is doing. Ends the session when the person plays something else."""
        with self.lock:
            st, cur = self.player._do(lambda c: (c.status(), c.currentsong()))
            state, ours = st.get("state"), self._ours(cur)
            if self.saved is None:
                return st
            now = time.time()
            if state in ("play", "pause") and ours:
                self.last = now
                if self.status != "loading":
                    self.status = "playing" if state == "play" else "paused"
                self.message = ""
            elif state in ("play", "pause"):
                self.finish(leave_playing=True)
            else:
                if self.status in ("loading", "playing", "paused"):
                    if st.get("error"):
                        self.status, self.message = "error", f"The player reports: {st['error']}"
                    elif now - self.started >= CLIPS[self.clip]["duration"] - 3:
                        self.status = "done"
                    elif now - self.started > 2:
                        self.status = "stopped"
                if now - self.last > IDLE_SECONDS:
                    self.finish(False)
            return st

    def _watch(self):
        while True:
            if self.saved is None:
                self.wake.wait(30)
                self.wake.clear()
            else:
                try:
                    self._look()
                except Exception as e:                             # the player is away: try again
                    log.debug("room: %s", e)
                time.sleep(1)

    def _camilla(self):
        """Name of moOde's active CamillaDSP configuration ("off" when none), None when moOde does not say. Asked in the
        background, so a slow answer never holds up the page."""
        if self.moode_web and time.time() - self.cdsp_at > 10 and not self.cdsp_busy:
            self.cdsp_busy = True

            def ask():
                try:
                    with urllib.request.urlopen(self.moode_web + "/command/?cmd=get_cdsp_config", timeout=4) as r:
                        v = json.loads(r.read(4000)).get("config")
                        self.cdsp = str(v)[:80] if v else None
                except (urllib.error.URLError, OSError, ValueError, AttributeError):
                    self.cdsp = None
                self.cdsp_at, self.cdsp_busy = time.time(), False
            threading.Thread(target=ask, daemon=True).start()
        return self.cdsp

    def state(self):
        st = self._look()
        with self.lock:
            s, live = self.saved, self.status in ("loading", "playing", "paused")
            audio = st.get("audio", "") if live else ""
            vol = st.get("volume")
            return {"clips": [dict(id=k, title=v["title"], duration=v["duration"], parts=v["parts"]) for k, v in CLIPS.items()],
                    "clip": self.clip, "source": self.source if live else None, "status": self.status, "message": self.message, "elapsed": num(st.get("elapsed")) if live else 0.0,
                    "audio": audio, "rate_ok": not audio or audio.split(":")[0] == RATE,
                    "volume": int(vol) if vol not in (None, "-1") else None, "session": s is not None,
                    "interrupted": s["title"] if s and s.get("was") in ("play", "pause") and s.get("songid") is not None else None,
                    "camilla": self._camilla()}


def handle(room, method, name, body):
    """-> (status code, dict)"""
    if room is None:
        return 503, {"message": "the player is not set up (MPD_HOST is empty)"}
    try:
        if method == "GET" and name == "state":
            return 200, room.state()
        if method == "POST" and name == "play":
            return 200, room.play(body.get("clip"))
        if method == "POST" and name == "stop":
            return 200, room.stop()
        if method == "POST" and name == "finish":
            return 200, room.finish(bool(body.get("resume")))
        return 404, {"message": "not found"}
    except PlayerError as e:
        return e.code, {"message": str(e)}


def clip_file(name):
    """The clip's path, only for the clips themselves."""
    for v in CLIPS.values():
        if name == v["file"]:
            return FOLDER / name
    return None
