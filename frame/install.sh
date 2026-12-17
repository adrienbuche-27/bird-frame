#!/usr/bin/env bash
# Install the AvianVisitors e-ink frame (display side) on a Raspberry Pi.
# Enables SPI + I2C, installs deps, makes a venv, installs the systemd timer.
#
# Four ways to feed the frame, pick one:
#   ./install.sh                            mirror the BirdNET-Pi on your network
#                                           (birdnet.local), rendered on this Pi
#   ./install.sh --image-url <URL>          fetch a ready-made frame PNG instead
#                                           (e.g. a public Cloudflare Worker)
#   ./install.sh --bird-weather --zip <ZIP> standalone from BirdWeather, no mic
#                                           (add --ebird-key <KEY> for remote ZIPs)
#   ./install.sh --station-id <ID>           follow one public BirdWeather station
#
# For a frame Pi that cannot run a browser (a Pi Zero W), the station renders:
#   ./install.sh --publish                  on the BirdNET-Pi station: render the
#                                           frame image and publish it at /frame/
#   ./install.sh --from-station <URL>       on the frame Pi: show what that
#                                           station publishes (e.g. http://birds.local)
#
# Panel: the Pimoroni Inky Impression by default. For a Waveshare 7.3" HAT add
#   --panel waveshare_7in3e | waveshare_7in3f | waveshare_7in3g
set -euo pipefail
cd "$(dirname "$0")"
FRAME="$(pwd)"

MODE=local            # local | image | birdweather | publish
PUBLISH=0
FROM_STATION=""
SIGNATURE_URL=""
BIRD_WEATHER=0
ZIP=""
STATION_ID=""
IMAGE_URL=""
EBIRD_KEY=""
PANEL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bird-weather) BIRD_WEATHER=1; MODE=birdweather; shift ;;
    --zip) [ $# -ge 2 ] || { echo "--zip needs a value, e.g. --zip 94107" >&2; exit 1; }
           ZIP="$2"; shift 2 ;;
    --zip=*) ZIP="${1#*=}"; shift ;;
    --station-id) [ $# -ge 2 ] || { echo "--station-id needs a value, e.g. --station-id 12345" >&2; exit 1; }
                  MODE=birdweather; STATION_ID="$2"; shift 2 ;;
    --station-id=*) MODE=birdweather; STATION_ID="${1#*=}"; shift ;;
    --image-url) [ $# -ge 2 ] || { echo "--image-url needs a URL, e.g. --image-url https://bird.example/frame.png" >&2; exit 1; }
                 MODE=image; IMAGE_URL="$2"; shift 2 ;;
    --image-url=*) MODE=image; IMAGE_URL="${1#*=}"; shift ;;
    --ebird-key) [ $# -ge 2 ] || { echo "--ebird-key needs a value (a free key from ebird.org/api/keygen)" >&2; exit 1; }
                 EBIRD_KEY="$2"; shift 2 ;;
    --ebird-key=*) EBIRD_KEY="${1#*=}"; shift ;;
    --panel) [ $# -ge 2 ] || { echo "--panel needs a value, e.g. --panel waveshare_7in3e" >&2; exit 1; }
             PANEL="$2"; shift 2 ;;
    --panel=*) PANEL="${1#*=}"; shift ;;
    --publish) PUBLISH=1; shift ;;
    --from-station) [ $# -ge 2 ] || { echo "--from-station needs the station's address, e.g. --from-station http://birds.local" >&2; exit 1; }
                    FROM_STATION="$2"; shift 2 ;;
    --from-station=*) FROM_STATION="${1#*=}"; shift ;;
    *) echo "unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [ "$PUBLISH" = 1 ]; then
  if [ -n "$IMAGE_URL" ] || [ -n "$FROM_STATION" ] || [ -n "$PANEL" ] \
      || [ "$BIRD_WEATHER" = 1 ] || [ -n "$ZIP" ] || [ -n "$STATION_ID" ] || [ -n "$EBIRD_KEY" ]; then
    echo "--publish runs on the station and takes no other option (the panel is on the frame Pi)" >&2
    exit 1
  fi
  MODE=publish
fi
if [ -n "$FROM_STATION" ]; then
  if [ -n "$IMAGE_URL" ]; then
    echo "use either --from-station or --image-url, not both" >&2
    exit 1
  fi
  # Scheme and host (and port) only: the published files live at fixed paths.
  FROM_STATION="${FROM_STATION%/}"
  if ! printf '%s' "$FROM_STATION" | LC_ALL=C grep -qE '^https?://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?$'; then
    echo "--from-station must be the station's address, e.g. http://birds.local or http://192.168.1.20" >&2
    exit 1
  fi
  MODE=image
  IMAGE_URL="$FROM_STATION/frame/frame.png"
  SIGNATURE_URL="$FROM_STATION/frame/frame.json"
fi
if [ -n "$IMAGE_URL" ] && { [ "$BIRD_WEATHER" = 1 ] || [ -n "$ZIP" ] || [ -n "$STATION_ID" ] || [ -n "$EBIRD_KEY" ]; }; then
  echo "--image-url cannot be combined with BirdWeather options" >&2
  exit 1
fi
if [ -n "$ZIP" ] && [ "$BIRD_WEATHER" != 1 ]; then
  echo "--zip only applies with --bird-weather" >&2
  exit 1
fi
if [ -n "$EBIRD_KEY" ] && [ "$MODE" != birdweather ]; then
  echo "--ebird-key only applies with --bird-weather" >&2
  exit 1
fi
if [ -n "$ZIP" ] && [ -n "$STATION_ID" ]; then
  echo "use either --zip or --station-id, not both" >&2
  exit 1
fi
if [ -n "$STATION_ID" ] && [ -n "$EBIRD_KEY" ]; then
  echo "--ebird-key only applies to BirdWeather ZIP mode" >&2
  exit 1
fi

case "$PANEL" in
  ""|waveshare_7in3e|waveshare_7in3f|waveshare_7in3g) ;;
  *) echo "--panel must be waveshare_7in3e, waveshare_7in3f or waveshare_7in3g" >&2; exit 1 ;;
esac
WAVESHARE=0
if [ -n "$PANEL" ]; then WAVESHARE=1; fi

# Validate inputs up front: a bad value would otherwise land in a config file or
# a systemd unit verbatim. These checks also reject a flag passed as a value
# (e.g. "--zip --image-url"), which would fail the format below.
if [ "$MODE" = birdweather ]; then
  if [ -z "$ZIP" ] && [ -z "$STATION_ID" ]; then
    echo "BirdWeather mode needs --zip <ZIP code> or --station-id <ID>" >&2
    exit 1
  fi
  if [ -n "$ZIP" ] && ! printf '%s' "$ZIP" | LC_ALL=C grep -qE '^[A-Za-z0-9][A-Za-z0-9 -]{0,8}[A-Za-z0-9]$'; then
    echo "--zip should look like a postal code, e.g. 94107 or SW1A 1AA" >&2
    exit 1
  fi
  if [ -n "$STATION_ID" ]; then
    if ! printf '%s' "$STATION_ID" | LC_ALL=C grep -qE '^[1-9][0-9]{0,9}$' \
        || [ "$STATION_ID" -gt 2147483647 ]; then
      echo "--station-id must be a number from 1 through 2147483647" >&2
      exit 1
    fi
  fi
  if [ -n "$EBIRD_KEY" ] && ! printf '%s' "$EBIRD_KEY" | LC_ALL=C grep -qE '^[A-Za-z0-9]+$'; then
    echo "--ebird-key should be the alphanumeric token from ebird.org/api/keygen" >&2
    exit 1
  fi
fi
if [ "$MODE" = image ]; then
  if [ -z "$IMAGE_URL" ]; then
    echo "--image-url needs a URL, e.g. install.sh --image-url https://bird.example/frame.png" >&2
    exit 1
  fi
  case "$IMAGE_URL" in
    http://*|https://*) ;;
    *) echo "--image-url must start with http:// or https://" >&2; exit 1 ;;
  esac
  if printf '%s' "$IMAGE_URL" | LC_ALL=C grep -q '[^A-Za-z0-9._~:/?#@!$&()*+,;=%-]'; then
    echo "--image-url has characters that are not allowed in a URL" >&2
    exit 1
  fi
fi

CONFIG="$HOME/.birdframe/config.toml"
CONFIG_EXISTS=0
if [ -f "$CONFIG" ]; then
  CONFIG_EXISTS=1
  CONFIG_PYTHON=""
  if python3 -c 'import tomllib' >/dev/null 2>&1 \
      || python3 -c 'import tomli' >/dev/null 2>&1; then
    CONFIG_PYTHON=python3
  elif [ -x "$FRAME/.venv/bin/python" ] \
      && { "$FRAME/.venv/bin/python" -c 'import tomllib' >/dev/null 2>&1 \
           || "$FRAME/.venv/bin/python" -c 'import tomli' >/dev/null 2>&1; }; then
    CONFIG_PYTHON="$FRAME/.venv/bin/python"
  else
    echo "Cannot safely verify the existing frame config without Python tomllib or tomli." >&2
    echo "Review $CONFIG manually before running the installer again." >&2
    exit 1
  fi
  CONFIG_ARGS=("$CONFIG" --mode "$MODE")
  if [ -n "$STATION_ID" ]; then CONFIG_ARGS+=(--station-id "$STATION_ID"); fi
  if [ -n "$ZIP" ]; then CONFIG_ARGS+=(--zip "$ZIP"); fi
  if [ -n "$IMAGE_URL" ]; then CONFIG_ARGS+=(--image-url "$IMAGE_URL"); fi
  if ! "$CONFIG_PYTHON" "$FRAME/config_contract.py" "${CONFIG_ARGS[@]}" >/dev/null 2>&1; then
    case "$MODE" in
      birdweather)
        if [ -n "$STATION_ID" ]; then
          echo "$CONFIG does not select BirdWeather station $STATION_ID." >&2
        else
          echo "$CONFIG does not select BirdWeather ZIP $ZIP." >&2
        fi
        ;;
      image) echo "$CONFIG does not select image URL $IMAGE_URL." >&2 ;;
      publish) echo "$CONFIG does not set up publish mode." >&2 ;;
      local) echo "$CONFIG does not select a supported local or preserved image source." >&2 ;;
    esac
    echo "Review the file, or remove it and re-run the installer to switch sources." >&2
    exit 1
  fi
  if [ "$WAVESHARE" = 1 ] && ! grep -qE "^panel[[:space:]]*=[[:space:]]*\"$PANEL\"" "$CONFIG"; then
    echo "Note: $CONFIG is kept as is and does not set panel = \"$PANEL\"."
    echo "      Add that line (and opening = 0.98 for a bare panel) or the frame will look for an Inky board."
  fi
fi

if [ -n "$STATION_ID" ] && [ "$CONFIG_EXISTS" = 0 ]; then
  echo "Checking public BirdWeather station $STATION_ID..."
  if ! python3 "$FRAME/birdweather.py" --station-id "$STATION_ID" --check-station >/dev/null; then
    echo "BirdWeather station $STATION_ID could not be verified. Check the public station-page URL and try again." >&2
    exit 1
  fi
fi

# local + birdweather render on the Pi (need a browser); image only fetches.
NEEDS_BROWSER=1
if [ "$MODE" = image ]; then NEEDS_BROWSER=0; fi

# Publish mode writes into the station's web root, which Caddy already serves:
# <EXTRACTED>/frame/frame.png is http://<station>/frame/frame.png.
PUBLISH_DIR=""
if [ "$MODE" = publish ]; then
  PUBLISH_DIR="${BIRDFRAME_PUBLISH_DIR:-}"
  if [ -z "$PUBLISH_DIR" ]; then
    EXTRACTED_DIR="$(sed -n 's/^EXTRACTED=//p' /etc/birdnet/birdnet.conf 2>/dev/null | tail -n 1 | tr -d "\"'")"
    case "$EXTRACTED_DIR" in ""|*'$'*) EXTRACTED_DIR="$HOME/BirdSongs/Extracted" ;; esac
    PUBLISH_DIR="$EXTRACTED_DIR/frame"
  fi
  if ! printf '%s' "$PUBLISH_DIR" | LC_ALL=C grep -qE '^/[A-Za-z0-9._/-]+$'; then
    echo "Cannot use $PUBLISH_DIR as the publish folder (set EXTRACTED in /etc/birdnet/birdnet.conf)." >&2
    exit 1
  fi
fi

CONFIG_TXT="${BIRDFRAME_CONFIG_TXT:-/boot/firmware/config.txt}"
[ -f "$CONFIG_TXT" ] || CONFIG_TXT=/boot/config.txt
REBOOT_FOR_SPI=0

if [ "$MODE" = publish ]; then
  echo "1/5  Publish mode: no panel on this Pi, SPI and I2C left as they are."
elif [ "$WAVESHARE" = 1 ]; then
  echo "1/5  Enabling SPI (Waveshare uses the hardware chip-select, CE0)..."
  sudo raspi-config nonint do_spi 0
  # spi0-0cs is the Inky's no-chip-select overlay; with it active the Waveshare
  # panel receives nothing. Comment it out, never delete it.
  if grep -q "^dtoverlay=spi0-0cs" "$CONFIG_TXT" 2>/dev/null; then
    echo "     Commenting out dtoverlay=spi0-0cs in $CONFIG_TXT (Inky-only setting)..."
    sudo sed -i 's/^dtoverlay=spi0-0cs/#dtoverlay=spi0-0cs/' "$CONFIG_TXT"
    REBOOT_FOR_SPI=1
  fi
else
  echo "1/5  Enabling SPI + I2C (Inky needs both; SPI with no chip-select)..."
  sudo raspi-config nonint do_spi 0
  sudo raspi-config nonint do_i2c 0
  grep -q "^dtoverlay=spi0-0cs" "$CONFIG_TXT" || echo "dtoverlay=spi0-0cs" | sudo tee -a "$CONFIG_TXT" >/dev/null
fi

echo "2/5  Installing system packages (build tools to compile spidev, libatlas3-base for numpy)..."
sudo apt-get update -qq
sudo apt-get install -y python3-venv python3-dev build-essential libatlas3-base
# On 32-bit Raspberry Pi OS (Pi Zero W) pip takes Pillow from piwheels, built
# against the system image libraries rather than bundling them: without these,
# "import PIL" fails with e.g. libopenjp2.so.7 missing. Only packages this
# release knows are requested.
case "$(uname -m)" in
  armv6l|armv7l)
    PIL_LIBS=()
    for pkg in libopenjp2-7 libtiff6 libxcb1 liblcms2-2 libwebpdemux2 libwebpmux3; do
      if apt-cache show "$pkg" >/dev/null 2>&1; then PIL_LIBS+=("$pkg"); fi
    done
    if [ "${#PIL_LIBS[@]}" -gt 0 ]; then sudo apt-get install -y "${PIL_LIBS[@]}"; fi
    ;;
esac

echo "3/5  Creating venv and installing Python deps..."
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
if [ "$MODE" = publish ]; then
  .venv/bin/pip install -q -r requirements-shoot.txt  # no panel library on the station
else
  .venv/bin/pip install -q -r requirements-frame.txt
fi
if [ "$WAVESHARE" = 1 ]; then
  echo "     Installing the Waveshare driver dependencies..."
  .venv/bin/pip install -q -r requirements-waveshare.txt
fi
if [ "$NEEDS_BROWSER" = 1 ]; then
  echo "     Installing Playwright + Chromium so the Pi can render the collage (a few minutes)..."
  .venv/bin/pip install -q playwright
  sudo .venv/bin/playwright install-deps chromium
  .venv/bin/playwright install chromium
fi

echo "4/5  Writing config..."
mkdir -p "$HOME/.birdframe"
if [ "$CONFIG_EXISTS" = 1 ]; then
  echo "     $CONFIG already exists, leaving it untouched."
elif [ "$MODE" = local ]; then
  cat > "$CONFIG" <<'CFG'
# birdframe-mode: local
# AvianVisitors frame, local mode: mirrors the BirdNET-Pi on your network.
# This Pi screenshots birdnet.local itself, so there is nothing else to set up.
base_url = "http://birdnet.local"
shoot = true
shoot_title = "Avian Visitors"
shoot_subtitle = "Heard Today"
bird_names = false
rotate = 90          # flip to 270 if the frame hangs the other way up
saturation = 0.6
timeout = 180        # a Zero 2 W needs ~70-120s to shoot the collage
# If your BirdNET-Pi is behind basic-auth, uncomment and set these:
# basic_user = "..."
# basic_pass = "..."
CFG
  if [ "$WAVESHARE" = 1 ]; then
    {
      printf '%s\n' '# Last hour by day, every bird since sunrise by night (see config.example.toml).'
      printf '%s\n' 'schedule = "sun"'
    } >> "$CONFIG"
  fi
elif [ "$MODE" = publish ]; then
  {
    printf '%s\n' '# birdframe-mode: publish'
    printf '%s\n' '# AvianVisitors frame, publish mode: this station renders the frame image for'
    printf '%s\n' '# a frame Pi that cannot run a browser (install.sh --from-station on that Pi).'
    printf '%s\n' '# Titles, schedule and bird names are set here; layout and panel on the frame Pi.'
    printf '%s\n' 'base_url = "http://localhost"'
    printf '%s\n' 'shoot = true'
    printf '%s\n' 'shoot_dsf = 1        # enough for a 7.3" panel, and half the browser memory'
    printf 'publish_dir = "%s"\n' "$PUBLISH_DIR"
    printf '%s\n' 'shoot_title = "Avian Visitors"'
    printf '%s\n' 'shoot_subtitle = "Heard Today"'
    printf '%s\n' 'bird_names = false'
    printf '%s\n' '# Last hour by day, every bird since sunrise by night (see config.example.toml).'
    printf '%s\n' 'schedule = "sun"'
  } > "$CONFIG"
elif [ "$MODE" = image ]; then
  BASE="$(printf '%s' "$IMAGE_URL" | sed -E 's#^(https?://[^/]+).*#\1#')"
  # printf, not a heredoc: the URL is written literally, never shell-expanded.
  {
    printf '%s\n' '# birdframe-mode: image'
    printf '%s\n' '# AvianVisitors frame, image mode: fetches a ready-made frame PNG.'
    printf 'base_url = "%s"\n' "$BASE"
    printf 'image_url = "%s"\n' "$IMAGE_URL"
    if [ -n "$SIGNATURE_URL" ]; then
      printf '%s\n' '# The station says when its image changed; layout and panel are set here.'
      printf 'image_signature_url = "%s"\n' "$SIGNATURE_URL"
    fi
    printf '%s\n' 'shoot = false'
    printf '%s\n' 'rotate = 90          # flip to 270 if the frame hangs the other way up'
    printf '%s\n' 'saturation = 0.6'
  } > "$CONFIG"
else
  # BirdWeather renders on this Pi and redraws only when that source changes.
  {
    printf '%s\n' '# birdframe-mode: birdweather'
    printf '%s\n' 'species_source = "birdweather"'
    if [ -n "$STATION_ID" ]; then
      printf '%s\n' '# AvianVisitors frame, BirdWeather mode: follows one public station.'
      printf 'bw_station_id = "%s"\n' "$STATION_ID"
    else
      printf '%s\n' '# AvianVisitors frame, BirdWeather mode: renders the top birds near a ZIP.'
      printf 'zip = "%s"\n' "$ZIP"
      printf '%s\n' 'bw_country = "us"    # geocoder country for the ZIP'
    fi
    printf '%s\n' 'bw_days = 7          # BirdWeather lookback window, in days'
    printf '%s\n' 'shoot = true         # this Pi renders the collage'
    printf '%s\n' 'shoot_title = "Avian Visitors"'
    printf '%s\n' 'shoot_subtitle = "Heard Today"'
    printf '%s\n' 'bird_names = false'
    printf '%s\n' 'rotate = 90          # flip to 270 if the frame hangs the other way up'
    printf '%s\n' 'saturation = 0.6'
  } > "$CONFIG"
fi

if [ "$CONFIG_EXISTS" = 0 ] && [ "$WAVESHARE" = 1 ]; then
  {
    printf '%s\n' '# Waveshare 7.3" panel (800x480), written by install.sh --panel.'
    printf 'panel = "%s"\n' "$PANEL"
    printf '%s\n' 'opening = 0.98       # bare panel; 0.7071 keeps the A5 mat layout'
  } >> "$CONFIG"
fi

sudo ln -sfn "$FRAME/birdframe-names" /usr/local/bin/birdframe-names

echo "5/5  Installing systemd service + timer..."
# Every mode runs display.py against the config on the standard 15-minute timer;
# only the config differs. display.py renders inline for local + birdweather and
# pushes to the panel only when the birds change.
sed "s|/home/monalisa/AvianVisitors/frame|$FRAME|g; s|/home/monalisa|$HOME|g; s|User=monalisa|User=$USER|" \
  systemd/birdframe.service | sudo tee /etc/systemd/system/birdframe.service >/dev/null
# BirdWeather's remote-ZIP eBird fallback reads its key from the unit environment.
if [ "$MODE" = birdweather ] && [ -n "$EBIRD_KEY" ]; then
  echo "Environment=EBIRD_API_KEY=$EBIRD_KEY" | sudo tee -a /etc/systemd/system/birdframe.service >/dev/null
fi
# On a station the capture shares the Pi with the BirdNET analysis: low CPU
# priority, and if memory runs out let the browser go, not the analysis. Disk
# access stays best-effort (lowest level), not idle: the analysis writes a file
# every few seconds and a 512 MB Pi swaps, so an idle-class capture never got
# the SD card and was killed at the start timeout. A slow Pi also needs longer
# than the panel frames' 5 minutes to render.
if [ "$MODE" = publish ]; then
  printf '%s\n' 'Nice=19' 'IOSchedulingClass=best-effort' 'IOSchedulingPriority=7' \
    'OOMScoreAdjust=800' 'TimeoutStartSec=900' \
    | sudo tee -a /etc/systemd/system/birdframe.service >/dev/null
  # BirdNET-Pi also runs services only its stock pages use: the Streamlit stats,
  # chart and spectrogram renderers, a web terminal and log viewer, and the live
  # audio stream. On a 512 MB station they pushed the capture deep into swap
  # (the browser could not load the local page in 3 minutes). The AvianVisitors
  # site and the analysis need none of them. Re-enable one with
  # sudo systemctl enable --now <name>.
  echo "     Stopping BirdNET-Pi services the AvianVisitors site does not use (frees memory)..."
  STOPPED=()
  for unit in birdnet_stats chart_viewer spectrogram_viewer web_terminal birdnet_log livestream icecast2; do
    if systemctl cat "$unit" >/dev/null 2>&1; then
      sudo systemctl disable --now "$unit" >/dev/null 2>&1 || true
      STOPPED+=("$unit")
    fi
  done
fi
# Checking a station's frame.json costs a few bytes, so look every 5 minutes.
if [ -n "$SIGNATURE_URL" ]; then
  sed 's/^OnUnitActiveSec=15min$/OnUnitActiveSec=5min/' systemd/birdframe.timer \
    | sudo tee /etc/systemd/system/birdframe.timer >/dev/null
else
  sudo cp systemd/birdframe.timer /etc/systemd/system/birdframe.timer
fi
sudo systemctl daemon-reload
sudo systemctl enable --now birdframe.timer  # --now starts it immediately, not only on the next boot

if [ "$CONFIG_EXISTS" = 1 ]; then
  cat <<DONE

Installed. The existing frame source and settings in
  $CONFIG
were left unchanged. The frame refreshes every 15 minutes.
DONE
else
case "$MODE" in
  local)
    cat <<DONE

Installed. The frame mirrors birdnet.local on your network and refreshes every
15 min, only when the birds change. Until the mic has heard its first bird it
shows a plain title card. If the panel hangs upside down, set rotate = 270 in
~/.birdframe/config.toml.
DONE
    ;;
  image)
    if [ -n "$SIGNATURE_URL" ]; then
      cat <<DONE

Installed. The frame shows what $FROM_STATION publishes. It checks every 5 min
and redraws only when the station's image changes. The station needs
install.sh --publish; titles, schedule and bird names are set there.
DONE
    else
      cat <<DONE

Installed. The frame fetches its image from
  $IMAGE_URL
and refreshes every 15 min, only when the birds change.
DONE
    fi
    ;;
  publish)
    cat <<DONE

Installed. This station renders the frame every 15 min when the birds change and
publishes it at http://$(hostname).local/frame/frame.png (files in $PUBLISH_DIR).
On the frame Pi run: ./install.sh --from-station http://$(hostname).local --panel <panel>

To leave memory for the capture, these BirdNET-Pi services were stopped and
disabled: ${STOPPED[*]:-none}. Live listening from the site uses livestream and
icecast2; turn it back on with: sudo systemctl enable --now livestream icecast2
DONE
    ;;
  birdweather)
    if [ -n "$STATION_ID" ]; then
      SOURCE_LABEL="BirdWeather station $STATION_ID"
      MISSING_ARGS=(--station-id "$STATION_ID" --missing)
      GENERATE_ARG="--station-id $STATION_ID"
      cat <<DONE

Installed for BirdWeather station $STATION_ID. The frame renders that station's
birds and refreshes every 15 min, only when its top birds change.
DONE
    else
      SOURCE_LABEL="the area near $ZIP"
      MISSING_ARGS=("$ZIP" --missing)
      GENERATE_ARG="--zip $ZIP"
      cat <<DONE

Installed in BirdWeather ZIP mode for $ZIP. The frame renders the top birds near
you and refreshes every 15 min, only when the local top birds change.
DONE
    fi
    # Surface drawable-species gaps and point at the matching generator mode.
    MISSING="$("$FRAME/.venv/bin/python" "$FRAME/birdweather.py" "${MISSING_ARGS[@]}" 2>/dev/null || true)"
    if [ -n "$MISSING" ]; then
      N="$(printf '%s\n' "$MISSING" | grep -c . || true)"
      NAMES="$(printf '%s\n' "$MISSING" | head -8 | sed 's/.*|/    /')"
      if [ "$N" -gt 8 ]; then NAMES="$NAMES
    ... and $((N - 8)) more"; fi
      cat <<FLAG
Heads up: $N bird(s) from $SOURCE_LABEL aren't in the illustration set you cloned, so
the frame will skip them:
$NAMES
To add them, run this on a laptop or workstation (it needs rembg, which the Pi
can't fit) and commit or copy the new cutouts over:
  python3 $FRAME/generate_illustrations.py $GENERATE_ARG --gemini-key <KEY>
A paid Google Gemini API key is needed: https://ai.google.dev
FLAG
    fi
    ;;
esac
fi

# SPI only takes effect on a reboot, so do it for the user. Skip if SPI is
# already up (e.g. a re-run) so we don't bounce a working frame. A publishing
# station has no panel and is never rebooted.
if [ "$MODE" = publish ]; then
  :
elif [ "$REBOOT_FOR_SPI" = 1 ]; then
  echo "Rebooting so the SPI change takes effect (back on its own in ~1 min)..."
  sleep 4
  sudo reboot
elif [ -e /dev/spidev0.0 ]; then
  echo "SPI already active, no reboot needed."
else
  echo "Rebooting to bring SPI up (back on its own in ~1 min)..."
  sleep 4
  sudo reboot
fi
