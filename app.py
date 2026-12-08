#!/usr/bin/env python3
"""
LED Matrix Web Controller
Supports: image viewer, multi-image playlist, scrolling text, solid color, live preview
"""

import datetime
import glob
import hmac
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from flask import (Flask, render_template, request, redirect, url_for,
                   flash, jsonify, send_from_directory, session)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24))

# ---------------------------------------------------------------------------
# Security / network configuration
#   LED_WEB_PASSWORD : shared password. When set, the whole UI requires login
#                      (session cookie) and remote power control is enabled.
#                      When empty, the UI is open but remote power control stays
#                      disabled (a safe default on an untrusted LAN).
#   SECRET_KEY       : signs session cookies. Set a stable value so logins
#                      survive restarts (random per start otherwise).
#   LED_WEB_HOST     : bind address (default 0.0.0.0 = reachable on the LAN,
#                      which is the point of this service).
#   LED_WEB_PORT     : port (default 8080).
# ---------------------------------------------------------------------------
SECRETS_FILE = Path(__file__).resolve().parent / "secrets.env"

def _secret_from_file(key: str) -> str:
    """Read KEY from secrets.env (fallback when the env var isn't set, e.g. a direct run)."""
    try:
        for line in SECRETS_FILE.read_text().splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, _, v = s.partition("=")
            if k.strip() == key:
                return v.strip()
    except FileNotFoundError:
        pass
    return ""

def _write_secret_to_file(key: str, value: str):
    """Set KEY=value in secrets.env, preserving every other line; create the file (mode 600) if missing."""
    existing = SECRETS_FILE.read_text().splitlines() if SECRETS_FILE.exists() else []
    out, found = [], False
    for line in existing:
        t = line.strip()
        if t and not t.startswith("#") and "=" in t and t.partition("=")[0].strip() == key:
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{key}={value}")
    fd = os.open(str(SECRETS_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(out).rstrip() + "\n")

WEB_PASSWORD = os.environ.get("LED_WEB_PASSWORD", "").strip() or _secret_from_file("LED_WEB_PASSWORD")
BIND_HOST    = os.environ.get("LED_WEB_HOST", "0.0.0.0")
try:
    BIND_PORT    = int(os.environ.get("LED_WEB_PORT", "8080"))
except ValueError:
    BIND_PORT    = 8080


def _csrf_token() -> str:
    """Return (and lazily create) the per-session CSRF token."""
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


@app.context_processor
def _inject_csrf():
    return {"csrf_token": _csrf_token}


@app.before_request
def _security_guard():
    # 1) Authentication gate (active only when a password is configured).
    if WEB_PASSWORD and not session.get("authed"):
        if request.path == "/login":
            return None                       # let the login page through
        if request.path in ("/status", "/preview.jpg"):
            return jsonify({"error": "unauthorized"}), 401
        return redirect(url_for("login", next=request.path))

    # 2) CSRF gate for every state-changing request (login itself is exempt).
    if request.method == "POST" and request.path != "/login":
        token    = request.form.get("_csrf") or request.args.get("_csrf") or ""
        expected = session.get("csrf") or ""
        if not expected or not hmac.compare_digest(token, expected):
            return ("Missing or invalid CSRF token", 400)


@app.route("/login", methods=["GET", "POST"])
def login():
    if not WEB_PASSWORD:
        return redirect(url_for("index"))
    if request.method == "POST":
        pw = request.form.get("password", "")
        if hmac.compare_digest(pw, WEB_PASSWORD):
            session["authed"] = True
            session.pop("csrf", None)         # rotate token on login (anti-fixation)
            nxt = request.args.get("next") or "/"
            if not (nxt.startswith("/") and not nxt.startswith("//")):
                nxt = "/"                     # block open / protocol-relative redirects
            flash("Logged in", "success")
            return redirect(nxt)
        flash("Incorrect password", "error")
    return render_template("login.html")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    flash("Logged out", "success")
    return redirect(url_for("login"))


@app.route("/set_password", methods=["POST"])
def set_password():
    """Set (open mode) or change (authenticated) the shared web password."""
    global WEB_PASSWORD
    current = request.form.get("current", "")
    new     = request.form.get("new", "").strip()
    confirm = request.form.get("confirm", "")

    # If a password is already set, the caller must prove they know it.
    if WEB_PASSWORD and not hmac.compare_digest(current, WEB_PASSWORD):
        flash("Current password is incorrect.", "error")
        return redirect(url_for("index"))

    if len(new) < 4:
        flash("New password must be at least 4 characters.", "error")
        return redirect(url_for("index"))
    if any(c in new for c in "\n\r"):
        flash("Password cannot contain line breaks.", "error")
        return redirect(url_for("index"))
    if new != confirm:
        flash("New password and confirmation do not match.", "error")
        return redirect(url_for("index"))

    _write_secret_to_file("LED_WEB_PASSWORD", new)   # persist (survives restart)
    WEB_PASSWORD = new                               # apply immediately (no restart needed)
    log.info("Web password updated via settings UI")
    flash("Password updated.", "success")
    return redirect(url_for("index"))

# ---------------------------------------------------------------------------
# Logging – so we can actually see what is happening
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("led-matrix-web")

BASE_DIR = Path(__file__).parent
UPLOAD_FOLDER = BASE_DIR / "uploads"
PLAYLIST_FOLDER = BASE_DIR / "playlists"
SETTINGS_FILE  = BASE_DIR / "settings.json"
PLAYLIST_STATE_FILE = BASE_DIR / "playlist_state.json"
UPLOAD_FOLDER.mkdir(exist_ok=True)
PLAYLIST_FOLDER.mkdir(exist_ok=True)

ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ppm"}

# ---------------------------------------------------------------------------
# Matrix binary paths – auto-discovered, overridable via env var
# ---------------------------------------------------------------------------
def _discover_matrix_utils() -> Path | None:
    """
    Try to locate the rpi-rgb-led-matrix utils directory.

    Search order:
      1. MATRIX_UTILS_DIR environment variable (explicit override)
      2. led-image-viewer on $PATH
      3. Common home-directory clones  (~, /home/*, /root)
      4. /usr/local, /opt, /usr/share
    Returns the *utils* directory or None.
    """
    # 1 – explicit env var
    env_dir = os.environ.get("MATRIX_UTILS_DIR")
    if env_dir:
        p = Path(env_dir)
        if (p / "led-image-viewer").exists():
            log.info("MATRIX_UTILS_DIR from env: %s", p)
            return p
        log.warning("MATRIX_UTILS_DIR=%s but led-image-viewer not found there", p)

    # 2 – on PATH?
    viewer_on_path = shutil.which("led-image-viewer")
    if viewer_on_path:
        p = Path(viewer_on_path).parent
        log.info("Found led-image-viewer on PATH: %s", p)
        return p

    # 3 – common clone locations
    home_candidates = [
        Path.home(),
        Path("/home/pi"),
        Path("/root"),
    ]
    # also pick up any other /home/<user>
    home_candidates += [Path(d) for d in glob.glob("/home/*")]

    search_roots = home_candidates + [Path("/usr/local"), Path("/opt")]
    # Canonical clone dir is "rpi-rgb-led-matrix" (matches the upstream repo name,
    # and what install.sh/update.sh use). "rgb-led-matrix" is kept as a legacy
    # fallback so installs made before that rename still resolve without env vars.
    repo_dirs = ["rpi-rgb-led-matrix", "rgb-led-matrix"]

    # Probing system dirs (/root, other users' homes) can raise PermissionError
    # for a non-root user; Path.exists()/is_dir() do NOT swallow that. Guard every
    # probe so discovery degrades to "not found" instead of crashing at import.
    def _is_dir(p):
        try:
            return p.is_dir()
        except OSError:
            return False

    def _has_viewer(utils_dir):
        try:
            return (utils_dir / "led-image-viewer").is_file()
        except OSError:
            return False

    for root in search_roots:
        if not _is_dir(root):
            continue
        for repo in repo_dirs:             # typical: <root>/<repo>/utils/led-image-viewer
            candidate = root / repo / "utils"
            if _has_viewer(candidate):
                log.info("Discovered matrix utils at: %s", candidate)
                return candidate

    # 4 – slightly deeper search (one level of subdirs under common roots)
    for root in search_roots:
        if not _is_dir(root):
            continue
        try:
            subdirs = sorted(d for d in root.iterdir() if _is_dir(d))
        except OSError:
            continue
        for subdir in subdirs:
            for repo in repo_dirs:
                candidate = subdir / repo / "utils"
                if _has_viewer(candidate):
                    log.info("Discovered matrix utils at: %s", candidate)
                    return candidate

    log.warning("Could not auto-discover rpi-rgb-led-matrix utils. "
                "Set MATRIX_UTILS_DIR or add the utils dir to PATH.")
    return None


_discovered = _discover_matrix_utils()
if _discovered:
    MATRIX_UTILS       = _discovered
    LED_IMAGE_VIEWER   = MATRIX_UTILS / "led-image-viewer"
    LED_TEXT           = MATRIX_UTILS / "text-scroller"
else:
    # fall back to the old default so error messages still make sense
    MATRIX_UTILS       = Path.home() / "rpi-rgb-led-matrix" / "utils"
    LED_IMAGE_VIEWER   = MATRIX_UTILS / "led-image-viewer"
    LED_TEXT           = MATRIX_UTILS / "text-scroller"

# ---------------------------------------------------------------------------
# Persistent settings (saved to settings.json)
# ---------------------------------------------------------------------------
DEFAULT_SETTINGS = {
    # --- Matrix hardware settings (saved via "Save Settings" button) ---
    "led_rows":            "64",
    "led_cols":            "64",
    "led_chain":           "1",
    "led_parallel":        "1",
    "led_brightness":      "80",
    "led_pwm_bits":        "",
    "led_gpio_mapping":    "adafruit-hat",
    "led_slowdown_gpio":   "2",
    "led_pixel_mapper":    "V-mapper",
    "led_scan_mode":       "",
    "led_row_addr_type":   "",
    "led_multiplexing":    "",
    "led_rgb_sequence":    "",
    "led_pwm_lsb_nanoseconds": "",
    "led_show_refresh":    False,
    "led_inverse":         False,
    "led_no_hardware_pulse": False,
    # --- Action defaults (auto-saved on each play/solid/text action) ---
    "splash_enabled":      True,
    "solid_color":         "#00ff00",
    "center":              True,
    "wait":                "4",
    "text":                "Hello from the Pi!",
    "speed":               "15",
    "direction":           "right-left",
}

def load_settings() -> dict:
    """Return saved settings merged over defaults."""
    s = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        try:
            s.update(json.loads(SETTINGS_FILE.read_text()))
        except Exception as e:
            log.warning("Could not read settings.json: %s", e)
    return s

def save_settings(data: dict):
    """Persist a subset of form fields to settings.json."""
    current = load_settings()
    for key in DEFAULT_SETTINGS:
        val = data.get(key)
        if val is not None and val != "":
            # booleans arrive as the string "on" or "1" from checkboxes
            if isinstance(DEFAULT_SETTINGS[key], bool):
                current[key] = (val in ("on", "1", True))
            else:
                current[key] = val
    SETTINGS_FILE.write_text(json.dumps(current, indent=2))
    log.info("Settings saved: %s", {k: v for k, v in current.items() if v})


def _load_playlist_state() -> dict:
    """Load saved image selections from disk."""
    if PLAYLIST_STATE_FILE.exists():
        try:
            return json.loads(PLAYLIST_STATE_FILE.read_text())
        except Exception:
            pass
    return {"selected": {}, "center": True}


def _save_playlist_state(data):
    """Save current image selections to disk for persistence."""
    all_files = sorted(f.name for f in UPLOAD_FOLDER.iterdir() if f.is_file() and not f.name.startswith("_"))
    selected = {}
    for i, fname in enumerate(all_files):
        mode = data.get(f"img_mode_{i}", "delay")
        val = data.get(f"img_val_{i}", "4")
        is_checked = fname in data.getlist("images")
        if is_checked:
            selected[fname] = {"mode": mode, "val": val}
    state = {
        "selected": selected,
        "center": bool(data.get("center")),
    }
    PLAYLIST_STATE_FILE.write_text(json.dumps(state, indent=2))


def _persist_action(data):
    """
    Auto-save action-specific form fields to settings.json.
    Called at the start of play_images / play_text / solid so that
    the user's last-used values survive a reboot.
    """
    # request.form is an ImmutableMultiDict – make a mutable copy
    d = dict(data)
    if "color" in d:
        d["solid_color"] = d["color"]
    save_settings(d)

# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------
current_process = None
preview_lock = threading.Lock()
last_preview = None          # holds a small JPEG of the last frame (for live preview)

# ---------------------------------------------------------------------------
# Display state – tracks what is currently on the matrix for live preview
# ---------------------------------------------------------------------------
display_state = {
    "mode": "idle",       # idle | solid | image | text
    "color": (0, 0, 0),   # for solid mode
    "images": [],         # list of file paths for image mode
    "frames": [],         # [[path, seconds_on_panel], ...] in display order
    "wait": 4.0,          # seconds between images (fallback when no frames)
    "center": True,
    "text": "",
    "speed": 15,
    "direction": "right-left",
    "start_time": None,   # time.time() when display started
}

# led-image-viewer takes ~1s to initialise before the first frame is visible
PREVIEW_STARTUP_OFFSET = 1.0


def allowed_file(filename: str) -> bool:
    return Path(filename).suffix.lower() in ALLOWED_EXTENSIONS


def kill_current():
    global current_process
    if current_process and current_process.poll() is None:
        log.info("Killing process PID %s", current_process.pid)
        current_process.send_signal(signal.SIGTERM)
        try:
            current_process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            current_process.kill()
    current_process = None
    # safety net – skip sudo if we are already root
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    for pattern in ("led-image-viewer", "text-scroller"):
        subprocess.run(prefix + ["pkill", "-f", pattern],
                       check=False, capture_output=True)


def build_matrix_flags(data=None) -> list:
    """
    Build --led-* CLI flags.

    Priority: form fields (if provided) > saved settings.json > defaults.
    Passing data=None uses only the persisted settings.
    """
    s = load_settings()
    if data is not None:
        # overlay any values that came in with this specific request
        for k in s:
            v = data.get(k)
            if v not in (None, ""):
                s[k] = v

    flags = []
    mapping = {
        "led_rows": "--led-rows",
        "led_cols": "--led-cols",
        "led_chain": "--led-chain",
        "led_parallel": "--led-parallel",
        "led_brightness": "--led-brightness",
        "led_pwm_bits": "--led-pwm-bits",
        "led_gpio_mapping": "--led-gpio-mapping",
        "led_slowdown_gpio": "--led-slowdown-gpio",
        "led_pixel_mapper": "--led-pixel-mapper",
        "led_scan_mode": "--led-scan-mode",
        "led_row_addr_type": "--led-row-addr-type",
        "led_multiplexing": "--led-multiplexing",
        "led_rgb_sequence": "--led-rgb-sequence",
        "led_pwm_lsb_nanoseconds": "--led-pwm-lsb-nanoseconds",
    }
    for key, flag in mapping.items():
        val = s.get(key)
        if val not in (None, ""):
            flags.append(f"{flag}={val}")

    if s.get("led_show_refresh"):
        flags.append("--led-show-refresh")
    if s.get("led_inverse"):
        flags.append("--led-inverse")
    if s.get("led_no_hardware_pulse"):
        flags.append("--led-no-hardware-pulse")
    return flags


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------

def _autostart_enabled() -> bool:
    """Check if the systemd service is enabled (starts at boot)."""
    try:
        r = subprocess.run(
            ["systemctl", "is-enabled", "led-matrix-web"],
            capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "enabled"
    except Exception:
        return False


@app.route("/")
def index():
    files = sorted(f.name for f in UPLOAD_FOLDER.iterdir() if f.is_file() and not f.name.startswith("_"))
    # Determine which files are animated (for UI: hide Loops option on static images)
    animated_set = set()
    for fname in files:
        if _is_animated(str(UPLOAD_FOLDER / fname)):
            animated_set.add(fname)
    streams = sorted(p.name for p in PLAYLIST_FOLDER.glob("*.stream"))
    playlists = sorted(p.stem for p in PLAYLIST_FOLDER.glob("*.txt"))
    settings = load_settings()
    autostart = _autostart_enabled()
    playlist_state = _load_playlist_state()
    # Default display order = the order images are currently selected (file-list order).
    selected_in_list = [f for f in files if f in playlist_state.get("selected", {})]
    order_map = {f: i + 1 for i, f in enumerate(selected_in_list)}
    # Preview box aspect ratio = EFFECTIVE panel size (pixel-mapper aware)
    _pw, _ph = _effective_panel_dims(
        settings.get("led_rows"), settings.get("led_cols"),
        settings.get("led_chain"), settings.get("led_parallel"),
        settings.get("led_pixel_mapper"))
    preview_aspect = f"{_pw} / {_ph}"
    _m = settings.get("led_pixel_mapper") or "none"
    preview_label = (f"Panel {settings.get('led_cols')}x{settings.get('led_rows')} "
                     f"x{settings.get('led_chain')} chain, mapper '{_m}' "
                     f"-> effective {_pw}x{_ph} ({_pw/_ph:.2f}:1)")
    return render_template("index.html", files=files, playlists=playlists,
                           streams=streams, settings=settings,
                           preview_aspect=preview_aspect,
                           preview_label=preview_label,
                           autostart_enabled=autostart,
                           playlist_state=playlist_state,
                           animated_set=animated_set,
                           order_map=order_map,
                           auth_required=bool(WEB_PASSWORD),
                           power_allowed=bool(WEB_PASSWORD and session.get("authed")),
                           logged_in=bool(session.get("authed")))


@app.route("/upload", methods=["POST"])
def upload():
    if "file" not in request.files:
        flash("No file part", "error")
        return redirect(url_for("index"))
    f = request.files["file"]
    if f.filename == "":
        flash("No selected file", "error")
        return redirect(url_for("index"))
    if f and allowed_file(f.filename):
        name = Path(f.filename).name
        dest = UPLOAD_FOLDER / name
        if dest.exists():
            flash(f"'{name}' already exists - delete or rename it first, then upload.", "error")
        else:
            f.save(dest)
            flash(f"Uploaded {name}", "success")
    else:
        flash("Unsupported file type", "error")
    return redirect(url_for("index"))


@app.route("/delete/<filename>", methods=["POST"])
def delete(filename):
    path = UPLOAD_FOLDER / Path(filename).name
    if path.exists():
        path.unlink()
        flash(f"Deleted {filename}", "success")
    return redirect(url_for("index"))


def _ordered_selected(data) -> list:
    """
    Return the selected image filenames in the user's chosen display order.

    Each selected row carries an ``order_<idx>`` value (1-based position). We
    sort by those values; any image without one falls back to its file-list
    position, so a plain selection (no explicit order) still plays in list order.
    """
    images = data.getlist("images")
    if not images:
        return []
    all_files = sorted(f.name for f in UPLOAD_FOLDER.iterdir() if f.is_file() and not f.name.startswith("_"))
    def key(img):
        try:
            idx = all_files.index(img)
        except ValueError:
            idx = 0
        raw = data.get(f"order_{idx}", "")
        try:
            return (0, int(float(raw)), img)   # explicit order wins
        except (ValueError, TypeError):
            return (1, idx, img)               # fallback: file-list position
    return sorted(images, key=key)


@app.route("/play_images", methods=["POST"])
def play_images():
    """Play one or more images (playlist)."""
    global current_process
    data = request.form
    _persist_action(data)
    _save_playlist_state(data)
    selected = request.form.getlist("images")
    if not selected:
        flash("No images selected", "error")
        return redirect(url_for("index"))
    images = _ordered_selected(data)   # apply the user's display order

    # -- validate binary exists ------------------------------------------
    if not LED_IMAGE_VIEWER.exists():
        msg = (f"led-image-viewer not found (searched PATH, ~/rpi-rgb-led-matrix, /home/*, /usr/local, /opt). "
               f"Build rpi-rgb-led-matrix or set MATRIX_UTILS_DIR.")
        log.error(msg)
        flash(msg, "error")
        return redirect(url_for("index"))

    # -- validate every uploaded file actually exists ---------------------
    missing = [i for i in images if not (UPLOAD_FOLDER / i).exists()]
    if missing:
        flash(f"File(s) not found on disk: {', '.join(missing)}", "error")
        return redirect(url_for("index"))

    # -- build command with per-image positional flags ----------------------
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    cmd = prefix + [str(LED_IMAGE_VIEWER)]
    cmd += build_matrix_flags(data)

    if data.get("center"):
        cmd.append("-C")

    # -f keeps the process alive (cycle forever through provided images)
    cmd.append("-f")

    # Per-image flags: -w<sec> for delay, -l<n> for animation loops
    # Indices in form fields refer to position in the FULL file list,
    # so we must look up each selected image's original index.
    all_files = sorted(f.name for f in UPLOAD_FOLDER.iterdir() if f.is_file() and not f.name.startswith("_"))
    frames = []   # [[path, seconds], ...] for the live preview
    for img in images:
        try:
            idx = all_files.index(img)
        except ValueError:
            idx = 0
        mode = data.get(f"img_mode_{idx}", "delay")
        val = data.get(f"img_val_{idx}", "4")
        img_path = str(UPLOAD_FOLDER / img)
        if mode == "loops":
            cmd.append(f"-l{val}")
        else:
            # -t works for animations (stop after N seconds)
            # -w works for static images (wait before next image)
            if _is_animated(img_path):
                cmd.append(f"-t{val}")
            else:
                cmd.append(f"-w{val}")
        cmd.append(img_path)
        frames.append([img_path, _image_display_duration(img_path, mode, val)])

    log.info("Command: %s", " ".join(cmd))

    kill_current()
    try:
        current_process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # give it a moment to die on startup errors (bad binary, missing libs)
        time.sleep(0.5)
        if current_process.poll() is not None:
            err = (current_process.stderr.read().decode(errors="replace")
                   if current_process.stderr else "")
            log.error("led-image-viewer exited immediately (rc=%s): %s",
                      current_process.returncode, err.strip())
            flash(f"Process died on start: {err.strip()[:300]}", "error")
            current_process = None
        else:
            display_state.update({
                "mode": "image",
                "images": [str(UPLOAD_FOLDER / i) for i in images],
                "frames": frames,
                "wait": float(data.get("wait", 4) or 4),
                "center": bool(data.get("center")),
                "start_time": time.time(),
            })
            flash(f"Playing {len(images)} image(s)", "success")
    except Exception as e:
        log.exception("Failed to start led-image-viewer")
        flash(f"Failed: {e}", "error")
    return redirect(url_for("index"))


@app.route("/play_text", methods=["POST"])
def play_text():
    """Scrolling text using text-scroller."""
    global current_process
    data = request.form
    _persist_action(data)
    text = data.get("text", "Hello").strip()
    if not text:
        flash("No text entered", "error")
        return redirect(url_for("index"))

    if not LED_TEXT.exists():
        msg = (f"text-scroller not found at {LED_TEXT}. "
               f"Rebuild rpi-rgb-led-matrix with utils enabled.")
        log.error(msg)
        flash(msg, "error")
        return redirect(url_for("index"))

    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    cmd = prefix + [str(LED_TEXT)]
    cmd += build_matrix_flags(data)
    font_path = MATRIX_UTILS.parent / "fonts" / "9x18.bdf"
    if font_path.exists():
        cmd += ["-f", str(font_path)]
    cmd += ["-C", "255,255,255"]          # white

    # Speed & direction → -s flag
    #   positive = right→left, negative = left→right, 0 = static
    try:
        speed = int(data.get("speed", "15"))
    except (ValueError, TypeError):
        speed = 15
    direction = data.get("direction", "right-left")
    if direction == "left-right":
        speed = -speed
    elif direction == "static":
        speed = 0
    cmd += ["-s", str(speed)]

    cmd.append(text)

    log.info("Command: %s", " ".join(cmd))

    kill_current()
    try:
        current_process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.5)
        if current_process.poll() is not None:
            err = (current_process.stderr.read().decode(errors="replace")
                   if current_process.stderr else "")
            flash(f"text-scroller died on start: {err.strip()[:300]}", "error")
            current_process = None
        else:
            display_state.update({
                "mode": "text",
                "text": text,
                "speed": abs(speed),
                "direction": direction,
                "start_time": time.time(),
            })
            flash(f"Scrolling: {text}", "success")
    except Exception as e:
        log.exception("Failed to start text-scroller")
        flash(f"Failed: {e}", "error")
    return redirect(url_for("index"))


@app.route("/solid", methods=["POST"])
def solid():
    """Fill the whole matrix with a solid color."""
    global current_process
    data = request.form
    _persist_action(data)
    color = data.get("color", "#00ff00").lstrip("#")
    try:
        r = int(color[0:2], 16)
        g = int(color[2:4], 16)
        b = int(color[4:6], 16)
    except Exception:
        flash("Invalid color", "error")
        return redirect(url_for("index"))

    if not LED_IMAGE_VIEWER.exists():
        msg = (f"led-image-viewer not found at {LED_IMAGE_VIEWER}. "
               f"Build rpi-rgb-led-matrix or set MATRIX_UTILS_DIR.")
        log.error(msg)
        flash(msg, "error")
        return redirect(url_for("index"))

    # Generate a tiny 1x1 PNG of that color and display it stretched
    from PIL import Image
    img = Image.new("RGB", (1, 1), (r, g, b))
    tmp = UPLOAD_FOLDER / "_solid.png"
    img.save(tmp)

    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    cmd = prefix + [str(LED_IMAGE_VIEWER)]
    cmd += build_matrix_flags(data)
    cmd.append("-f")  # keep displaying forever (single image loop)
    cmd.append(str(tmp))

    log.info("Command: %s", " ".join(cmd))

    kill_current()
    try:
        current_process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.5)
        if current_process.poll() is not None:
            err = (current_process.stderr.read().decode(errors="replace")
                   if current_process.stderr else "")
            flash(f"Process died on start: {err.strip()[:300]}", "error")
            current_process = None
        else:
            display_state.update({
                "mode": "solid",
                "color": (r, g, b),
                "start_time": time.time(),
            })
            flash(f"Solid color #{color}", "success")
    except Exception as e:
        log.exception("Failed to start solid color")
        flash(f"Failed: {e}", "error")
    return redirect(url_for("index"))


@app.route("/stop", methods=["POST"])
def stop():
    kill_current()
    display_state.update({"mode": "idle", "start_time": None, "frames": []})
    flash("Stopped", "success")
    return redirect(url_for("index"))


@app.route("/save_settings", methods=["POST"])
def save_settings_route():
    """Persist matrix settings so they survive page reloads."""
    data = request.form
    save_settings(data)
    flash("Settings saved", "success")
    return redirect(url_for("index"))


@app.route("/status")
def status():
    running = current_process is not None and current_process.poll() is None
    viewer_ok = LED_IMAGE_VIEWER.exists()
    text_ok   = LED_TEXT.exists()

    # Check if we can actually run the viewer (sudo works without password)
    sudo_ok = True
    if viewer_ok and os.geteuid() != 0:
        test = subprocess.run(
            ["sudo", "-n", str(LED_IMAGE_VIEWER), "--help"],
            capture_output=True, timeout=5)
        # If sudo itself failed, stderr will say "password is required"
        # or "a terminal is required". Any other output means sudo worked.
        err = test.stderr.decode(errors="replace").lower()
        sudo_ok = ("password is required" not in err
                   and "a terminal is required" not in err
                   and "no askpass program" not in err)

    import shutil as _shutil
    try:
        usage = _shutil.disk_usage(str(BASE_DIR))
        disk = {
            "total_mb": usage.total // (1024 * 1024),
            "free_mb": usage.free // (1024 * 1024),
            "percent": round((usage.used / usage.total) * 100, 1),
        }
    except Exception:
        disk = {"total_mb": 0, "free_mb": 0, "percent": 0}

    return jsonify({
        "running":   running,
        "viewer":    str(LED_IMAGE_VIEWER),
        "viewer_ok": viewer_ok,
        "text_ok":   text_ok,
        "sudo_ok":   sudo_ok,
        "disk":      disk,
    })


@app.route("/save_playlist", methods=["POST"])
def save_playlist():
    name = request.form.get("playlist_name", "").strip()
    images = request.form.getlist("images")
    if not name or not images:
        flash("Name and at least one image required", "error")
        return redirect(url_for("index"))
    path = PLAYLIST_FOLDER / f"{name}.txt"
    path.write_text("\n".join(images))
    flash(f"Playlist '{name}' saved", "success")
    return redirect(url_for("index"))


@app.route("/play_stream", methods=["POST"])
def play_stream():
    """Play a pre-rendered stream file on the matrix."""
    global current_process
    data = request.form
    _persist_action(data)
    streams = data.getlist("streams")
    if not streams:
        flash("No stream selected", "error")
        return redirect(url_for("index"))

    if not LED_IMAGE_VIEWER.exists():
        flash("led-image-viewer not found", "error")
        return redirect(url_for("index"))

    # Build command for first selected stream (or cycle through multiple)
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    cmd = prefix + [str(LED_IMAGE_VIEWER)]
    cmd += build_matrix_flags(data)

    if data.get("center"):
        cmd.append("-C")
    cmd.append("-f")  # cycle forever through provided streams

    frames = []   # [[path, seconds], ...] for the live preview
    for stream_name in streams:
        # Loop count control per stream
        s_idx = streams.index(stream_name)
        loops = data.get(f"stream_loops_{s_idx}", "0")
        if loops and loops != "0":
            cmd.append(f"-l{loops}")
        cmd.append(str(PLAYLIST_FOLDER / stream_name))
        frames.extend(_stream_frames(PLAYLIST_FOLDER / stream_name))

    log.info("Command: %s", " ".join(cmd))
    kill_current()
    try:
        current_process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.5)
        if current_process.poll() is not None:
            err = (current_process.stderr.read().decode(errors="replace")
                   if current_process.stderr else "")
            flash(f"Stream playback failed: {err.strip()[:300]}", "error")
            current_process = None
        else:
            display_state.update({
                "mode": "image",
                "images": [str(PLAYLIST_FOLDER / s) for s in streams],
                "frames": frames,
                "wait": 1.0,
                "center": bool(data.get("center")),
                "start_time": time.time(),
            })
            flash(f"Playing {len(streams)} stream(s)", "success")
    except Exception as e:
        log.exception("Failed to start stream playback")
        flash(f"Failed: {e}", "error")
    return redirect(url_for("index"))


@app.route("/delete_stream", methods=["POST"])
def delete_stream():
    """Delete selected stream files."""
    streams = request.form.getlist("streams")
    if not streams:
        flash("No streams selected", "error")
        return redirect(url_for("index"))
    deleted = []
    for s in streams:
        safe_name = Path(s).name
        path = PLAYLIST_FOLDER / safe_name
        if path.exists() and path.suffix == ".stream":
            path.unlink()
            manifest = _stream_manifest_path(path)
            if manifest.exists():
                manifest.unlink()
            deleted.append(safe_name)
    if deleted:
        flash(f"Deleted {len(deleted)} stream(s)", "success")
    else:
        flash("No valid streams to delete", "error")
    return redirect(url_for("index"))


def _is_animated(image_path: str) -> bool:
    """Check if an image file is animated (GIF with multiple frames)."""
    try:
        from PIL import Image as PILImage
        with PILImage.open(image_path) as im:
            return getattr(im, "n_frames", 1) > 1
    except Exception:
        return False


def _loop_seconds(image_path: str) -> float:
    """Total seconds for one full loop of an animated image (0.0 if static)."""
    try:
        from PIL import Image as PILImage
        with PILImage.open(image_path) as im:
            n = getattr(im, "n_frames", 1)
            if n <= 1:
                return 0.0
            total_ms = 0
            for f in range(n):
                im.seek(f)
                total_ms += im.info.get("duration", 100)
        return total_ms / 1000.0
    except Exception:
        return 0.0


def _image_display_duration(image_path: str, mode: str, val_str: str) -> float:
    """
    How long one occurrence of this image stays on the panel given the
    per-image mode/val that was used to build the viewer command.
    - static + delay  : -w<sec>  -> sec (min 0.1s, matching the panel's -w wait)
    - static + loops  : each call shows ~1 second, n calls -> n seconds
    - animated + delay: -t<sec>  -> sec
    - animated + loops: -l<n>    -> n * one-loop duration
    """
    try:
        val = float(val_str)
    except (ValueError, TypeError):
        val = 4.0
    loop_s = _loop_seconds(image_path)
    if loop_s > 0:                      # animated file
        if mode == "loops":
            try:
                n = max(1, int(float(val_str)))
            except (ValueError, TypeError):
                n = 1
            return n * loop_s
        return val if val > 0 else loop_s
    # static image – each viewer call displays for ~1 second
    if mode == "loops":
        try:
            n = max(1, int(float(val_str)))
        except (ValueError, TypeError):
            n = 1
        return float(n)
    return val if val > 0 else 0.1


def _stream_manifest_path(stream_path) -> Path:
    """Sidecar timing manifest for a .stream file: <name>.stream.json."""
    return Path(str(stream_path) + ".json")


def _stream_frames(stream_path) -> list:
    """
    Return [[source_image_path, seconds_on_panel], ...] for a stream's live
    preview.

    Real .stream files are BINARY (a header followed by raw pixel frames and
    per-frame hold times), so their timing cannot be recovered by parsing them
    as text. Instead we read the sidecar manifest that create_stream() writes
    next to the stream. If no manifest exists (e.g. a stream created before
    manifests, or an external one) we return an empty list and the preview
    falls back to black -- playback of the binary stream itself still works.
    """
    frames = []
    try:
        data = json.loads(_stream_manifest_path(stream_path).read_text())
        for entry in data.get("frames", []):
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            frames.append([str(entry[0]), float(entry[1])])
    except FileNotFoundError:
        log.info("Preview: no timing manifest for %s -> black preview", stream_path)
    except Exception as e:
        log.warning("Preview: cannot read manifest for %s: %s", stream_path, e)
    return frames


def _current_frame(frames: list, elapsed: float):
    """Return (path, seconds_into_that_slot) for the given elapsed time."""
    total = sum(d for _, d in frames)
    if not frames or total <= 0:
        return None, 0.0
    t = elapsed % total
    for path, dur in frames:
        if t < dur:
            return path, t
        t -= dur
    return frames[-1][0], frames[-1][1]


def _plan_stream_image(img_path: str, mode: str, val_str: str):
    """
    Plan how to encode ONE image's timing when creating a binary stream, and
    what on-panel duration each occurrence will have (for the preview manifest).

    Returns (tokens, occurrences, dur_per_occurrence):
      tokens               : flag(s) to emit immediately before each occurrence
                             (e.g. ["-w4"] for a static delay; [] otherwise)
      occurrences          : how many times to append the image path
      dur_per_occurrence   : seconds on panel per occurrence

    This mirrors exactly what led-image-viewer bakes into the stream:
      * static + delay : -w<sec>              -> <sec>  (default 1.5s if unset)
      * static + loops : N repeats @ default  -> 1.5s each
      * anim   + delay : ceil(sec/loop) repeats of one natural loop
      * anim   + loops : N repeats of one natural loop
    """
    import math
    try:
        val = float(val_str)
    except (ValueError, TypeError):
        val = 4.0

    if _is_animated(img_path):
        loop_s = _loop_seconds(img_path)
        if loop_s <= 0:                      # degenerate animation; one pass
            return [], 1, max(1.0, val)
        if mode == "loops":
            n = max(1, int(val))
            return [], n, loop_s
        # delay: fill with whole natural loops (each occurrence = one loop)
        n = max(1, math.ceil(val / loop_s))
        return [], n, loop_s

    # static image
    if mode == "loops":
        n = max(1, int(val))
        return [], n, 1.5                    # upstream default wait per occurrence
    dur = max(0.1, val)                      # exact delay via -w (honored on create)
    return [f"-w{dur:g}"], 1, dur


@app.route("/create_stream", methods=["POST"])
def create_stream():
    """Create a pre-rendered stream file from selected images for fast playback."""
    data = request.form
    # Debug: log all form fields received
    log.info("create_stream form keys: %s", list(data.keys()))
    for k in data.keys():
        if k.startswith("img_") or k == "images":
            log.info("  %s = %s", k, data.get(k))
    selected = data.getlist("images")
    if not selected:
        flash("No images selected", "error")
        return redirect(url_for("index"))
    images = _ordered_selected(data)   # apply the user's display order

    name = data.get("stream_name", "").strip() or "playlist"
    # Sanitize name
    name = "".join(c for c in name if c.isalnum() or c in "-_").lower() or "playlist"
    out_path = PLAYLIST_FOLDER / f"{name}.stream"
    manifest_path = Path(str(out_path) + ".json")   # timing manifest for the live preview

    if not LED_IMAGE_VIEWER.exists():
        flash("led-image-viewer not found – cannot create stream", "error")
        return redirect(url_for("index"))

    # Build command: led-image-viewer -O<output> [matrix flags] [per-image flags] <images>
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    cmd = prefix + [str(LED_IMAGE_VIEWER), f"-O{out_path}"]
    cmd += build_matrix_flags(data)
    if data.get("center"):
        cmd.append("-C")

    all_files = sorted(f.name for f in UPLOAD_FOLDER.iterdir() if f.is_file() and not f.name.startswith("_"))
    frames = []   # [[source_image_path, seconds_on_panel], ...] for the preview manifest
    for img in images:
        try:
            idx = all_files.index(img)
        except ValueError:
            idx = 0
        mode = data.get(f"img_mode_{idx}", "delay")
        val = data.get(f"img_val_{idx}", "4")
        img_path = str(UPLOAD_FOLDER / img)

        # Encode this image's timing in the binary stream AND record the
        # matching on-panel duration for the live preview. The two must agree:
        #   static + delay -> -w<sec> (honored at create time), shown <sec>
        #   static + loops -> N repeats at the viewer's default wait (1.5s)
        #   anim   + delay -> ceil(sec / loop) repeats, each one natural loop
        #   anim   + loops -> N repeats, each one natural loop
        tokens, occurrences, dur = _plan_stream_image(img_path, mode, val)
        for _ in range(occurrences):
            cmd.extend(tokens)
            cmd.append(img_path)
            frames.append([img_path, dur])

    log.info("Creating stream: %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120)
        if result.returncode == 0 and out_path.exists():
            # Record the exact per-frame on-panel timing so the live preview
            # can be rendered from the source images in sync with playback.
            manifest = {
                "name": name,
                "center": bool(data.get("center")),
                "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "frames": frames,
            }
            manifest_path.write_text(json.dumps(manifest, indent=2))
            size_kb = out_path.stat().st_size // 1024
            flash(f"Stream '{name}.stream' created ({size_kb} KB)", "success")
        else:
            if manifest_path.exists():
                manifest_path.unlink()   # drop stale preview data
            err = result.stderr.decode(errors="replace").strip()[:300]
            flash(f"Stream creation failed: {err}", "error")
    except subprocess.TimeoutExpired:
        if manifest_path.exists():
            manifest_path.unlink()
        flash("Stream creation timed out (120s limit)", "error")
    except Exception as e:
        log.exception("Stream creation failed")
        if manifest_path.exists():
            manifest_path.unlink()
        flash(f"Failed: {e}", "error")
    return redirect(url_for("index"))


@app.route("/load_playlist/<name>")
def load_playlist(name):
    path = PLAYLIST_FOLDER / f"{name}.txt"
    if not path.exists():
        flash("Playlist not found", "error")
        return redirect(url_for("index"))
    images = path.read_text().splitlines()
    # Re-use the play_images logic by faking a form
    # (simplest is to redirect with query params or just call the same code)
    flash(f"Loaded playlist {name} – select the images and press Play", "success")
    return redirect(url_for("index"))


@app.route("/reboot", methods=["POST"])
def reboot():
    """Reboot the Raspberry Pi."""
    if not (WEB_PASSWORD and session.get("authed")):
        flash("Remote power control is disabled. Set LED_WEB_PASSWORD and log in to enable it.", "error")
        return redirect(url_for("index"))

    log.info("Reboot requested via web UI")
    def _do_reboot():
        time.sleep(1)
        if os.geteuid() == 0:
            subprocess.run(["reboot"], check=False)
        else:
            subprocess.run(["sudo", "-n", "reboot"], check=False)
    t = threading.Thread(target=_do_reboot, daemon=True)
    t.start()
    return "Rebooting Pi... You can close this tab."


@app.route("/shutdown", methods=["POST"])
def shutdown():
    """Properly shut down the Raspberry Pi."""
    if not (WEB_PASSWORD and session.get("authed")):
        flash("Remote power control is disabled. Set LED_WEB_PASSWORD and log in to enable it.", "error")
        return redirect(url_for("index"))

    log.info("Shutdown requested via web UI")
    def _do_shutdown():
        time.sleep(1)
        if os.geteuid() == 0:
            subprocess.run(["shutdown", "-h", "now"], check=False)
        else:
            subprocess.run(["sudo", "-n", "shutdown", "-h", "now"], check=False)
    t = threading.Thread(target=_do_shutdown, daemon=True)
    t.start()
    return "Shutting down Pi... You can close this tab."


@app.route("/toggle_autostart", methods=["POST"])
def toggle_autostart():
    """Enable or disable the service at boot."""
    enabled = request.form.get("autostart") == "on"
    action = "enable" if enabled else "disable"
    log.info("Autostart %s", action)
    try:
        prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
        subprocess.run(prefix + ["systemctl", action, "led-matrix-web"],
                       capture_output=True, timeout=10, check=True)
        msg = f"Server will {'start' if enabled else 'NOT start'} at boot"
        flash(msg, "success")
    except Exception as e:
        log.error("Failed to %s service: %s", action, e)
        flash(f"Failed: {e}", "error")
    return redirect(url_for("index"))


@app.route("/rename_file", methods=["POST"])
def rename_file():
    """Rename an uploaded image or stream file."""
    old_name = request.form.get("old_name", "").strip()
    new_name = request.form.get("new_name", "").strip()
    folder_type = request.form.get("folder", "uploads")  # uploads or playlists

    if not old_name or not new_name:
        flash("Both old and new name required", "error")
        return redirect(url_for("index"))

    # Sanitize - prevent path traversal
    safe_old = Path(old_name).name
    safe_new = Path(new_name).name
    if ".." in safe_old or ".." in safe_new or safe_new.startswith("."):
        flash("Invalid filename", "error")
        return redirect(url_for("index"))

    base_folder = UPLOAD_FOLDER if folder_type == "uploads" else PLAYLIST_FOLDER
    old_path = base_folder / safe_old
    new_path = base_folder / safe_new

    if not old_path.exists():
        flash(f"'{safe_old}' not found", "error")
        return redirect(url_for("index"))
    if new_path.exists():
        flash(f"'{safe_new}' already exists", "error")
        return redirect(url_for("index"))

    old_path.rename(new_path)
    # keep the stream timing manifest in sync with a renamed .stream file
    if folder_type == "playlists" and safe_old.endswith(".stream"):
        old_manifest = _stream_manifest_path(old_path)
        new_manifest = _stream_manifest_path(new_path)
        if old_manifest.exists() and not new_manifest.exists():
            old_manifest.rename(new_manifest)
    log.info("Renamed %s/%s -> %s", folder_type, safe_old, safe_new)
    flash(f"Renamed to '{safe_new}'", "success")
    return redirect(url_for("index"))


# ------------------------------------------------------------------
# Live preview – very lightweight
# We keep a small JPEG that the UI can poll.
# (A full framebuffer grab would need extra code; this is a placeholder
#  that shows the last solid color / a status image.)
# ------------------------------------------------------------------

def _effective_panel_dims(rows, cols, chain, parallel, mapper):
    """
    Return the EFFECTIVE display size in panel pixels (width, height) after
    applying the configured pixel mapper.

    The physical matrix is ``cols*chain`` wide by ``rows*parallel`` tall.
    Mappers change which axis the chain extends: e.g. V-mapper stacks the
    chain vertically instead of horizontally, so it becomes ``cols*parallel``
    wide by ``rows*chain`` tall. Rotate:90/270 swaps the final axes. A
    Remap:W,H mapper states its canvas explicitly and is used as-is. Unknown
    mappers fall back to the physical size (safe default).
    """
    import re

    def _i(v, d):
        try:
            return max(1, int(v))
        except (ValueError, TypeError):
            return d

    rows = _i(rows, 64)
    cols = _i(cols, 64)
    chain = _i(chain, 1)
    parallel = _i(parallel, 1)

    m = (mapper or "").strip()

    # "Remap:W,H|..." states the final canvas explicitly -> authoritative.
    rm = re.match(r"^\s*Remap\s*:\s*(\d+)\s*,\s*(\d+)", m, re.I)
    if rm:
        return int(rm.group(1)), int(rm.group(2))

    tokens = [t.strip() for t in m.split(";") if t.strip()]
    names = [t.split(":", 1)[0].strip().replace("_", "-").lower() for t in tokens]

    # V-mapper stacks the chain vertically (chain -> height); default is horizontal.
    vertical = any(n.replace("-", "").startswith("vmapper") for n in names)
    if vertical:
        W, H = cols * parallel, rows * chain
    else:
        W, H = cols * chain, rows * parallel

    # Rotate:90 / 270 swaps the two axes.
    for t in tokens:
        mm = re.match(r"Rotate\s*:\s*(\d+)", t, re.I)
        if mm and int(mm.group(1)) % 180 == 90:
            W, H = H, W

    return W, H


@app.route("/preview.jpg")
def preview_jpg():
    """
    Render a live preview of what is currently on the LED matrix.
    The preview always uses the exact aspect ratio of the panel defined in
    the saved settings (rows x cols x chain). Black when nothing displays.
    """
    import io
    from PIL import Image, ImageDraw

    # Effective panel size (pixel-mapper aware) – preview matches this aspect ratio
    s = load_settings()
    eff_w, eff_h = _effective_panel_dims(
        s.get("led_rows"), s.get("led_cols"),
        s.get("led_chain"), s.get("led_parallel"),
        s.get("led_pixel_mapper"))

    # Adaptive scale: keep the long side around 512px, exact aspect ratio
    scale = max(3, min(16, round(512 / max(eff_w, eff_h))))
    pw, ph = eff_w * scale, eff_h * scale

    with preview_lock:
        mode = display_state["mode"]
        running = current_process is not None and current_process.poll() is None

        if not running or mode == "idle":
            # Nothing on the panel – pure black
            img = Image.new("RGB", (pw, ph), (0, 0, 0))
        elif mode == "solid":
            r, g, b = display_state["color"]
            img = Image.new("RGB", (pw, ph), (r, g, b))
        elif mode == "image":
            img = _render_image_preview(pw, ph, eff_w, eff_h, scale)
        elif mode == "text":
            img = _render_text_preview(pw, ph, eff_w, eff_h)
        else:
            img = Image.new("RGB", (pw, ph), (0, 0, 0))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    buf.seek(0)
    return app.response_class(buf.read(), mimetype="image/jpeg",
                              headers={"Cache-Control": "no-store"})


def _render_image_preview(pw, ph, total_cols, rows, scale):
    """
    Render the image currently on the panel (playlist or stream).
    Uses per-image display durations so transitions stay in sync with the
    real viewer; animated GIFs show the actual frame for this moment.
    """
    from PIL import Image as PILImage

    center = display_state["center"]
    start = display_state["start_time"] or time.time()
    elapsed = max(0.0, time.time() - start - PREVIEW_STARTUP_OFFSET)

    frames = display_state.get("frames") or []
    if not frames:
        # Fallback: legacy timing with a single global wait value
        images = display_state["images"] or []
        try:
            wait = max(0.1, float(display_state.get("wait", 4) or 4))
        except (ValueError, TypeError):
            wait = 4.0
        frames = [[i, wait] for i in images]

    path, t_in_slot = _current_frame(frames, elapsed)
    if not path:
        return PILImage.new("RGB", (pw, ph), (0, 0, 0))

    try:
        src = PILImage.open(path)
    except Exception as e:
        log.warning("Preview: cannot open %s: %s", path, e)
        return PILImage.new("RGB", (pw, ph), (0, 0, 0))

    # Animated image – seek to the actual animation frame for this moment
    try:
        n = getattr(src, "n_frames", 1)
        if n > 1:
            durs_ms = []
            total_ms = 0.0
            for f in range(n):
                src.seek(f)
                d = src.info.get("duration", 100)
                durs_ms.append(d)
                total_ms += d
            if total_ms > 0:
                tms = (t_in_slot * 1000.0) % total_ms
                acc = 0.0
                for f, d in enumerate(durs_ms):
                    if tms < acc + d or f == n - 1:
                        src.seek(f)
                        break
                    acc += d
    except Exception:
        pass

    src = src.convert("RGB")
    if center:
        # Fit within matrix bounds, centered on black
        src.thumbnail((total_cols * scale, rows * scale), PILImage.LANCZOS)
        canvas = PILImage.new("RGB", (pw, ph), (0, 0, 0))
        canvas.paste(src, ((pw - src.width) // 2, (ph - src.height) // 2))
        return canvas
    # Stretch to fill
    return src.resize((pw, ph), PILImage.LANCZOS)


def _render_text_preview(pw, ph, total_cols, rows):
    """Render scrolling text with animated position based on elapsed time."""
    from PIL import Image as PILImage, ImageDraw, ImageFont

    text = display_state["text"] or ""
    speed = display_state["speed"] or 15
    direction = display_state["direction"]
    start = display_state["start_time"] or time.time()

    img = PILImage.new("RGB", (pw, ph), (0, 0, 0))
    d = ImageDraw.Draw(img)

    if not text:
        return img

    # Try to load a font that matches the matrix size
    font = None
    font_path = MATRIX_UTILS.parent / "fonts" / "9x18.bdf"
    # BDF fonts can't be loaded by PIL directly – use a bitmap-style approach
    # Scale: each "matrix pixel" is SCALE px in preview
    scale = 4
    try:
        font = ImageFont.load_default(size=rows * scale // 2)
    except Exception:
        font = ImageFont.load_default()

    # Calculate text width and position
    bbox = d.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    text_y = (ph - text_h) // 2

    # Animate x position based on elapsed time and speed
    # speed = chars/sec, so pixels/sec ≈ speed * (text_w / len(text))
    if text:
        px_per_sec = speed * (text_w / max(len(text), 1))
    else:
        px_per_sec = 0

    elapsed = time.time() - start
    offset = int(elapsed * px_per_sec)

    if direction == "right-left":
        # Text starts off-screen right, scrolls left
        x = pw - (offset % (pw + text_w))
    elif direction == "left-right":
        # Text starts off-screen left, scrolls right
        x = -text_w + (offset % (pw + text_w))
    else:  # static
        x = (pw - text_w) // 2

    d.text((x, text_y), text, fill=(255, 255, 255), font=font)
    return img


def _play_splash():
    """Play the splash screen GIF once on startup if enabled."""
    s = load_settings()
    if not s.get("splash_enabled", True):
        log.info("Splash screen disabled")
        return
    splash = UPLOAD_FOLDER / "_splashscreen.gif"
    if not splash.exists():
        log.info("No _splashscreen.gif found - skipping splash")
        return
    if not LED_IMAGE_VIEWER.exists():
        log.warning("led-image-viewer not found - cannot play splash")
        return

    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    cmd = prefix + [str(LED_IMAGE_VIEWER)]
    cmd += build_matrix_flags()
    cmd.append("-C")   # center on matrix
    cmd.append("-l1")  # play exactly 1 loop
    cmd.append(str(splash))

    log.info("Playing splash screen: %s", " ".join(cmd))

    # Show the splash in the live preview while it plays
    splash_dur = _loop_seconds(str(splash)) or 3.0
    mark = time.time()
    with preview_lock:
        display_state.update({
            "mode": "image",
            "images": [str(splash)],
            "frames": [[str(splash), splash_dur]],
            "center": True,
            "start_time": mark,
        })
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # Wait for it to finish (1 loop should be a few seconds)
        proc.wait(timeout=30)
        log.info("Splash screen complete")
    except Exception as e:
        log.warning("Splash screen failed: %s", e)
    finally:
        # Clear the splash from the preview unless something else started
        with preview_lock:
            if display_state.get("start_time") == mark \
                    and display_state["images"] == [str(splash)]:
                display_state.update({"mode": "idle", "start_time": None, "frames": []})


# ============================================================================
# Scheduling
# ----------------------------------------------------------------------------
# Time-of-day schedules with:
#   * per-day-of-week assignment
#   * seasonal / holiday overrides (a date range -> alternate schedule)
#   * copy / delete
#   * actions: solid color, stream, or images
# State lives in schedules.json. A daemon thread checks the clock and triggers
# due entries. Actions reuse the same led-image-viewer pipeline as the manual
# Play buttons, so the live preview keeps working.
# ============================================================================

SCHEDULES_FILE = BASE_DIR / "schedules.json"
SCHEDULER_INTERVAL = 20                 # seconds between scheduler ticks
_scheduler_fired = set()                # "YYYY-MM-DD|schedule|idx" already run today
_sched_lock = threading.RLock()         # guards schedules.json reads/writes

WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
ACTION_TYPES = ("solid", "stream", "images")


def _default_schedules():
    return {"enabled": False, "schedules": {},
            "weekly": {k: "" for k in WEEKDAY_KEYS}, "overrides": []}


def load_schedules() -> dict:
    data = _default_schedules()
    if SCHEDULES_FILE.exists():
        try:
            with _sched_lock:
                raw = json.loads(SCHEDULES_FILE.read_text())
            if isinstance(raw, dict):
                for k in data:
                    if k in raw:
                        data[k] = raw[k]
        except Exception as e:
            log.warning("Could not read schedules.json: %s", e)
    data["enabled"] = bool(data.get("enabled", False))
    if not isinstance(data.get("schedules"), dict):
        data["schedules"] = {}
    if not isinstance(data.get("weekly"), dict):
        data["weekly"] = {k: "" for k in WEEKDAY_KEYS}
    for k in WEEKDAY_KEYS:
        data["weekly"].setdefault(k, "")
    if not isinstance(data.get("overrides"), list):
        data["overrides"] = []
    return data


def save_schedules(data: dict):
    with _sched_lock:
        SCHEDULES_FILE.write_text(json.dumps(data, indent=2))


def _clean_name(s) -> str:
    s = " ".join(str(s or "").split())
    return s[:64]


def _norm_time(t):
    """Normalize a time string to 24h 'HH:MM'; return None if invalid."""
    t = str(t or "").strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.datetime.strptime(t, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return None


def _valid_hex(h) -> bool:
    h = str(h or "").lstrip("#")
    if len(h) != 6:
        return False
    try:
        int(h, 16)
        return True
    except ValueError:
        return False


def _parse_date(s):
    try:
        return datetime.date.fromisoformat(str(s).strip())
    except Exception:
        return None


def _weekday_key(d) -> str:
    return WEEKDAY_KEYS[d.weekday()]


def _active_schedule_name(data: dict, now):
    """Which schedule applies right now: seasonal override wins, else weekly."""
    for ov in data.get("overrides", []):
        start, end = _parse_date(ov.get("start")), _parse_date(ov.get("end"))
        name = ov.get("schedule")
        if start and end and name and start <= now.date() <= end:
            if name in data.get("schedules", {}):
                return name
    wk = data.get("weekly", {}).get(_weekday_key(now), "")
    if wk and wk in data.get("schedules", {}):
        return wk
    return None


def _start_viewer(cmd, mode, extra_state):
    """Kill the current process and start a new led-image-viewer run.
    Returns (ok, message). Mirrors the manual Play routes."""
    global current_process
    if not LED_IMAGE_VIEWER.exists():
        return False, "led-image-viewer not found"
    log.info("Scheduler running: %s", " ".join(cmd))
    kill_current()
    try:
        current_process = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE)
        time.sleep(0.5)
        if current_process.poll() is not None:
            err = (current_process.stderr.read().decode(errors="replace").strip()
                   if current_process.stderr else "")
            current_process = None
            return False, f"process exited immediately: {err[:200]}"
        state = {"mode": mode, "start_time": time.time()}
        state.update(extra_state)
        display_state.update(state)
        return True, "started"
    except Exception as e:
        log.exception("Scheduler failed to start viewer")
        return False, str(e)


def _run_scheduled_action(entry: dict):
    """Execute one schedule entry. Returns (ok, message)."""
    etype = str(entry.get("type", "")).strip()
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]

    if etype == "solid":
        color = str(entry.get("color", "#00ff00")).lstrip("#")
        if not _valid_hex(color):
            return False, f"invalid color #{color}"
        r, g, b = int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)
        from PIL import Image
        tmp = UPLOAD_FOLDER / "_solid.png"
        Image.new("RGB", (1, 1), (r, g, b)).save(tmp)
        cmd = prefix + [str(LED_IMAGE_VIEWER)] + build_matrix_flags(None) + ["-f", str(tmp)]
        return _start_viewer(cmd, "solid", {"color": (r, g, b), "images": [], "frames": []})

    if etype == "stream":
        streams = entry.get("streams") or []
        if isinstance(streams, str):
            streams = [streams]
        streams = [Path(s).name for s in streams if s]
        if not streams:
            return False, "no stream selected"
        for s in streams:
            if not (PLAYLIST_FOLDER / s).exists():
                return False, f"stream not found: {s}"
        cmd = prefix + [str(LED_IMAGE_VIEWER)] + build_matrix_flags(None)
        if entry.get("center"):
            cmd.append("-C")
        cmd.append("-f")
        frames = []
        for s in streams:
            loops = str(entry.get("loops", "")).strip()
            if loops and loops != "0":
                cmd.append(f"-l{loops}")
            p = str(PLAYLIST_FOLDER / s)
            cmd.append(p)
            frames.extend(_stream_frames(PLAYLIST_FOLDER / s))
        return _start_viewer(cmd, "image", {
            "images": [str(PLAYLIST_FOLDER / s) for s in streams],
            "frames": frames, "wait": 1.0, "center": bool(entry.get("center"))})

    if etype == "images":
        images = entry.get("images") or []
        if isinstance(images, str):
            images = [images]
        images = [Path(i).name for i in images if i]
        if not images:
            return False, "no images selected"
        for i in images:
            if not (UPLOAD_FOLDER / i).exists():
                return False, f"image not found: {i}"
        mode = "loops" if entry.get("mode") == "loops" else "delay"
        val = str(entry.get("val", "4")).strip() or "4"
        cmd = prefix + [str(LED_IMAGE_VIEWER)] + build_matrix_flags(None)
        if entry.get("center"):
            cmd.append("-C")
        cmd.append("-f")
        frames = []
        for img in images:
            p = str(UPLOAD_FOLDER / img)
            if mode == "loops":
                cmd.append(f"-l{val}")
            else:
                cmd.append(f"-t{val}" if _is_animated(p) else f"-w{val}")
            cmd.append(p)
            frames.append([p, _image_display_duration(p, mode, val)])
        try:
            wait = float(val)
        except (ValueError, TypeError):
            wait = 4.0
        return _start_viewer(cmd, "image", {
            "images": [str(UPLOAD_FOLDER / i) for i in images],
            "frames": frames, "wait": wait, "center": bool(entry.get("center"))})

    return False, f"unknown action type: {etype}"


def _scheduler_tick():
    data = load_schedules()
    if not data.get("enabled"):
        return
    now = datetime.datetime.now()
    name = _active_schedule_name(data, now)
    if not name:
        return
    entries = (data["schedules"].get(name) or {}).get("entries", [])
    hhmm = now.strftime("%H:%M")
    daykey = now.date().isoformat()
    due = []
    for idx, entry in enumerate(entries):
        if str(entry.get("time", "")).strip() != hhmm:
            continue
        key = f"{daykey}|{name}|{idx}"
        if key in _scheduler_fired:
            continue
        _scheduler_fired.add(key)
        due.append((idx, entry))
    # bound memory: drop keys from previous days
    for k in list(_scheduler_fired):
        if not k.startswith(daykey + "|"):
            _scheduler_fired.discard(k)
    for idx, entry in due:
        try:
            ok, msg = _run_scheduled_action(entry)
            log.info("Scheduler fired '%s' entry #%d (%s): %s",
                     name, idx, entry.get("type"), msg)
        except Exception:
            log.exception("Scheduler action error")


def _scheduler_loop():
    log.info("Scheduler thread started (interval %ss)", SCHEDULER_INTERVAL)
    while True:
        try:
            _scheduler_tick()
        except Exception:
            log.exception("Scheduler tick error")
        time.sleep(SCHEDULER_INTERVAL)


# ---------------------------------------------------------------------------
# Schedule management routes (all POSTs are CSRF-guarded by _security_guard)
# ---------------------------------------------------------------------------

@app.route("/schedules")
def schedules_page():
    data = load_schedules()
    files = sorted(f.name for f in UPLOAD_FOLDER.iterdir()
                   if f.is_file() and not f.name.startswith("_"))
    streams = sorted(p.name for p in PLAYLIST_FOLDER.glob("*.stream"))
    now = datetime.datetime.now()
    return render_template("schedules.html",
                           sched=data, files=files, streams=streams,
                           weekday_keys=WEEKDAY_KEYS,
                           active_schedule=_active_schedule_name(data, now),
                           now_hhmm=now.strftime("%H:%M"),
                           auth_required=bool(WEB_PASSWORD),
                           logged_in=bool(session.get("authed")))


@app.route("/schedules/toggle", methods=["POST"])
def schedules_toggle():
    data = load_schedules()
    data["enabled"] = not data.get("enabled", False)
    save_schedules(data)
    flash(f"Scheduler {'enabled' if data['enabled'] else 'disabled'}", "success")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/create_schedule", methods=["POST"])
def schedules_create_schedule():
    data = load_schedules()
    name = _clean_name(request.form.get("name", ""))
    if not name:
        flash("Schedule name is required", "error")
    elif name in data["schedules"]:
        flash(f"Schedule '{name}' already exists", "error")
    else:
        data["schedules"][name] = {"entries": []}
        save_schedules(data)
        flash(f"Created schedule '{name}'", "success")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/save_schedule", methods=["POST"])
def schedules_save_schedule():
    data = load_schedules()
    name = _clean_name(request.form.get("name", ""))
    if not name:
        flash("Schedule name is required", "error")
        return redirect(url_for("schedules_page"))

    idxs = set()
    for key in request.form.keys():
        if key.startswith("entry_time_"):
            try:
                idxs.add(int(key[len("entry_time_"):]))
            except ValueError:
                pass

    entries, errors = [], []
    for i in sorted(idxs):
        t = _norm_time(request.form.get(f"entry_time_{i}", ""))
        raw_t = str(request.form.get(f"entry_time_{i}", "")).strip()
        if not raw_t:
            continue
        if not t:
            errors.append(f"entry '{raw_t}': invalid time")
            continue
        etype = str(request.form.get(f"entry_type_{i}", "")).strip()
        if etype not in ACTION_TYPES:
            errors.append(f"entry {t}: unknown type '{etype}'")
            continue
        entry = {"time": t, "type": etype}
        if etype == "solid":
            color = str(request.form.get(f"entry_color_{i}", "")).strip()
            if not _valid_hex(color):
                errors.append(f"entry {t}: invalid color")
                continue
            entry["color"] = "#" + color.lstrip("#").lower()
        elif etype == "stream":
            sels = [Path(s).name for s in request.form.getlist(f"entry_streams_{i}") if s]
            if not sels:
                errors.append(f"entry {t}: select at least one stream")
                continue
            for s in sels:
                if not (PLAYLIST_FOLDER / s).exists():
                    errors.append(f"entry {t}: stream not found: {s}")
            entry["streams"] = sels
            entry["center"] = request.form.get(f"entry_center_{i}") == "on"
            loops = str(request.form.get(f"entry_loops_{i}", "")).strip()
            if loops and loops != "0":
                entry["loops"] = loops
        elif etype == "images":
            sels = [Path(s).name for s in request.form.getlist(f"entry_images_{i}") if s]
            if not sels:
                errors.append(f"entry {t}: select at least one image")
                continue
            for s in sels:
                if not (UPLOAD_FOLDER / s).exists():
                    errors.append(f"entry {t}: image not found: {s}")
            entry["images"] = sels
            entry["mode"] = "loops" if request.form.get(f"entry_mode_{i}") == "loops" else "delay"
            entry["val"] = str(request.form.get(f"entry_val_{i}", "4")).strip() or "4"
            entry["center"] = request.form.get(f"entry_center_{i}") == "on"
        entries.append(entry)

    if errors:
        for e in errors:
            flash(e, "error")
        flash("Schedule not saved (fix the errors above)", "error")
        return redirect(url_for("schedules_page"))

    data["schedules"][name] = {"entries": entries}
    save_schedules(data)
    flash(f"Saved schedule '{name}' ({len(entries)} "
          f"{'entry' if len(entries) == 1 else 'entries'})", "success")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/delete_schedule", methods=["POST"])
def schedules_delete_schedule():
    data = load_schedules()
    name = _clean_name(request.form.get("name", ""))
    if name in data["schedules"]:
        del data["schedules"][name]
        for k in WEEKDAY_KEYS:
            if data["weekly"].get(k) == name:
                data["weekly"][k] = ""
        for ov in data["overrides"]:
            if ov.get("schedule") == name:
                ov["schedule"] = ""
        save_schedules(data)
        flash(f"Deleted schedule '{name}'", "success")
    else:
        flash("Schedule not found", "error")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/copy_schedule", methods=["POST"])
def schedules_copy_schedule():
    import copy as _copy
    data = load_schedules()
    src = _clean_name(request.form.get("source", ""))
    dst = _clean_name(request.form.get("new_name", ""))
    if src not in data["schedules"]:
        flash("Source schedule not found", "error")
    elif not dst:
        flash("New name is required", "error")
    elif dst in data["schedules"]:
        flash(f"Schedule '{dst}' already exists", "error")
    else:
        data["schedules"][dst] = _copy.deepcopy(data["schedules"][src])
        save_schedules(data)
        flash(f"Copied '{src}' to '{dst}'", "success")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/weekly", methods=["POST"])
def schedules_weekly():
    data = load_schedules()
    for k in WEEKDAY_KEYS:
        v = _clean_name(request.form.get(f"weekly_{k}", ""))
        data["weekly"][k] = v if (v == "" or v in data["schedules"]) else ""
    save_schedules(data)
    flash("Weekly schedule assignment saved", "success")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/save_override", methods=["POST"])
def schedules_save_override():
    data = load_schedules()
    name = _clean_name(request.form.get("name", ""))
    start = str(request.form.get("start", "")).strip()
    end = str(request.form.get("end", "")).strip()
    sched = _clean_name(request.form.get("schedule", ""))
    sd, ed = _parse_date(start), _parse_date(end)
    if not name or not sd or not ed:
        flash("Override needs a name and valid start/end dates", "error")
    elif sd > ed:
        flash("Override start date is after its end date", "error")
    elif sched and sched not in data["schedules"]:
        flash("Selected schedule does not exist", "error")
    else:
        ov = {"name": name, "start": start, "end": end, "schedule": sched}
        for i, existing in enumerate(data["overrides"]):
            if existing.get("name") == name:
                data["overrides"][i] = ov
                break
        else:
            data["overrides"].append(ov)
        save_schedules(data)
        flash("Seasonal override saved", "success")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/delete_override", methods=["POST"])
def schedules_delete_override():
    data = load_schedules()
    name = _clean_name(request.form.get("name", ""))
    before = len(data["overrides"])
    data["overrides"] = [o for o in data["overrides"] if o.get("name") != name]
    save_schedules(data)
    removed = len(data["overrides"]) < before
    flash("Override deleted" if removed else "Override not found",
          "success" if removed else "error")
    return redirect(url_for("schedules_page"))


@app.route("/schedules/test", methods=["POST"])
def schedules_test():
    data = load_schedules()
    name = _clean_name(request.form.get("name", ""))
    try:
        idx = int(request.form.get("idx", "-1"))
    except ValueError:
        idx = -1
    entries = (data["schedules"].get(name) or {}).get("entries", [])
    if idx < 0 or idx >= len(entries):
        flash("Entry not found", "error")
        return redirect(url_for("schedules_page"))
    ok, msg = _run_scheduled_action(entries[idx])
    flash(("Test started: " if ok else "Test failed: ") + msg,
          "success" if ok else "error")
    return redirect(url_for("index"))


if __name__ == "__main__":
    # Play splash screen in background (don't block web server startup)
    def _startup_splash():
        time.sleep(2)  # wait for Flask to be ready
        _play_splash()
    threading.Thread(target=_startup_splash, daemon=True).start()

    # Start the scheduling daemon (checks the clock and fires due entries)
    threading.Thread(target=_scheduler_loop, daemon=True).start()

    app.run(host=BIND_HOST, port=BIND_PORT, debug=False)
