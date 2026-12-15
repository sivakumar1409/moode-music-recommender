# Changelog

Versions follow [semantic versioning](https://semver.org): `MAJOR.MINOR.PATCH`. Patch = fixes, minor = new features,
major = changes that need action from you (for example a change of data format). Releases are made with `./release.sh`.

## Unreleased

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
