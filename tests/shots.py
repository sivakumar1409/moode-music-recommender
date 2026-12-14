"""Screenshots of the player page at phone, tablet and desktop sizes (a design aid, not a pass/fail test).
   python tests/shots.py OUTDIR      (needs Playwright with Chromium; skips quietly without it)"""
import os, sys, tempfile, threading, time
from http.server import ThreadingHTTPServer
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("MUSICREC_DATA", tempfile.mkdtemp())
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("no playwright -> skipped"); sys.exit(0)
import fake_mpd, player as P, webui
from test_ui_browser import png, song

SIZES = {"phone": (390, 844), "small": (360, 640), "landscape": (844, 390), "tablet": (768, 1024), "desktop": (1280, 800)}

def main(out):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    titles = ["Uyir Konda Rojaave (Remastered 2004 Version)", "Pachamala Poovu", "Vaa Vaa Vasanthamey", "Kalyanam Kacheri",
              "En Mel Vizhunda Mazhai Thuliye", "Mellisaye", "Ennavale", "Kannukkul Kannai", "Thendral Vanthu", "Anbe Sivam"]
    songs = [song("Album A", i + 1, t, "A. R. Rahman, Hariharan, Sadhana Sargam", "Very Long Album Name of a Film (Original Motion Picture Soundtrack)")
             for i, t in enumerate(titles)] + [song("Album B", 1, "Delta", "Bob", "Album B")]
    mpd = fake_mpd.FakeMPD(songs, covers={"NAS/Music/Album A": png(300, 300, (200, 80, 60))})
    _, port = fake_mpd.serve(mpd)
    pl = P.Player("127.0.0.1", port, moode_web=""); pl.start(); webui.HOOKS["player"] = pl
    srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler); srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    with sync_playwright() as p:
        b = p.chromium.launch()
        for name, (w, h) in SIZES.items():
            ctx = b.new_context(viewport={"width": w, "height": h}, device_scale_factor=2, has_touch=w < 900, is_mobile=w < 900)
            pg = ctx.new_page(); pg.goto(url); pg.wait_for_selector("#dot.ok")
            pg.evaluate("api('queue',{action:'clear'}).then(()=>api('queue',{action:'add',dirs:['NAS/Music/Album A']}))")
            pg.wait_for_selector("#queue .row"); pg.evaluate("cmd('playid',{id:S.songid||1})") if False else None
            pg.click("#queue .row"); time.sleep(0.6)
            pg.evaluate("window.scrollTo(0,0)"); time.sleep(0.2)
            pg.screenshot(path=str(out / f"{name}-player.png"))
            pg.click("[data-v=library]"); pg.wait_for_selector("#lib .row"); pg.click("#lib .row"); time.sleep(0.4)
            pg.screenshot(path=str(out / f"{name}-library.png"))
            if w < 900 or name == "tablet":
                pg.click("#lib .row .more") if pg.query_selector("#lib .row .more") else None
                time.sleep(0.2); pg.screenshot(path=str(out / f"{name}-sheet.png"))
            ctx.close()
        b.close()
    print("screenshots in", out)

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else tempfile.gettempdir())
