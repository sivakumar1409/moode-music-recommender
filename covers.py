"""Cover pictures embedded in song files, read straight from the file.

Asking MPD for an embedded picture (its `readpicture` command) makes it read the whole file: a 58 MB WAV took 71 seconds over
the network to give a 1 MB picture, and while it does that every other command to the player waits too. The picture is a few
hundred KB at a known place in the file (an ID3 chunk at the end of a WAV, a block at the start of a FLAC), so here only
the tags are read: a few KB, whatever the size of the song. Only the picture is returned; nothing else of the file is used.

Works for any disk or share that is mounted on this machine (a NAS, a USB disk, an internal disk, an SD card), not only the NAS.
Settings: MUSICREC_MPD_MUSIC_DIR (else the music_directory of /etc/mpd.conf, else /var/lib/mpd/music); the drive folders and
drives named by hand (MUSICREC_DRIVE_DIRS, MUSICREC_EXTRA_DRIVES, MUSICREC_LIBRARY) are searched as well.
"""
import base64
import os
import threading

try:
    import mutagen
except ImportError:                                     # the page still works; pictures then come from MPD as before
    mutagen = None

AUDIO = {".wav", ".flac", ".mp3", ".m4a", ".mp4", ".aac", ".ogg", ".opus", ".oga", ".aif", ".aiff", ".dsf", ".dff", ".wv", ".ape", ".wma"}
LIMIT = 8_000_000                                       # a picture bigger than this is not a cover
SLOTS = threading.Semaphore(2)                          # at most two files are opened at once (a slow network share)


def available():
    return mutagen is not None


_last_base = None
MPD_CONF = ("/etc/mpd.conf", "/etc/mpd/mpd.conf")


def _mpd_music_dir():
    """MPD's music folder: MUSICREC_MPD_MUSIC_DIR, else the music_directory line of its config, else moOde's default."""
    env = os.environ.get("MUSICREC_MPD_MUSIC_DIR")
    if env:
        return env
    for conf in MPD_CONF:
        try:
            for line in open(conf, encoding="utf-8", errors="replace"):
                s = line.split("#")[0].strip()
                if s.startswith("music_directory"):
                    return s.split(None, 1)[1].strip().strip('"\'')
        except (OSError, IndexError):
            continue
    return "/var/lib/mpd/music"


def _bases():
    """Folders a song's path can start in, besides MPD's own music folder: every place this program already looks for
    music (the main library, the drive folders and the drives found in them, drives named by hand). Any mounted disk or
    share counts: a NAS, a USB disk, an internal disk, an SD card."""
    import drives
    out = []
    try:
        s = drives.settings()
        dirs = list(s["dirs"])
        out += [folder for _, folder in s["extra"]]
    except Exception:
        dirs = ["/media", "/mnt/NAS", "/mnt"]
    try:
        import config
        if config.DEFAULT_LIBRARY:
            out.append(str(config.DEFAULT_LIBRARY))
    except Exception:
        pass
    for d in dirs:
        out.append(d)
        try:
            out += [os.path.join(d, n) for n in sorted(os.listdir(d))][:60]
        except OSError:
            pass
    seen, uniq = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def music_path(uri):
    """The file on this machine for a player path like NAS/Music/Album/01 Song.wav, or None (not found, or not safe).
    MPD's music folder holds links to every disk and share (NAS/..., USB/..., SDCARD/...), so the path is first tried
    there, exactly as MPD does. If that folder is not on this machine, the rest of the path is tried under each place
    music lives: a path NAS/Music/Album/x.wav may be /mnt/NAS/Music/Album/x.wav, and USB/Disk1/Rock/x.flac may be
    /media/Disk1/Rock/x.flac."""
    global _last_base
    if not uri or "\0" in uri or uri.startswith("/") or os.path.splitext(uri)[1].lower() not in AUDIO:
        return None
    parts = uri.split("/")
    if ".." in parts or "" in parts or "." in parts:
        return None
    p = os.path.join(_mpd_music_dir(), uri)
    if os.path.isfile(p):
        return p
    bases = _bases()
    if _last_base in bases:
        bases.remove(_last_base)
        bases.insert(0, _last_base)
    for base in bases:
        for i in range(len(parts)):                      # the whole path, then without its first folder, and so on
            p = os.path.join(base, *parts[i:])
            if os.path.isfile(p):
                _last_base = base
                return p
    return None


def _pictures(f):
    """(type, bytes) of every picture in an opened mutagen file, whatever the format."""
    out = [(p.type, bytes(p.data)) for p in (getattr(f, "pictures", None) or [])]              # FLAC, Ogg FLAC
    tags = getattr(f, "tags", None)
    if tags is None:
        return out
    if hasattr(tags, "getall"):                                                                # ID3: MP3, WAV, AIFF, DSF
        out += [(a.type, bytes(a.data)) for a in tags.getall("APIC")]
    try:
        out += [(3, bytes(c)) for c in (tags.get("covr") or [])]                               # MP4 / M4A
    except (AttributeError, TypeError):
        pass
    try:
        for b in tags.get("metadata_block_picture") or []:                                     # Ogg Vorbis / Opus
            p = mutagen.flac.Picture(base64.b64decode(b))
            out.append((p.type, bytes(p.data)))
    except Exception:
        pass
    return out


def embedded(path):
    """The cover picture inside a song file as bytes (the front cover if there is one), or None."""
    if mutagen is None:
        return None
    with SLOTS:
        try:
            f = mutagen.File(path)
            pics = _pictures(f) if f is not None else []
        except Exception:                                                                      # damaged tags: no picture, no crash
            return None
    pics = [p for p in pics if 100 < len(p[1]) <= LIMIT]
    if not pics:
        return None
    return next((d for t, d in pics if t == 3), pics[0][1])
