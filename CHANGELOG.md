# Changelog

Versions follow [semantic versioning](https://semver.org): `MAJOR.MINOR.PATCH`. Patch = fixes, minor = new features,
major = changes that need action from you (for example a change of data format). Releases are made with `./release.sh`.

## Unreleased

### Added
- A new page, "Room correction helper", plays the two test clips of Calibrate Stereo (level check and stereo sweep) through moOde, so there is nothing to copy to the music library and the measurement goes through your real player, DAC and amplifier. It shows which speaker plays, warns when the player resamples the clip, and shows whether CamillaDSP is on.
- While you measure, random, repeat, single, consume, crossfade and ReplayGain are switched off and the recommender is on hold: the song you interrupted does not count as a skip, and nothing is queued behind a clip. "Finish and resume music" puts everything back and carries on with that song. This also happens by itself when you play something else, or after 30 minutes.
- A clip is loaded for 3 seconds before it sounds, and the sweep starts with 6 seconds of silence: the player could run dry for a moment just after starting, which put a short pause into the sweep and made the measurement unusable.
- moOde's "HTTP Server" output (and any other output that sends the music over the network) is switched off during a session and back on afterwards. With it on, the sound could break up for a moment in the middle of a sweep, which spoils the measurement.
- The clips are played as files (from memory, or from `room-correction-clips` in the player's music folder, which the installer makes), so the network plays no part.
- Nothing heavy runs on the Pi during a session: no learning, no reloading, no scanning or embedding.

## 1.0.8 - 2026-12-16

### Fixed
- Search now finds songs by a word anywhere in their name, also songs that have no title tag. Such songs (for example untagged WAV rips) are shown under their file name, but the player's search only looked at tags, so only part of the name could ever match and some songs were never found. It now looks in the file name too (not in folder names or the file extension).

### Changed
- Pressing Play with nothing queued now starts a song instead of saying the queue is empty. It picks one at random from the songs you are most likely to enjoy right now (favourites, your overall taste, the time of day), leaving out what you played just before. Until it has learned anything, it picks any song. The page says which song it started and why. With "Auto-recommend" on, the next songs are added as usual.

## 1.0.7 - 2026-12-15

- Changed: tapping the playing bar at the bottom of the other screens opens the Player (its play, previous and next buttons still work as before).
- Removed: the temporary diagnostics log (`diag.py`, `data/logs/diag-*.log`) and the timing it added to web requests, player
  commands, cover pictures and the helper. The slowdown it was added to find is fixed (cover pictures, 1.0.5). The older files
  `data/logs/diag-*.log` can be deleted by hand: `rm ~/music-recommender/data/logs/diag-*.log`.
- Kept: a page that goes away before its answer is sent no longer prints an error trace, and the cover-picture reading from the file.

## 1.0.6 - 2026-12-15

- Changed: finding a song's picture works for any disk or share that is mounted (a NAS, a USB disk, an internal disk, an SD card),
  not only the NAS: MPD's own music folder is tried first (its location is read from MPD's config), then every place this program
  already looks for music (the drive folders, drives named by hand, the main library).

## 1.0.5 - 2026-12-15

- Fixed: the page and player froze for minutes while cover pictures loaded. Pictures inside song files were fetched through MPD,
  which reads the whole file over the network (71 seconds for a 58 MB WAV, and every other player command waited behind it).
  The picture is now read from the file's tags directly (a few KB, about 0.1 s), and MPD's slow command is not used for WAV or AIFF files.

## 1.0.4 - 2026-12-15

- Fixed (1.0.3 slip): the timing log's call clashed with an event field called `kind`, so "More like this" failed with "bad request".
  The log call can no longer raise, and the whole listening simulation now runs with the log switched on.

## 1.0.3 - 2026-12-15

- Temporary diagnostics: a timestamped log, `data/logs/diag-YYYY-MM-DD.log` (one JSON line per entry, 3 days kept), to find what
  makes the page slow or hang. It records every web request with its time, every command to the music player with its time, waits
  for the player's locks, cover pictures (where found, how long), library re-reads, listening events, and every 10 seconds the
  CPU, waiting-for-disk, load, memory, temperature, throttling, busiest programs and this program's own memory and threads.
  When a request runs over 5 seconds or the program stalls, it also writes what every busy thread is doing. Switch off with
  `MUSICREC_DIAG=0`. To be removed once the program is stable.
- Changed: a page that goes away before an answer is finished no longer prints a long error trace in the service log.

## 1.0.2 - 2026-12-15

- Fixed: a failed update's banner stayed in the System tab for good, even after reloading, checking for updates and a working Update now.
  It now shows for half an hour after the failure, has a Dismiss button, and is hidden once the installed version has changed.

## 1.0.1 - 2026-12-15

- Fixed: clicking the Listen Deeper logo only changed the address to `#player`; now it opens the Player. Typing a page's address
  (`#library`, `#sys`, ...) and the browser's back button now change the page too.

## 1.0.0 - 2026-12-15

First numbered release of Deeper moOde (Listen Deeper by Avis Labs).

- Next-song recommendations from your own library (CLAP audio embeddings), learning from what you play and skip.
- Player page for moOde: queue, library and playlists, album art, responsive layout.
- System tab: CPU, memory and temperature, highest use in the last hour, what is running.
- Several drives (NAS, USB), data backup and restore, merging embeddings made on another computer.
- Warning before the embedder runs while music plays (it can make playback break up).
- "Update now" in the System tab installs the newest release, with automatic rollback.
- Listen Deeper by Avis Labs look: light and dark themes.
- The player page also opens at `http://deeper.local/` (no port number). The installer adds a separate web-server rule next to
  moOde's (moOde's own site is not changed) and announces the name on the network. Choose another name with `--alias NAME`,
  or skip it with `--no-alias`. `musicrec check` tests it. The page is still at port 8780 as before.
- Phones: the cover shrinks to fit the screen height, so the player down to More / Less like this needs no scrolling.
- New player page: side menu, large cover, format chips (FLAC, bit depth, sample rate, drive), bigger controls.
- "Up next, picked for you": the songs the recommender will play, each with a match score and a plain reason.
- "More like this" and "Less like this" buttons: the recommender learns from them ("less" also skips the song).
- Auto-recommend switch: turn the recommender's queue filling on or off.
- Library search rebuilt: one search box (press / anywhere), filters with counts, top result with Play all and Start radio,
  songs table and album tiles. Single and consume moved to "Play options".
