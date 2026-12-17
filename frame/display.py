#!/usr/bin/env python3
"""Frame-Pi client: turn a collage screenshot into Inky panel pixels.

Runs on the frame Pi (a 3 A+ or Zero 2 W) on a systemd timer. Each run it decides whether a
refresh is worth it (the species set or call-count brackets changed, and it
is not quiet hours), then crops the title and collage from the screenshot,
centres and mats them, and pushes the result to the Inky Impression 13.3".
``--preview out.png`` writes an approximate 6-ink dither instead, so the
look can be checked on any machine without the panel.
"""
from __future__ import annotations

import argparse
import fcntl
import base64
import hashlib
import inspect
import io
import json
import os
import re
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timedelta

from PIL import Image, ImageChops, ImageDraw, ImageEnhance

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

PANEL_W, PANEL_H = 1200, 1600  # portrait; the panel itself is 1600x1200

# Approximate Spectra-6 inks, used only for --preview. On hardware the Inky
# library maps to the panel's real palette.
SPECTRA6 = [(236, 234, 223), (26, 26, 28), (165, 60, 56),
            (198, 176, 74), (49, 71, 130), (58, 110, 72)]

DEFAULTS = {
    "base_url": "http://birdnet.local",
    "species_source": "",   # "" = the recent API; "birdweather" = one station or a ZIP
    "zip": "",              # BirdWeather ZIP / postal code (use one locator only)
    "bw_station_id": "",    # public BirdWeather station ID (use instead of zip)
    "bw_days": 7,           # BirdWeather lookback window, in days
    "bw_country": "us",     # geocoder country for the ZIP
    "hours": 24,
    "image": "",            # local PNG written by the shooter
    "image_url": "",        # or a published screenshot URL
    # With image_url: the publisher's frame.json, whose signature says when the
    # image changed (written by a station in publish mode, see publish_dir).
    "image_signature_url": "",
    # Publish mode (a station rendering for a frame Pi without a browser, such
    # as a Pi Zero W): write the capture and its signature to this folder
    # instead of driving a panel.
    "publish_dir": "",
    "shoot": False,         # or capture inline (needs a browser; the 3 A+ and Zero 2 W both handle it)
    "shoot_title": None, "shoot_subtitle": None,
    "shoot_headline_px": 42, "shoot_eyebrow_px": 18, "shoot_lowercase": False,
    "shoot_mat": 0.04, "shoot_small_floor": 0.04, "shoot_count_exp": 0.65,
    "shoot_dsf": 2,         # capture scale; 1 is plenty for the 7.3" panel and halves the browser's memory
    "bird_names": False,
    "mat": 0.0,             # extra global shrink of the content inside the A5 opening
    "opening": 0.7071,      # opening height as a panel fraction; 0.7071 preserves A5
    "rotate": 90,           # 90 or 270 if the frame hangs the other way up
    "saturation": 0.6,
    "panel": "",            # "el133uf1" forces the 13.3" driver; "waveshare_7in3e" / "_7in3f" / "_7in3g" for Waveshare 7.3"
    "quiet_start": 0, "quiet_end": 0,    # 0/0 = no quiet hours
    "schedule": "",         # "sun" = last day_hours by day, everything since sunrise by night
    "latitude": None, "longitude": None,  # for schedule = "sun"; default: read birdnet_conf
    "birdnet_conf": "/etc/birdnet/birdnet.conf",
    "day_hours": 1,
    "day_subtitle": "Dernière heure", "night_subtitle": "Aujourd'hui",
    # A line under the subtitle when birds in the window have no illustration
    # yet (local capture only). {n} is the count; "" turns the note off.
    "missing_label": "+ {n} oiseaux non illustrés", "missing_label_one": "+ {n} oiseau non illustré",
    "heal_hours": 24,
    "state": "~/.birdframe/state.json",
    "cache": "~/.birdframe",
    "timeout": 180,      # seconds; a Zero 2 W needs ~70-120s to shoot the collage
    "basic_user": None, "basic_pass": None,
}


def _auth(cfg):
    if not cfg.get("basic_user"):
        return None
    raw = f"{cfg['basic_user']}:{cfg.get('basic_pass') or ''}".encode()
    return "Basic " + base64.b64encode(raw).decode()


# --- change detection -------------------------------------------------------
def slugify(sci):
    return re.sub(r"[^a-z0-9]+", "-", sci.lower()).strip("-")


def _bucket(n):
    for i, edge in enumerate((1, 2, 5, 15, 40, 100, 300, 1000)):
        if n <= edge:
            return i
    return 8


def fetch_recent(base, hours, timeout, auth=None):
    url = f"{base.rstrip('/')}/avian/api/birdnet-api.php?action=recent&hours={hours}"
    req = urllib.request.Request(url, headers={"User-Agent": "AvianVisitors-frame/1.0"})
    if auth:
        req.add_header("Authorization", auth)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read(2_000_000))
    if not isinstance(data, dict) or not isinstance(data.get("species"), list):
        raise ValueError("recent API has no species list")
    return data["species"]


def fetch_dims(base, timeout, auth=None):
    """Slugs that have an illustration: the keys of the station's dims.json,
    the same table the collage uses to decide which birds it can draw."""
    url = f"{base.rstrip('/')}/dims.json"
    req = urllib.request.Request(url, headers={"User-Agent": "AvianVisitors-frame/1.0"})
    if auth:
        req.add_header("Authorization", auth)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read(5_000_000))
    if not isinstance(data, dict) or not data:
        raise ValueError("dims.json has no illustrations")
    return set(data)


def missing_count(species, dims):
    """How many species in the list the collage cannot draw (no illustration)."""
    return len({slugify(s["sci"]) for s in species} - dims)


def missing_note(cfg, count):
    if not count:
        return None
    label = cfg["missing_label_one"] if count == 1 else cfg["missing_label"]
    return label.format(n=count) if label else None


def art_index(cfg):
    """dims.json slugs when the missing-illustration note applies, else None.

    Only local capture draws from this station's illustrations. A failed fetch
    leaves the note out rather than blocking the refresh."""
    if cfg.get("species_source") == "birdweather" or not cfg["shoot"] or not cfg["missing_label"]:
        return None
    try:
        return fetch_dims(cfg["base_url"], cfg["timeout"], _auth(cfg))
    except Exception as e:
        print(f"illustration list fetch failed, no missing count: {e}", file=sys.stderr)
        return None


def signature(species, scope=""):
    items = sorted((slugify(s["sci"]), _bucket(int(s.get("n") or 1))) for s in species)
    material = [scope, items] if scope else items
    return hashlib.sha256(json.dumps(material).encode()).hexdigest()[:16]


def birdweather_locator(cfg):
    """Return (kind, value) for the one configured BirdWeather source."""
    station = cfg.get("bw_station_id")
    has_station = station not in (None, "", 0)
    zip_code = cfg.get("zip")
    has_zip = isinstance(zip_code, str) and bool(zip_code.strip())
    if has_station and has_zip:
        raise ValueError("BirdWeather config must use either bw_station_id or zip, not both")
    if has_station:
        import birdweather
        return "station", birdweather.station_id(station)
    if has_zip:
        return "zip", zip_code.strip()
    raise ValueError("BirdWeather config needs bw_station_id or zip")


def birdweather_signature_scope(cfg):
    kind, value = birdweather_locator(cfg)
    if kind == "station":
        return f"birdweather:station:{value}:days:{cfg['bw_days']}"
    return f"birdweather:zip:{cfg['bw_country']}:{value}:days:{cfg['bw_days']}"


def fetch_species(cfg, auth=None):
    """The species list the signature is built from: the BirdNET-Pi recent API
    by default, or BirdWeather detections from one station or near a ZIP when
    species_source = "birdweather"."""
    if cfg.get("species_source") == "birdweather":
        import birdweather
        kind, value = birdweather_locator(cfg)
        if kind == "station":
            return birdweather.species_for_station(value, days=cfg["bw_days"])
        return birdweather.species_for_zip(value, country=cfg["bw_country"], days=cfg["bw_days"])
    return fetch_recent(cfg["base_url"], cfg["hours"], cfg["timeout"], auth)


# --- publish ----------------------------------------------------------------
# A station in publish mode renders the frame for a frame Pi that cannot run a
# browser. It writes frame.png, then frame.json carrying the signature of the
# birds in that image. The frame Pi compares signatures, fetches the PNG only
# when it changed, and lays it out for its own panel as for any image_url.
SIGNATURE_RE = re.compile(r"^[A-Za-z0-9_:|.-]{1,128}$")


def _write_atomic(path, data):
    folder = os.path.dirname(path)
    tmp = os.path.join(folder, "." + os.path.basename(path) + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)  # the web server reads it through the owner's group
    os.replace(tmp, path)


def publish_frame(folder, img, sig, when):
    """Write frame.png, then frame.json: a reader that sees the new signature
    always finds the matching image already in place."""
    folder = os.path.expanduser(folder)
    os.makedirs(folder, mode=0o755, exist_ok=True)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    if not sig:  # no species list to sign (--no-signature): sign the pixels
        sig = "png:" + hashlib.sha256(data).hexdigest()[:16]
    _write_atomic(os.path.join(folder, "frame.png"), data)
    meta = {"signature": sig, "rendered_at": datetime.fromtimestamp(when).astimezone().isoformat(timespec="seconds"),
            "width": img.width, "height": img.height}
    _write_atomic(os.path.join(folder, "frame.json"), (json.dumps(meta) + "\n").encode())
    return sig


def fetch_published_signature(url, timeout, auth=None):
    req = urllib.request.Request(url, headers={"User-Agent": "AvianVisitors-frame/1.0", "Cache-Control": "no-cache"})
    if auth:
        req.add_header("Authorization", auth)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read(64_000))
    sig = data.get("signature") if isinstance(data, dict) else None
    if not isinstance(sig, str) or not SIGNATURE_RE.match(sig):
        raise ValueError("published frame.json has no valid signature")
    return sig


# --- image ------------------------------------------------------------------
def get_image(src, timeout, auth=None):
    if re.match(r"^https?://", src):
        req = urllib.request.Request(src, headers={"User-Agent": "AvianVisitors-frame/1.0"})
        if auth:
            req.add_header("Authorization", auth)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return Image.open(io.BytesIO(r.read(20_000_000))).convert("RGB")
    return Image.open(os.path.expanduser(src)).convert("RGB")


def fit_panel(img):
    if img.size != (PANEL_W, PANEL_H):
        img = img.resize((PANEL_W, PANEL_H), Image.LANCZOS)
    return img


def _paper(img):
    """Median of the four corners, robust to a stray inked corner."""
    w, h = img.size
    px = (img.getpixel(p) for p in ((4, 4), (w - 5, 4), (4, h - 5), (w - 5, h - 5)))
    return tuple(int(statistics.median(c)) for c in zip(*px))


# The opening is a 1:sqrt(2) rectangle centred in the panel. `opening` sets
# how much of the panel height it covers; 0.7071 preserves the A5 default.
def opening_size(opening):
    if isinstance(opening, bool):
        raise ValueError("opening must be greater than 0 and at most 1")
    try:
        opening = float(opening)
    except (TypeError, ValueError) as exc:
        raise ValueError("opening must be greater than 0 and at most 1") from exc
    if not 0 < opening <= 1:
        raise ValueError("opening must be greater than 0 and at most 1")
    h = PANEL_H * opening
    return h / 1.41421, h


def _place(content, paper, mat, opening):
    box_w, box_h = opening_size(opening)
    s = min(box_w * (1 - mat) / content.width, box_h * (1 - mat) / content.height)
    nw, nh = max(1, round(content.width * s)), max(1, round(content.height * s))
    content = content.resize((nw, nh), Image.LANCZOS)
    canvas = Image.new("RGB", (PANEL_W, PANEL_H), paper)
    canvas.paste(content, ((PANEL_W - nw) // 2, (PANEL_H - nh) // 2))
    return canvas


def _region_bbox(img, paper, y0, y1):
    region = img.crop((0, y0, img.width, y1))
    diff = ImageChops.difference(region, Image.new("RGB", region.size, paper))
    bb = diff.convert("L").point(lambda p: 255 if p > 34 else 0).getbbox()
    return None if not bb else (bb[0], y0 + bb[1], bb[2], y0 + bb[3])


def _scale_w(img, target_w):
    s = target_w / img.width
    return img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS)


def _scale_h(img, target_h):
    s = target_h / img.height
    return img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS)


def _centroid_x(img, paper):
    """Horizontal centre of ink weight (what the eye reads as centred)."""
    m = ImageChops.difference(img, Image.new("RGB", img.size, paper)).convert("L")
    cols = list(m.resize((img.width, 1), Image.BOX).tobytes())
    total = sum(cols) or 1
    return sum(x * v for x, v in enumerate(cols)) / total


# Content layout inside the A5 opening: the title and collage are sized
# independently (as fractions of the opening width), so tuning one leaves the
# other untouched. gap is a fraction of the opening height.
TITLE_H_FRAC, COLLAGE_FRAC, GAP_FRAC = 0.065, 0.66, 0.1


def mat_and_center(img, mat, opening):
    """Crop the title and collage, size each to a fraction of the opening,
    stack with a gap, and centre on the panel."""
    img = img.convert("RGB")
    paper = _paper(img)
    mask = ImageChops.difference(img, Image.new("RGB", img.size, paper))
    mask = mask.convert("L").point(lambda p: 255 if p > 34 else 0)
    full = mask.getbbox()
    if not full:
        return img
    levels = list(mask.resize((1, img.height), Image.BOX).tobytes())  # per-row content
    top, bot = full[1], full[3]
    split, run = None, 0
    for y in range(top, bot):
        if levels[y] <= 2:
            run += 1
            if run >= 60:  # split below the headline; a 60px band clears the ~30px eyebrow/headline gap so the title stays whole
                cy = y
                while cy < bot and levels[cy] <= 2:
                    cy += 1
                split = (y - run + 1, cy)
                break
        else:
            run = 0
    tb = _region_bbox(img, paper, top, split[0]) if split else None
    cb = _region_bbox(img, paper, split[1], bot + 1) if split else None
    ow, oh = opening_size(opening)
    box_w, box_h = ow * (1 - mat), oh * (1 - mat)
    if not (tb and cb):
        return _place(img.crop(full), paper, mat, opening)
    title = _scale_h(img.crop(tb), box_h * TITLE_H_FRAC)
    gap = round(box_h * GAP_FRAC)
    # Size the collage to fill the room left under the fixed-size title,
    # binding on whichever of width or remaining height runs out first, so the
    # title stays a consistent size whether the collage is tall or compact
    # instead of ballooning when the collage happens to be short.
    coll = img.crop(cb)
    cs = min(box_w * COLLAGE_FRAC / coll.width, (box_h - title.height - gap) / coll.height)
    collage = coll.resize((max(1, round(coll.width * cs)), max(1, round(coll.height * cs))), Image.LANCZOS)
    ccx = _centroid_x(collage, paper)  # centre the collage by ink weight, not bbox
    half = max(ccx, collage.width - ccx)
    # A wildly off-centre collage can push the centroid-mirrored width (2*half)
    # past the A5 opening; shrink only the collage, never the fixed-size title,
    # so nothing spills under the physical mat.
    if 2 * half > box_w:
        s = box_w / (2 * half)
        collage = collage.resize((max(1, round(collage.width * s)), max(1, round(collage.height * s))), Image.LANCZOS)
        ccx = round(ccx * s)
        half = max(ccx, collage.width - ccx)
    cw = round(max(title.width, 2 * half))
    comp = Image.new("RGB", (cw, title.height + gap + collage.height), paper)
    comp.paste(title, ((cw - title.width) // 2, 0))
    comp.paste(collage, (round(cw / 2 - ccx), title.height + gap))
    canvas = Image.new("RGB", (PANEL_W, PANEL_H), paper)
    canvas.paste(comp, ((PANEL_W - comp.width) // 2, (PANEL_H - comp.height) // 2))
    return canvas


def quantize_spectra6(img):
    pal = Image.new("P", (1, 1))
    flat = [c for ink in SPECTRA6 for c in ink]
    flat += list(SPECTRA6[0]) * ((768 - len(flat)) // 3)  # pad the 256-entry palette with paper
    pal.putpalette(flat[:768])
    return img.convert("RGB").quantize(palette=pal, dither=Image.Dither.FLOYDSTEINBERG).convert("RGB")


def _draw_mat_box(img, opening):
    """Dev aid: outline the configured mat opening."""
    ow, oh = opening_size(opening)
    x0, y0 = round((PANEL_W - ow) / 2), round((PANEL_H - oh) / 2)
    ImageDraw.Draw(img).rectangle((x0, y0, PANEL_W - x0 - 1, PANEL_H - y0 - 1),
                                  outline=(170, 60, 56), width=2)


# --- hardware ---------------------------------------------------------------
# Waveshare 7.3" panels (800x480). These have no ID EEPROM, so the Inky
# library cannot detect them; pick one with `panel = "..."` in the config.
#   waveshare_7in3e  7.3inch e-Paper (E), 6-colour Spectra 6
#   waveshare_7in3f  7.3inch e-Paper (F), 7-colour ACeP
#   waveshare_7in3g  7.3inch e-Paper (G), 4-colour
WAVESHARE = {"waveshare_7in3e": "epd7in3e", "waveshare_7in3f": "epd7in3f",
             "waveshare_7in3g": "epd7in3g"}


def _fit_aspect(img, tw, th):
    """Match a panel of another shape without stretching: trim spare paper
    when the content allows it, otherwise pad with paper, then resize."""
    w, h = img.size
    paper = _paper(img)
    diff = ImageChops.difference(img, Image.new("RGB", img.size, paper))
    bb = diff.convert("L").point(lambda p: 255 if p > 34 else 0).getbbox() or (0, 0, w, h)
    if w * th > h * tw:        # too wide for the panel
        cw = round(h * tw / th)
        x0 = (w - cw) // 2
        if bb[0] >= x0 and bb[2] <= x0 + cw:
            img = img.crop((x0, 0, x0 + cw, h))
        else:
            nh = round(w * th / tw)
            canvas = Image.new("RGB", (w, nh), paper)
            canvas.paste(img, (0, (nh - h) // 2))
            img = canvas
    elif w * th < h * tw:      # too tall for the panel
        ch = round(w * th / tw)
        y0 = (h - ch) // 2
        if bb[1] >= y0 and bb[3] <= y0 + ch:
            img = img.crop((0, y0, w, y0 + ch))
        else:
            nw = round(h * tw / th)
            canvas = Image.new("RGB", (nw, h), paper)
            canvas.paste(img, ((nw - w) // 2, 0))
            img = canvas
    return img.resize((tw, th), Image.LANCZOS)


def _prep_waveshare(img, saturation):
    """The Waveshare driver dithers to pure inks. Lift the cream paper to
    white first so the background stays clean instead of speckled, then
    boost colour, which these panels render paler than a screen does."""
    paper = _paper(img)
    if min(paper) >= 180:
        img = Image.merge("RGB", [c.point(lambda v, p=p: min(255, round(v * 255 / p)))
                                  for c, p in zip(img.split(), paper)])
    return ImageEnhance.Color(img).enhance(1 + max(0.0, float(saturation)))


def push_waveshare(img, rotate, saturation, panel):
    import importlib
    try:
        epd = importlib.import_module(f"waveshare_epd.{WAVESHARE[panel]}").EPD()
    except ModuleNotFoundError as e:
        raise RuntimeError(f"Waveshare driver not installed ({e}); put the waveshare_epd "
                           "folder next to display.py and pip install gpiozero lgpio spidev") from e
    buf = _fit_aspect(img.rotate(rotate, expand=True), epd.width, epd.height)
    buf = _prep_waveshare(buf, saturation)
    if epd.init() == -1:
        raise RuntimeError("Waveshare panel did not initialise (check SPI and the HAT seating)")
    try:
        epd.display(epd.getbuffer(buf))
    finally:
        epd.sleep()   # never leave an e-paper panel powered between refreshes


def push_panel(img, rotate, saturation, panel=""):
    """Rotate to the panel's landscape buffer and push. Lazy import so this
    module still loads on a machine without the Inky library."""
    if rotate not in (90, 270):
        print(f"rotate must be 90 or 270, not {rotate}; using 90", file=sys.stderr)
        rotate = 90
    if panel in WAVESHARE:
        return push_waveshare(img, rotate, saturation, panel)
    if panel == "el133uf1":
        from inky.inky_el133uf1 import Inky
        dev = Inky(resolution=(1600, 1200))
    else:
        from inky.auto import auto
        dev = auto()
    buf = img.rotate(rotate, expand=True)
    if buf.size != (dev.width, dev.height):
        buf = buf.resize((dev.width, dev.height), Image.LANCZOS)
    kw = {"saturation": saturation} if "saturation" in inspect.signature(dev.set_image).parameters else {}
    dev.set_image(buf, **kw)
    dev.show()


# --- state ------------------------------------------------------------------
def load_state(path):
    try:
        with open(os.path.expanduser(path)) as f:
            return json.load(f)
    except Exception:
        return {"signature": None, "last_refresh": 0}


def save_state(path, sig, when):
    path = os.path.expanduser(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"signature": sig, "last_refresh": when}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)  # atomic: a power cut can't leave a half-written file


def in_quiet_hours(cfg, hour):
    s, e = cfg["quiet_start"], cfg["quiet_end"]
    if s == e:
        return False
    return s <= hour < e if s < e else hour >= s or hour < e


def frame_url(url, bird_names):
    """Set the frame's label preference without disturbing other URL state."""
    import urllib.parse
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if k != "labels"]
    query.append(("labels", "1" if bird_names else "0"))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


# --- sun schedule -----------------------------------------------------------
def _conf_location(path):
    """LATITUDE / LONGITUDE from the station's birdnet.conf (shell KEY=value)."""
    found = {}
    with open(os.path.expanduser(path)) as f:
        for line in f:
            key, sep, value = line.strip().partition("=")
            if sep and key in ("LATITUDE", "LONGITUDE"):
                found[key] = float(value.strip().strip("'\""))
    return found["LATITUDE"], found["LONGITUDE"]


def sun_location(cfg):
    if cfg.get("latitude") is not None and cfg.get("longitude") is not None:
        return float(cfg["latitude"]), float(cfg["longitude"])
    return _conf_location(cfg["birdnet_conf"])


def sun_window(now, lat, lon):
    """Pick what to show at ``now`` (an aware datetime).

    Daytime: the "day" phase. Night: the "night" phase, covering everything
    since the latest sunrise, returned as ``since``.
    """
    from suntimes import sun_times
    rise, sset = sun_times(now.date(), lat, lon)
    if rise == "polar_day":
        return "day", None
    if sset == "polar_night":
        return "night", now.replace(hour=0, minute=0, second=0, microsecond=0)
    if rise <= now < sset:
        return "day", None
    if now >= sset:
        return "night", rise
    prev, _ = sun_times(now.date() - timedelta(days=1), lat, lon)
    if not isinstance(prev, datetime):  # yesterday had no sunrise: since midnight
        prev = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return "night", prev


def apply_sun_schedule(cfg, now):
    """Return cfg with hours and subtitle set for the current sun phase.

    The recent API takes whole hours, so the night window rounds up and may
    start up to an hour before sunrise.
    """
    if cfg.get("species_source") == "birdweather" or not cfg["shoot"]:
        print("schedule = \"sun\" needs shoot = true and the local mic; ignored", file=sys.stderr)
        return cfg
    phase, since = sun_window(now, *sun_location(cfg))
    cfg = dict(cfg)
    if phase == "day":
        cfg["hours"] = int(cfg["day_hours"])
        cfg["shoot_subtitle"] = cfg["day_subtitle"]
    else:
        cfg["hours"] = max(1, -(-int((now - since).total_seconds()) // 3600))
        cfg["shoot_subtitle"] = cfg["night_subtitle"]
    cfg["_schedule_scope"] = f"sun:{phase}"
    print(f"schedule: {phase}, last {cfg['hours']}h")
    return cfg


def scheduled(cfg):
    """cfg adjusted for the sun schedule, or unchanged when it is off or fails."""
    if cfg.get("schedule") != "sun":
        return cfg
    try:
        return apply_sun_schedule(cfg, datetime.now().astimezone())
    except Exception as e:
        print(f"schedule failed, using config as is: {e}", file=sys.stderr)
        return cfg


def skip_reason(cfg, changed, heal_due, species):
    if not changed and not heal_due:
        return "no change; skip"
    if species == [] and "_schedule_scope" in cfg:
        return "no birds in the window; keeping the current image"
    return None


def signature_scope(cfg, species=None, dims=None):
    if cfg.get("species_source") == "birdweather":
        return birdweather_signature_scope(cfg)
    scope = cfg.get("_schedule_scope", "")
    # The missing count is printed on the panel, so generating an illustration
    # must refresh it even when the birds in the window stay the same. A count
    # of zero adds nothing, so existing signatures stay valid.
    n = missing_count(species, dims) if species is not None and dims is not None else 0
    return f"{scope}|missing:{n}" if n else scope


# --- run --------------------------------------------------------------------
def obtain_image(cfg, species=None, *, capture=None, dims=None):
    if cfg.get("species_source") == "birdweather":
        from shoot import shoot_birdweather
        if species is None:  # gate skipped (--no-signature): fetch the list to render
            species = fetch_species(cfg, _auth(cfg))
        out = os.path.join(os.path.expanduser(cfg["cache"]), "frame.png")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        shoot_birdweather(out, species, title=cfg["shoot_title"], subtitle=cfg["shoot_subtitle"],
                          timeout_ms=cfg["timeout"] * 1000, bird_names=cfg["bird_names"], capture=capture)
        return Image.open(out).convert("RGB")
    if cfg["shoot"]:
        from shoot import shoot
        out = os.path.join(os.path.expanduser(cfg["cache"]), "shot.png")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        shoot(cfg["base_url"], out, title=cfg["shoot_title"], subtitle=cfg["shoot_subtitle"],
              headline_px=cfg["shoot_headline_px"], eyebrow_px=cfg["shoot_eyebrow_px"],
              lowercase=cfg["shoot_lowercase"], mat=cfg["shoot_mat"], dsf=cfg["shoot_dsf"],
              small_floor=cfg["shoot_small_floor"], count_exp=cfg["shoot_count_exp"], timeout_ms=cfg["timeout"] * 1000,
              user=cfg["basic_user"], password=cfg["basic_pass"], window_hours=cfg["hours"],
              bird_names=cfg["bird_names"], capture=capture,
              subtitle_note=None if dims is None else (lambda sp: missing_note(cfg, missing_count(sp, dims))))
        return Image.open(out).convert("RGB")
    src = cfg["image_url"] or cfg["image"]
    if not src:
        raise ValueError("set image, image_url, or shoot in config")
    # A pre-rendered frame is still someone's render, so ask it for names the
    # same way this Pi asks its own browser. A source that does not know the
    # parameter ignores it and sends what it always sent, so this is safe
    # against anything. URLs only: a local file path has no query string.
    if cfg["image_url"]:
        src = frame_url(src, cfg["bird_names"])
    return get_image(src, cfg["timeout"], _auth(cfg))


def current_signature(cfg, dims):
    """(species, signature) of what the frame would show now."""
    if cfg.get("image_signature_url") and cfg.get("image_url") and not cfg["shoot"]:
        # The publisher decided the window and the schedule; trust its signature.
        return None, fetch_published_signature(cfg["image_signature_url"], cfg["timeout"], _auth(cfg))
    species = fetch_species(cfg, _auth(cfg))
    return species, signature(species, signature_scope(cfg, species, dims))


def publication_missing(cfg):
    """A publishing station whose frame.json is gone renders again at once."""
    folder = cfg.get("publish_dir")
    return bool(folder) and not os.path.exists(os.path.join(os.path.expanduser(folder), "frame.json"))


def publish_and_record(cfg, shot, sig, now):
    try:
        sig = publish_frame(cfg["publish_dir"], shot, sig, now)
    except Exception as e:
        print(f"could not publish the frame: {e}", file=sys.stderr)  # keep the last published one
        return
    save_state(cfg["state"], sig, now)
    print("frame published")


def run(cfg, preview=None, force=False, use_signature=True, mat_box=False):
    now = time.time()
    cfg = scheduled(cfg)
    state = load_state(cfg["state"])
    sig = None
    species = None
    dims = art_index(cfg)
    if use_signature:
        try:
            species, sig = current_signature(cfg, dims)
        except Exception as e:
            print(f"signature fetch failed: {e}", file=sys.stderr)  # treat as no change
    heal_due = now - state.get("last_refresh", 0) >= cfg["heal_hours"] * 3600
    changed = (not use_signature) or (sig is not None and sig != state.get("signature"))
    changed = changed or publication_missing(cfg)
    if not force and not preview:
        if in_quiet_hours(cfg, datetime.now().hour):
            print("quiet hours; skip")
            return
        reason = skip_reason(cfg, changed, heal_due, species)
        if reason:
            print(reason)
            return
        print("refresh:", "changed" if changed else "heal")

    try:
        capture = {}
        shot = obtain_image(cfg, species, capture=capture, dims=dims)
        if "species" in capture:
            sig = signature(capture["species"], signature_scope(cfg, capture["species"], dims))
    except Exception as e:
        print(f"could not get image: {e}", file=sys.stderr)  # keep last panel image
        return
    if cfg.get("publish_dir") and not preview:
        publish_and_record(cfg, shot, sig, now)
        return
    img = mat_and_center(fit_panel(shot), cfg["mat"], cfg["opening"])
    if preview:
        out = quantize_spectra6(img)
        if mat_box:
            _draw_mat_box(out, cfg["opening"])
        out.save(preview)
        print(f"wrote preview {preview}")
        return
    try:
        push_panel(img, cfg["rotate"], cfg["saturation"], cfg.get("panel", ""))
    except Exception as e:
        print(f"panel push failed: {e}", file=sys.stderr)
        return
    save_state(cfg["state"], sig if sig is not None else state.get("signature"), now)
    print("panel updated")


def load_config(path):
    cfg = dict(DEFAULTS)
    if path:
        with open(os.path.expanduser(path), "rb") as f:
            cfg.update(tomllib.load(f))
    return cfg


def main():
    ap = argparse.ArgumentParser(description="Push the collage screenshot to the Inky panel.")
    ap.add_argument("--config")
    ap.add_argument("--base-url")
    ap.add_argument("--image")
    ap.add_argument("--image-url")
    ap.add_argument("--preview", help="write a 6-ink preview PNG instead of pushing")
    ap.add_argument("--rotate", type=int)
    ap.add_argument("--force", action="store_true", help="refresh even if unchanged")
    ap.add_argument("--no-signature", action="store_true", help="skip change detection")
    ap.add_argument("--mat-box", action="store_true", help="dev: outline the mat window on the preview")
    args = ap.parse_args()

    cfg = load_config(args.config)
    for key in ("base_url", "image", "image_url"):
        val = getattr(args, key)
        if val:
            cfg[key] = val
    if args.rotate is not None:
        cfg["rotate"] = args.rotate
    # One render at a time. A manual --force colliding with the timer's run
    # pushes two refreshes into the panel mid-cycle; on the 13.3" (two
    # half-panel controllers) that shows a split image and can wedge one
    # controller until a full power cycle. The lock lives in the cache dir
    # and is dropped automatically on exit.
    lock_path = os.path.join(os.path.expanduser(cfg["cache"]), ".render.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock = open(lock_path, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another render is in progress; skipping")
        return
    run(cfg, preview=args.preview, force=args.force, use_signature=not args.no_signature, mat_box=args.mat_box)


if __name__ == "__main__":
    main()
