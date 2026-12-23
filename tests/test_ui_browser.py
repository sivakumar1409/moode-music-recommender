#!/usr/bin/env python3
"""Drives the page (ui/app.html) in a real headless Chromium against a fake MPD: browse, queue, play, search,
playlists, pushed updates, tabs. Skipped (exit 0) where Playwright and its browser are not installed.

  pip install playwright && playwright install chromium     # once
  python tests/test_ui_browser.py
"""
import os
import struct
import sys
import tempfile
import threading
import time
import zlib
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.update(MUSICREC_DATA=tempfile.mkdtemp(prefix="uidata-"), MUSICREC_ENV="/nonexistent")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("Playwright is not installed: browser test skipped")
    sys.exit(0)
import fake_mpd  # noqa: E402
import player as P  # noqa: E402
import room as R  # noqa: E402
import sysmon  # noqa: E402
import selfupdate as su  # noqa: E402
import config  # noqa: E402
import json  # noqa: E402
import webui  # noqa: E402

passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def png(w, h, rgb):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    def ch(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")


def song(folder, n, title, artist, album):
    return {"file": f"NAS/Music/{folder}/{n:02d} {title}.flac", "title": title, "artist": artist, "album": album,
            "albumartist": artist, "track": str(n), "duration": 200.0}


def main():
    songs = [dict(song("Album A", 1, "Alpha", "Ann", "Album A"), format="96000:24:2"), song("Album A", 2, "Beta", "Ann", "Album A"),
             song("Album A", 3, "Gamma - a very long song title that just goes on and on (Remastered 2004 Version) [Live at the Royal Albert Hall]", "Ann, Bob, Cara and the Very Long Named Orchestra", "Album A"), song("Album B", 1, "Delta", "Bob", "Album B")]
    mpd = fake_mpd.FakeMPD(songs, covers={"NAS/Music/Album A": png(300, 300, (200, 80, 60))})
    _, port = fake_mpd.serve(mpd)
    pl = P.Player("127.0.0.1", port, moode_web="")
    pl.start()
    webui.HOOKS["player"] = pl
    mon = sysmon.Sampler(data_dir=tempfile.gettempdir(), interval=0.3).start()
    webui.HOOKS["sysmon"] = mon
    srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/"

    def clock():                                   # like MPD: the song advances while playing
        while True:
            time.sleep(1)
            with mpd.cv:
                if mpd.state == "play":
                    mpd.elapsed += 1
    threading.Thread(target=clock, daemon=True).start()

    errs = []
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:
            print("no browser available:", str(e)[:100], "-> browser test skipped")
            return
        pg = b.new_page(viewport={"width": 1100, "height": 800})
        pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        pg.on("pageerror", lambda e: errs.append(str(e)))
        t0 = time.time()
        pg.goto(url)
        pg.wait_for_selector("#dot.ok", timeout=5000)
        check(time.time() - t0 < 3, "the page loads and connects at once")
        shots = os.environ.get("SHOTS")
        if shots:                                          # optional: screenshots of the main screens (SHOTS=dir)
            os.makedirs(shots, exist_ok=True)
            def snap(tag, w, h, theme=None, view="player"):
                pg.set_viewport_size({"width": w, "height": h})
                pg.emulate_media(color_scheme=theme or "dark")
                pg.click(f"[data-v={view}]") if pg.is_visible(f"[data-v={view}]") else None
                time.sleep(0.4)
                pg.screenshot(path=os.path.join(shots, tag + ".png"))
            snap("player_desktop_dark", 1440, 900)
            snap("player_desktop_light", 1440, 900, "light")
            snap("player_tablet", 820, 1100)
            snap("player_phone", 390, 844)
            pg.set_viewport_size({"width": 1100, "height": 800})
            pg.emulate_media(color_scheme="light")
        pg.click("[data-v=library]")
        pg.wait_for_selector("#lib .row")
        for name in ("Music", "Album A", "Alpha"):            # NAS > Music > Album A
            pg.click("#lib .row")
            pg.wait_for_function(f"document.getElementById('lib').innerText.includes('{name}')")
        check("Alpha" in pg.inner_text("#lib") and "Gamma" in pg.inner_text("#lib"), "browsing folders down to songs")
        pg.click("#lib .row")
        pg.wait_for_selector("#sheet button")
        pg.click("#sheet button:has-text('Add to queue')")
        pg.click("[data-v=player]")
        pg.wait_for_selector("#queue .row")
        check("Alpha" in pg.inner_text("#queue"), "a song added from the library shows in the queue (pushed, no reload)")
        pg.click("#queue .row")
        pg.wait_for_function("document.getElementById('ttl').textContent==='Alpha'")
        check(pg.get_attribute("#bplay", "data-s") == "pause" and pg.get_attribute("#bplay", "aria-label") == "Pause", "playing: the button shows pause")
        t1 = pg.inner_text("#tel")
        time.sleep(2.3)
        check(pg.inner_text("#tel") != t1, "the time moves on by itself between updates")
        pg.click("#bplay")
        pg.wait_for_function("document.getElementById('bplay').dataset.s==='play'")
        check(mpd.state == "pause", "pause reaches the player")
        pg.click("#mrandom")
        pg.wait_for_function("document.getElementById('mrandom').classList.contains('on')")
        check(mpd.opts["random"] == 1, "shuffle toggles")
        check(pg.evaluate("document.getElementById('art').naturalWidth") == 300, "cover art shows")
        f = pg.inner_text("#fmt")
        check("FLAC" in f and "16-bit / 44.1 kHz" in f and "NAS · Music" in f, f"the audio format is shown (bits and rate as MPD reports them): codec, bits and rate, and where it lives ({f!r})")
        check(pg.inner_text("#eyebrow").lower() in ("now playing", "paused"), "an eyebrow says what is happening (paused here)")
        pg.wait_for_function("document.getElementById('upnext').innerText.trim().length>0")
        check("not available" in pg.inner_text("#upnext"), "'Up next' says plainly when there is no recommender (and nothing breaks)")
        check(pg.is_hidden("#autorec"), "the auto-recommend switch is hidden when there is no recommender to switch")
        lay = pg.evaluate("(()=>{const h=document.querySelector('header').getBoundingClientRect(),m=document.querySelector('main').getBoundingClientRect(),t=[...document.querySelectorAll('#tabs button')].map(b=>b.getBoundingClientRect());return {hw:h.width,hh:h.height,ml:m.left,vert:t.every((r,i)=>!i||r.top>t[i-1].top),vh:innerHeight}})()")
        check(lay["hw"] == 288 and lay["hh"] == lay["vh"] and lay["ml"] >= 288 and lay["vert"], "a large screen gets the side menu: logo, app name and pages down the left")
        check(pg.is_visible("#gq"), "and a search box on the player page")
        with pl.art_lock:
            pl.art.clear()
        mpd.art_delay = 1.5
        pg.evaluate("setArt('NAS/Music/Album A/03 Slow.flac')")
        check(pg.evaluate("document.getElementById('art').classList.contains('loading')"), "a shimmer shows while the cover is fetched")
        t0 = time.time()
        pg.click("#mrandom")                                    # the controls answer while the cover is still loading
        pg.wait_for_function("!document.getElementById('mrandom').classList.contains('on')")
        check(time.time() - t0 < 1.0, "controls stay quick during a slow cover")
        pg.wait_for_function("!document.getElementById('art').classList.contains('loading')", timeout=8000)
        check(pg.evaluate("document.getElementById('art').naturalWidth") == 300, "the cover replaces the shimmer when it arrives")
        mpd.art_delay = 0
        pg.click("#blike")
        pg.wait_for_function("document.getElementById('toast').innerText.includes('more like this')", timeout=4000)
        check(True, "'More like this' is answered")
        before = pg.inner_text("#ttl")
        pg.click("#bdislike")
        pg.wait_for_function(f"document.getElementById('ttl').textContent!=={before!r}", timeout=5000)
        check("less like this" in pg.inner_text("#toast").lower(), "'Less like this' says so and skips to the next song")
        pg.click("#bmodes")
        check("Single" in pg.inner_text("#sheet") and "Consume" in pg.inner_text("#sheet"), "single and consume live under the ⋯ button")
        pg.click("#sheetbg", position={"x": 5, "y": 5})
        with mpd.cv:
            mpd.volume = 33
            mpd.emit("mixer")
        pg.wait_for_function("document.getElementById('vol').value==='33'")
        check(True, "a volume change made elsewhere shows up on the page")
        with mpd.cv:
            mpd.fixed_volume = True
            mpd.emit("mixer")
        pg.wait_for_function("document.getElementById('volrow').style.display==='none'")
        check("fixed" in pg.inner_text("#fixedvol").lower(), "a fixed-volume player hides the slider and says so")
        pg.click("[data-v=library]")
        pg.fill("#q", "Delt")
        pg.wait_for_function("document.getElementById('sres').innerText.includes('Delta')")
        check(pg.is_hidden("#browse"), "search: results replace the folder view")
        pg.fill("#q", "Ann")
        pg.wait_for_selector("#sres .topcard")
        txt = pg.inner_text("#sres")
        check("TOP RESULT · ARTIST" in txt.upper() and "Ann" in pg.inner_text("#sres .topcard h2"), "a name that matches an artist gives the artist as the top result")
        check(pg.locator("#sres table.stbl tbody tr").count() == 3 and pg.locator("#sres .tile").count() == 1, "songs come as a table, albums as tiles")
        check("Songs3" in pg.inner_text("#sres .chiprow").replace(" ", "").replace("\n", "") and pg.locator("#sres .fc.on").inner_text().strip() == "All", "the filter chips carry counts")
        th = pg.evaluate("[...document.querySelectorAll('#sres .tile img')].map(i=>i.naturalWidth)")
        check(all(w > 0 for w in th), "album tiles show the cover, or the brand mark when there is none")
        pg.click("#sres #shi")
        pg.wait_for_function("document.querySelectorAll('#sres table.stbl tbody tr').length===1")
        check("Alpha" in pg.inner_text("#sres table.stbl"), "'Hi-res only' keeps the 24-bit / 96 kHz song")
        pg.click("#sres #shi")
        pg.click("#sres [data-f=songs]")
        check(pg.locator("#sres .tile").count() == 0 and pg.locator("#sres table.stbl tbody tr").count() == 3, "the Songs chip shows only songs")
        pg.click("#sres [data-f=all]")
        pg.click("#sres #tplay")
        pg.wait_for_function("document.getElementById('toast').innerText.includes('Playing 3')", timeout=4000)
        check(len(pl.queue()) == 3, "'Play all' on the top artist plays all their songs")
        pg.click("#sres .tile")
        pg.wait_for_function("document.getElementById('lib').innerText.includes('Gamma')")
        check(pg.is_hidden("#sres") and "Album A" in pg.inner_text("#libhead"), "an album tile opens the album")
        pg.fill("#q", "zzzz")
        pg.wait_for_function("document.getElementById('sres').innerText.includes('No songs match')")
        check(True, "no match is said in words")
        pg.fill("#q", "")
        check(pg.is_visible("#browse"), "clearing the search brings the folders back")
        pg.click("#libmode [data-m=folders]")
        pg.click("[data-v=player]")
        pg.fill("#gq", "D")
        pg.wait_for_function("location.hash==='#library' && document.getElementById('q').value==='D'")
        check(pg.evaluate("document.activeElement.id") == "q", "typing in the player's search box goes on in the Library search")
        pg.fill("#q", "")
        pg.click("[data-v=player]")
        pg.click("#qsave")
        pg.wait_for_selector("#askin")
        pg.fill("#askin", "Evening")
        pg.click("#askok")
        pg.click("[data-v=playlists]")
        pg.wait_for_selector("#pl .row")
        check("Evening" in pg.inner_text("#pl"), "save the queue as a playlist")
        pg.click("[data-v=rec]")
        pg.wait_for_function("document.getElementById('recf').getAttribute('src')==='/status'")
        pg.click("[data-v=player]")
        check(pg.get_attribute("#recf", "src") is None, "the recommender page stops running when you leave its tab")
        pg.set_viewport_size({"width": 390, "height": 800})
        pg.click("[data-v=library]")
        check(pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "no sideways scrolling on a phone")
        pg.click("[data-v=player]")
        check(pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "and on the player")
        # --- loading behaviour: instant where possible, explicit where waiting, never stale, never silent
        pg.set_viewport_size({"width": 1100, "height": 800})
        pg.click("[data-v=library]")
        pg.evaluate("cache.clear()")
        mpd.delays = {"lsinfo": 1.2}
        pg.click("#libhead [data-go='']")
        check(pg.evaluate("document.querySelectorAll('#lib .sk').length") > 0, "a folder that is still loading shows placeholders at once")
        check(pg.evaluate("document.querySelectorAll('#libhead .crumbs').length") == 1, "and the path is already shown")
        pg.wait_for_selector("#lib .row", timeout=6000)
        check(pg.evaluate("document.querySelectorAll('#lib .sk').length") == 0, "the placeholders give way to the content")
        pg.click("#libhead [data-go='']")
        check(pg.evaluate("document.querySelectorAll('#lib .row').length") > 0, "a folder seen before opens instantly (no wait at all)")
        pg.wait_for_function("true")
        pg.click("#lib .row")                                   # NAS: not seen yet, slow
        pg.click("#libhead [data-go='']")                       # back to the root at once (instant), while NAS is still loading
        time.sleep(2.0)                                         # the slow answer for NAS arrives now and must be ignored
        txt = pg.inner_text("#lib")
        check("NAS" in txt and "Music" not in txt, "a slow answer for an old click never overwrites what you are looking at now")
        pg.evaluate("cache.clear()")
        mpd.delays = {}
        mpd.fail = {"lsinfo"}
        pg.click("#libhead [data-go='']")
        pg.wait_for_selector("#lib .retry", timeout=4000)
        check("Could not load" in pg.inner_text("#lib"), "a failure is said out loud, with a retry button")
        mpd.fail = set()
        pg.click("#lib .retry")
        pg.wait_for_selector("#lib .row", timeout=4000)
        check(True, "retry works")
        errs[:] = [e for e in errs if "status of 400" not in e]   # the browser logs the failure we caused on purpose
        pg.click("[data-v=player]")
        pg.wait_for_selector("#queue .row")
        n = pg.evaluate("document.querySelectorAll('#queue .row').length")
        mpd.delays = {"deleteid": 1.2}
        pg.click("#queue .row .more")
        pg.click("#sheet button:has-text('Remove from queue')")
        check(pg.evaluate("document.querySelectorAll('#queue .row').length") == n - 1, "removing a song from the queue shows at once")
        check("Removing" in pg.inner_text("#toast"), "and a progress note says it is being done")
        pg.wait_for_function("document.getElementById('toast').style.display==='none' || !document.getElementById('toast').innerText.includes('Removing')", timeout=6000)
        mpd.delays = {}
        # --- phones: nothing may be wider than the screen, tabs at the bottom, the mini player above them
        gamma = songs[2]["file"]
        pg.set_viewport_size({"width": 390, "height": 844})
        pg.evaluate("api('queue',{action:'add',uris:[%r]})" % gamma)
        pg.click("[data-v=player]")
        pg.wait_for_selector("#queue .row:has-text('Gamma')")
        pg.click("#queue .row:has-text('Gamma')")
        pg.wait_for_function("document.getElementById('ttl').textContent.startsWith('Gamma')")
        fits = "document.documentElement.scrollWidth <= window.innerWidth"
        check(pg.evaluate(fits), "a very long title does not make the player page wider than the phone")
        r = pg.evaluate("(()=>{const q=e=>document.getElementById(e).getBoundingClientRect();return {nb:q('tabs').bottom,nt:q('tabs').top,vh:innerHeight,pb:q('bplay').bottom,pr:q('bplay').right,vw:innerWidth}})()")
        check(abs(r["nb"] - r["vh"]) < 2, "the tabs sit at the bottom of the screen (thumb reach)")
        check(r["pr"] <= r["vw"] and r["pb"] < r["nt"] + 400, "the play button is on screen")
        pg.click("[data-v=library]")
        pg.wait_for_selector("#lib .row, #lib .empty")
        check(pg.evaluate(fits), "and the library page")
        r = pg.evaluate("(()=>{const q=e=>document.getElementById(e).getBoundingClientRect();return {mb:q('mini').bottom,nt:q('tabs').top,vis:getComputedStyle(document.getElementById('mini')).display}})()")
        check(r["vis"] != "none" and r["mb"] <= r["nt"] + 1, "the mini player sits above the tabs")
        # tapping the playing bar on another screen opens the Player; its own buttons do not
        prev = pg.evaluate("curView")
        check(prev != "player", "(the playing bar is shown on another screen)")
        pg.click("#mplay")
        pg.wait_for_timeout(300)
        check(pg.evaluate("curView") == prev, "the bar's play button plays or pauses and does not leave the screen")
        pg.click("#mplay")
        pg.wait_for_timeout(300)
        pg.click("#mt")
        pg.wait_for_function("document.getElementById('v-player').classList.contains('on')", timeout=3000)
        check(pg.evaluate("location.hash") == "#player", "tapping the playing bar on another screen opens the Player")
        pg.evaluate("show(%r)" % prev)
        pg.wait_for_function("!document.getElementById('v-player').classList.contains('on')", timeout=3000)
        pg.click("#mini .p")
        pg.wait_for_function("document.getElementById('v-player').classList.contains('on')", timeout=3000)
        check(True, "... also when the progress line under it is tapped")
        pg.evaluate("show(%r)" % prev)
        pg.focus("#mini .t")
        pg.keyboard.press("Enter")
        pg.wait_for_function("document.getElementById('v-player').classList.contains('on')", timeout=3000)
        check(True, "... and with the keyboard (Enter on the title)")
        pg.evaluate("show(%r)" % prev)
        pg.set_viewport_size({"width": 360, "height": 640})
        pg.click("[data-v=player]")
        check(pg.evaluate(fits), "a small phone fits too")
        pg.set_viewport_size({"width": 844, "height": 390})
        pg.click("[data-v=player]")
        check(pg.evaluate(fits) and pg.evaluate("document.getElementById('tabs').getBoundingClientRect().top < 100"),
              "a phone held sideways fits, with the tabs back at the top")
        pg.set_viewport_size({"width": 768, "height": 1024})
        check(pg.evaluate(fits) and pg.evaluate("getComputedStyle(document.getElementById('v-player').querySelector('.grid')).gridTemplateColumns.split(' ').length") == 2,
              "a tablet gets two columns")
        pg.set_viewport_size({"width": 1100, "height": 800})
        # starting from a stop: slow start is shown, an empty queue is explained
        pg.set_viewport_size({"width": 1100, "height": 800})
        pg.click("[data-v=player]")
        pl.command({"cmd": "stop"})
        pg.wait_for_function("document.getElementById('bplay').dataset.s==='play'")
        check(pl.queue() != [], "(the queue has songs for the slow-start check)")
        mpd.delays["play"] = 2.0
        pg.click("#bplay")
        pg.wait_for_selector("#bplay .spin", timeout=500)
        check("Starting" in pg.inner_text("#toast"), "a slow start shows a spinner and 'Starting playback' at once")
        pg.wait_for_function("document.getElementById('bplay').dataset.s==='pause'", timeout=6000)
        check(not pg.is_visible("#toast") or "Starting" not in pg.inner_text("#toast"), "and it clears when playback begins")
        mpd.delays["play"] = 0
        pl.command({"cmd": "stop"})
        pl.queue_action({"action": "clear"})
        pg.wait_for_function("document.getElementById('bplay').dataset.s==='play'")
        pg.click("#bplay")
        pg.wait_for_function("document.getElementById('toast').innerText.includes('queue is empty')", timeout=1500)
        check(mpd.state == "stop" and pg.get_attribute("#bplay", "data-s") == "play", "an empty queue says so and the button stays as it was")
        errs[:] = [e for e in errs if "status of 400" not in e]       # the refusal (no recommender here) is expected
        # with a recommender behind it, Play on an empty queue starts a song and says why
        pl.pathmap = type("M", (), {"to_uri": lambda s, rel, c: rel, "to_rel": lambda s, u: u})()
        pl.starter = lambda seen: (200, {"tracks": [{"rel_path": songs[0]["file"], "title": "Alpha", "artist": "Ann", "album": "Album A", "score": 1}], "how": "taste"})
        pg.click("#bplay")
        pg.wait_for_function("document.getElementById('bplay').dataset.s==='pause'", timeout=6000)
        check(mpd.state == "play" and len(mpd.queue) == 1, "Play on an empty queue starts a song")
        pg.wait_for_function("document.getElementById('toast').innerText.includes('Nothing was queued')", timeout=3000)
        check("Alpha" in pg.inner_text("#toast") and "tend to like" in pg.inner_text("#toast"), "and the page says which song and why")
        pl.starter = None
        pl.pathmap = None
        pl.command({"cmd": "stop"})
        pl.queue_action({"action": "clear"})
        pg.wait_for_function("document.getElementById('bplay').dataset.s==='play'")
        # system monitor
        pg.set_viewport_size({"width": 1100, "height": 800})
        pg.wait_for_function("!document.getElementById('chip').hidden", timeout=6000)
        check(pg.inner_text("#chip").strip() != "…", "the header shows CPU (and temperature when there is a sensor)")
        pg.click("#chip")
        pg.wait_for_selector("#v-sys.on .big", timeout=6000)
        check(pg.evaluate("location.hash") == "#sys" and "CPU" in pg.inner_text("#sysbody") and "Memory" in pg.inner_text("#sysbody"),
              "the chip opens the System tab with CPU and memory")
        check(pg.locator("#sysbody svg.spark").count() >= 1, "graphs are drawn")
        pg.wait_for_function("document.getElementById('sysbody').innerText.includes('Most memory, last hour')", timeout=15000)
        check("MB" in pg.inner_text("#sysbody .peaks"), "the 'What is running' tile names the program that used the most memory in the last hour")
        check(pg.inner_text("#sysbody").count("Highest, last hour") >= 2, "CPU and memory tiles show the highest reading of the last hour")
        a = pg.inner_text("#sysbody .cores")
        check("Core 1" in a and "Running for" in pg.inner_text("#sysbody"), "per-core bars and details are shown")
        pg.wait_for_timeout(2600)
        check(pg.locator("#sysbody .big").count() >= 2, "the numbers keep refreshing without the page flickering to blank")
        # the logo and the address bar change the page, not only the address
        pg.click("#brand")
        pg.wait_for_function("document.getElementById('v-player').classList.contains('on')", timeout=3000)
        check(pg.evaluate("location.hash") == "#player" and pg.is_visible("#v-player") and not pg.is_visible("#v-sys"),
              "clicking the logo from another page opens the Player (it used to change only the address)")
        pg.evaluate("location.hash='#library'")
        pg.wait_for_function("document.getElementById('v-library').classList.contains('on')", timeout=3000)
        check(pg.is_visible("#v-library") and not pg.is_visible("#v-player") and pg.locator("#tabs button.on").get_attribute("data-v") == "library",
              "typing a page's address (#library) opens that page and marks its tab")
        pg.click("[data-v=sys]")
        pg.click("#brand")
        pg.evaluate("location.hash='#sys'")
        pg.wait_for_function("document.getElementById('v-sys').classList.contains('on')", timeout=3000)
        check(pg.is_visible("#v-sys"), "and a link to #sys opens the System tab again")
        pg.set_viewport_size({"width": 390, "height": 844})
        check(pg.evaluate(fits), "the System tab fits a phone")
        r = pg.evaluate("(()=>{const b=[...document.querySelectorAll('#tabs button')].map(x=>x.getBoundingClientRect());return {n:b.length,l:Math.min(...b.map(x=>x.left)),r:Math.max(...b.map(x=>x.right)),w:innerWidth}})()")
        check(r["n"] == 6 and r["l"] >= 0 and r["r"] <= r["w"] + 1, "six tabs fit the phone's bottom bar")
        pg.set_viewport_size({"width": 1100, "height": 800})
        pg.click("[data-v=player]")
        # phones: the player down to the More / Less like this buttons needs no scrolling, whatever the screen
        for w, h in ((390, 844), (360, 740), (375, 667), (430, 932), (412, 915), (360, 640)):
            pg.set_viewport_size({"width": w, "height": h})
            pg.evaluate("window.scrollTo(0,0)")
            m = pg.evaluate("""(()=>{const r=e=>document.querySelector(e).getBoundingClientRect();
                return {fb:r('#bdislike').bottom, nav:r('nav').top, art:r('#art').width, w:innerWidth, sw:document.documentElement.scrollWidth}})()""")
            check(m["fb"] <= m["nav"] + 0.5 and m["art"] >= 90 and m["sw"] <= m["w"] + 1,
                  f"{w}x{h} phone: the player down to 'Less like this' fits above the bottom bar (cover {m['art']:.0f}px)")
        pg.set_viewport_size({"width": 1100, "height": 800})
        # the player goes away and comes back
        pg.screenshot(path=os.path.join(tempfile.gettempdir(), "player_mobile.png"))
        # Avis Labs brand
        pg.set_viewport_size({"width": 1100, "height": 800})
        pg.click("[data-v=player]")
        sym = pg.evaluate("document.getElementById('mark').innerHTML")
        for frag in ('points="26,18 94,18 64,58 56,58" fill="#121417"', 'points="56,62 64,62 94,102 26,102" fill="#B8864B"',
                     'M40 4 Q60 -5 80 4', 'M30 126 Q60 137 90 126', 'cx="99" cy="42" r="5"', 'cx="22" cy="80" r="5"', 'fill="#7A5529"',
                     'stroke-opacity="0.55"'):
            check(frag in sym, "the logo is the exact Avis Labs damaru: " + frag[:28])
        check(pg.get_attribute("#mark", "viewBox") == "0 -20 120 160", "with the brand's viewBox")
        check(pg.inner_text(".brand .wm").strip() == "Listen Deeper" and pg.evaluate("getComputedStyle(document.querySelector('.brand .wm')).fontWeight") == "600",
              "the header carries the 'Listen Deeper' wordmark (Manrope weight 600)")
        check(pg.is_visible(".brand .by") and pg.inner_text(".brand .by").strip() == "by Avis Labs", "the logo is the Listen Deeper lockup with the 'by Avis Labs' note beneath the wordmark")
        m = pg.evaluate("(()=>{const q=s=>document.querySelector(s).getBoundingClientRect();const mk=q('header .mk'),wm=q('.brand .wm'),by=q('.brand .by');return {mw:mk.width,mh:mk.height,wmh:parseFloat(getComputedStyle(document.querySelector('.brand .wm')).fontSize),gap:wm.left-mk.right,byTop:by.top,wmBottom:wm.bottom}})()")
        check(abs(m["mw"] / m["mh"] - 0.75) < 0.02, f"the mark keeps its 3:4 shape: {m['mw']:.0f}x{m['mh']:.0f}")
        check(abs(m["mh"] / m["wmh"] - 2.4) < 0.1 and abs(m["gap"] / m["wmh"] - 0.5) < 0.12, f"lockup proportions: mark {m['mh'] / m['wmh']:.2f} x the wordmark, gap {m['gap'] / m['wmh']:.2f} x")
        check(m["byTop"] >= m["wmBottom"] - 1 and m["wmh"] >= 24, "'by Avis Labs' sits beneath the wordmark, which is at least 24 px (so the note is allowed)")
        pg.set_viewport_size({"width": 390, "height": 844})
        mk = pg.evaluate("document.querySelector('header .mk').getBoundingClientRect().height")
        check(pg.is_visible(".brand .by") and 32 <= mk <= 48, f"on a phone the lockup keeps its note and the mark stays within 32-48 px ({mk:.0f})")
        check(pg.evaluate("document.documentElement.scrollWidth <= innerWidth"), "and the header does not widen the phone page")
        pg.set_viewport_size({"width": 844, "height": 390})
        check(not pg.is_visible(".brand .by"), "held sideways, the header is compact: wordmark under 24 px, so the note is dropped")
        pg.set_viewport_size({"width": 1100, "height": 800})
        check(pg.inner_text("#prodname").split("\n")[0].strip() == "Deeper moOde", "the app is named 'Deeper moOde'")
        # the app name must not look like one of the pages
        d = pg.evaluate("""(()=>{const q=s=>document.querySelector(s),r=s=>q(s).getBoundingClientRect(),cs=s=>getComputedStyle(q(s));
          return {brandBottom:r('.hbar').bottom,navTop:r('#tabs').top,bandBg:cs('.hbar').backgroundColor,navBg:cs('#tabs').backgroundColor,pageBg:cs('body').backgroundColor,
                  brandInNav:!!q('#tabs').querySelector('.brand'),onBg:cs('#tabs button.on').backgroundColor,offBg:cs('#tabs button:not(.on)').backgroundColor,cur:q('#tabs button.on').getAttribute('aria-current'),
                  brandUnderline:cs('.brand').borderBottomWidth,tabs:[...document.querySelectorAll('#tabs button')].map(b=>b.innerText.trim())}})()""")
        check(d["brandBottom"] <= d["navTop"] + 1 and not d["brandInNav"], "the app name sits in its own band above the tabs, not in the tab row")
        check(d["bandBg"] != d["pageBg"], "and that band is a different surface from the page")
        check(d["onBg"] != d["offBg"] and d["cur"] == "page" and d["brandUnderline"] == "0px", "only the current page is marked (filled, aria-current); the app name never is")
        check("Listen Deeper" not in " ".join(d["tabs"]) and "moOde" not in " ".join(d["tabs"]), "no tab carries the app's name")
        pn = pg.evaluate("(()=>{const e=document.getElementById('prodname'),c=getComputedStyle(e);return {tag:e.tagName,cursor:c.cursor,deco:c.textDecorationLine,inNav:!!e.closest('#tabs'),bg:c.backgroundColor,bottom:c.borderBottomWidth}})()")
        pg.set_viewport_size({"width": 768, "height": 1024})
        u = pg.evaluate("getComputedStyle(document.querySelector('#tabs button.on')).borderBottomWidth")
        check(u == "3px", "on a tablet the pages are a tab row under the band, the current one underlined")
        pg.set_viewport_size({"width": 1100, "height": 800})
        check(pn["tag"] == "SPAN" and pn["cursor"] == "default" and pn["deco"] == "none" and not pn["inNav"] and pn["bg"] == "rgba(0, 0, 0, 0)" and pn["bottom"] == "0px",
              "the app name is plain text: not a button or link, no pill, no underline, never in the tab row")
        pg.set_viewport_size({"width": 390, "height": 844})
        r2 = pg.evaluate("(()=>{const a=document.getElementById('prodname').getBoundingClientRect(),b=document.getElementById('tabs').getBoundingClientRect();return [a.bottom,b.top,a.width,innerWidth]})()")
        check(r2[2] <= r2[3] and pg.is_visible("#prodname"), "on a phone the name still shows (on its own line in the band) and the tabs are at the bottom of the screen")
        pg.set_viewport_size({"width": 1100, "height": 800})
        check("Deeper moOde" in pg.title() and "Listen Deeper" in pg.title(), "the tab title names the app and the brand")
        for path, kind in (("/favicon.svg", "image/svg+xml"), ("/favicon.ico", "image/x-icon"), ("/apple-touch-icon.png", "image/png"), ("/icon-512.png", "image/png"), ("/maskable-512.png", "image/png"), ("/site.webmanifest", "application/manifest+json")):
            rsp = pg.request.get(url.rstrip("/") + path)
            check(rsp.ok and rsp.headers["content-type"].startswith(kind) and len(rsp.body()) > 100, f"the kit's {path} is served ({kind})")
        mf = json.loads(pg.request.get(url + "site.webmanifest").text())
        check(mf["name"] == "Deeper moOde" and mf["description"] == "Listen Deeper by Avis Labs" and mf["theme_color"] == "#121417" and mf["background_color"] == "#F4F1EA", "the web manifest names the app and carries the brand colours")
        check(pg.evaluate("[...document.querySelectorAll('link[rel~=icon],link[rel=apple-touch-icon],link[rel=manifest]')].length") >= 4, "and the page links the icons and the manifest")
        check(pg.evaluate("getComputedStyle(document.getElementById('art')).backgroundImage").startswith("url("), "with no cover, the mark is the cover placeholder")
        # both appearances, and the choice sticks
        pg.click("[data-v=sys]")
        pg.click("#themeseg [data-t=dark]")
        check(pg.evaluate("document.documentElement.dataset.theme") == "dark" and pg.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(18, 20, 23)",
              "dark: brand black background")
        check(pg.evaluate("getComputedStyle(document.querySelector('header .lg')).backgroundColor") == "rgb(244, 241, 234)",
              "dark: the mark sits on the warm-paper plate")
        pg.click("#themeseg [data-t=light]")
        check(pg.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(244, 241, 234)", "light: warm paper background")
        check(pg.evaluate("getComputedStyle(document.querySelector('header .lg')).backgroundColor") == "rgba(0, 0, 0, 0)", "light: no plate needed")
        def lum(c):
            v = [x / 255 for x in c]
            v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
            return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
        def ratio(a, b):
            la, lb = sorted([lum(a), lum(b)], reverse=True)
            return (la + 0.05) / (lb + 0.05)
        for theme in ("light", "dark"):
            pg.click(f"#themeseg [data-t={theme}]")
            pairs = pg.evaluate("""(()=>{const g=n=>{const d=document.createElement('i');d.style.color='var(--'+n+')';document.body.appendChild(d);const c=getComputedStyle(d).color;d.remove();return c.match(/\\d+/g).slice(0,3).map(Number)};
              return {text:g('text'),dim:g('dim'),bg:g('bg'),panel2:g('panel2'),accent:g('accent'),onaccent:g('onaccent'),brasttext:g('brasttext'),bad:g('bad')}})()""")
            for name, fg, bgk, need in (("text", "text", "bg", 4.5), ("secondary text", "dim", "bg", 4.5), ("secondary text on panels", "dim", "panel2", 4.5),
                                     ("button text", "onaccent", "accent", 4.5), ("brass text", "brasttext", "bg", 4.5), ("error", "bad", "bg", 4.5)):
                r = ratio(pairs[fg], pairs[bgk])
                check(r >= need, f"{theme}: {name} contrast {r:.1f}:1 (needs {need})")
        pg.click("#themeseg [data-t=dark]")
        pg.reload()
        pg.wait_for_selector("#dot.ok")
        check(pg.evaluate("document.documentElement.dataset.theme") == "dark", "the chosen appearance is remembered after a reload")
        pg.click("[data-v=sys]")
        check("Listen Deeper" in pg.inner_text("#about") and "by Avis Labs" in pg.inner_text("#about") and "Deeper moOde" in pg.inner_text("#about"), "the About card shows the stacked lockup ('Listen Deeper', 'by Avis Labs') and the app name 'Deeper moOde'")
        check("© Avis Labs. Listen Deeper is a brand of Avis Labs." in pg.inner_text("#foot"), "the footer carries the company line")
        check("moOde audio player" in pg.inner_text("#about") and "not an official moOde product" in pg.inner_text("#about"), "and says what the app is: it adds to moOde, and it is not an official moOde product")
        pg.screenshot(path=os.path.join(tempfile.gettempdir(), "brand_dark_sys.png"), full_page=True)
        pg.click("#themeseg [data-t=auto]")
        check(pg.evaluate("document.documentElement.dataset.theme") is None, "Auto goes back to following the device")
        # software update card
        vf = Path(tempfile.mkdtemp(prefix="ver-")) / "VERSION"
        su.VERSION_FILE = vf
        vf.write_text("1.0.0\n")
        newver = "1.1.0"
        su.latest = lambda force=False: {"tag": "v1.1.0", "version": newver, "notes": "Faster page and a System tab", "date": "2026-12-14T00:00:00Z", "url": ""}
        sf = config.DATA / "selfupdate.json"
        def write_state(phase, msg, ok=None):
            d = {"phase": phase, "message": msg, "from": "1.0.0", "to": newver, "started": time.time(), "updated": time.time()}
            if ok is not None:
                d["ok"] = ok
            sf.write_text(json.dumps(d))
        def good_start(embedder_running=False):
            def go():
                write_state("downloading", "Downloading v1.1.0 from GitHub")
                time.sleep(1.5)
                write_state("installing", "Installing the new version (this restarts the page; music keeps playing)")
                time.sleep(1.5)
                vf.write_text(newver + "\n")
                write_state("done", "Updated to version 1.1.0", True)
            threading.Thread(target=go, daemon=True).start()
            return True, "Update started."
        su.start = good_start
        su.SYSTEMCTL = "/bin/true"
        _isdir = os.path.isdir
        os.path.isdir = lambda x: True if x == "/run/systemd/system" else _isdir(x)
        pg.set_viewport_size({"width": 1100, "height": 800})
        pg.click("[data-v=sys]")
        pg.wait_for_selector("#upd .upd-badge", timeout=6000)
        txt = pg.inner_text("#upd")
        check("version 1.0.0" in txt and "version 1.1.0" in txt and "Update available" in txt and "Faster page" in txt and "aaaaaaa" not in txt,
              "the update card shows the installed version number, the newest release (with its notes) and that an update is available")
        check("Version 1.0.0" in pg.inner_text("#about") and "v1.0.0" in pg.inner_text("#foot"), "the About card and the footer show the version number")
        pg.click("#updask")
        check("Music keeps playing" in pg.inner_text("#upd") and "put back automatically" in pg.inner_text("#upd"), "'Update now' first explains what will happen")
        pg.click("#updno")
        check(pg.locator("#updgo").count() == 0 and pg.locator("#updask").count() == 1, "and can be cancelled")
        pg.click("#updask")
        pg.click("#updgo")
        pg.wait_for_function("document.getElementById('upd').innerText.includes('Downloading')", timeout=5000)
        check("restarts" in pg.inner_text("#upd") or "goes away" in pg.inner_text("#upd"), "progress is shown with a spinner, and what to expect")
        check(pg.locator("#updgo,#updask").count() == 0, "the buttons are gone while it runs")
        pg.wait_for_function("document.getElementById('upd').innerText.includes('Installing')", timeout=5000)
        with pg.expect_navigation(timeout=15000):
            pass                                           # the page reloads itself when the update reports success
        pg.wait_for_selector("#upd .upd-badge", timeout=8000)
        check("Up to date" in pg.inner_text("#upd") and "version 1.1.0" in pg.inner_text("#upd") and "v1.1.0" in pg.inner_text("#foot"), "after the update the page reloads and shows the new version, up to date")
        # a failed update
        sf.unlink()
        vf.write_text("1.0.0\n")
        def bad_start(embedder_running=False):
            threading.Timer(0.8, lambda: write_state("failed", "the installer failed: the previous version was restored", False)).start()
            return True, "Update started."
        su.start = bad_start
        pg.click("[data-v=sys]")
        pg.click("#updask"); pg.click("#updgo")
        pg.wait_for_function("document.getElementById('upd').innerText.includes('last update failed')", timeout=8000)
        check("previous version was restored" in pg.inner_text("#upd") and pg.locator("#updask").count() == 1, "a failed update is reported with the reason, and can be retried")
        check(pg.locator("#upddismiss").count() == 1, "the failure banner can be dismissed")
        pg.click("#upddismiss")
        check("last update failed" not in pg.inner_text("#upd") and pg.locator("#updask").count() == 1, "dismissing it hides the banner")
        pg.reload(); pg.wait_for_selector("#updask", timeout=8000)
        check("last update failed" not in pg.inner_text("#upd"), "and it stays hidden after the page is reloaded")
        def failure(age, frm="1.0.0", why="old trouble"):
            sf.write_text(json.dumps({"phase": "failed", "message": why, "from": frm, "to": newver, "started": time.time() - age,
                                      "updated": time.time() - age, "ok": False}))
            pg.reload(); pg.wait_for_selector("#updask", timeout=8000)
        failure(60, why="fresh trouble")
        check("fresh trouble" in pg.inner_text("#upd"), "a new failure is shown (also after a reload)")
        failure(7200)
        check("old trouble" not in pg.inner_text("#upd") and "last update failed" not in pg.inner_text("#upd"),
              "a failure from two hours ago is history: no banner next to a working Update now")
        failure(60, frm="0.9.0", why="from another version")
        check("another version" not in pg.inner_text("#upd"), "a failure from before the installed version changed is not shown")
        # refused (for example the embedder is running)
        sf.unlink()
        su.start = lambda embedder_running=False: (False, "The embedder is running. Stop it (or wait until it finishes) and then update.")
        pg.click("#updask"); pg.click("#updgo")
        pg.wait_for_function("document.getElementById('upd').innerText.includes('embedder is running')", timeout=5000)
        check(pg.locator("#updask").count() == 1, "a refusal is shown in words and nothing is left spinning")
        # installed before version numbers existed (VERSION in the old commit format)
        vf.write_text(json.dumps({"sha": "a" * 40, "ref": "main", "at": 1}))
        pg.click("[data-v=player]"); pg.click("[data-v=sys]")
        pg.wait_for_function("document.getElementById('upd').innerText.includes('no version number')", timeout=5000)
        check("no version number" in pg.inner_text("#upd") and "Update available" in pg.inner_text("#upd"), "a copy from before version numbers says so and is offered the newest release")
        # no release published yet
        su.latest = lambda force=False: {"error": "No release has been published yet."}
        pg.click("[data-v=player]"); pg.click("[data-v=sys]")
        pg.wait_for_function("document.getElementById('upd').innerText.includes('No release')", timeout=5000)
        check("Update available" not in pg.inner_text("#upd"), "with no release published the card says so and does not claim an update")
        su.latest = lambda force=False: {"tag": "v1.1.0", "version": newver, "notes": "Faster page and a System tab", "date": "2026-12-14T00:00:00Z", "url": ""}
        vf.write_text("1.0.0\n")
        pg.click("[data-v=player]"); pg.click("[data-v=sys]")
        pg.wait_for_selector("#upd .upd-badge", timeout=5000)
        pg.set_viewport_size({"width": 390, "height": 844})
        check(pg.evaluate(fits), "the update card fits a phone")
        pg.set_viewport_size({"width": 1100, "height": 800})
        os.path.isdir = _isdir
        # --- the room correction helper
        with mpd.cv:
            mpd.fixed_volume = False
            mpd.emit("mixer")
        pg.evaluate("show('player')")
        pg.evaluate("api('queue',{action:'replace',uris:[%r,%r]})" % (songs[0]["file"], songs[1]["file"]))
        pg.wait_for_function("S&&S.song&&S.song.title==='Alpha'&&S.state==='play'")
        room = webui.HOOKS["room"] = R.Room(pl, port=srv.server_address[1]).start()
        shots = os.environ.get("ROOM_SHOTS")
        pg.click("[data-v=room]")
        pg.wait_for_selector("#v-room [data-clip=level] button")
        check(pg.locator("#tabs [data-v=room]").inner_text().strip() == "Room correction helper", "the side menu names the page in full")
        r = pg.evaluate("(()=>{const n=document.getElementById('rnote'),t=n.getBoundingClientRect();return {txt:n.innerText,top:t.top,bottom:t.bottom,h:innerHeight,prev:n.previousElementSibling.tagName}})()")
        check("meant to work with the Calibrate Stereo app" in r["txt"] and r["prev"] == "H1" and r["bottom"] < r["h"], "the page says at the top that it goes with the Calibrate Stereo app")
        check(pg.is_disabled("[data-clip=level] button") and pg.is_disabled("[data-clip=sweep] button"), "nothing can be played before the volume box is ticked")
        pg.check("#rquiet")
        pg.click("[data-clip=level] button")
        pg.wait_for_function("document.querySelector('[data-clip=level] button').textContent==='Stop'")
        check(mpd.current()["file"].endswith(R.CLIPS["level"]["file"]), "Play plays the level check in moOde")
        pg.wait_for_function("document.querySelector('[data-clip=level] .now').innerText.includes('Loading')")
        pg.wait_for_function("RM.d.status==='playing'", timeout=8000)
        check(mpd.state == "play", "after loading it first")
        with mpd.cv:
            mpd.elapsed = 5
        pg.wait_for_function("document.querySelector('[data-clip=level] .now').innerText.includes('Left speaker')", timeout=4000)
        with mpd.cv:
            mpd.elapsed = 20
        pg.wait_for_function("document.querySelector('[data-clip=level] .now').innerText.includes('Right speaker')", timeout=4000)
        check(pg.is_visible("text=“Alpha” was interrupted"), "it says which speaker plays, and which song was interrupted")
        check(pg.is_visible("#rrate") and "44.1 kHz" in pg.inner_text("#rrate"), "a player that resamples the clip is pointed out")
        pg.evaluate("(()=>{const v=document.getElementById('rvol');v.value=23;v.dispatchEvent(new Event('input'));v.dispatchEvent(new Event('change'))})()")
        pg.wait_for_timeout(300)
        check(mpd.volume == 23, "the volume can be set from the page")
        if shots:
            pg.screenshot(path=shots + "/room1.png")
        for w, h in ((390, 844), (360, 640), (844, 390)):
            pg.set_viewport_size({"width": w, "height": h})
            r = pg.evaluate("(()=>{const b=[...document.querySelectorAll('#tabs button')].map(x=>x.getBoundingClientRect());return {l:Math.min(...b.map(x=>x.left)),r:Math.max(...b.map(x=>x.right)),w:innerWidth,o:[...document.querySelectorAll('#tabs button')].some(x=>x.scrollWidth>x.clientWidth+1)}})()")
            check(pg.evaluate(fits) and (w > 700 or (r["r"] <= r["w"] + 1 and not r["o"])), f"the page and its tab fit {w}x{h}")
            if shots:
                pg.screenshot(path=f"{shots}/room{w}.png", full_page=True)
        pg.set_viewport_size({"width": 1100, "height": 800})
        pg.click("[data-clip=level] button")
        pg.wait_for_function("document.querySelector('[data-clip=level] button').textContent==='Play'")
        check(mpd.state == "stop", "Stop stops the clip")
        pg.click("[data-clip=sweep] button")
        pg.wait_for_function("document.querySelector('[data-clip=sweep] button').textContent==='Stop'")
        pg.click("[data-r=resume]")
        pg.wait_for_function("!document.querySelector('[data-r=resume]')")
        check(mpd.current()["file"] == songs[0]["file"] and mpd.state == "play" and len(mpd.queue) == 2, "Finish and resume music goes back to the song and the queue")
        pg.reload()
        pg.wait_for_function("document.getElementById('v-room').classList.contains('on')")
        check(not pg.is_checked("#rquiet"), "the page's address (#room) opens it, and the volume must be confirmed again")
        # control page: running while music plays needs a clear warning and a tick
        cp = b.new_page(viewport={"width": 900, "height": 900})
        cp.goto(url + "status")
        cp.wait_for_selector("#go")
        check(not cp.is_visible("#fw") and cp.is_enabled("#go"), "normally Start embedding is plain, with no warning")
        cp.check("#force")
        check(cp.is_visible("#fw") and "break up" in cp.inner_text("#fw") and "network" in cp.inner_text("#fw"),
              "ticking 'run even while music is playing' shows the strong warning with the consequences")
        check(cp.is_disabled("#go") and "music may break up" in cp.inner_text("#go"), "Start is disabled and says what it will do")
        cp.check("#ack")
        check(cp.is_enabled("#go"), "it only enables after 'I understand'")
        cp.uncheck("#force")
        check(not cp.is_visible("#fw") and not cp.is_checked("#ack") and cp.is_enabled("#go"), "unticking clears the warning and the tick")
        errs[:] = [e for e in errs if "status of 409" not in e]       # the refusal we provoked on purpose
        b.close()
    check(not errs, "no errors in the browser console" + (": " + "; ".join(errs[:3]) if errs else ""))
    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
