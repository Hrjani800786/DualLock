"""
DualLock 2 - modern Windows 11 style lock overlay for every monitor.

* A different wallpaper on each screen (Bing picture of the day, your own image, or a colourful gradient)
* Live weather card (same location the Windows Weather app uses) and a timer you can run while locked
* Unlock with your DualLock PIN or Windows Hello (fingerprint / face)
* Global lock shortcut, tray icon, optional start with Windows

    python dual_lock.py               open settings
    python dual_lock.py --lock        lock now, exit after unlock
    python dual_lock.py --background  start hidden in the tray (shortcut active)
    python dual_lock.py --make-icon   write DualLock.ico (used by build_exe.bat)

This is a screen cover, not a security boundary: Ctrl+Alt+Del and the power button
can never be blocked by a normal app. Keep your normal Windows sign-in on too.
"""
import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import math
import os
import queue
import random
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from functools import lru_cache
from tkinter import filedialog, messagebox
import tkinter as tk

import customtkinter as ctk
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, ImageTk

IS_WIN = sys.platform == "win32"
APPDATA = os.environ.get("APPDATA", os.path.expanduser("~"))
CFG_DIR = os.path.join(APPDATA, "DualLock")
CFG_PATH = os.path.join(CFG_DIR, "config.json")
BING_DIR = os.path.join(CFG_DIR, "bing")
BING_META = os.path.join(BING_DIR, "meta.json")

MAX_FAILS, LOCKOUT_SECONDS, SIGNIN_IDLE_SECONDS = 5, 30, 25
DEFAULT_HOTKEY = "ctrl+alt+l"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) DualLock/2.0"

DEFAULTS = {
    "name": "", "clock_24h": False,
    "wp1_source": "bing_today", "wp1_path": "", "wp2_source": "bing_yesterday", "wp2_path": "",
    "hotkey": DEFAULT_HOTKEY, "hotkey_enabled": True, "autostart": False,
    "hello_enabled": True, "hello_auto": True,
    "weather_enabled": True, "weather_mode": "windows", "weather_city": "", "weather_units": "C",
    "timer_seconds": 300,
}


# ----------------------------------------------------------------- config --
def load_cfg():
    cfg = dict(DEFAULTS)
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            stored = json.load(f)
    except Exception:
        stored = {}
    if "wallpapers" in stored and "wp1_source" not in stored:  # settings from DualLock 1
        a, b = (list(stored["wallpapers"]) + ["", ""])[:2]
        stored.update(wp1_source="custom" if a else "gradient", wp1_path=a,
                      wp2_source="custom" if b else "gradient", wp2_path=b)
    cfg.update(stored)
    return cfg


def save_cfg(cfg):
    os.makedirs(CFG_DIR, exist_ok=True)
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def hash_pin(pin, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex(), hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, 200_000).hex()


def check_pin(pin, cfg):
    try:
        _, digest = hash_pin(pin, bytes.fromhex(cfg["pin_salt"]))
        return hmac.compare_digest(digest, cfg["pin_hash"])
    except Exception:
        return False


# ---------------------------------------------------------------- hotkey --
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x1, 0x2, 0x4, 0x8
MOD_NAMES = {"alt": MOD_ALT, "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
             "shift": MOD_SHIFT, "win": MOD_WIN, "windows": MOD_WIN}
SPECIAL_KEYS = {"space": 0x20, "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
                "insert": 0x2D, "delete": 0x2E, "pause": 0x13}


def parse_hotkey(text):
    """'ctrl+alt+l' -> (modifier_flags, virtual_key). Raises ValueError with a friendly message."""
    parts = [p for p in text.lower().replace(" ", "").split("+") if p]
    if len(parts) < 2:
        raise ValueError("Use at least one modifier and one key, for example ctrl+alt+l")
    mods, key = 0, None
    for p in parts:
        if p in MOD_NAMES:
            mods |= MOD_NAMES[p]
        elif key is None:
            key = p
        else:
            raise ValueError("Only one normal key is allowed (plus modifiers).")
    if key is None:
        raise ValueError("Add a key after the modifiers, for example ctrl+alt+l")
    if not mods & (MOD_ALT | MOD_CONTROL | MOD_WIN):
        raise ValueError("Include Ctrl, Alt or Win (Shift alone is not enough).")
    if len(key) == 1 and key.isascii() and key.isalnum():
        vk = ord(key.upper())
    elif key in SPECIAL_KEYS:
        vk = SPECIAL_KEYS[key]
    elif re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", key):
        vk = 0x70 + int(key[1:]) - 1
    else:
        raise ValueError(f"Unknown key '{key}'. Use a letter, digit, F1-F24, space, home, end...")
    if mods == MOD_WIN and key == "l":
        raise ValueError("Win+L is reserved by Windows. Pick another combination.")
    return mods, vk


def describe_hotkey(text):
    return "+".join(p.capitalize() for p in text.lower().replace(" ", "").split("+") if p)


class HotkeyListener(threading.Thread):
    """Registers one global hotkey and calls callback() (from this thread) when it is pressed."""

    def __init__(self, mods, vk, callback):
        super().__init__(daemon=True)
        self.mods, self.vk, self.callback = mods, vk, callback
        self.ready, self.ok, self.tid = threading.Event(), False, None

    def run(self):
        user32 = ctypes.windll.user32
        self.tid = ctypes.windll.kernel32.GetCurrentThreadId()
        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0x0400, 0x0400, 0)  # create the message queue
        self.ok = bool(user32.RegisterHotKey(None, 1, self.mods | 0x4000, self.vk))  # 0x4000 = no repeat
        self.ready.set()
        if not self.ok:
            return
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                self.callback()
        user32.UnregisterHotKey(None, 1)

    def stop(self):
        if IS_WIN and self.tid and self.is_alive():
            ctypes.windll.user32.PostThreadMessageW(self.tid, 0x0012, 0, 0)  # WM_QUIT
            self.join(timeout=1)


# --------------------------------------------------------------- autostart --
def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --background'
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(pyw):
        exe = pyw
    return f'"{exe}" "{os.path.abspath(__file__)}" --background'


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "DualLock", 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, "DualLock")
            except FileNotFoundError:
                pass


def beep():
    if IS_WIN:
        try:
            import winsound
            winsound.MessageBeep(0x30)
        except Exception:
            pass


# ------------------------------------------------------------------ network --
def http_get(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_json(url, timeout=8):
    return json.loads(http_get(url, timeout).decode("utf-8"))


def run_powershell(script, timeout):
    """Runs a PowerShell script (hidden window) and returns its stdout, or None on failure."""
    if not IS_WIN:
        return None
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    try:
        p = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", enc], capture_output=True, text=True, errors="replace",
                           timeout=timeout, creationflags=0x08000000)
        return (p.stdout or "").strip()
    except Exception:
        return None


# ---------------------------------------------------------------- Bing images --
def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def bing_fetch_meta(network=True, force=False):
    """List of the last 8 Bing pictures of the day, newest first (cached for 6 hours)."""
    meta = _read_json(BING_META, {"fetched": 0, "images": []})
    fresh = time.time() - meta.get("fetched", 0) < 6 * 3600
    if network and (force or not fresh or not meta.get("images")):
        try:
            data = http_json("https://www.bing.com/HPImageArchive.aspx?format=js&idx=0&n=8&mkt=en-US")
            imgs = [{"date": i["startdate"], "base": i.get("urlbase", ""), "url": i.get("url", ""),
                     "title": i.get("title", ""), "copyright": i.get("copyright", "")}
                    for i in data.get("images", [])]
            if imgs:
                os.makedirs(BING_DIR, exist_ok=True)
                meta = {"fetched": time.time(), "images": imgs}
                with open(BING_META, "w", encoding="utf-8") as f:
                    json.dump(meta, f)
        except Exception:
            pass
    return meta.get("images", [])


def bing_image_path(entry, download=True):
    path = os.path.join(BING_DIR, entry["date"] + ".jpg")
    if os.path.exists(path):
        return path
    if not download:
        return None
    os.makedirs(BING_DIR, exist_ok=True)
    tries = [entry["base"] + "_UHD.jpg", entry["base"] + "_1920x1080.jpg", entry["url"]]
    for rel in tries:
        if not rel:
            continue
        try:
            data = http_get(urllib.parse.urljoin("https://www.bing.com", rel), timeout=20)
            if len(data) > 20000:
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
                _bing_cleanup()
                return path
        except Exception:
            continue
    return None


def _bing_cleanup(keep=12):
    try:
        files = sorted(f for f in os.listdir(BING_DIR) if f.endswith(".jpg"))
        for f in files[:-keep]:
            os.remove(os.path.join(BING_DIR, f))
    except Exception:
        pass


def bing_prefetch(cfg, force=False):
    """Downloads the pictures the current settings need. Returns a short status message."""
    imgs = bing_fetch_meta(network=True, force=force)
    if not imgs:
        return "Couldn't reach Bing. Check your internet connection."
    srcs = {cfg.get("wp1_source"), cfg.get("wp2_source")}
    idx = set()
    if "bing_today" in srcs:
        idx.add(0)
    if "bing_yesterday" in srcs:
        idx.add(1)
    if "bing_random" in srcs:
        idx.update(range(len(imgs)))
    got = sum(1 for i in sorted(idx) if i < len(imgs) and bing_image_path(imgs[i]))
    return f"Bing wallpapers ready ({got} downloaded)."


def resolve_wallpapers(cfg, network=False):
    """-> [(image_path_or_None, caption), (...)] for screen 1 and screen 2."""
    imgs = bing_fetch_meta(network=network) if any(
        str(cfg.get(f"wp{i}_source", "")).startswith("bing") for i in (1, 2)) else []
    out, used = [], set()
    for i in (1, 2):
        src, path = cfg.get(f"wp{i}_source", "gradient"), cfg.get(f"wp{i}_path", "")
        entry = None
        if src == "custom":
            out.append((path if path and os.path.exists(path) else None, ""))
            continue
        if src == "bing_today" and imgs:
            entry = imgs[0]
        elif src == "bing_yesterday" and imgs:
            entry = imgs[1] if len(imgs) > 1 else imgs[0]
        elif src == "bing_random" and imgs:
            have = [e for e in imgs if os.path.exists(os.path.join(BING_DIR, e["date"] + ".jpg"))]
            pool = [e for e in have if e["date"] not in used] or have
            entry = random.choice(pool) if pool else None
        p = bing_image_path(entry, download=network) if entry else None
        if p:
            used.add(entry["date"])
            out.append((p, entry.get("copyright") or entry.get("title", "")))
        else:
            out.append((None, ""))
    return out


# -------------------------------------------------------------------- weather --
def weather_info(code, is_day=True):
    """Open-Meteo weather code -> (icon kind, description)."""
    if code == 0:
        return "clear", ("Sunny" if is_day else "Clear")
    if code == 1:
        return "partly", ("Mostly sunny" if is_day else "Mostly clear")
    if code == 2:
        return "partly", "Partly cloudy"
    if code == 3:
        return "cloud", "Cloudy"
    if code in (45, 48):
        return "fog", "Foggy"
    if code in (51, 53, 55, 56, 57):
        return "rain", "Drizzle"
    if code in (61, 63, 65, 66, 67):
        return "rain", "Rain" if code < 66 else "Freezing rain"
    if code in (71, 73, 75, 77):
        return "snow", "Snow"
    if code in (80, 81, 82):
        return "rain", "Showers"
    if code in (85, 86):
        return "snow", "Snow showers"
    if code in (95, 96, 99):
        return "storm", "Thunderstorm"
    return "cloud", "Cloudy"


PS_PRELUDE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); [void]$t.Wait(-1); $t.Result }
"""
PS_LOCATION = PS_PRELUDE + r"""
[void][Windows.Devices.Geolocation.Geolocator, Windows.Devices.Geolocation, ContentType = WindowsRuntime]
[void][Windows.Devices.Geolocation.Geoposition, Windows.Devices.Geolocation, ContentType = WindowsRuntime]
$g = New-Object Windows.Devices.Geolocation.Geolocator
$p = Await ($g.GetGeopositionAsync()) ([Windows.Devices.Geolocation.Geoposition])
$pos = $p.Coordinate.Point.Position
[string]::Format([Globalization.CultureInfo]::InvariantCulture, '{0},{1}', $pos.Latitude, $pos.Longitude)
"""
PS_HELLO_CHECK = PS_PRELUDE + r"""
[void][Windows.Security.Credentials.UI.UserConsentVerifier, Windows.Security.Credentials.UI, ContentType = WindowsRuntime]
[void][Windows.Security.Credentials.UI.UserConsentVerifierAvailability, Windows.Security.Credentials.UI, ContentType = WindowsRuntime]
Await ([Windows.Security.Credentials.UI.UserConsentVerifier]::CheckAvailabilityAsync()) ([Windows.Security.Credentials.UI.UserConsentVerifierAvailability])
"""
PS_HELLO_VERIFY = PS_PRELUDE + r"""
[void][Windows.Security.Credentials.UI.UserConsentVerifier, Windows.Security.Credentials.UI, ContentType = WindowsRuntime]
[void][Windows.Security.Credentials.UI.UserConsentVerificationResult, Windows.Security.Credentials.UI, ContentType = WindowsRuntime]
Await ([Windows.Security.Credentials.UI.UserConsentVerifier]::RequestVerificationAsync('Verify it is you to unlock DualLock')) ([Windows.Security.Credentials.UI.UserConsentVerificationResult])
"""


def windows_location():
    out = run_powershell(PS_LOCATION, 25)
    try:
        lat, lon = (float(v) for v in (out or "").splitlines()[-1].split(","))
        return {"lat": lat, "lon": lon, "name": None}
    except Exception:
        return None


def ip_location():
    for url in ("https://ipwho.is/", "https://ipapi.co/json/"):
        try:
            d = http_json(url, 6)
            if d.get("latitude") is not None and d.get("success", True) is not False:
                return {"lat": float(d["latitude"]), "lon": float(d["longitude"]), "name": d.get("city")}
        except Exception:
            continue
    return None


def geocode_city(name):
    try:
        q = urllib.parse.quote(name)
        d = http_json(f"https://geocoding-api.open-meteo.com/v1/search?name={q}&count=1&language=en&format=json", 8)
        r = d["results"][0]
        return {"lat": r["latitude"], "lon": r["longitude"], "name": r.get("name", name)}
    except Exception:
        return None


def parse_weather(d, loc, unit):
    cur, day = d["current"], d.get("daily", {})
    city = loc.get("name") or d.get("timezone", "").split("/")[-1].replace("_", " ") or "Your location"
    return {"temp": round(cur["temperature_2m"]), "feels": round(cur.get("apparent_temperature", cur["temperature_2m"])),
            "code": int(cur.get("weather_code", 3)), "is_day": bool(cur.get("is_day", 1)),
            "hi": round(day["temperature_2m_max"][0]) if day.get("temperature_2m_max") else None,
            "lo": round(day["temperature_2m_min"][0]) if day.get("temperature_2m_min") else None,
            "city": city, "unit": unit, "updated": time.time()}


class WeatherService(threading.Thread):
    """Background thread: finds the location and refreshes the forecast every 15 minutes."""

    def __init__(self, get_cfg):
        super().__init__(daemon=True)
        self.get_cfg, self.wake = get_cfg, threading.Event()
        self.data, self.status, self.version = None, "Getting the forecast...", 0
        self.loc, self.loc_key, self.loc_time = None, None, 0.0

    def refresh_now(self):
        self.wake.set()

    def run(self):
        while True:
            try:
                self.update()
            except Exception:
                self.status = "Weather unavailable"
            self.wake.wait(900)
            self.wake.clear()

    def update(self):
        cfg = self.get_cfg()
        if not cfg.get("weather_enabled", True):
            self.data, self.status = None, "Weather is off"
            self.version += 1
            return
        city = cfg.get("weather_city", "").strip()
        key = (cfg.get("weather_mode"), city.lower())
        if self.loc is None or key != self.loc_key or time.time() - self.loc_time > 6 * 3600:
            loc = geocode_city(city) if cfg.get("weather_mode") == "city" and city else None
            loc = loc or windows_location() or ip_location()
            if loc:
                self.loc, self.loc_key, self.loc_time = loc, key, time.time()
        if not self.loc:
            self.status = "Couldn't find your location"
            self.version += 1
            return
        f = cfg.get("weather_units", "C") == "F"
        url = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&timezone=auto&forecast_days=1"
               "&current=temperature_2m,apparent_temperature,weather_code,is_day"
               "&daily=temperature_2m_max,temperature_2m_min%s" %
               (self.loc["lat"], self.loc["lon"], "&temperature_unit=fahrenheit" if f else ""))
        try:
            self.data = parse_weather(http_json(url, 10), self.loc, "F" if f else "C")
            self.status = "Updated"
        except Exception:
            self.status = "Weather unavailable (offline?)"
        self.version += 1


# ------------------------------------------------------------- Windows Hello --
def hello_check():
    """'Available' when a fingerprint/face/PIN Windows Hello method is ready, else the reason."""
    out = run_powershell(PS_HELLO_CHECK, 15)
    return (out or "").splitlines()[-1] if out else "DeviceNotPresent"


def hello_verify():
    """Shows the Windows Security prompt. Returns 'Verified' on success, else the reason."""
    out = run_powershell(PS_HELLO_VERIFY, 120)
    return (out or "").splitlines()[-1] if out else "Error"


# ---------------------------------------------------------------------- timer --
class TimerState:
    """Countdown timer shared by the lock screen and the rest of the app (Tk thread only)."""

    def __init__(self, seconds=300):
        self.total, self.remaining, self.state = int(seconds), float(seconds), "idle"
        self.end, self.ring_start = 0.0, 0.0

    def left(self):
        if self.state == "running":
            return max(0.0, self.end - time.monotonic())
        return self.remaining

    def shown(self):
        return int(math.ceil(self.left() - 1e-6)) if self.state == "running" else int(self.left())

    def tick(self):
        """Returns True once when the countdown reaches zero."""
        if self.state == "running" and time.monotonic() >= self.end:
            self.state, self.remaining, self.ring_start = "done", 0.0, time.monotonic()
            return True
        return False

    def start(self):
        if self.state in ("idle", "paused") and self.remaining > 0:
            self.end, self.state = time.monotonic() + self.remaining, "running"

    def pause(self):
        if self.state == "running":
            self.remaining, self.state = self.left(), "paused"

    def toggle(self):
        if self.state == "running":
            self.pause()
        elif self.state == "done":
            self.reset()
        else:
            self.start()

    def reset(self):
        self.state, self.remaining = "idle", float(self.total)

    def set_seconds(self, sec):
        if self.state in ("idle", "paused"):
            self.total = max(0, min(int(sec), 99 * 60 + 59))
            self.state, self.remaining = "idle", float(self.total)

    def adjust(self, delta):
        if self.state in ("idle", "paused"):
            self.set_seconds(int(self.remaining) + delta)


# ================================================================= drawing ==
FONT_DIRS = [os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
             "/usr/share/fonts/opentype/inter", "/usr/share/fonts/truetype/dejavu"]
FONT_FILES = {
    "light": ["segoeuil.ttf", "Inter-Light.otf", "DejaVuSans.ttf"],
    "regular": ["segoeui.ttf", "Inter-Regular.otf", "DejaVuSans.ttf"],
    "semibold": ["seguisb.ttf", "Inter-SemiBold.otf", "DejaVuSans-Bold.ttf"],
    "bold": ["segoeuib.ttf", "Inter-Bold.otf", "DejaVuSans-Bold.ttf"],
}


@lru_cache(maxsize=256)
def font(kind, size):
    size = max(int(size), 6)
    for name in FONT_FILES[kind]:
        for d in FONT_DIRS:
            p = os.path.join(d, name)
            if os.path.exists(p):
                try:
                    return ImageFont.truetype(p, size)
                except Exception:
                    pass
    return ImageFont.load_default(size)


def fit_font(kind, size, text, max_w):
    f = font(kind, size)
    while size > 10 and f.getlength(text) > max_w:
        size -= 1
        f = font(kind, size)
    return f


def T(img, xy, text, f, fill=(255, 255, 255), alpha=1.0, anchor="la", shadow=0):
    """Draws anti-aliased text with optional opacity and soft drop shadow."""
    layer = Image.new("L", img.size, 0)
    ImageDraw.Draw(layer).text(xy, text, font=f, fill=255, anchor=anchor)
    if shadow:
        sh = layer.filter(ImageFilter.GaussianBlur(shadow))
        sh = ImageChops.offset(sh, 0, max(1, int(shadow * 0.6)))
        img.paste((0, 0, 0), (0, 0), sh.point(lambda v: int(v * 0.55)))
    if alpha < 1:
        layer = layer.point(lambda v: int(v * alpha))
    img.paste(fill, (0, 0), layer)


def rrect_mask(w, h, r, ss=3):
    m = Image.new("L", (w * ss, h * ss), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, w * ss - 1, h * ss - 1], radius=r * ss, fill=255)
    return m.resize((w, h), Image.LANCZOS)


def grad(w, h, colors, vertical=False):
    g = Image.linear_gradient("L")  # black (top) -> white (bottom)
    g = g if vertical else g.rotate(90)  # rotate(90): black on the left
    g = g.resize((max(w, 1), max(h, 1)), Image.BILINEAR)
    mid = colors[1] if len(colors) == 3 else None
    return ImageOps.colorize(g, colors[0], colors[-1], mid=mid)


def vgrad_L(w, h, a, b):
    g = Image.linear_gradient("L").resize((max(w, 1), max(h, 1)), Image.BILINEAR)
    return g.point(lambda v: int(a + (b - a) * v / 255))


def paste_rr(img, rect, r, fill, alpha=1.0):
    """Pastes a colour (RGB tuple) or gradient image into a rounded rectangle, with opacity."""
    x, y, w, h = rect
    mask = rrect_mask(w, h, r)
    if alpha < 1:
        mask = mask.point(lambda v: int(v * alpha))
    if isinstance(fill, tuple):
        img.paste(fill, (x, y), mask)
    else:
        img.paste(fill.resize((w, h)), (x, y), mask)


def ring_rr(img, rect, r, t, color=(255, 255, 255), alpha=0.3):
    x, y, w, h = rect
    outer = rrect_mask(w, h, r)
    inner = Image.new("L", (w, h), 0)
    inner.paste(rrect_mask(max(w - 2 * t, 1), max(h - 2 * t, 1), max(r - t, 1)), (t, t))
    img.paste(color, (x, y), ImageChops.subtract(outer, inner).point(lambda v: int(v * alpha)))


def make_glass(bg, rect, r, m, s, wash=None):
    """Frosted-glass card cut out of bg, with soft shadow. Returns an image of rect grown by margin m."""
    x, y, w, h = rect
    big = bg.crop((x - m, y - m, x + w + m, y + h + m)).convert("RGB")
    out = big.copy()
    sh = Image.new("L", big.size, 0)
    sh.paste(rrect_mask(w, h, r), (m, m + int(10 * s)))
    out.paste((0, 0, 0), (0, 0), sh.filter(ImageFilter.GaussianBlur(14 * s)).point(lambda v: int(v * 0.5)))
    inner = big.filter(ImageFilter.GaussianBlur(20 * s)).crop((m, m, m + w, m + h))
    inner = ImageEnhance.Color(inner).enhance(1.3)
    inner.paste((255, 255, 255), (0, 0), vgrad_L(w, h, 62, 26))
    if wash:
        inner.paste(grad(w, h, wash[:2]), (0, 0), Image.new("L", (w, h), int(255 * wash[2])))
    out.paste(inner, (m, m), rrect_mask(w, h, r))
    ring_rr(out, (m, m, w, h), r, max(int(1.5 * s), 1), alpha=0.35)
    return out


def dot(img, cx, cy, r, color):
    ss = 4
    d = int(r * 2 + 2)
    m = Image.new("L", (d * ss, d * ss), 0)
    ImageDraw.Draw(m).ellipse([ss, ss, (2 * r + 1) * ss, (2 * r + 1) * ss], fill=255)
    img.paste(color, (int(cx - d / 2), int(cy - d / 2)), m.resize((d, d), Image.LANCZOS))


# ---------------------------------------------------------------- wallpapers --
def aurora(w, h, variant):
    """Colourful mesh-gradient wallpaper used when no picture is chosen."""
    sw = 480
    sh = max(int(sw * h / w), 1)
    pal = [((10, 14, 46), [(70, 120, 255, .50, .25, .55), (160, 70, 255, .75, .25, .45),
                           (0, 205, 225, .55, .95, .55), (255, 90, 170, .95, .75, .35)]),
           ((30, 8, 44), [(255, 80, 120, .20, .30, .50), (255, 160, 50, .80, .20, .45),
                          (120, 60, 255, .50, .95, .55), (40, 170, 255, .95, .85, .35)])][variant % 2]
    img = Image.new("RGB", (sw, sh), pal[0])
    for r_, g_, b_, fx, fy, fr in pal[1]:
        m = Image.new("L", (sw, sh), 0)
        rad = fr * sw / 2
        ImageDraw.Draw(m).ellipse([fx * sw - rad, fy * sh - rad, fx * sw + rad, fy * sh + rad], fill=255)
        m = m.filter(ImageFilter.GaussianBlur(sw * 0.10)).point(lambda v: int(v * 0.9))
        img.paste((r_, g_, b_), (0, 0), m)
    return img.resize((w, h), Image.LANCZOS)


def cover_fit(img, w, h):
    r = max(w / img.width, h / img.height)
    im = img.resize((int(img.width * r) + 1, int(img.height * r) + 1), Image.LANCZOS)
    left, top = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((left, top, left + w, top + h))


def load_wallpaper(path, w, h, index):
    try:
        img = Image.open(path).convert("RGB") if path else aurora(max(w // 2, 640), max(h // 2, 360), index)
    except Exception:
        img = aurora(max(w // 2, 640), max(h // 2, 360), index)
    return cover_fit(img, w, h)


def vignette(img):
    w, h = img.size
    mask = Image.new("L", (w, h), 0)
    mask.paste(vgrad_L(w, int(h * 0.30), 110, 0), (0, 0))
    mask.paste(vgrad_L(w, int(h * 0.45), 0, 165), (0, h - int(h * 0.45)))
    out = img.copy()
    out.paste((6, 8, 20), (0, 0), mask)
    return out


def dim_image(img):
    w, h = img.size
    small = img.resize((max(w // 4, 1), max(h // 4, 1)), Image.BILINEAR).filter(ImageFilter.GaussianBlur(9))
    out = small.resize((w, h), Image.BILINEAR)
    return ImageEnhance.Color(ImageEnhance.Brightness(out).enhance(0.55)).enhance(1.15)


# --------------------------------------------------------------------- icons --
def weather_icon(kind, night, size):
    ss = 4
    N = size * ss
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = N / 100.0

    def circ(cx, cy, r, fill):
        d.ellipse([(cx - r) * u, (cy - r) * u, (cx + r) * u, (cy + r) * u], fill=fill)

    def cloud(dx=0, dy=0, k=1.0, col=(255, 255, 255, 255), shade=(206, 218, 240, 255)):
        def P(x, y):
            return 50 + (x - 50) * k + dx, 50 + (y - 50) * k + dy
        for c, off in ((shade, 3), (col, 0)):
            for cx, cy, r in ((30, 62, 15), (48, 50, 21), (68, 57, 17)):
                x, y = P(cx, cy + off)
                circ(x, y, r * k, c)
            x0, y0 = P(24, 58 + off)
            x1, y1 = P(84, 78 + off)
            d.rounded_rectangle([x0 * u, y0 * u, x1 * u, y1 * u], radius=10 * k * u, fill=c)

    def sun(cx, cy, r):
        for i in range(8):
            a = i * math.pi / 4
            d.line([(cx + math.cos(a) * (r + 6)) * u, (cy + math.sin(a) * (r + 6)) * u,
                    (cx + math.cos(a) * (r + 14)) * u, (cy + math.sin(a) * (r + 14)) * u],
                   fill=(255, 196, 60, 255), width=max(int(4.5 * u), 1))
        circ(cx, cy, r, (255, 160, 40, 255))
        circ(cx - 1, cy - 1, r * 0.82, (255, 214, 80, 255))

    def moon(cx, cy, r):
        m = Image.new("L", (N, N), 0)
        md = ImageDraw.Draw(m)
        md.ellipse([(cx - r) * u, (cy - r) * u, (cx + r) * u, (cy + r) * u], fill=255)
        md.ellipse([(cx + r * 0.35 - r * 0.85) * u, (cy - r * 0.35 - r * 0.85) * u,
                    (cx + r * 0.35 + r * 0.85) * u, (cy - r * 0.35 + r * 0.85) * u], fill=0)
        img.paste(Image.new("RGBA", (N, N), (236, 240, 255, 255)), (0, 0), m)
        circ(cx + r * 1.0, cy - r * 1.05, 1.8, (255, 255, 255, 255))
        circ(cx + r * 1.3, cy + r * 0.2, 1.3, (255, 255, 255, 255))

    gray, gray_s = (222, 228, 242, 255), (170, 184, 210, 255)
    if kind == "clear":
        moon(48, 50, 24) if night else sun(50, 50, 22)
    elif kind == "partly":
        moon(36, 38, 17) if night else sun(36, 36, 16)
        cloud(dx=8, dy=12)
    elif kind == "cloud":
        cloud(dx=-10, dy=-12, k=0.75, col=(196, 208, 232, 255), shade=(160, 174, 204, 255))
        cloud(dx=4, dy=6, k=1.0)
    elif kind == "fog":
        cloud(dy=-12, col=gray, shade=gray_s)
        for i, y in enumerate((76, 85, 94)):
            d.rounded_rectangle([(24 + i * 4) * u, y * u, (78 - i * 3) * u, (y + 4.5) * u], radius=2.2 * u,
                                fill=(235, 240, 255, 235))
    elif kind in ("rain", "snow"):
        cloud(dy=-10, col=gray, shade=gray_s)
        for x in (34, 50, 66):
            if kind == "rain":
                d.line([(x + 3) * u, 74 * u, (x - 2) * u, 90 * u], fill=(80, 170, 255, 255), width=max(int(5 * u), 1))
            else:
                circ(x, 84 + (6 if x == 50 else 0), 3.6, (255, 255, 255, 255))
    elif kind == "storm":
        cloud(dy=-10, col=(176, 186, 210, 255), shade=(120, 132, 164, 255))
        d.polygon([(p[0] * u, p[1] * u) for p in [(56, 62), (40, 88), (51, 88), (45, 102), (68, 74), (56, 74)]],
                  fill=(255, 210, 60, 255))
    return img.resize((size, size), Image.LANCZOS)


def fingerprint_icon(size, color=(255, 255, 255)):
    ss = 4
    N = size * ss
    m = Image.new("L", (N, N), 0)
    d = ImageDraw.Draw(m)
    cx, cy = N / 2, N / 2
    wd = max(int(N * 0.05), 2)
    # concentric ridges (taller than wide), each with its gap in a different place
    for rx, gap in ((0.07, 200), (0.15, 300), (0.23, 110), (0.31, 20), (0.39, 230)):
        ry = rx * 1.18
        d.arc([cx - N * rx, cy - N * ry, cx + N * rx, cy + N * ry], gap + 40, gap + 320, fill=255, width=wd)
    d.line([cx, cy - N * 0.02, cx, cy + N * 0.10], fill=255, width=wd)
    out = Image.new("RGBA", (N, N), color + (0,))
    out.putalpha(m)
    return out.resize((size, size), Image.LANCZOS)


def arrow_icon(size, color=(255, 255, 255)):
    ss = 4
    N = size * ss
    m = Image.new("L", (N, N), 0)
    d = ImageDraw.Draw(m)
    w = max(int(N * 0.09), 2)
    d.line([N * 0.24, N * 0.5, N * 0.74, N * 0.5], fill=255, width=w)
    d.line([N * 0.54, N * 0.28, N * 0.76, N * 0.5], fill=255, width=w)
    d.line([N * 0.54, N * 0.72, N * 0.76, N * 0.5], fill=255, width=w)
    out = Image.new("RGBA", (N, N), color + (0,))
    out.putalpha(m)
    return out.resize((size, size), Image.LANCZOS)


def avatar_image(size):
    ss = 3
    N = size * ss
    out = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    circle = Image.new("L", (N, N), 0)
    ImageDraw.Draw(circle).ellipse([0, 0, N - 1, N - 1], fill=255)
    out.paste(grad(N, N, [(255, 96, 170), (124, 92, 255), (34, 211, 238)]), (0, 0), circle)
    t = int(N * 0.045)
    inner = Image.new("L", (N, N), 0)
    ImageDraw.Draw(inner).ellipse([t, t, N - 1 - t, N - 1 - t], fill=255)
    body = Image.new("RGB", (N, N), (34, 40, 78))
    p = ImageDraw.Draw(body)
    p.ellipse([N * 0.36, N * 0.22, N * 0.64, N * 0.50], fill=(232, 236, 255))
    p.ellipse([N * 0.20, N * 0.56, N * 0.80, N * 1.12], fill=(232, 236, 255))
    out.paste(body, (0, 0), inner)
    return out.resize((size, size), Image.LANCZOS)


def make_app_icon(size=256):
    ss = 2
    N = size * ss
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    img.paste(grad(N, N, [(255, 96, 170), (124, 92, 255), (34, 211, 238)]), (0, 0), rrect_mask(N, N, int(N * 0.22)))
    d = ImageDraw.Draw(img)
    d.arc([N * 0.31, N * 0.17, N * 0.69, N * 0.60], 180, 360, fill="white", width=int(N * 0.07))
    d.rounded_rectangle([N * 0.24, N * 0.42, N * 0.76, N * 0.80], radius=int(N * 0.07), fill="white")
    d.ellipse([N * 0.45, N * 0.54, N * 0.55, N * 0.64], fill=(124, 92, 255))
    return img.resize((size, size), Image.LANCZOS)


# ================================================================== scene ==
PRESETS = (("p1", 60, "1 min"), ("p5", 300, "5 min"), ("p10", 600, "10 min"), ("p25", 1500, "25 min"))
WX_WASH = {"clear": ((255, 170, 60), (255, 110, 90)), "partly": ((90, 170, 255), (255, 190, 90)),
           "cloud": ((120, 140, 190), (80, 100, 160)), "fog": ((140, 150, 175), (100, 110, 140)),
           "rain": ((60, 120, 255), (60, 80, 190)), "snow": ((120, 190, 255), (150, 160, 255)),
           "storm": ((110, 70, 220), (50, 60, 150))}
GREEN, AMBER, RED = [(34, 197, 94), (20, 184, 166)], [(251, 191, 36), (249, 115, 22)], [(244, 63, 94), (236, 72, 153)]
VIOLET = [(255, 96, 170), (124, 92, 255), (34, 211, 238)]


def brighten(colors, k=30):
    return [tuple(min(255, c + k) for c in col) for col in colors]


def timer_layout(s):
    S = lambda v: int(round(v * s))
    L = {"min+": (S(65), S(58), S(70), S(34)), "min-": (S(65), S(188), S(70), S(34)),
         "sec+": (S(217), S(58), S(70), S(34)), "sec-": (S(217), S(188), S(70), S(34)),
         "start": (S(336), S(58), S(236), S(66)), "reset": (S(336), S(138), S(236), S(50))}
    for i, (k, _, _) in enumerate(PRESETS):
        L[k] = (S(28 + i * 140), S(236), S(124), S(34))
    return L


class Scene:
    """Every pre-rendered layer for one monitor. Pure PIL, so it can be rendered and tested anywhere."""

    def __init__(self, w, h, base, primary, caption=""):
        self.w, self.h, self.primary = w, h, primary
        s = self.s = max(h / 1080.0, 0.55)
        S = self.S = lambda v: int(round(v * s))
        m = self.m = S(30)
        pad = S(48)
        self.idle, self.dim = vignette(base), dim_image(base)
        if caption:
            f = fit_font("regular", S(20), caption, int(w * 0.32))
            for img in (self.idle, self.dim):
                T(img, (w // 2, h - pad - S(6)), caption, f, alpha=0.8, anchor="ms", shadow=S(4))
        self.rect_weather = (pad, h - pad - S(176), S(430), S(176))
        if primary:
            self.rect_timer = (w - pad - S(600), h - pad - S(290), S(600), S(290))
            self.rect_signin = (w // 2 - S(300), int(h * 0.075), S(600), S(600))
        else:
            self.rect_timer = (w - pad - S(330), h - pad - S(150), S(330), S(150))
            self.rect_signin = None
        self.clock_rect = (w // 2 - S(520), int(h * 0.06), S(1040), S(360))
        self.tl = timer_layout(s)
        self.cards = {}
        for mode, bg in (("idle", self.idle), ("dim", self.dim)):
            self.cards[(mode, "weather")] = make_glass(bg, self.rect_weather, S(28), m, s)
            self.cards[(mode, "timer")] = make_glass(bg, self.rect_timer, S(28), m, s, wash=(VIOLET[1], VIOLET[2], 0.16))
        if primary:
            self.cards[("dim", "signin")] = make_glass(self.dim, self.rect_signin, S(38), m, s,
                                                       wash=(VIOLET[0], VIOLET[1], 0.10))
        x, y, cw, ch = self.clock_rect
        self.clock_bg = {k: im.crop((x, y, x + cw, y + ch)) for k, im in (("idle", self.idle), ("dim", self.dim))}
        self.avatar = avatar_image(S(172)) if primary else None
        self.hits = {"w:weather": self.rect_weather}
        if primary:
            tx, ty = self.rect_timer[:2]
            for k, (a, b, c, d) in self.tl.items():
                self.hits["t:" + k] = (tx + a, ty + b, c, d)
            sx, sy = self.rect_signin[:2]
            self.sl = {"pill": (S(70), S(316), S(460), S(70)), "submit": (S(468), S(324), S(54), S(54)),
                       "hello": (S(150), S(452), S(300), S(58))}
            self.hits["s:submit"] = (sx + self.sl["submit"][0], sy + self.sl["submit"][1], S(54), S(54))
            self.hits["s:hello"] = (sx + self.sl["hello"][0], sy + self.sl["hello"][1], S(300), S(58))

    # ---- small widgets -------------------------------------------------
    def _chip(self, img, rect, text, f, hover, enabled=True, active=False):
        x, y, w, h = rect
        R = (self.m + x, self.m + y, w, h)
        if active:
            paste_rr(img, R, h // 2, grad(w, h, [VIOLET[1], VIOLET[2]]))
        else:
            paste_rr(img, R, h // 2, (255, 255, 255), 0.30 if (hover and enabled) else 0.15)
        ring_rr(img, R, h // 2, max(int(self.s), 1), alpha=0.30 if enabled else 0.12)
        T(img, (R[0] + w // 2, R[1] + h // 2), text, f, alpha=1.0 if enabled else 0.38, anchor="mm")

    def _button(self, img, rect, text, colors, hover, f):
        x, y, w, h = rect
        R = (self.m + x, self.m + y, w, h)
        paste_rr(img, R, h // 2, grad(w, h, brighten(colors) if hover else colors))
        T(img, (R[0] + w // 2, R[1] + h // 2), text, f, anchor="mm")

    # ---- cards ---------------------------------------------------------
    def render_clock(self, mode, now, h24):
        img = self.clock_bg[mode].copy()
        S, cx = self.S, self.clock_rect[2] // 2
        txt = now.strftime("%H:%M") if h24 else now.strftime("%I:%M").lstrip("0")
        T(img, (cx, S(150)), txt, font("light", S(210)), anchor="mm", shadow=S(8))
        T(img, (cx, S(292)), f"{now:%A}, {now:%B} {now.day}", font("semibold", S(46)), anchor="mm", shadow=S(6))
        return img, self.clock_rect[:2]

    def render_weather(self, mode, data, status, note, hover):
        img = self.cards[(mode, "weather")].copy()
        S, m = self.S, self.m
        x, y, w, h = self.rect_weather
        kind, night, desc = "cloud", False, ""
        if data:
            kind, desc = weather_info(data["code"], data["is_day"])
            night = not data["is_day"]
            c1, c2 = WX_WASH[kind]
            if night:
                c1, c2 = (60, 60, 150), (30, 40, 110)
            img.paste(grad(w, h, [c1, c2]), (m, m), rrect_mask(w, h, S(28)).point(lambda v: int(v * 0.22)))
            ring_rr(img, (m, m, w, h), S(28), max(int(self.s), 1), alpha=0.35)
        icon = weather_icon(kind, night, S(116))
        img.paste(icon, (m + S(20), m + S(30)), icon)
        tx = m + S(158)
        if data:
            T(img, (tx, m + S(18)), data["city"], fit_font("semibold", S(20), data["city"], S(250)), alpha=0.9)
            deg = f"{data['temp']}°"
            tf = font("light", S(76))
            T(img, (tx, m + S(36)), deg, tf)
            T(img, (tx + tf.getlength(deg) + S(4), m + S(50)), data["unit"], font("regular", S(24)), alpha=0.8)
            T(img, (tx, m + S(120)), desc, fit_font("semibold", S(22), desc, S(250)))
            detail = note or (f"H {data['hi']}°  L {data['lo']}°  Feels {data['feels']}°" if data["hi"] is not None
                              else f"Feels like {data['feels']}°")
            T(img, (tx, m + S(148)), detail, fit_font("regular", S(17), detail, S(250)), alpha=0.8)
        else:
            T(img, (tx, m + S(40)), "Weather", font("semibold", S(30)))
            T(img, (tx, m + S(86)), status, fit_font("regular", S(19), status, S(250)), alpha=0.8)
            if note:
                T(img, (tx, m + S(120)), note, fit_font("regular", S(17), note, S(250)), alpha=0.8)
        return img, (x - m, y - m)

    def render_timer(self, mode, snap, hover, pulse):
        secs, state, total = snap
        img = self.cards[(mode, "timer")].copy()
        S, m = self.S, self.m
        x, y, w, h = self.rect_timer
        status = {"idle": "Ready", "running": "Running", "paused": "Paused", "done": "Time's up!"}[state]
        scol = {"idle": (190, 198, 230), "running": (110, 240, 170), "paused": (255, 205, 90),
                "done": (255, 110, 140) if pulse else (255, 190, 205)}[state]
        mm, ss_ = divmod(secs, 60)
        dcol = (255, 150, 175) if (state == "done" and pulse) else (255, 255, 255)
        if not self.primary:  # compact read-only card
            T(img, (m + S(24), m + S(16)), "Timer", font("semibold", S(22)), alpha=0.9)
            T(img, (m + w - S(24), m + S(19)), status, font("regular", S(17)), fill=scol, anchor="ra")
            T(img, (m + w // 2, m + S(88)), f"{mm:02d}:{ss_:02d}", font("light", S(70)), fill=dcol, anchor="mm")
            return img, (x - m, y - m)
        T(img, (m + S(28), m + S(16)), "Timer", font("semibold", S(24)), alpha=0.95)
        T(img, (m + S(572), m + S(19)), status, font("semibold", S(18)), fill=scol, anchor="ra")
        df = font("light", S(92))
        T(img, (m + S(100), m + S(140)), f"{mm:02d}", df, fill=dcol, anchor="mm")
        T(img, (m + S(176), m + S(134)), ":", df, fill=dcol, anchor="mm", alpha=0.7)
        T(img, (m + S(252), m + S(140)), f"{ss_:02d}", df, fill=dcol, anchor="mm")
        edit = state in ("idle", "paused")
        cf = font("semibold", S(24))
        for k, label in (("min+", "+"), ("min-", "–"), ("sec+", "+"), ("sec-", "–")):
            self._chip(img, self.tl[k], label, cf, hover == "t:" + k, edit)
        label, cols = {"idle": ("Start", GREEN), "paused": ("Resume", GREEN), "running": ("Pause", AMBER),
                       "done": ("Stop alarm", RED)}[state]
        self._button(img, self.tl["start"], label, cols, hover == "t:start", font("semibold", S(26)))
        self._chip(img, self.tl["reset"], "Reset", font("semibold", S(22)), hover == "t:reset", state != "idle" or total != secs)
        pf = font("semibold", S(18))
        for k, val, text in PRESETS:
            self._chip(img, self.tl[k], text, pf, hover == "t:" + k, edit, active=(edit and total == val and secs == val))
        return img, (x - m, y - m)

    def render_signin(self, st):
        img = self.cards[("dim", "signin")].copy()
        S, m = self.S, self.m
        x, y, w, h = self.rect_signin
        cx = m + w // 2
        av = self.avatar
        img.paste(av, (cx - av.width // 2, m + S(42)), av)
        name = st["name"]
        T(img, (cx, m + S(262)), name, fit_font("semibold", S(40), name, S(500)), anchor="mm", shadow=S(3))
        px, py, pw, ph = self.sl["pill"]
        R = (m + px, m + py, pw, ph)
        paste_rr(img, R, ph // 2, grad(pw, ph, VIOLET))
        t = max(S(3), 2)
        paste_rr(img, (R[0] + t, R[1] + t, pw - 2 * t, ph - 2 * t), (ph - 2 * t) // 2, (247, 248, 253))
        n = st["pin_len"]
        if n == 0:
            T(img, (R[0] + S(34), R[1] + ph // 2), "PIN", font("regular", S(26)), fill=(120, 128, 160), anchor="lm")
        for i in range(min(n, 12)):
            dot(img, R[0] + S(40) + i * S(26), R[1] + ph // 2, S(7), (34, 40, 78))
        sx, sy, sw, sh = self.sl["submit"]
        hov = st["hover"] == "s:submit"
        paste_rr(img, (m + sx, m + sy, sw, sh), sh // 2, grad(sw, sh, brighten(VIOLET[1:], 40) if hov else VIOLET[1:]))
        ai = arrow_icon(S(34))
        img.paste(ai, (m + sx + (sw - ai.width) // 2, m + sy + (sh - ai.height) // 2), ai)
        if st["msg"]:
            T(img, (cx, m + S(414)), st["msg"], fit_font("regular", S(21), st["msg"], S(520)), fill=(255, 175, 185), anchor="mm")
        if st["hello"] != "off":
            hx, hy, hw, hh = self.sl["hello"]
            HR = (m + hx, m + hy, hw, hh)
            wait = st["hello"] == "wait"
            if wait:
                paste_rr(img, HR, hh // 2, grad(hw, hh, [VIOLET[1], VIOLET[2]]))
            else:
                paste_rr(img, HR, hh // 2, (255, 255, 255), 0.30 if st["hover"] == "s:hello" else 0.15)
            ring_rr(img, HR, hh // 2, max(int(self.s), 1), alpha=0.35)
            text = "Waiting for fingerprint..." if wait else "Use fingerprint"
            f = fit_font("semibold", S(21), text, hw - S(90))
            icon = fingerprint_icon(S(34))
            tw = f.getlength(text)
            x0 = HR[0] + (hw - (icon.width + S(12) + tw)) / 2
            img.paste(icon, (int(x0), HR[1] + (hh - icon.height) // 2), icon)
            T(img, (x0 + icon.width + S(12), HR[1] + hh // 2), text, f, anchor="lm")
        T(img, (cx, m + S(556)), "Press Esc to go back", font("regular", S(17)), alpha=0.5, anchor="mm")
        return img, (x - m, y - m)


# ============================================================ windows helpers ==
def get_monitors():
    """[(x, y, w, h), ...] with the primary monitor first."""
    if not IS_WIN:
        return [(0, 0, 1280, 720)]
    mons = []
    proc_t = ctypes.WINFUNCTYPE(wt.BOOL, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wt.RECT), wt.LPARAM)

    def cb(_m, _dc, rect, _lp):
        r = rect.contents
        mons.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return 1

    ctypes.windll.user32.EnumDisplayMonitors(None, None, proc_t(cb), 0)
    mons.sort(key=lambda m: (not (m[0] == 0 and m[1] == 0), m[0], m[1]))
    return mons or [(0, 0, 1280, 720)]


def keep_display_awake(on):
    if not IS_WIN:
        return
    flags = 0x80000000 | ((0x1 | 0x2) if on else 0)  # ES_CONTINUOUS | SYSTEM | DISPLAY required
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


class KeyBlocker:
    """Blocks Win key, Alt+Tab, Alt+Esc, Ctrl+Esc, Alt+F4 while locked (Ctrl+Alt+Del can't be blocked)."""

    def __init__(self):
        self.hook, self._proc = None, None

    def install(self):
        if not IS_WIN or self.hook:
            return
        user32 = ctypes.windll.user32

        class KBD(ctypes.Structure):
            _fields_ = [("vk", wt.DWORD), ("scan", wt.DWORD), ("flags", wt.DWORD),
                        ("time", wt.DWORD), ("extra", ctypes.c_size_t)]

        proc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, proc_t, ctypes.c_void_p, wt.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]

        def cb(n, wparam, lparam):
            if n >= 0:
                k = ctypes.cast(lparam, ctypes.POINTER(KBD)).contents
                alt = bool(k.flags & 0x20)
                ctrl = bool(user32.GetAsyncKeyState(0x11) & 0x8000)
                if (k.vk in (0x5B, 0x5C) or (k.vk == 0x09 and alt) or (k.vk == 0x1B and (alt or ctrl))
                        or (k.vk == 0x73 and alt)):
                    return 1
            return user32.CallNextHookEx(None, n, wparam, lparam)

        self._proc = proc_t(cb)
        self.hook = user32.SetWindowsHookExW(13, self._proc, ctypes.windll.kernel32.GetModuleHandleW(None), 0)

    def uninstall(self):
        if IS_WIN and self.hook:
            ctypes.windll.user32.UnhookWindowsHookEx(self.hook)
        self.hook = None


# ============================================================== lock screen ==
class MonitorWindow:
    """One borderless full-screen window. All pixels come from Scene; this only shows and clicks."""

    def __init__(self, owner, root, geom, wp_path, caption, index, primary):
        self.owner, self.primary = owner, primary
        x, y, w, h = geom
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.win.attributes("-topmost", True)
        self.win.configure(bg="black")
        self.win.protocol("WM_DELETE_WINDOW", lambda: None)
        self.scene = Scene(w, h, load_wallpaper(wp_path, w, h, index), primary, caption)
        self.canvas = tk.Canvas(self.win, width=w, height=h, bg="black", highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.bg_photo = {"idle": ImageTk.PhotoImage(self.scene.idle), "dim": ImageTk.PhotoImage(self.scene.dim)}
        self.bg_key = "idle"
        self.bg_item = self.canvas.create_image(0, 0, image=self.bg_photo["idle"], anchor="nw")
        self.items, self.photos, self.sig, self.hover = {}, {}, {}, None
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<Button-1>", self._click)
        self.win.bind("<Key>", owner.on_key)

    def hit(self, x, y):
        for name, (rx, ry, rw, rh) in self.scene.hits.items():
            if name.startswith("s:") and self.owner.mode != "signin":
                continue
            if rx <= x < rx + rw and ry <= y < ry + rh:
                return name
        return None

    def _motion(self, e):
        name = self.hit(e.x, e.y)
        if name != self.hover:
            self.hover = name
            self.canvas.configure(cursor="hand2" if name else "arrow")
            self.owner.refresh()

    def _click(self, e):
        name = self.hit(e.x, e.y)
        if name:
            self.owner.on_button(name)
        else:
            self.owner.wake()

    def _put(self, name, sig, make):
        if self.sig.get(name) == sig:
            return
        img, pos = make()
        photo = ImageTk.PhotoImage(img)
        if name in self.items:
            self.canvas.itemconfigure(self.items[name], image=photo, state="normal")
        else:
            self.items[name] = self.canvas.create_image(pos[0], pos[1], image=photo, anchor="nw")
        self.photos[name] = photo
        self.sig[name] = sig

    def _hide(self, name):
        if name in self.items:
            self.canvas.itemconfigure(self.items[name], state="hidden")
        self.sig.pop(name, None)

    def update(self, c):
        sc, mode = self.scene, c.mode
        key = "dim" if mode == "signin" else "idle"
        if key != self.bg_key:
            self.canvas.itemconfigure(self.bg_item, image=self.bg_photo[key])
            self.bg_key = key
            self.sig.clear()
        now, h24, hv = datetime.now(), bool(c.cfg.get("clock_24h")), self.hover
        if mode == "signin" and self.primary:
            self._hide("clock")
        else:
            self._put("clock", (key, now.strftime("%H%M"), h24), lambda: sc.render_clock(key, now, h24))
        wx = c.weather
        note = c.note if time.time() < c.note_until else ""
        self._put("weather", (key, wx.version, note, hv == "w:weather"),
                  lambda: sc.render_weather(key, wx.data, wx.status, note, hv))
        t = c.timer
        snap = (t.shown(), t.state, t.total)
        pulse = int(time.time() * 2) % 2 if t.state == "done" else 0
        thv = hv if (hv or "").startswith("t:") else None
        self._put("timer", (key, snap, thv, pulse), lambda: sc.render_timer(key, snap, thv, bool(pulse)))
        if self.primary:
            if mode == "signin":
                shv = hv if (hv or "").startswith("s:") else None
                st = {"pin_len": len(c.pin), "msg": c.msg, "hello": c.hello_state(), "hover": shv, "name": c.display_name()}
                self._put("signin", (len(c.pin), c.msg, st["hello"], shv, st["name"]), lambda: sc.render_signin(st))
            else:
                self._hide("signin")

    def set_topmost(self, flag):
        self.win.attributes("-topmost", flag)

    def keep_on_top(self):
        self.win.lift()
        self.win.attributes("-topmost", True)


class LockScreen:
    def __init__(self, root, app, on_unlock):
        self.root, self.app, self.on_unlock = root, app, on_unlock
        self.cfg, self.timer, self.weather = app.cfg, app.timer, app.weather
        self.mode, self.pin, self.msg = "idle", "", ""
        self.fails, self.locked_until, self.last_activity = 0, 0.0, time.time()
        self.closed, self.hello_busy, self.hello_done = False, False, False
        self.hello_enabled = bool(self.cfg.get("hello_enabled", True)) and app.hello_ok is not False
        self.note, self.note_until, self.open_weather = "", 0.0, False
        self.events, self._n, self._last_beep = queue.Queue(), 0, 0.0
        self.blocker = KeyBlocker()
        walls = resolve_wallpapers(self.cfg, network=False)
        self.windows = []
        for i, geom in enumerate(get_monitors()):
            path, caption = walls[0] if i == 0 else walls[1]
            self.windows.append(MonitorWindow(self, root, geom, path, caption, i, i == 0))
        self.primary = self.windows[0]
        keep_display_awake(True)
        self.blocker.install()
        self.primary.win.focus_force()
        self.refresh()
        self._tick()

    # ---- helpers -------------------------------------------------------
    def display_name(self):
        return self.cfg.get("name") or os.environ.get("USERNAME") or "User"

    def hello_state(self):
        return "off" if not self.hello_enabled else ("wait" if self.hello_busy else "idle")

    def refresh(self):
        if self.closed:
            return
        for w in self.windows:
            w.update(self)

    # ---- input ---------------------------------------------------------
    def wake(self):
        self.last_activity = time.time()
        if self.mode == "idle":
            self.mode = "signin"
            self.primary.win.focus_force()
            self.primary.canvas.focus_set()
            if self.hello_enabled and self.cfg.get("hello_auto", True) and not self.hello_done:
                self.root.after(350, self.start_hello)
        self.refresh()

    def sleep(self):
        self.mode, self.pin, self.msg, self.hello_done = "idle", "", "", False
        self.refresh()

    def on_key(self, e):
        if self.closed:
            return
        ks = e.keysym
        self.last_activity = time.time()
        if ks in ("Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Caps_Lock", "Num_Lock"):
            return
        if self.mode == "idle":
            if ks == "Escape":
                return
            self.wake()
        if ks == "Escape":
            self.sleep()
            return
        if ks in ("Return", "KP_Enter"):
            self.submit()
            return
        if ks == "BackSpace":
            self.pin = self.pin[:-1]
        elif e.char and e.char.isprintable() and len(self.pin) < 32:
            self.pin += e.char
        if time.time() >= self.locked_until:
            self.msg = ""
        self.refresh()

    def on_button(self, name):
        self.last_activity = time.time()
        t = self.timer
        if name.startswith("t:"):
            k = name[2:]
            deltas = {"min+": 60, "min-": -60, "sec+": 5, "sec-": -5}
            presets = {p[0]: p[1] for p in PRESETS}
            if k == "start":
                t.toggle()
            elif k == "reset":
                t.reset()
            elif k in deltas:
                t.adjust(deltas[k])
            elif k in presets:
                t.set_seconds(presets[k])
        elif name == "s:submit":
            self.submit()
        elif name == "s:hello":
            self.start_hello()
        elif name == "w:weather":
            self.open_weather = not self.open_weather
            self.note = "Weather opens after you unlock" if self.open_weather else "OK, Weather won't open"
            self.note_until = time.time() + 4
        self.refresh()

    # ---- PIN -----------------------------------------------------------
    def submit(self):
        now = time.time()
        if now < self.locked_until or not self.pin:
            return
        if check_pin(self.pin, self.cfg):
            self.unlock()
            return
        self.fails += 1
        self.pin = ""
        if self.fails >= MAX_FAILS:
            self.fails, self.locked_until = 0, now + LOCKOUT_SECONDS
        else:
            self.msg = "That PIN is incorrect. Try again."
        self.refresh()

    # ---- Windows Hello -------------------------------------------------
    def start_hello(self):
        if self.hello_busy or not self.hello_enabled or self.closed or self.mode != "signin":
            return
        self.hello_busy, self.msg = True, ""
        for w in self.windows:  # let the Windows Security prompt appear above the cover
            w.set_topmost(False)
        threading.Thread(target=lambda: self.events.put(("hello", hello_verify())), daemon=True).start()
        self.refresh()

    def _hello_result(self, res):
        self.hello_busy, self.hello_done = False, True
        for w in self.windows:
            w.keep_on_top()
        if res == "Verified":
            self.unlock()
            return
        gone = ("DeviceNotPresent", "NotConfiguredForUser", "DisabledByPolicy")
        text = {"RetriesExhausted": "Too many fingerprint attempts. Use your PIN.",
                "DeviceBusy": "The fingerprint reader is busy. Try again.",
                "NotConfiguredForUser": "Set up Windows Hello fingerprint in Windows Settings first.",
                "DeviceNotPresent": "No fingerprint reader found on this PC.",
                "DisabledByPolicy": "Windows Hello is disabled by policy on this PC."}
        if res in gone:
            self.hello_enabled = False
            self.app.hello_ok = False
        self.msg = "" if res == "Canceled" else text.get(res, "Fingerprint didn't work. Use your PIN.")
        self.primary.win.focus_force()
        self.last_activity = time.time()
        self.refresh()

    # ---- loop ----------------------------------------------------------
    def _tick(self):
        if self.closed:
            return
        try:
            try:
                while True:
                    kind, val = self.events.get_nowait()
                    if kind == "hello":
                        self._hello_result(val)
                        if self.closed:
                            return
            except queue.Empty:
                pass
            now = time.time()
            self._n += 1
            if self.hello_busy:
                self.last_activity = now
            elif self.mode == "signin" and now - self.last_activity > SIGNIN_IDLE_SECONDS:
                self.sleep()
            if now < self.locked_until:
                self.msg = f"Too many attempts. Try again in {int(self.locked_until - now) + 1}s."
            elif self.msg.startswith("Too many attempts"):
                self.msg = ""
            if self.timer.state == "done" and time.monotonic() - self.timer.ring_start < 20 and now - self._last_beep >= 1:
                self._last_beep = now
                beep()
            if not self.hello_busy and self._n % 4 == 0:
                for w in self.windows:
                    w.keep_on_top()
            self.refresh()
        finally:
            if not self.closed:
                self.root.after(250, self._tick)

    def unlock(self):
        if self.closed:
            return
        self.closed = True
        self.blocker.uninstall()
        keep_display_awake(False)
        for w in self.windows:
            w.win.destroy()
        self.on_unlock()


# ================================================================== settings ==
BG, PANEL, FIELD = "#0c0e1f", "#151833", "#1d2144"
ACCENT, ACCENT_H, TEXT, MUTED = "#7c5cff", "#6a49f2", "#eef0ff", "#9aa3c7"
GOOD, WARN, BAD = "#4ade80", "#fbbf24", "#f87171"
SRC_LABELS = [("bing_today", "Bing: today's picture"), ("bing_yesterday", "Bing: yesterday's picture"),
              ("bing_random", "Bing: random from the last 8 days"), ("custom", "My own image"),
              ("gradient", "Colourful gradient")]
SRC_BY_KEY, SRC_BY_LABEL = dict(SRC_LABELS), {v: k for k, v in SRC_LABELS}


def make_banner(w, h):
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    img.paste(grad(w, h, VIOLET), (0, 0), rrect_mask(w, h, h // 5))
    sheen = Image.new("RGBA", (w, h), (255, 255, 255, 0))
    sheen.putalpha(vgrad_L(w, h, 60, 0).point(lambda v: v))
    img.alpha_composite(Image.composite(sheen, Image.new("RGBA", (w, h), (0, 0, 0, 0)), rrect_mask(w, h, h // 5)))
    icon = make_app_icon(int(h * 0.62))
    img.alpha_composite(icon, (int(h * 0.22), int(h * 0.19)))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).text((int(h * 1.0), int(h * 0.40)), "DualLock", font=font("bold", int(h * 0.36)), fill=255, anchor="lm")
    ImageDraw.Draw(mask).text((int(h * 1.0), int(h * 0.72)), "A Windows 11 style lock screen for every display",
                              font=font("regular", int(h * 0.17)), fill=235, anchor="lm")
    img.paste((255, 255, 255), (0, 0), mask)
    return img


class Settings:
    def __init__(self, app):
        self.app, self.root, self.cfg = app, app.root, app.cfg
        root, cfg = self.root, self.cfg
        root.title("DualLock")
        root.geometry("900x820")
        root.minsize(860, 760)
        root.configure(fg_color=BG)
        root.protocol("WM_DELETE_WINDOW", app.close_window)
        self.banner = ctk.CTkImage(make_banner(1640, 190), size=(820, 95))
        ctk.CTkLabel(root, text="", image=self.banner).pack(padx=20, pady=(18, 4))
        self.tabs = ctk.CTkTabview(root, fg_color=PANEL, corner_radius=16, segmented_button_fg_color=FIELD,
                                   segmented_button_selected_color=ACCENT, segmented_button_selected_hover_color=ACCENT_H,
                                   segmented_button_unselected_color=FIELD, segmented_button_unselected_hover_color="#2a3065",
                                   text_color=TEXT)
        self.tabs.pack(fill="both", expand=True, padx=20, pady=(6, 0))
        for name in ("Account", "Wallpapers", "Weather", "Security"):
            self.tabs.add(name)
        self.name = tk.StringVar(value=cfg.get("name", ""))
        self.pin1, self.pin2 = tk.StringVar(), tk.StringVar()
        self.h24 = tk.BooleanVar(value=cfg.get("clock_24h", False))
        self._tab_account(self.tabs.tab("Account"))
        self._tab_wallpapers(self.tabs.tab("Wallpapers"))
        self._tab_weather(self.tabs.tab("Weather"))
        self._tab_security(self.tabs.tab("Security"))
        bar = ctk.CTkFrame(root, fg_color="transparent")
        bar.pack(fill="x", padx=20, pady=14)
        self.status = ctk.CTkLabel(bar, text="", anchor="w", justify="left", wraplength=470, text_color=MUTED, font=self.F(13))
        self.status.pack(side="left", fill="x", expand=True)
        self.button(bar, "Save & Lock now", self.save_and_lock, True, 170).pack(side="right", padx=(8, 0))
        self.button(bar, "Save", self.save, False, 110).pack(side="right")
        for i in (1, 2):
            self.refresh_preview(i)

    # ---- widget helpers --------------------------------------------------
    def F(self, size=14, weight="normal"):
        return ctk.CTkFont(family="Segoe UI", size=size, weight=weight)

    def lbl(self, parent, text, muted=False, size=14, bold=False, wrap=0, pady=(12, 2)):
        w = ctk.CTkLabel(parent, text=text, anchor="w", justify="left", wraplength=wrap,
                         text_color=MUTED if muted else TEXT, font=self.F(size, "bold" if bold else "normal"))
        w.pack(anchor="w", padx=24, pady=pady)
        return w

    def entry(self, parent, var, show=None, ph="", pack=True):
        e = ctk.CTkEntry(parent, textvariable=var, show=show, placeholder_text=ph, height=38, corner_radius=10,
                         fg_color=FIELD, border_color="#2b3160", font=self.F())
        if pack:
            e.pack(fill="x", padx=24, pady=2)
        return e

    def switch(self, parent, text, var):
        s = ctk.CTkSwitch(parent, text=text, variable=var, progress_color=ACCENT, font=self.F())
        s.pack(anchor="w", padx=24, pady=8)
        return s

    def button(self, parent, text, cmd, primary=False, width=170):
        return ctk.CTkButton(parent, text=text, command=cmd, width=width, height=38, corner_radius=10,
                             fg_color=ACCENT if primary else FIELD, hover_color=ACCENT_H if primary else "#2a3065",
                             font=self.F(14, "bold"))

    def set_status(self, text, color=MUTED):
        self.status.configure(text=text, text_color=color)

    # ---- tabs ------------------------------------------------------------
    def _tab_account(self, t):
        self.lbl(t, "Name shown on the lock screen", pady=(14, 2))
        self.entry(t, self.name, ph="Leave empty to use your Windows user name")
        self.lbl(t, "New PIN (4-12 digits)")
        self.entry(t, self.pin1, show="●")
        self.lbl(t, "Confirm PIN")
        self.entry(t, self.pin2, show="●")
        self.lbl(t, "This PIN only unlocks DualLock. It is not your Windows password. Leave both boxes empty to keep "
                    "your current PIN.", muted=True, size=13, wrap=760)
        self.switch(t, "Use a 24-hour clock", self.h24)

    def _tab_wallpapers(self, t):
        row = ctk.CTkFrame(t, fg_color="transparent")
        row.pack(fill="x", padx=4, pady=(8, 4))
        row.grid_columnconfigure((0, 1), weight=1)
        self.wp = {}
        for i, title in ((1, "Main screen"), (2, "Second screen")):
            card = ctk.CTkFrame(row, fg_color=FIELD, corner_radius=14)
            card.grid(row=0, column=i - 1, padx=8, sticky="nsew")
            ctk.CTkLabel(card, text=title, font=self.F(16, "bold"), text_color=TEXT).pack(anchor="w", padx=16, pady=(14, 6))
            src = tk.StringVar(value=SRC_BY_KEY.get(self.cfg.get(f"wp{i}_source"), SRC_LABELS[0][1]))
            path = tk.StringVar(value=self.cfg.get(f"wp{i}_path", ""))
            ctk.CTkOptionMenu(card, values=[l for _, l in SRC_LABELS], variable=src, height=36, fg_color="#2a2f62",
                              button_color=ACCENT, button_hover_color=ACCENT_H, font=self.F(), dynamic_resizing=False,
                              command=lambda _v, i=i: self.refresh_preview(i)).pack(fill="x", padx=16)
            prow = ctk.CTkFrame(card, fg_color="transparent")
            prow.pack(fill="x", padx=16, pady=(8, 0))
            pe = ctk.CTkEntry(prow, textvariable=path, placeholder_text="Picture file (for 'My own image')", height=34,
                              corner_radius=10, fg_color=BG, border_color="#2b3160", font=self.F(12))
            pe.pack(side="left", fill="x", expand=True)
            ctk.CTkButton(prow, text="Browse", width=76, height=34, corner_radius=10, fg_color="#2a2f62", hover_color="#343a78",
                          font=self.F(13, "bold"), command=lambda i=i: self.browse(i)).pack(side="left", padx=(6, 0))
            prev = ctk.CTkLabel(card, text="")
            prev.pack(padx=16, pady=14)
            self.wp[i] = {"src": src, "path": path, "preview": prev, "img": None}
        self.button(t, "Download Bing wallpapers now", self.download_bing, True, 260).pack(anchor="w", padx=12, pady=(8, 2))
        self.bing_status = self.lbl(t, "Bing's picture of the day is downloaded in the background and cached, so locking "
                                       "never waits for the internet.", muted=True, size=13, wrap=780, pady=(4, 0))

    def _tab_weather(self, t):
        cfg = self.cfg
        self.wx_on = tk.BooleanVar(value=cfg.get("weather_enabled", True))
        self.wx_mode = tk.StringVar(value="City name" if cfg.get("weather_mode") == "city" else "Windows location")
        self.wx_city = tk.StringVar(value=cfg.get("weather_city", ""))
        self.wx_unit = tk.StringVar(value="°F" if cfg.get("weather_units") == "F" else "°C")
        self.switch(t, "Show live weather on the lock screen", self.wx_on)
        self.lbl(t, "Where are you?")
        ctk.CTkSegmentedButton(t, values=["Windows location", "City name"], variable=self.wx_mode, selected_color=ACCENT,
                               selected_hover_color=ACCENT_H, unselected_color=FIELD, font=self.F()).pack(anchor="w", padx=24, pady=4)
        self.entry(t, self.wx_city, ph="City, for example Shanghai (used when 'City name' is selected)")
        self.lbl(t, "Temperature unit")
        ctk.CTkSegmentedButton(t, values=["°C", "°F"], variable=self.wx_unit, selected_color=ACCENT,
                               selected_hover_color=ACCENT_H, unselected_color=FIELD, font=self.F()).pack(anchor="w", padx=24, pady=4)
        rowb = ctk.CTkFrame(t, fg_color="transparent")
        rowb.pack(fill="x", padx=18, pady=(14, 0))
        self.button(rowb, "Check weather now", self.check_weather, True, 190).pack(side="left", padx=6)
        self.button(rowb, "Open Windows Weather app", self.open_weather_app, False, 230).pack(side="left", padx=6)
        self.wx_status = self.lbl(t, "", size=14, wrap=780, pady=(12, 0))
        self.lbl(t, "'Windows location' uses the same Windows location setting as the Weather app (Settings > Privacy & "
                    "security > Location). Windows doesn't let other programs read the Weather app's own data, so the forecast "
                    "comes from Open-Meteo. Click the weather card on the lock screen to open the Weather app after unlocking.",
                 muted=True, size=13, wrap=780)

    def _tab_security(self, t):
        cfg = self.cfg
        self.hello_on = tk.BooleanVar(value=cfg.get("hello_enabled", True))
        self.hello_auto = tk.BooleanVar(value=cfg.get("hello_auto", True))
        self.hk_text = tk.StringVar(value=cfg.get("hotkey", DEFAULT_HOTKEY))
        self.hk_on = tk.BooleanVar(value=cfg.get("hotkey_enabled", True))
        self.auto = tk.BooleanVar(value=cfg.get("autostart", False))
        self.switch(t, "Unlock with Windows Hello (fingerprint / face)", self.hello_on)
        self.switch(t, "Open the fingerprint prompt as soon as the PIN box appears", self.hello_auto)
        rowb = ctk.CTkFrame(t, fg_color="transparent")
        rowb.pack(fill="x", padx=18, pady=(2, 0))
        self.button(rowb, "Test fingerprint now", self.test_hello, False, 200).pack(side="left", padx=6)
        self.hello_status = ctk.CTkLabel(rowb, text="Checking Windows Hello...", text_color=MUTED, font=self.F(13), anchor="w")
        self.hello_status.pack(side="left", padx=10)
        self.lbl(t, "Lock shortcut", pady=(18, 2))
        self.entry(t, self.hk_text, ph="ctrl+alt+l")
        self.switch(t, "Shortcut enabled", self.hk_on)
        self.lbl(t, "Examples: ctrl+alt+l   ctrl+shift+f12   win+f1   (needs Ctrl, Alt or Win; Win+L belongs to Windows)",
                 muted=True, size=13, wrap=780, pady=(0, 2))
        self.switch(t, "Start DualLock with Windows (runs hidden in the tray)", self.auto)
        self.refresh_hello_status()

    # ---- actions -----------------------------------------------------------
    def refresh_hello_status(self):
        ok, why = self.app.hello_ok, self.app.hello_reason
        if ok is None:
            text, col = "Checking Windows Hello...", MUTED
        elif ok:
            text, col = "Windows Hello is ready on this PC", GOOD
        else:
            text, col = {"NotConfiguredForUser": "Set up a fingerprint in Windows Settings > Accounts > Sign-in options",
                         "DisabledByPolicy": "Disabled by policy on this PC"}.get(why, "No Windows Hello reader found"), WARN
        self.hello_status.configure(text=text, text_color=col)

    def test_hello(self):
        self.set_status("Touch your fingerprint reader when Windows asks...", WARN)

        def work():
            res = hello_verify()
            msg, col = ("Fingerprint verified. It will work on the lock screen.", GOOD) if res == "Verified" else (
                f"Windows Hello said: {res}", BAD)
            self.app.post(lambda: self.set_status(msg, col))
        threading.Thread(target=work, daemon=True).start()

    def browse(self, i):
        p = filedialog.askopenfilename(filetypes=[("Pictures", "*.jpg *.jpeg *.png *.bmp *.webp"), ("All files", "*.*")])
        if p:
            self.wp[i]["path"].set(p)
            self.wp[i]["src"].set(SRC_BY_KEY["custom"])
            self.refresh_preview(i)

    def refresh_preview(self, i):
        w = self.wp[i]
        src, path, pil = SRC_BY_LABEL.get(w["src"].get(), "gradient"), w["path"].get().strip(), None
        try:
            if src == "custom" and path and os.path.exists(path):
                pil = Image.open(path)
            elif src.startswith("bing"):
                imgs = bing_fetch_meta(network=False)
                if imgs:
                    p = bing_image_path(imgs[min(1 if src == "bing_yesterday" else 0, len(imgs) - 1)], download=False)
                    pil = Image.open(p) if p else None
        except Exception:
            pil = None
        pil = cover_fit((pil or aurora(512, 288, i - 1)).convert("RGB"), 512, 288)
        w["img"] = ctk.CTkImage(pil, size=(256, 144))
        w["preview"].configure(image=w["img"])

    def wp_cfg(self):
        return {f"wp{i}_source": SRC_BY_LABEL.get(self.wp[i]["src"].get(), "gradient") for i in (1, 2)}

    def download_bing(self):
        self.bing_status.configure(text="Downloading from Bing...")
        cfg = self.wp_cfg()
        cfg["wp1_source"] = cfg["wp1_source"] if cfg["wp1_source"].startswith("bing") else "bing_today"

        def work():
            msg = bing_prefetch(cfg, force=True)
            self.app.post(lambda: (self.bing_status.configure(text=msg), self.refresh_preview(1), self.refresh_preview(2)))
        threading.Thread(target=work, daemon=True).start()

    def apply_weather_form(self):
        c = self.cfg
        c["weather_enabled"] = bool(self.wx_on.get())
        c["weather_mode"] = "city" if self.wx_mode.get() == "City name" else "windows"
        c["weather_city"] = self.wx_city.get().strip()
        c["weather_units"] = "F" if self.wx_unit.get() == "°F" else "C"

    def check_weather(self):
        self.apply_weather_form()
        wx = self.app.weather
        start = wx.version
        wx.loc = None
        wx.refresh_now()
        self.wx_status.configure(text="Checking...", text_color=MUTED)

        def poll(n=0):
            if wx.version != start or n > 40:
                d = wx.data
                if d:
                    desc = weather_info(d["code"], d["is_day"])[1]
                    self.wx_status.configure(text=f"{d['city']}: {d['temp']}°{d['unit']}, {desc}", text_color=GOOD)
                else:
                    self.wx_status.configure(text=wx.status, text_color=WARN)
            else:
                self.root.after(500, lambda: poll(n + 1))
        self.root.after(500, poll)

    def open_weather_app(self):
        try:
            os.startfile("msnweather:")
        except Exception:
            messagebox.showinfo("DualLock", "Couldn't open the Windows Weather app on this PC.")

    def save(self):
        p1, p2, c = self.pin1.get(), self.pin2.get(), self.cfg
        need_pin = bool(p1 or p2 or not c.get("pin_hash"))
        if need_pin:
            if not (p1.isdigit() and 4 <= len(p1) <= 12):
                self.tabs.set("Account")
                messagebox.showerror("DualLock", "PIN must be 4-12 digits.")
                return False
            if p1 != p2:
                self.tabs.set("Account")
                messagebox.showerror("DualLock", "The two PINs don't match.")
                return False
        hk = self.hk_text.get().strip() or DEFAULT_HOTKEY
        if self.hk_on.get():
            try:
                parse_hotkey(hk)
            except ValueError as e:
                self.tabs.set("Security")
                messagebox.showerror("DualLock", str(e))
                return False
        if need_pin:
            c["pin_salt"], c["pin_hash"] = hash_pin(p1)
        c.update(self.wp_cfg())
        for i in (1, 2):
            c[f"wp{i}_path"] = self.wp[i]["path"].get().strip()
        c.update(name=self.name.get().strip(), clock_24h=bool(self.h24.get()), hello_enabled=bool(self.hello_on.get()),
                 hello_auto=bool(self.hello_auto.get()), hotkey=hk, hotkey_enabled=bool(self.hk_on.get()),
                 autostart=bool(self.auto.get()))
        self.apply_weather_form()
        save_cfg(c)
        if IS_WIN:
            try:
                set_autostart(c["autostart"])
            except Exception as e:
                messagebox.showwarning("DualLock", f"Could not change the start-with-Windows setting:\n{e}")
        self.pin1.set("")
        self.pin2.set("")
        self.set_status("Saved. " + self.app.on_saved(), GOOD)
        return True

    def save_and_lock(self):
        if self.save():
            self.app.lock_now()


# ====================================================================== app ==
class App:
    def __init__(self, root, cfg, once, background):
        self.root, self.cfg, self.once = root, cfg, once
        self.timer = TimerState(int(cfg.get("timer_seconds", 300)))
        self.weather = WeatherService(lambda: self.cfg)
        self.weather.start()
        self.hello_ok, self.hello_reason = None, ""
        self.lock, self.pending, self.restore_settings, self.quitting = None, False, False, False
        self.hk, self.tray, self.settings, self.popup = None, None, None, None
        self.q = queue.Queue()  # work handed to the Tk thread by the hotkey, tray and worker threads
        if cfg.get("hello_enabled", True):
            threading.Thread(target=self._check_hello, daemon=True).start()
        if not once:
            self.prefetch_bing()
            self.settings = Settings(self)
            self.start_tray()
            self.settings.set_status(self.apply_hotkey())
            if background and cfg.get("pin_hash"):
                root.withdraw() if self.tray else root.iconify()
        else:
            root.withdraw()
            self.lock_now()
        root.after(150, self.poll)

    # ---- plumbing ------------------------------------------------------------
    def post(self, fn):
        self.q.put(fn)

    def poll(self):
        try:
            while True:
                cmd = self.q.get_nowait()
                try:
                    if callable(cmd):
                        cmd()
                    elif cmd == "lock":
                        self.lock_now()
                    elif cmd == "settings":
                        self.show_settings()
                    elif cmd == "quit":
                        self.quit()
                        return
                except Exception:
                    pass
        except queue.Empty:
            pass
        try:
            if self.timer.tick():
                self.on_timer_done()
        finally:
            if not self.quitting:
                self.root.after(150, self.poll)

    def _check_hello(self):
        res = hello_check()
        self.hello_ok, self.hello_reason = res == "Available", res
        self.post(lambda: self.settings and self.settings.refresh_hello_status())

    def prefetch_bing(self):
        if any(str(self.cfg.get(f"wp{i}_source", "")).startswith("bing") for i in (1, 2)):
            threading.Thread(target=lambda: bing_prefetch(self.cfg), daemon=True).start()

    def on_saved(self):
        self.weather.loc = None
        self.weather.refresh_now()
        self.prefetch_bing()
        if self.cfg.get("hello_enabled", True) and self.hello_ok is None:
            threading.Thread(target=self._check_hello, daemon=True).start()
        return self.apply_hotkey()

    # ---- locking -------------------------------------------------------------
    def locked(self):
        return self.pending or (self.lock is not None and not self.lock.closed)

    def lock_now(self):
        if self.locked():
            return
        if not self.cfg.get("pin_hash"):
            self.show_settings()
            messagebox.showinfo("DualLock", "Set a PIN first, then you can lock.")
            return
        self.restore_settings = (not self.once) and self.root.state() == "normal"
        self.pending = True
        self.root.withdraw()
        self.root.after(200, self._start_lock)

    def _start_lock(self):
        self.pending = False
        self.lock = LockScreen(self.root, self, self.on_unlocked)

    def on_unlocked(self):
        open_weather = self.lock.open_weather if self.lock else False
        self.lock = None
        if open_weather and IS_WIN:
            try:
                os.startfile("msnweather:")
            except Exception:
                pass
        if self.timer.state == "done":
            self.show_timer_popup()
        if self.once:
            self.root.after(300, self.quit) if self.popup else self.quit()
        elif self.restore_settings:
            self.show_settings()

    def show_settings(self):
        if self.settings is None or self.locked():
            return
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def close_window(self):
        if self.tray:
            self.root.withdraw()
        else:
            self.quit()

    def quit(self):
        if self.locked():
            return
        self.quitting = True
        if self.hk:
            self.hk.stop()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
        self.root.destroy()

    # ---- timer alarm when the PC is unlocked -----------------------------------
    def on_timer_done(self):
        if not self.locked():
            self.show_timer_popup()

    def show_timer_popup(self):
        if self.popup is not None:
            return
        p = self.popup = tk.Toplevel(self.root)
        p.title("DualLock timer")
        p.configure(bg="#12152e")
        p.attributes("-topmost", True)
        p.resizable(False, False)
        mm, ss = divmod(self.timer.total, 60)
        tk.Label(p, text="Time's up!", font=("Segoe UI", 28, "bold"), fg="#fbbf24", bg="#12152e").pack(padx=70, pady=(30, 6))
        tk.Label(p, text=f"Your {mm}:{ss:02d} timer has finished.", font=("Segoe UI", 12), fg="#c8cdf0", bg="#12152e").pack(padx=40)

        def dismiss():
            self.popup = None
            p.destroy()
            self.timer.reset()
        tk.Button(p, text="Dismiss", command=dismiss, font=("Segoe UI", 13, "bold"), bg=ACCENT, fg="white",
                  activebackground=ACCENT_H, activeforeground="white", relief="flat", padx=30, pady=8,
                  cursor="hand2").pack(pady=26)
        p.protocol("WM_DELETE_WINDOW", dismiss)
        p.update_idletasks()
        p.geometry("+%d+%d" % ((p.winfo_screenwidth() - p.winfo_reqwidth()) // 2, (p.winfo_screenheight() - p.winfo_reqheight()) // 3))

        def ring(n=0):
            if self.popup is p and n < 20:
                beep()
                p.after(1000, lambda: ring(n + 1))
        ring()

    # ---- hotkey / tray ---------------------------------------------------------
    def apply_hotkey(self):
        if self.hk:
            self.hk.stop()
            self.hk = None
        if self.once or not self.cfg.get("hotkey_enabled", True):
            return "Shortcut is off."
        text = self.cfg.get("hotkey", DEFAULT_HOTKEY)
        try:
            mods, vk = parse_hotkey(text)
        except ValueError as e:
            return str(e)
        if not IS_WIN:
            return ""
        hk = HotkeyListener(mods, vk, lambda: self.q.put("lock"))
        hk.start()
        if not hk.ready.wait(2) or not hk.ok:
            return f"Could not use {describe_hotkey(text)}: another program already uses it. Pick a different shortcut."
        self.hk = hk
        return f"Shortcut active: {describe_hotkey(text)}"

    def start_tray(self):
        try:
            import pystray
            menu = pystray.Menu(
                pystray.MenuItem("Settings", lambda icon, item: self.q.put("settings"), default=True),
                pystray.MenuItem("Lock now", lambda icon, item: self.q.put("lock")),
                pystray.MenuItem("Quit", lambda icon, item: self.q.put("quit")))
            self.tray = pystray.Icon("DualLock", make_app_icon(64), "DualLock", menu)
            self.tray.run_detached()
        except Exception:
            self.tray = None


# ====================================================================== main ==
def main():
    if "--make-icon" in sys.argv:
        make_app_icon(256).save("DualLock.ico", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
        print("DualLock.ico written")
        return
    if not IS_WIN:
        print("DualLock only runs on Windows.")
        sys.exit(1)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixel sizes on every monitor
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()
    ctk.set_appearance_mode("dark")
    cfg = load_cfg()
    once = "--lock" in sys.argv and bool(cfg.get("pin_hash"))
    root = ctk.CTk()
    App(root, cfg, once, "--background" in sys.argv)
    root.mainloop()


if __name__ == "__main__":
    main()
