# Frame on a Pi Zero W

The frame normally screenshots the collage itself with Chromium. A Pi Zero W
(the first one, ARMv6, 32-bit) cannot run Chromium, so here the **station**
renders the frame image and the Zero W only fetches it and drives the panel.
A Zero 2 W does not need this: install it as a normal frame.

```
BirdNET-Pi station (publish mode)             Pi Zero W (frame)
every 15 min, when the birds change:          every 5 min:
  screenshot the collage                        read frame.json (a few bytes)
  write frame.png, then frame.json              signature changed?
  (frame.json = signature of the birds)           yes: fetch frame.png, lay it
                                                  out and push it to the panel
```

Everything that decides *what* is shown happens on the station: the sun
schedule, titles, bird names and the "+ N oiseaux non illustrés" line. The
Zero W decides only *how* it fits its panel (`panel`, `opening`, `rotate`,
`saturation`).

## 1. On the station

```bash
cd ~/BirdNET-Pi/frame
./install.sh --publish
```

This installs Playwright and Chromium (no panel driver, SPI untouched, no
reboot), writes `~/.birdframe/config.toml` in publish mode with
`schedule = "sun"`, and starts the `birdframe` timer. The files go to
`<EXTRACTED>/frame/` (`~/BirdSongs/Extracted/frame/`), which the web server
already serves: open `http://<station>.local/frame/frame.png` to see the
current image.

The capture runs at the lowest CPU priority and the lowest best-effort disk
priority, may take up to 15 minutes, captures at half scale
(`shoot_dsf = 1`, plenty for the 7.3" panel), and if memory runs out the
browser is stopped rather than the BirdNET analysis.

It also stops and disables the BirdNET-Pi services that only the stock pages
use: `birdnet_stats` (Streamlit), `chart_viewer`, `spectrogram_viewer`,
`web_terminal`, `birdnet_log`, and the live audio stream (`livestream`,
`icecast2`). On a 512 MB Pi 3A+ they pushed about 700 MB into swap, and the
capture could not even load the local page. The AvianVisitors site and the
analysis need none of them; the only feature lost is live listening, which
`sudo systemctl enable --now livestream icecast2` brings back (at the cost of
memory).

**Check the memory once** on a 512 MB station (Pi 3A+), before leaving it
alone. In one SSH session watch memory:

```bash
free -m -s 2
```

and in another force a capture:

```bash
~/BirdNET-Pi/frame/.venv/bin/python ~/BirdNET-Pi/frame/display.py --config ~/.birdframe/config.toml --force
systemctl is-active birdnet_analysis
journalctl -k --since "-10 min" | grep -i -E "oom|killed process"
```

It should print `frame published`, the analysis should still be `active`, and
the last command should print nothing. Swap use during the capture is
expected; the analysis catches up afterwards.

Titles and names are set in the station's `~/.birdframe/config.toml`
(`shoot_title`, `day_subtitle`, `night_subtitle`, `missing_label`), and
`birdframe-names on|off` on the station.

## 2. On the Pi Zero W

Flash **Raspberry Pi OS Lite (32-bit)**, Bookworm, with Raspberry Pi Imager
(hostname, user, Wi-Fi and SSH in its settings). Then, over SSH, fetch only
the `frame/` folder (about 1 MB instead of the whole repository):

```bash
sudo apt update && sudo apt install -y git
git clone --depth=1 --filter=blob:none --sparse https://github.com/adrienbuche-27/bird-frame.git ~/bird-frame
cd ~/bird-frame && git sparse-checkout set frame
cd frame && ./install.sh --from-station http://<station>.local --panel waveshare_7in3e
```

The installer enables SPI, installs the Waveshare driver (no browser), writes
`image_url` and `image_signature_url` for that station, sets the timer to
5 minutes, and reboots once to bring SPI up.

To update later: `cd ~/bird-frame && git pull`.

## Messages

On the station (`journalctl -u birdframe -n 20`):

| Message | Meaning |
|---|---|
| `frame published` | A new image and signature are online. |
| `no change; skip` | Same birds; the Zero W keeps its image. |
| `no birds in the window; keeping the current image` | Sun schedule, empty window. |
| `could not publish the frame: ...` | The folder is not writable; the previous image stays online. |

On the Zero W:

| Message | Meaning |
|---|---|
| `panel updated` | It fetched and drew the new image. |
| `no change; skip` | The station's signature is the one already shown. |
| `signature fetch failed: ...` | The station is off or unreachable, or not in publish mode (`frame.json` missing). The panel keeps its image. |

## Notes

- The two Pis can refresh up to about 20 minutes apart (15 on the station, 5
  on the Zero W); the Zero W never shows an image older than the signature it
  read, because the station writes the image before its signature.
- `--from-station` takes only the station's address (`http://host` or
  `http://host:port`); the files are always at `/frame/frame.png` and
  `/frame/frame.json`.
