"""Cover pictures embedded in song files, read straight from the file.

Asking MPD for an embedded picture (its `readpicture` command) makes it read the whole file: a 58 MB WAV took 71 seconds over
the network to give a 1 MB picture, and while it does that every other command to the player waits too. The picture is a few
hundred KB at a known place in the file (an ID3 chunk at the end of a WAV, a block at the start of a FLAC), so here only
the tags are read: a few KB, whatever the size of the song. Only the picture is returned; nothing else of the file is used.

Settings: MUSICREC_MPD_MUSIC_DIR (/var/lib/mpd/music, where moOde keeps its NAS/ USB/ folders). The player's own names
NAS/... and USB/... are also looked up under /mnt/NAS and /media, where moOde mounts them.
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


def music_path(uri):
    """The file on this machine for a player path like NAS/Music/Album/01 Song.wav, or None (not found, or not safe)."""
    if not uri or "\0" in uri or uri.startswith("/") or os.path.splitext(uri)[1].lower() not in AUDIO:
        return None
    parts = uri.split("/")
    if ".." in parts or "" in parts:
        return None
    roots = [os.environ.get("MUSICREC_MPD_MUSIC_DIR", "/var/lib/mpd/music")]
    rest = "/".join(parts[1:])
    if parts[0] == "NAS" and rest:
        roots.append(("/mnt/NAS", rest))
    if parts[0] == "USB" and rest:
        roots.append(("/media", rest))
    for r in roots:
        p = os.path.join(r, uri) if isinstance(r, str) else os.path.join(r[0], r[1])
        if os.path.isfile(p):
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
