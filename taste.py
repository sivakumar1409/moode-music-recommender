#!/usr/bin/env python3
"""Learning from what you play and skip.

Reads data/plays.sqlite (one row per play: finished, skipped, how long you listened) and turns it into a per-song
score offset (Recommender.bias) that is ADDED to the sound-similarity score. All offsets are in score units, so
they can be compared with how far apart the candidates are: in the first 636-song test, the best pick leads the
5th best by about 0.03, the 10th by 0.04, the 20th by 0.06 and the 50th by 0.08. A bigger library packs the
candidates closer, so the same offset moves a song further.

What counts (everything fades with time, see the half-lives):
  early skip  skipped within min(30 s, 20% of the song)       strong "not this"
  late skip   skipped later, before 80% of the song            weak "not now"
  finished    played to within 8 s of the end, or to 80%+      positive
  stopped / still playing                                      ignored (pausing is not an opinion)

What it does (defaults below; override any of them in data/taste.json, picked up within seconds, no restart):
  1  the song itself      early skip -0.25, late skip -0.05 (sum capped at -0.50), half-life 21 days
  2  its closest sounds   the 30 nearest songs get up to -0.06 x strength, fading with rank (sum capped at -0.12)
  3  the artist           3+ plays and mostly skipped: up to -0.08;  5+ plays and mostly finished: up to +0.04
                          (songs with no artist tag, or "Unknown artist", are left out)
  3b the album folder     the same idea for the folder a song sits in (a film's soundtrack): -0.05 / +0.03
  4  your taste           songs that sound like what you finish: +0.04 per standard deviation (max about +0.08);
                          like what you skip: -0.04 per standard deviation; fades in over the first ~50 plays
  5  time of day         what you finish at about this hour on this kind of day (weekday/weekend): +0.02 per
                          standard deviation (max about +0.04); needs 10+ such plays
  6  favourites          finished 3+ times and not skipped: +0.02, up to +0.04
  7  your playlists       songs in the saved playlists you let count (playlists.py): +0.02 per playlist, up to +0.04,
                          unless you skipped the song early; they also count as half a finished song each in
                          "your taste" (4), so the taste profile is useful long before the play log is
"""
import json
import logging
import math
import os
import sqlite3
import time
import unicodedata

import numpy as np

import config

DEFAULTS = {
    "enabled": True,
    "early_skip_seconds": 30, "early_skip_fraction": 0.2, "mostly_played_fraction": 0.8,
    "window_days": 90,
    "song_early_skip": -0.25, "song_late_skip": -0.05, "song_cap": -0.50, "song_half_life_days": 21,
    "neighbour_skip": -0.06, "neighbour_count": 30, "neighbour_cap": -0.12, "neighbour_max_songs": 150,
    "artist_skip": -0.08, "artist_like": 0.04, "artist_min_plays": 3, "artist_like_min_plays": 5,
    "album_skip": -0.05, "album_like": 0.03,
    "artist_half_life_days": 30,
    "taste_weight": 0.04, "taste_min_finished": 15, "taste_min_skips": 5, "taste_ramp": 50, "taste_z_clip": 2.0,
    "time_weight": 0.02, "time_min_plays": 10, "time_window_hours": 2,
    "favourite": 0.02, "favourite_min_finishes": 3, "favourite_cap": 0.04,
    "playlist_like": 0.02, "playlist_like_cap": 0.04, "playlist_song_weight": 0.5,
}
SETTINGS_FILE = "taste.json"
NO_ARTIST = {"", "unknown", "unknown artist", "<unknown>", "various artists", "various", "va", "artist"}
LATE_SKIP_AS_NEGATIVE = 0.6          # a late skip counts this much as a skip when judging an artist


def nfc(s):
    return unicodedata.normalize("NFC", s)


def settings():
    s = dict(DEFAULTS)
    try:
        with open(config.DATA / SETTINGS_FILE) as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


def set_enabled(on):
    """Switch learning on or off (kept in data/taste.json together with any other overrides)."""
    path = config.DATA / SETTINGS_FILE
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        d = {}
    d["enabled"] = bool(on)
    config.DATA.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d, indent=1))


def classify(outcome, played, duration, s):
    """-> 'early' | 'late' | 'finish' | 'mostly' | None"""
    if outcome == "finished":
        return "finish"
    if outcome != "skipped":
        return None                                     # stopped, or still playing
    played, duration = played or 0.0, duration or 0.0
    limit = min(s["early_skip_seconds"], s["early_skip_fraction"] * duration) if duration > 0 else s["early_skip_seconds"]
    if played < limit:
        return "early"
    if duration > 0 and played >= s["mostly_played_fraction"] * duration:
        return "mostly"
    return "late"


def is_early_skip(played, duration, s=None):
    return classify("skipped", played, duration, s or settings()) == "early"


def decay(age_days, half_life):
    return 0.5 ** (max(age_days, 0.0) / half_life)


def zscore(v, clip):
    z = (v - v.mean()) / (v.std() + 1e-6)
    return np.clip(z, -clip, clip)


def hour_distance(a, b):
    d = abs(a - b) % 24
    return min(d, 24 - d)


class Taste:
    def __init__(self, plays_path=None):
        self.path = plays_path
        self.info = {"enabled": True, "plays": 0}

    def plays_file(self):
        return self.path or (config.DATA / "plays.sqlite")

    def mtime(self):
        try:
            return os.stat(self.plays_file()).st_mtime_ns
        except OSError:
            return 0

    def load_plays(self, window_days):
        since = time.time() - window_days * 86400
        try:
            db = sqlite3.connect(f"file:{self.plays_file()}?mode=ro", uri=True, timeout=5)
            try:
                rows = db.execute("SELECT started, rel_path, duration, played, outcome, hour, weekday, end_reason FROM plays "
                                  "WHERE started >= ? AND outcome IS NOT NULL ORDER BY started", (since,)).fetchall()
            except sqlite3.OperationalError:              # a log from before end_reason existed
                rows = [r + (None,) for r in db.execute("SELECT started, rel_path, duration, played, outcome, hour, weekday "
                        "FROM plays WHERE started >= ? AND outcome IS NOT NULL ORDER BY started", (since,)).fetchall()]
            db.close()
            return rows
        except sqlite3.Error:
            return []

    # ------------------------------------------------------------------------------------------------------
    def compute(self, X, artists, titles, index, now=None, playlists=None):
        """-> bias, a float32 vector with one offset per song (all zeros when there is nothing to learn from).
        X: (n, d) unit vectors; artists/titles: lists of n; index: NFC(rel_path) -> row;
        playlists: {name: [rel_path, ...]} of the playlists that count as your taste (or None)."""
        n = len(X)
        s = settings()
        bias = np.zeros(n, dtype=np.float32)
        info = {"enabled": bool(s["enabled"]), "plays": 0, "early_skips": 0, "late_skips": 0, "finishes": 0,
                "penalised": [], "artists": [], "taste": False, "time_of_day": False, "favourites": 0,
                "playlists": {"lists": 0, "songs": 0}}
        self.info = info
        if not s["enabled"]:
            return bias
        rows = self.load_plays(s["window_days"])
        now = now or time.time()
        lt = time.localtime(now)
        now_hour, now_weekend = lt.tm_hour + lt.tm_min / 60.0, lt.tm_wday >= 5

        early, late, fin = np.zeros(n), np.zeros(n), np.zeros(n)          # per song, decayed with the song half-life
        fin_n = np.zeros(n)                                               # per song: how many times finished, not decayed
        art = {}                                                          # artist -> [plays, skips, finishes] decayed
        alb = {}                                                          # album folder -> same
        def folder_of(rel_n):
            parts = rel_n.rsplit("/", 2)
            return parts[-2].lower() if len(parts) > 1 else ""

        folders = [set() for _ in range(n)]                               # every copy of a song may sit in another folder
        for rel_n, row in index.items():
            folders[row].add(folder_of(rel_n))
        tag = [("" if (a or "").strip().lower() in NO_ARTIST else a) for a in artists]
        pos_w, neg_w = np.zeros(n), np.zeros(n)                           # taste centroids, decayed with the artist half-life
        time_w = np.zeros(n)
        counts = {"early": 0, "late": 0, "fin": 0}
        for started, rel, duration, played, outcome, hour, weekday, end_reason in rows:
            # "less like this" counts as an early skip, "more like this" as a finished song, however long it played
            kind = "early" if end_reason == "disliked" else "finish" if end_reason == "liked" else classify(outcome, played, duration, s)
            i = index.get(nfc(rel or ""))
            if kind is None or i is None:
                continue
            age = (now - started) / 86400.0
            ws, wa = decay(age, s["song_half_life_days"]), decay(age, s["artist_half_life_days"])
            a = art.setdefault(tag[i], [0.0, 0.0, 0.0]) if tag[i] else None
            fo = folder_of(nfc(rel))
            al = alb.setdefault(fo, [0.0, 0.0, 0.0]) if fo else None
            if kind == "early":
                early[i] += ws; neg_w[i] += wa; counts["early"] += 1
                for x in (a, al):
                    if x: x[0] += wa; x[1] += wa
            elif kind == "late":
                late[i] += ws; counts["late"] += 1
                for x in (a, al):
                    if x: x[0] += wa; x[1] += wa * LATE_SKIP_AS_NEGATIVE
            else:                                                         # finish (1.0) or mostly (0.5)
                f = 1.0 if kind == "finish" else 0.5
                fin[i] += ws * f; fin_n[i] += f; pos_w[i] += wa * f; counts["fin"] += 1
                for x in (a, al):
                    if x: x[0] += wa; x[2] += wa * f
                if (weekday >= 5) == now_weekend and hour_distance(hour, now_hour) <= s["time_window_hours"]:
                    time_w[i] += wa * f
        info.update(plays=len(rows), early_skips=counts["early"], late_skips=counts["late"], finishes=counts["fin"])

        # 1 the song itself
        song = np.clip(s["song_early_skip"] * early + s["song_late_skip"] * late, s["song_cap"], 0.0)
        # 6 favourites: finished again and again, not skipped
        fav = np.where((fin_n >= s["favourite_min_finishes"]) & ((early + late) < 0.5 * fin),
                       np.minimum(s["favourite_cap"], s["favourite"] * fin / s["favourite_min_finishes"]), 0.0)
        info["favourites"] = int((fav > 0).sum())
        bias += (song + fav).astype(np.float32)

        # 7 your playlists: songs you collected on purpose (not the ones you skipped at once)
        member = np.zeros(n)
        for rels in (playlists or {}).values():
            seen = set()
            for rel in rels:
                i = index.get(nfc(rel or ""))
                if i is not None and i not in seen:
                    seen.add(i)
                    member[i] += 1
        in_list = member > 0
        pl_songs = int(in_list.sum())
        if pl_songs:
            info["playlists"] = {"lists": sum(1 for r in playlists.values() if r), "songs": pl_songs}
            bias += np.where(early < 0.05, np.minimum(s["playlist_like_cap"], s["playlist_like"] * member), 0.0).astype(np.float32)
            pos_w += s["playlist_song_weight"] * np.minimum(member, 3.0)       # same scale as one finished play
        fin_equiv = counts["fin"] + s["playlist_song_weight"] * pl_songs

        # 2 the songs that sound closest to a skipped one
        strength = np.minimum(1.0, early + 0.4 * late)
        top = np.argsort(-strength)[: s["neighbour_max_songs"]]
        nb = np.zeros(n)
        k = min(int(s["neighbour_count"]), n - 1)
        for i in top:
            if strength[i] <= 0.02 or k <= 0:
                break
            sim = X @ X[i]
            sim[i] = -np.inf
            near = np.argpartition(-sim, k)[:k]
            near = near[np.argsort(-sim[near])]
            nb[near] += s["neighbour_skip"] * strength[i] * (1.0 - np.arange(k) / k)
        bias += np.maximum(nb, s["neighbour_cap"]).astype(np.float32)

        # 3 the artist, and the album folder (a film's soundtrack)
        def group_bias(stats, skip_w, like_w):
            out = {}
            for name, (p, sk, fi) in stats.items():
                b = 0.0
                if p >= s["artist_min_plays"] and sk / p > 0.4:
                    b = skip_w * min(1.0, (sk / p - 0.4) / 0.6)
                elif p >= s["artist_like_min_plays"] and fi / p >= 0.6:
                    b = like_w * min(1.0, (fi / p - 0.6) / 0.4)
                if b:
                    out[name] = b
            return out

        art_bias = group_bias(art, s["artist_skip"], s["artist_like"])
        alb_bias = group_bias(alb, s["album_skip"], s["album_like"])
        if art_bias:
            bias += np.array([art_bias.get(a, 0.0) if a else 0.0 for a in tag], dtype=np.float32)
        if alb_bias:
            bias += np.array([max((alb_bias.get(f, 0.0) for f in fs), key=abs, default=0.0) for fs in folders],
                             dtype=np.float32)
        ranked = sorted(art_bias.items(), key=lambda kv: kv[1])
        info["artists"] = [{"artist": a, "offset": round(b, 3)} for a, b in ranked if b <= -0.01][:3] + \
                          [{"artist": a, "offset": round(b, 3)} for a, b in ranked[::-1] if b >= 0.01][:2]
        info["albums"] = [{"album": a, "offset": round(b, 3)} for a, b in sorted(alb_bias.items(), key=lambda kv: kv[1])
                          if abs(b) >= 0.01][:3]

        # 4 your overall taste: like what you finish, unlike what you skip
        if fin_equiv >= s["taste_min_finished"] and pos_w.sum() > 0:
            v = pos_w @ X
            bias += (s["taste_weight"] * min(1.0, fin_equiv / s["taste_ramp"]) *
                     zscore(X @ (v / (np.linalg.norm(v) + 1e-9)), s["taste_z_clip"])).astype(np.float32)
            info["taste"] = True
        if counts["early"] >= s["taste_min_skips"] and neg_w.sum() > 0:
            v = neg_w @ X
            bias -= (s["taste_weight"] * min(1.0, counts["early"] / s["taste_ramp"]) *
                     zscore(X @ (v / (np.linalg.norm(v) + 1e-9)), s["taste_z_clip"])).astype(np.float32)
            info["taste"] = True

        # 5 time of day
        if (time_w > 0).sum() >= s["time_min_plays"]:
            v = time_w @ X
            bias += (s["time_weight"] * zscore(X @ (v / (np.linalg.norm(v) + 1e-9)), s["taste_z_clip"])).astype(np.float32)
            info["time_of_day"] = True

        worst = np.argsort(bias)[:5]
        info["penalised"] = [{"title": titles[i] or "?", "artist": artists[i] or "", "offset": round(float(bias[i]), 3)}
                             for i in worst if bias[i] <= -0.05 and (early[i] + late[i]) > 0]
        logging.getLogger("musicrec.taste").debug(
            "learned from %d plays (early skips %d, late %d, finishes %d); %d songs pushed down, %d lifted; %s",
            len(rows), counts["early"], counts["late"], counts["fin"], int((bias < -0.01).sum()), int((bias > 0.01).sum()),
            ", ".join(f"{p['title']} {p['offset']:+.2f}" for p in info["penalised"]) or "no strong penalties")
        return bias
