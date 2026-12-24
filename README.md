# Deeper moOde

**Listen Deeper by Avis Labs.** A player page and a next-song recommender for [moOde audio player](https://moodeaudio.org),
built on your own music library.

## Install

**New to moOde?** Follow the [step-by-step installation guide with pictures](https://listendeeper.avislabs.in/articles/install-moode-deeper-moode/)
([தமிழ்](https://listendeeper.avislabs.in/ta/articles/install-moode-deeper-moode/)). It starts from an empty memory card. If moOde is already running, carry on here.

Run this **on the Raspberry Pi that runs moOde** (Raspberry Pi OS Lite, 64-bit; about 3 GB of free space and internet
access). Paste it into the Pi's terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/sivakumar1409/moode-music-recommender/main/bootstrap.sh \
  | sudo bash -s -- --yes --mpd-host localhost
```

That is all. It asks no questions and uses these defaults:

- **moOde is on the same Pi**, so it talks to moOde at `localhost`.
- **Your music** is found automatically on the drives already connected to the Pi (USB disks, NAS shares).
- **The page** opens at **`http://deeper.local/`** from any phone or computer on your network (moOde stays at `http://moode.local/`). If that name does not work on your device, use `http://moode.local:8780/`.

The install takes 10 to 25 minutes. When it finishes, open the page. To update later, use **Update now** in the System tab.
More options and troubleshooting: [`deploy/README.md`](deploy/README.md). Version history: [`CHANGELOG.md`](CHANGELOG.md).

## What Deeper moOde does

Deeper moOde is a second page for moOde, running on your Pi, that plays your library and chooses what comes next by how
the music **sounds**, not by what a streaming service wants you to hear.

- **Player.** Now playing with the cover and its format (FLAC, bit depth, sample rate, which drive), a queue, and
  playlists. One page that works on a phone, a tablet and a large screen, and updates the moment anything changes in moOde.
- **Library search.** One search box for songs, albums, artists and folders, with filters, a top result, *Play all* and
  *Start radio*. Several drives (NAS, USB) are searched together.
- **Next song, picked for you.** Every song in your library is turned into a numeric "sound fingerprint" with an AI audio
  model (CLAP). The recommender keeps songs queued that sound like what is playing, avoids repeats and back-to-back
  songs by the same artist, and adds a little variety. *Up next* shows each pick with a match score and the reason.
- **It learns from you.** Skips, finished songs, **More like this** and **Less like this**, artists, albums and the time of
  day gently shift the choices. Everything stays on your Pi.
- **You stay in control.** An Auto-recommend switch turns the queue filling on or off; you can use the page as a plain player.
- **Looks after the Pi.** The embedder processes only new songs, never while music is playing. The System tab shows CPU,
  memory and temperature, and what is using them. Data can be backed up and restored.

Your music never leaves your network: the fingerprints, the play history and the AI model all live on your own Pi.

## For developers

What each file does, setting up a development copy on a computer, and running the tools by hand: see [`DEVELOPING.md`](DEVELOPING.md).
Release and update details are in [`deploy/README.md`](deploy/README.md).
