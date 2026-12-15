#!/usr/bin/env python3
"""Tests of reading the cover picture out of the song file itself (covers.py), instead of asking MPD to read the whole file.

  python tests/test_covers.py        (needs the mutagen package, which the installer adds)
"""
import os
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, ID3
    from mutagen.wave import WAVE
except ImportError:
    print("mutagen is not installed: cover test skipped")
    sys.exit(0)
import covers  # noqa: E402
import player as P  # noqa: E402

FRONT = b"\x89PNG\r\n\x1a\n" + b"F" * 30000
BACK = b"\x89PNG\r\n\x1a\n" + b"B" * 20000
passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def read_bytes():
    """Bytes this process has read so far (Linux: /proc/self/io)."""
    try:
        for line in open("/proc/self/io"):
            if line.startswith("rchar:"):
                return int(line.split()[1])
    except OSError:
        pass
    return None


def make_wav(path, mb):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        chunk = b"\x00" * (1 << 20)
        for _ in range(mb):
            w.writeframes(chunk)
    f = WAVE(str(path))
    f.add_tags()
    f.tags.add(APIC(encoding=3, mime="image/png", type=4, desc="back", data=BACK))
    f.tags.add(APIC(encoding=3, mime="image/png", type=3, desc="front", data=FRONT))
    f.save()


def make_flac(path):
    sr, ch, bps, total = 44100, 2, 16, 44100
    packed = (sr << 44) | ((ch - 1) << 41) | ((bps - 1) << 36) | total
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + struct.pack(">Q", packed) + b"\x00" * 16
    Path(path).write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + info)
    f = FLAC(str(path))
    pic = Picture()
    pic.type, pic.mime, pic.data = 3, "image/png", FRONT
    f.add_picture(pic)
    f.save()


def make_mp3(path):
    Path(path).write_bytes((b"\xff\xfb\x90\x64" + b"\x00" * 413) * 12)
    t = ID3()
    t.add(APIC(encoding=3, mime="image/png", type=3, desc="front", data=FRONT))
    t.save(str(path))


class FakeClient:
    def __init__(self, log):
        self.log, self.timeout = log, 5

    def connect(self, host, port):
        pass

    def password(self, p):
        pass

    def disconnect(self):
        pass

    def albumart(self, uri):
        self.log.append(("albumart", uri))
        raise P.CommandError("52@0 {albumart} No file exists")

    def readpicture(self, uri):
        self.log.append(("readpicture", uri))
        return None


def main():
    root = Path(tempfile.mkdtemp(prefix="covers-"))
    os.environ["MUSICREC_MPD_MUSIC_DIR"] = str(root)
    album = root / "NAS" / "Nas" / "Album"
    album.mkdir(parents=True)

    print("reading the picture from the file")
    make_wav(album / "01 Big.wav", 60)
    size = (album / "01 Big.wav").stat().st_size
    before, t0 = read_bytes(), time.time()
    got = covers.embedded(str(album / "01 Big.wav"))
    took = time.time() - t0
    after = read_bytes()
    check(got == FRONT, f"a {size // 1000000} MB WAV gives its picture, and the front cover is preferred over the back")
    if before is not None:
        check(after - before < 1_000_000, f"... reading {(after - before) // 1000} KB of it, not the whole file")
    check(took < 1.0, f"... in {took * 1000:.0f} ms")
    make_flac(album / "02 Song.flac")
    check(covers.embedded(str(album / "02 Song.flac")) == FRONT, "a FLAC gives its picture")
    make_mp3(album / "03 Song.mp3")
    check(covers.embedded(str(album / "03 Song.mp3")) == FRONT, "an MP3 gives its picture")
    (album / "04 Broken.flac").write_bytes(b"not a flac file at all" * 50)
    check(covers.embedded(str(album / "04 Broken.flac")) is None, "a damaged file gives no picture and no crash")
    (album / "05 Plain.wav").write_bytes((album / "01 Big.wav").read_bytes()[:2000])
    check(covers.embedded(str(album / "05 Plain.wav")) is None, "a file without a picture gives None")

    print("finding the file")
    check(covers.music_path("NAS/Nas/Album/01 Big.wav") == str(album / "01 Big.wav"), "the player's path is found under the music folder")
    check(covers.music_path("NAS/Nas/Album/missing.wav") is None, "a song that is not there is None")
    for bad in ("../../etc/passwd.wav", "NAS/../../../etc/passwd.flac", "/etc/passwd.flac", "NAS//Nas/x.wav", "NAS/Nas/Album/notes.txt", "", "NAS/Nas/a\0b.wav"):
        check(covers.music_path(bad) is None, f"a path from the web is refused: {bad!r}")

    print("other disks and shares")
    mpd_dir = root / "mpdmusic"
    (mpd_dir / "SDCARD").mkdir(parents=True)
    os.environ["MUSICREC_MPD_MUSIC_DIR"] = str(mpd_dir)                       # MPD's own folder is not on this machine's disks
    usb = root / "media" / "Disk1" / "Rock"
    nas = root / "mnt" / "NAS" / "Music" / "Jazz"
    internal = root / "internal" / "Library" / "Pop"
    for d in (usb, nas, internal):
        d.mkdir(parents=True)
    make_flac(usb / "01 Song.flac")
    make_flac(nas / "02 Song.flac")
    make_flac(internal / "03 Song.flac")
    os.environ["MUSICREC_DRIVE_DIRS"] = f"{root / 'media'}:{root / 'mnt' / 'NAS'}"
    os.environ["MUSICREC_EXTRA_DRIVES"] = f"Internal={root / 'internal'}"
    os.environ["MUSICREC_LIBRARY"] = ""
    import importlib
    import config as _config
    importlib.reload(_config)
    check(covers.music_path("USB/Disk1/Rock/01 Song.flac") == str(usb / "01 Song.flac"), "a USB disk: USB/Disk1/Rock/... is found under /media/Disk1")
    check(covers.music_path("NAS/Music/Jazz/02 Song.flac") == str(nas / "02 Song.flac"), "a NAS share is found under its mount")
    check(covers.music_path("Library/Pop/03 Song.flac") == str(internal / "03 Song.flac"), "an internal disk named by hand is found")
    check(covers.embedded(covers.music_path("USB/Disk1/Rock/01 Song.flac")) == FRONT, "... and its picture is read like any other")
    (mpd_dir / "SDCARD" / "Tunes").mkdir()
    make_flac(mpd_dir / "SDCARD" / "Tunes" / "04 Song.flac")
    check(covers.music_path("SDCARD/Tunes/04 Song.flac") == str(mpd_dir / "SDCARD" / "Tunes" / "04 Song.flac"),
          "anything in MPD's own music folder (SD card, any link) is found exactly as MPD finds it")
    conf = root / "mpd.conf"
    conf.write_text('# comment\nmusic_directory   "%s"  # where\nport 6600\n' % (mpd_dir,))
    del os.environ["MUSICREC_MPD_MUSIC_DIR"]
    covers.MPD_CONF = (str(root / "nope.conf"), str(conf))
    check(covers._mpd_music_dir() == str(mpd_dir), "without the setting, the music_directory of MPD's own config is used")
    covers.MPD_CONF = (str(root / "nope.conf"),)
    check(covers._mpd_music_dir() == "/var/lib/mpd/music", "... and moOde's default folder when there is no config")
    os.environ["MUSICREC_MPD_MUSIC_DIR"] = str(root)

    print("in the player")
    log = []
    p = P.Player("127.0.0.1", 6600, client_factory=lambda: FakeClient(log), moode_web="")
    got = p.art_for("NAS/Nas/Album/01 Big.wav")
    check(got and got[0] == FRONT and got[1] == "image/png", "the cover of a WAV album comes from the file")
    check(not any(c[0] == "readpicture" for c in log), "... MPD's slow readpicture is not used")
    check([c[0] for c in log] == ["albumart"], "... only the quick look for a cover.jpg beside the songs is asked of MPD")
    del log[:]
    check(p.art_for("NAS/Nas/Album/01 Big.wav")[0] == FRONT and log == [], "the second ask is served from memory")
    del log[:]
    p.art_for("NAS/Other/Gone/01 Lost.wav")
    check(not any(c[0] == "readpicture" for c in log), "a WAV that cannot be reached from here is never sent to readpicture (it reads the whole file)")
    del log[:]
    p.art_for("NAS/Other/Gone2/01 Lost.flac")
    check(any(c[0] == "readpicture" for c in log), "another format that cannot be reached still falls back to MPD")
    del log[:]
    p.art_for("NAS/Nas/Album/05 Plain.wav")
    check(not any(c[0] == "readpicture" for c in log), "a reachable file without a picture is not sent to readpicture either")

    print()
    print(f"all {len(passed)} checks passed")


if __name__ == "__main__":
    main()
