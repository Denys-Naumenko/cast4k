<div align="center">

# 📺 Cast4K

**Play movies from your Mac on an Android TV / Google TV in full 4K HDR, with one click and a phone remote.**
No screen mirroring, no re-encoding, no apps to install on the TV.

[![CI](https://github.com/Denys-Naumenko/Cloud-tv-/actions/workflows/ci.yml/badge.svg)](https://github.com/Denys-Naumenko/Cloud-tv-/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![macOS](https://img.shields.io/badge/macOS-000000?logo=apple&logoColor=white)
![Chromecast](https://img.shields.io/badge/Chromecast-built--in-4285F4?logo=googlecast&logoColor=white)

**English** · [Українська](README.uk.md)

[Screenshots](#screenshots) · [Features](#features) · [Setup](#setup) · [Security](#security) · [How it works](#how-it-works) · [Troubleshooting](#troubleshooting)

</div>

---

You downloaded a 4K movie to your MacBook and want to watch it on the big TV. Screen mirroring (AirPlay, Chrome tab casting) compresses the picture and stutters. Cast4K turns your Mac into a tiny media server on your Wi-Fi and tells the TV's built-in Chromecast to pull the file directly — the original video stream, bit for bit, including 4K, HDR10 and HEVC.

## Screenshots

| On the Mac | Phone remote |
|:-:|:-:|
| <img src="docs/desktop.png" width="560" alt="Cast4K in the browser on a Mac: TV, movie list, remote"> | <img src="docs/phone.png" width="240" alt="Cast4K remote on a phone"> |

> The interface is in Ukrainian.

## Features

- **Original quality.** 4K, HDR10, HEVC and H.264 video is never re-encoded.
- **MKV just works.** Remuxed to MP4 on the fly with ffmpeg: instant, lossless.
- **Any audio.** DTS, TrueHD and FLAC (which Chromecast can't play) become AAC 5.1; AAC is passed through.
- **Audio tracks and subtitles.** Pick a dub track; subtitles from the MKV or a `movie.srt` next to the file.
- **Remote on the page:** play/pause, ±30 s, seek bar, volume.
- **Phone remote.** Scan a QR code on the Mac and control everything from the couch.
- **TV buttons.** D-pad, OK, Back, power and volume via the Android TV Remote protocol (one-time pairing code shown on the TV).
- **Philips TVs with a soundbar:** speaker volume through the TV's own JointSpace API.
- **One-line CLI** for the terminal or an AI assistant: `python -m cast4k.ctl play bunny --at 40m`.
- **Keeps the Mac awake** while a movie plays (`caffeinate`).

## Setup

You need a Mac, an Android TV / Google TV with Chromecast built-in on the same Wi-Fi, [Homebrew](https://brew.sh) and Python 3.11+ (`brew install python`).

```bash
git clone https://github.com/Denys-Naumenko/Cloud-tv-.git Cast4K
open Cast4K/Cast4K.command
```

Or download the ZIP and double-click **`Cast4K.command`** (if macOS refuses: right-click → *Open* → *Open*). The first run installs `ffmpeg` and the Python dependencies into a local `.venv`, then opens the control page in your browser. Pick the TV, pick a movie, press **▶ Дивитись на ТВ** (Watch on TV). 🍿

Movies are found in `~/Downloads`, `~/Movies` and `~/Desktop` (video files over 50 MB). Other folders:

```bash
./Cast4K.command --folder "/Volumes/Disk/Movies"
```

…or paste a file path on the page.

Allow Python to access the local network and accept incoming connections when macOS asks: the TV needs to fetch the file from your Mac.

### Command line

```bash
.venv/bin/python -m cast4k.ctl play <words from the title> --at 40m
.venv/bin/python -m cast4k.ctl pause | resume | stop | status | link
```

`ctl` starts the server if it isn't running, finds the movie and the TV, and prints the phone remote link.

## Security

Cast4K runs on your home network, so it is locked down by default:

- **Control is private.** Every control API accepts requests only from the Mac itself (`localhost`), or from a phone that presents the secret key from the QR code. Other devices on the Wi-Fi get 403.
- **The key** is 128 bits of randomness, stored in `~/.cast4k-key` with `0600` permissions and compared in constant time. Delete the file to revoke all paired phones.
- **The QR code and pairing link** are served only to `localhost`, never to the network.
- **No arbitrary file access.** The TV gets media by opaque IDs derived from a random per-run key, not by paths. Only video files can be added.
- **TV credentials** (Android TV Remote certificate, Philips pairing) live in `~/.cast4k/` on your Mac and are never committed.
- **Nothing leaves your network.** No accounts, no cloud, no telemetry.

Found a vulnerability? See [SECURITY.md](SECURITY.md).

## How it works

```
Mac: cast4k (Python)  ── HTTP :8765 ──▶  TV (Chromecast Default Media Receiver)
  ├─ control page and phone remote (localhost or key)
  ├─ /file/<id>   MP4 as is, with Range requests (native seeking)
  ├─ /live/<id>   ffmpeg -c:v copy → fragmented MP4 (seeking restarts from the position)
  └─ /subs/<id>   subtitles as WebVTT
```

| File | What it does |
|---|---|
| `cast4k/server.py` | HTTP server, casting, auth |
| `cast4k/media.py` | Library scan, ffprobe, remux and audio plans |
| `cast4k/tvremote.py` | Android TV Remote: TV buttons and pairing |
| `cast4k/philips.py` | Philips JointSpace: soundbar volume |
| `cast4k/ctl.py` | One-line CLI |
| `cast4k/ui.html` | Control page and phone remote |

Debug logging: `CAST4K_DEBUG=1 python -m cast4k`. Log file: `~/Library/Logs/cast4k.log`.

## Troubleshooting

| Problem | Fix |
|---|---|
| The TV isn't found | Is it on and on the same network? Check that Chrome on the Mac can cast to it. Allow Python local network access in System Settings → Privacy & Security → Local Network. |
| Guest network / client isolation | Turn off AP isolation on the router, otherwise the TV can't see the Mac. |
| The macOS firewall asks about incoming connections | Click Allow: the TV has to fetch the file from the Mac. |
| Stutters on heavy remuxes (60+ Mbit/s) | Move the Mac closer to the router or use 5 GHz. |
| Odd colours with Dolby Vision | Some TVs can't play DV profile 7; pick an HDR10 release. |

## License

[MIT](LICENSE)
