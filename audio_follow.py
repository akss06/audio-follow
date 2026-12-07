"""
Audio Follow
------------
Sends each app's sound to the speakers paired with the screen its window is on.
Drag Spotify to the monitor -> it plays on the monitor. Drag it back -> laptop speakers.

How it works (every ~1 second):
  1. List every app that has an audio session (Windows Core Audio, via pycaw).
  2. Work out which window that sound belongs to:
       - browsers: the browser window that's actually playing (reported by the
         small companion extension), most recent one wins
       - everything else: the app's focused window, else its biggest window,
         else its minimised window (minimised windows still remember their screen)
       - no window at all (closed to tray): the screen it was last seen on
  3. Switch the app to that screen's output and mic through Windows' per-app audio
     endpoint API (as EarTrumpet does). Each screen's output/mic can be picked from the
     tray; a picked Bluetooth headset falls back to the paired speakers when disconnected.
  4. If an app ignores the switch (some only change device on restart), you get a
     tray notification - or, for apps you list in "restart_to_switch", it restarts
     them automatically so they come back on the right speakers.

Usage:
  python audio_follow.py --setup     pair screens with speakers by hand (optional: new screens pair themselves)
  python audio_follow.py --console   run with live logs in the terminal (for testing)
  pythonw audio_follow.py            run silently in the system tray
  python audio_follow.py --list      just print detected screens and speakers
  python audio_follow.py --install   (re)create the Startup and desktop shortcuts
"""

import argparse
import copy
import ctypes
import gc
import json
import logging
import logging.handlers
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import winreg
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil
import win32api
import win32con
import win32event
import win32gui
import win32process
import winerror

import comtypes

# numpy's maths library would otherwise start a thread per core, each reserving its own workspace
# (~500 MB committed in all); the slide engine's small sums don't need any of them.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
import numpy as np  # noqa: E402
from comtypes import CLSCTX_ALL, GUID

try:
    from pycaw.pycaw import (AudioUtilities, IAudioSessionControl2,
                             IAudioSessionManager2, IMMDeviceEnumerator)
except ImportError:  # older/newer pycaw layouts
    from pycaw.utils import AudioUtilities
    from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
    from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
from pycaw.api.audioclient import IChannelAudioVolume
from pycaw.api.mmdeviceapi import PROPERTYKEY
from pycaw.api.policyconfig import IPolicyConfig
from pycaw.constants import CLSID_CPolicyConfigClient


# ---------------------------------------------------------------- paths & constants

FROZEN = getattr(sys, "frozen", False)   # running as the packaged AudioFollow.exe
if FROZEN:
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Everything Audio Follow writes lives in %LOCALAPPDATA%: Defender's Controlled Folder Access
# blocks unknown apps (pythonw.exe, the exe) from writing in Documents/Desktop, silently.
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or BASE_DIR, "AudioFollow")
CONFIG_PATH = os.path.join(DATA_DIR, "audio_follow_config.json")
LEGACY_CONFIG_PATH = os.path.join(BASE_DIR, "audio_follow_config.json")   # where older versions kept it
STATE_PATH = os.path.join(DATA_DIR, "audio_follow_state.json")
LOG_PATH = os.path.join(DATA_DIR, "audio_follow.log")
APP_NAME = "Audio Follow"
__version__ = "1.3.1"   # bump for every GitHub release; release tags are "v" + this

# Update notice: the newest GitHub release, checked about once a day. Only this repo's own
# release pages are ever opened, whatever the reply says.
RELEASES_API = "https://api.github.com/repos/akss06/audio-follow/releases/latest"
RELEASE_PAGES = "https://github.com/akss06/audio-follow/releases/"
UPDATE_FIRST_CHECK_SECONDS = 60
UPDATE_CHECK_SECONDS = 24 * 3600

CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
E_RENDER = 0                 # output devices
E_CAPTURE = 1                # microphones
DEVICE_STATE_ACTIVE = 0x1
DEVICE_REFRESH_SECONDS = 2   # how quickly a connected/disconnected headset is noticed
MISSING_NOTIFY_SECONDS = 30  # a screen's speaker missing this long while an app needs it -> tell the user
NEW_SCREEN_SECONDS = 4       # wait this long before pairing a new screen: its HDMI audio can appear a moment later
JUST_CONNECTED_SECONDS = 10  # Windows making a device the default this soon after it connects isn't your pick
# Endpoint property keys (lower-cased "{fmtid} pid", as pycaw stores them)
PKEY_ENUMERATOR_NAME = "{a45c254e-df1c-4efd-8020-67d146a850e0} 24"   # "HDAUDIO", "BTHENUM", ...
PKEY_PARENT_NAME = "{b3f8fa53-0004-438e-9003-51a46e139bfc} 6"        # "SOUNDPEATS Air6 HS Hands-Free"
PKEY_FRIENDLY_NAME = PROPERTYKEY(GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14)
STGM_READ = 0
SESSION_ACTIVE = 1
SESSION_EXPIRED = 2
MONITORINFOF_PRIMARY = 0x1
DISPLAY_DEVICE_ACTIVE = 0x1
DUPLICATE = "DUPLICATE|"     # key prefix for screens shown in duplicate (mirror) mode
DWMWA_CLOAKED = 14
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

# Window events (so we react the moment a window is dropped, instead of waiting for a poll)
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MOVESIZESTART = 0x000A
EVENT_SYSTEM_MOVESIZEEND = 0x000B
EVENT_SYSTEM_MINIMIZEEND = 0x0017
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
OBJID_WINDOW = 0
COALESCE_SECONDS = 0.05      # bundle a burst of window events into one check
MAX_DRAG_SECONDS = 30        # safety net if a "drag ended" event is ever missed

# "Slide sound while dragging": a playing window's sound follows it across the screens while dragged.
SLIDE_FRAME_SECONDS = 1 / 60   # where the window is gets passed to the sound this often while dragging
SLIDE_STOP_SECONDS = 6         # Pause/Quit wait this long for it to finish (starting a capture can take 5)
SLIDE_GLIDE_SECONDS = 0.06     # the sound eases toward the window's position, so a jerky mouse sounds smooth
QUIT_SECONDS = 15              # Quit/Restart wait this long for the router (twice SLIDE_STOP_SECONDS, if you paused first)
DPI_PER_MONITOR_AWARE_V2 = -4

# Windows' own UI takes focus while you use it (the volume flyout, taskbar, Start, our tray menu),
# but you're still "in" the app you came from.
SHELL_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "#32768",
                 "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland",
                 "XamlExplorerHostIslandWindow", "ControlCenterWindow"}
SHELL_EXES = {"shellexperiencehost.exe", "shellhost.exe", "startmenuexperiencehost.exe",
              "searchhost.exe", "searchapp.exe", "lockapp.exe"}

SWITCH_TRIES = 3            # a failed switch (often an app still starting up) is tried this many times,
RETRY_SECONDS = 3           # this far apart, before telling the user
STUCK_SECONDS = 4         # app still playing on the old speakers this long after a switch = stuck
EXTENSION_MAX_AGE = 75       # seconds; extension heartbeats every 30s

BROWSER_EXES = {"chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe", "opera.exe"}
# What the browser helper calls each browser (its brand name) -> the browser's program
BROWSER_BRANDS = {"google chrome": "chrome.exe", "microsoft edge": "msedge.exe", "brave": "brave.exe",
                  "vivaldi": "vivaldi.exe", "opera": "opera.exe"}


def report_from(browser, exes):
    """Is a helper report (from the browser it names) about one of these programs? Unknown names: maybe."""
    b = browser.lower()
    known = [exe for brand, exe in BROWSER_BRANDS.items() if brand in b]
    return not known or any(exe in exes for exe in known)

# When walking up from an audio process to find "its" window, stop at these.
# (Otherwise a windowless helper launched from Explorer/Steam would follow
# the Explorer/Steam window instead.)
STOP_PARENTS = {
    "explorer.exe", "svchost.exe", "services.exe", "wininit.exe", "winlogon.exe",
    "sihost.exe", "steam.exe", "steamwebhelper.exe", "epicgameslauncher.exe",
    "galaxyclient.exe", "cmd.exe", "powershell.exe", "pwsh.exe",
    "windowsterminal.exe", "conhost.exe", "python.exe", "pythonw.exe",
}
MAX_PARENT_HOPS = 4

DEFAULT_CONFIG = {
    "monitors": {},              # monitor key -> paired speaker
    "ignore": [],                # exe names to never touch, e.g. ["Discord.exe"]
    "restart_to_switch": [],     # exe names that may be auto-restarted if they ignore a switch, e.g. ["foobar2000.exe"]
    "remember_last_screen": True,
    "extension_port": 47321,     # 0 disables the browser-extension listener
    "poll_seconds": 0.5,         # only for catching apps that just started playing; moves are instant
    "check_for_updates": True,   # ask GitHub once a day whether a newer version exists
    "slide_sound": False,        # pan a playing window's sound across screens while dragging it
    "slide_pan": False,          # ...and lean it left/right toward the window on its own screen too
}

log = logging.getLogger("audio_follow")


# ---------------------------------------------------------------- config & state

config_recovered = False   # the settings file couldn't be read and was set aside (told once, in the tray)


def load_config():
    global config_recovered
    cfg = copy.deepcopy(DEFAULT_CONFIG)   # deep: screens get paired into cfg["monitors"] while running
    path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else LEGACY_CONFIG_PATH
    if not os.path.exists(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if not isinstance(saved, dict) or not isinstance(saved.get("monitors", {}), dict):
            raise ValueError("not an Audio Follow settings file")
    except (OSError, ValueError) as e:   # unreadable, or a bad hand edit (JSON errors are ValueErrors)
        # Starting anyway beats not starting at all: keep the broken file for reference, start
        # fresh (screens get paired with their speakers again by themselves) and say so.
        log.warning("Couldn't read the settings in %s (%s): starting with fresh settings", path, e)
        try:
            os.replace(path, os.path.splitext(path)[0] + ".broken.json")
        except OSError:
            pass
        try:
            save_config(cfg)
        except OSError:
            pass
        config_recovered = True
        return cfg
    cfg.update(saved)
    if path == LEGACY_CONFIG_PATH:
        try:
            save_config(cfg)   # move it to its new home; the old file is left as it was
        except OSError:
            pass
    return cfg


def _write_json(path, data):
    """Save a file so it's never left half-written (e.g. by a crash or power cut mid-save):
    write a temporary copy next to it, then swap it in, in one step."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


_config_lock = threading.RLock()  # the tray menu and the router both change and save settings


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _config_lock:
        _write_json(CONFIG_PATH, cfg)


def version_tuple(v):
    """"v1.10.0" -> (1, 10, 0), so versions compare as numbers, not text."""
    return tuple(int(n) for n in re.findall(r"\d+", v)[:3])


def latest_release():
    """The newest GitHub release as {"version", "url"}, or None if it can't be checked right now."""
    req = urllib.request.Request(RELEASES_API, headers={
        "User-Agent": f"AudioFollow/{__version__}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read(200_000))
    except (OSError, ValueError):   # offline, rate-limited, odd reply: just try again tomorrow
        return None
    tag, url = str(data.get("tag_name", "")), str(data.get("html_url", ""))
    if not version_tuple(tag) or not url.startswith(RELEASE_PAGES):
        return None
    return {"version": tag.lstrip("v"), "url": url}


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return {"last_screen": {}}   # missing or damaged: only tray picks are lost, which is fine


_state_lock = threading.RLock()  # the tray menu and the router both change and save state


def save_state(state):
    """Returns whether it was saved (most callers can shrug off a failure; sliding sound can't)."""
    try:
        with _state_lock:
            _write_json(STATE_PATH, state)
        return True
    except Exception:
        log.exception("Couldn't save state")
        return False


# ---------------------------------------------------------------- audio devices & sessions

def _enumerator():
    return comtypes.CoCreateInstance(
        CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)


def _active_endpoints(flow):
    coll = _enumerator().EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE)
    for i in range(coll.GetCount()):
        yield coll.Item(i)


def list_devices(flow=E_RENDER):
    """
    Active outputs (E_RENDER) or mics (E_CAPTURE):
    [{id, name, bluetooth, hands_free, base}] where `base` is the physical device's name,
    so a Bluetooth headset's "Headphones" output and "Headset" mic can be matched up.
    """
    out = []
    for dev in _active_endpoints(flow):
        dev_id = dev.GetId()
        # Reading all properties is ~30 ms a device, so only again when it's renamed (the name alone: ~0.1 ms).
        # Earbuds can also get their full name a moment after they connect.
        known = _device_info.get(dev_id)
        if not known or (device_name(dev) or known["name"]) != known["name"]:
            _device_info[dev_id] = _read_device(dev, dev_id)
        out.append(_device_info[dev_id])
    return out


_device_info = {}


def device_name(dev):
    """The device's name in Windows' sound settings, or None."""
    try:
        value = dev.OpenPropertyStore(STGM_READ).GetValue(PKEY_FRIENDLY_NAME)
        name = value.GetValue()
        value.clear()
        return name
    except Exception:
        return None


def _read_device(dev, dev_id):
    d = {"id": dev_id, "name": dev_id, "bluetooth": False, "hands_free": False, "base": ""}
    try:
        ad = AudioUtilities.CreateDevice(dev)
        d["name"] = ad.FriendlyName or dev_id
        props = {str(k).lower(): v for k, v in (ad.properties or {}).items()}
        enum = str(props.get(PKEY_ENUMERATOR_NAME) or "").upper()
        d["bluetooth"] = enum.startswith("BTH")    # BTHENUM = music mode, BTHHFENUM = call mode
        d["hands_free"] = enum == "BTHHFENUM"
        base = str(props.get(PKEY_PARENT_NAME) or "").strip()
        d["base"] = base.removesuffix("Hands-Free").strip()
    except Exception:
        pass
    return d


def short_device_name(d):
    """
    For the tooltip: "Headphones (SOUNDPEATS Air6 HS)" -> "SOUNDPEATS Air6 HS",
    "2 - BenQ GW2480 (AMD High Definition Audio Device)" -> "BenQ GW2480", "Speakers (Realtek(R) Audio)" -> "Speakers".
    """
    if d["bluetooth"] and d["base"]:
        return d["base"]
    return re.sub(r"^\d+\s*-\s*", "", d["name"].split(" (")[0]).strip() or d["name"]


def friendly_name(d, monitor_names=()):
    """For menus and messages: "SOUNDPEATS Air6 HS", "BenQ GW2480 speakers", "Speakers", "Microphone Array"."""
    short = short_device_name(d)
    if not d["bluetooth"] and any(n and n in _plain_name(d["name"]) for n in monitor_names):
        return f"{short} speakers"
    return short


def guess_speaker(m, outputs, default_id, monitor_names=()):
    """
    Best-guess speakers for a screen Audio Follow hasn't seen before (changeable from the tray):
    - a monitor: its own speakers. Windows names HDMI/DisplayPort audio after the monitor,
      e.g. "2 - BenQ GW2480 (AMD High Definition Audio Device)" for a "BenQ GW2480".
    - a laptop panel, or a monitor without speakers: the usual speakers (Windows' default if it's
      a normal one). Bluetooth is never guessed, since headphones come and go.
    """
    wired = [d for d in outputs if not d["bluetooth"]]
    pnps = [_pnp_code(k) for k in m.get("members", [])] or [m["pnp"]]
    for pnp in sorted(pnps, key=is_builtin_screen):   # external screens first
        name = "" if is_builtin_screen(pnp) else monitor_name(pnp).lower()
        if name:
            for d in wired:
                if name in _plain_name(d["name"]):
                    return d
    # Speakers named after a connected monitor aren't the usual speakers.
    usual = [d for d in wired if not any(n and n in _plain_name(d["name"]) for n in monitor_names)]
    for d in usual:
        if d["id"] == default_id:
            return d
    return next((d for d in usual if short_device_name(d).lower() == "speakers"), usual[0] if usual else None)


def _plain_name(name):
    """ "2 - BenQ GW2480 (AMD ...)" -> "benq gw2480 (amd ...)": drop Windows' duplicate-numbering prefix."""
    return re.sub(r"^\d+\s*-\s*", "", name).strip().lower()


def default_device_id(flow):
    try:
        return _enumerator().GetDefaultAudioEndpoint(flow, 0).GetId()   # 0 = console role
    except Exception:
        return None


def list_sessions(flow=E_RENDER):
    """
    Every app with an audio session on an output (or mic), and which device(s) it's on.
    Returns {pid: {"endpoints": set(device ids), "active": set(device ids), "sessions": [controls]}}
    """
    result = {}
    for dev in _active_endpoints(flow):
        try:
            dev_id = dev.GetId()
            mgr = dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
            mgr = mgr.QueryInterface(IAudioSessionManager2)
            sessions = mgr.GetSessionEnumerator()
        except Exception:
            continue
        for j in range(sessions.GetCount()):
            try:
                ctl = sessions.GetSession(j)
                if ctl is None:
                    continue
                ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                pid = ctl2.GetProcessId()
                state = ctl2.GetState()
            except Exception:
                continue  # multi-process or dying session
            if not pid or state == SESSION_EXPIRED:  # pid 0 = Windows system sounds
                continue
            entry = result.setdefault(pid, {"endpoints": set(), "active": set(), "sessions": []})
            entry["endpoints"].add(dev_id)
            entry["sessions"].append(ctl)
            if state == SESSION_ACTIVE:
                entry["active"].add(dev_id)
    return result


def app_channels(pid):
    """
    An app's left/right level controls: {output id: {session id: IChannelAudioVolume}}. An app can
    have several sound streams (sessions) on one output, and close and reopen them at any time.
    """
    found = {}
    for dev in _active_endpoints(E_RENDER):
        try:
            dev_id = dev.GetId()
            mgr = dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
            sessions = mgr.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
        except Exception:
            continue
        for j in range(sessions.GetCount()):
            try:
                ctl = sessions.GetSession(j)
                if ctl is None:
                    continue
                ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                if ctl2.GetProcessId() == pid:
                    found.setdefault(dev_id, {})[ctl2.GetSessionInstanceIdentifier()] =                         ctl.QueryInterface(IChannelAudioVolume)   # never ctypes.cast (see notes)
            except Exception:
                continue
    return found


def channel_levels(vol):
    return [vol.GetChannelVolume(i) for i in range(vol.GetChannelCount())]


def set_channel_levels(vol, levels):
    for i, level in enumerate(levels):
        vol.SetChannelVolume(i, min(1.0, max(0.0, level)), None)


def looks_set(levels, original, share):
    """Are these levels the original times this share (or these (left, right) shares), what sliding
    sets? Anything else was set by you or another program since, so sliding leaves it alone."""
    shares = share if isinstance(share, (tuple, list)) else (share,) * len(original)
    return len(levels) == len(original) == len(shares) and all(
        abs(c - o * s) < 1e-4 for c, o, s in zip(levels, original, shares))


def restore_channel_levels(vol: IChannelAudioVolume, original: list[float]) -> None:
    # A second-channel failure must not strand the first channel at our reduced level.
    if vol.GetChannelCount() != len(original):
        raise OSError("The audio session's channel count changed")
    for i, level in enumerate(original):
        current = vol.GetChannelVolume(i)
        if any(abs(current - level * share) < 1e-4 for share in ENGINE_LEVELS) and abs(current - level) > 1e-4:
            vol.SetChannelVolume(i, level, None)
            if abs(vol.GetChannelVolume(i) - level) > 1e-4:
                raise OSError("Windows did not restore the channel volume")


def physical_rects(hwnd):
    """
    A window's rectangle and every screen's ({\\\\.\\DISPLAYn: rect}), in real pixels. Audio Follow
    isn't DPI-aware, and with screens at different scaling (a laptop at 125% next to a monitor at
    100%) Windows would otherwise report positions that don't line up across them.
    """
    user32 = ctypes.windll.user32
    old = None
    try:
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        old = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_PER_MONITOR_AWARE_V2))
    except AttributeError:
        pass   # older Windows: positions as reported
    try:
        screens = {win32api.GetMonitorInfo(h)["Device"]: tuple(win32api.GetMonitorInfo(h)["Monitor"])
                   for h, _dc, _r in win32api.EnumDisplayMonitors(None, None)}
        return tuple(win32gui.GetWindowRect(hwnd)), screens
    finally:
        if old:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))


def _overlap(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))


def desk_mix(rect, screens, outputs, lined_up, pan=False):
    """
    How a dragged window's sound is spread over the speakers: {speaker id: (pan, share)}.
    rect: the window's (left, top, right, bottom); screens: {key: rect}; outputs: {key: speaker id};
    lined_up: True when the speakers' delays have been measured and matched (Line up speakers).
    Each speaker plays in proportion to how much of the window is on its screens (equal power, so
    the loudness stays even across the edge). Only while the window straddles screens is it also
    panned toward where its centre is (-1 far left .. 1 far right), most at halfway: on one screen
    it plays in plain stereo, like the app itself (pan=True: "Left/right follows the window", there too). Speakers that aren't lined up would sound
    doubled while both play, so then the handover at the edge is quick instead of gradual.
    """
    area, span = {}, {}
    for key, r in screens.items():
        dev = outputs.get(key)
        if dev:
            area[dev] = area.get(dev, 0) + _overlap(rect, r)
            left, right = span.get(dev, (r[0], r[2]))
            span[dev] = (min(left, r[0]), max(right, r[2]))
    total = sum(area.values())
    if not total:
        return {}
    shares = {dev: a / total for dev, a in area.items()}
    straddle = 1.0 if pan else min(1.0, 2 * (1 - max(shares.values())))   # 0 on one screen's speakers, 1 at halfway
    if not lined_up and len([s for s in shares.values() if s > 0]) > 1:
        # Hand over within 5% of halfway, each speaker measured against its strongest rival (not
        # the whole window), so the leading one always plays, even across three screens.
        top = sorted(shares.values(), reverse=True)
        shares = {dev: min(1.0, max(0.0, (s / (s + (top[1] if s == top[0] else top[0])) - 0.45) / 0.1))
                  for dev, s in shares.items()}
    cx = (rect[0] + rect[2]) / 2
    mix = {}
    for dev, s in shares.items():
        left, right = span[dev]
        pan = max(-1.0, min(1.0, 2 * (cx - left) / max(1, right - left) - 1))
        mix[dev] = (pan * straddle, math.sqrt(s))
    return mix


def pan_stereo(chunk, x0, x1, g0, g1):
    """
    A real pan of stereo sound (frames x 2 floats): toward a side, the other side's sound moves
    over instead of being turned down, so nothing in the mix is lost; it's averaged in, so a side
    never gets louder than the original. x: -1 left .. 1 right; g: this speaker's share. Both
    ramp smoothly across the chunk, from the last values to the new ones.
    """
    n = len(chunk)
    if not n:
        return chunk
    x = np.linspace(x0, x1, n, dtype=np.float32)
    g = np.linspace(g0, g1, n, dtype=np.float32)
    t = np.abs(x)
    left, right = chunk[:, 0], chunk[:, 1]
    to_left = x < 0
    out_l = np.where(to_left, (left + t * right) / (1 + t), (1 - t) * left)
    out_r = np.where(to_left, (1 - t) * right, (right + t * left) / (1 + t))
    out = np.stack([out_l * g, out_r * g], 1)
    if np.abs(out).max() > 1:      # only if the app itself went over full scale: round it off softly
        out = np.tanh(out)
    return out.astype(np.float32)


# ---------------------------------------------------------------- slide engine
# While a playing window is dragged with "Slide sound while dragging" on, the app keeps playing
# its own sound on its own speakers, turned down in small steps as the window leaves that screen,
# and Audio Follow plays a copy (Windows 11's per-process capture) on the other screens' speakers,
# by how much of the window is on each (desk_mix). Our copy is ~65 ms behind the app's own sound,
# so it never plays on the app's own speakers: handing over there would echo, or leave a gap. On
# drop it moves the app and stops ours. Measured on this setup: Windows applies a new level ~33 ms
# after asking, all at once, and exactly proportionally, so the capture's level is undone by
# dividing by it (up to 1 / ENGINE_DUCK, only once that drop shows in the sound).

ENGINE_RATE = 48000
ENGINE_DUCK = 0.003                          # the app's own level while we play it: -50 dB, inaudible
ENGINE_FADE = ENGINE_RATE // 100             # 10 ms fades where we take over and hand back
ENGINE_QUEUE = ENGINE_RATE * 30 // 1000      # sound queued per speaker (plus its line-up delay): one captured
                                             # chunk (10.7 ms) + one speaker period (10 ms) + room for jitter
ENGINE_WRITE_AHEAD = ENGINE_RATE * 25 // 1000  # of that, what's handed to the speaker; the rest we hold,
                                             # so a handback or a stall can still fade it out
ENGINE_HANDBACK_SECONDS = 0.35               # after a drop: ease to even and let a moved app reconnect
ENGINE_TAKEOVER_NS = 250e6                   # no clear sign the app went down by then: give up (normally ~30-60 ms)
ENGINE_LOST_FRAMES = ENGINE_RATE // 5        # 0.2 s of full-volume sound after taking over: the app is back up
ENGINE_SESSION_CHECK = 0.1                   # look for sound streams the app opened or reopened this often
ENGINE_RAMP = (0.875, 0.75, 0.625, 0.5, 0.375, 0.25, 0.125)   # the app's own level steps through these
                                             # (and ENGINE_DUCK), one per chunk: Windows applies each as a
                                             # jump, and one big jump clicks (measured quieter than 4 steps)
ENGINE_LEVELS = ENGINE_RAMP + (ENGINE_DUCK,)  # every share of the app's own level that sliding sets
ENGINE_SHARES = (1.0,) + ENGINE_LEVELS        # in order, from its own level down
ENGINE_FINISH_SECONDS = 1.0                  # after hand_back(): ours ends by then at the latest
ENGINE_PAN_DEPTH = 0.5                       # leaning left/right, the far side of the app's own speakers goes
                                             # down to this, never off: nothing in its stereo mix is lost
ENGINE_STEP_CHUNKS = 3                       # a level asked right after a captured chunk lands this many chunks
ENGINE_STEP_OFFSET = 64                      # and samples after that chunk's end (measured on both speakers);
                                             # sound we write reaches the speaker that much after our queue too
ENGINE_ASK_ON_TIME_NS = 2.5e6                # asked within this after the chunk ended, it lands where expected;
ENGINE_ASK_LATE_NS = 3.5e6                   # after this, a chunk later (measured: up to 3.0 / from 3.2 ms); between: wait
PROCESS_LOOPBACK_BUILD = 20348               # Windows can capture a single app from this build on
ENGINE_SUPPORTED = sys.getwindowsversion().build >= PROCESS_LOOPBACK_BUILD
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2


class IAudioCaptureClient(comtypes.IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = (
        comtypes.COMMETHOD([], comtypes.HRESULT, "GetBuffer",
                           (["out"], ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)), "data"),
                           (["out"], ctypes.POINTER(ctypes.c_uint32), "frames"),
                           (["out"], ctypes.POINTER(wintypes.DWORD), "flags"),
                           (["out"], ctypes.POINTER(ctypes.c_ulonglong), "device_position"),
                           (["out"], ctypes.POINTER(ctypes.c_ulonglong), "qpc_position")),
        comtypes.COMMETHOD([], comtypes.HRESULT, "ReleaseBuffer", (["in"], ctypes.c_uint32, "frames")),
        comtypes.COMMETHOD([], comtypes.HRESULT, "GetNextPacketSize",
                           (["out"], ctypes.POINTER(ctypes.c_uint32), "frames")),
    )


class IAudioRenderClient(comtypes.IUnknown):
    _iid_ = GUID("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")
    _methods_ = (
        comtypes.COMMETHOD([], comtypes.HRESULT, "GetBuffer", (["in"], ctypes.c_uint32, "frames"),
                           (["out"], ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)), "data")),
        comtypes.COMMETHOD([], comtypes.HRESULT, "ReleaseBuffer", (["in"], ctypes.c_uint32, "frames"),
                           (["in"], wintypes.DWORD, "flags")),
    )


class IActivateAudioInterfaceAsyncOperation(comtypes.IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = (
        comtypes.COMMETHOD([], comtypes.HRESULT, "GetActivateResult",
                           (["out"], ctypes.POINTER(ctypes.c_long), "result"),
                           (["out"], ctypes.POINTER(ctypes.POINTER(comtypes.IUnknown)), "interface")),
    )


class IActivateAudioInterfaceCompletionHandler(comtypes.IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = (
        comtypes.COMMETHOD([], comtypes.HRESULT, "ActivateCompleted",
                           (["in"], ctypes.POINTER(IActivateAudioInterfaceAsyncOperation), "operation")),
    )


class IAgileObject(comtypes.IUnknown):
    _iid_ = GUID("{94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90}")
    _methods_ = ()


class _ActivationDone(comtypes.COMObject):
    """Windows calls this (from its own thread, hence agile) once the app capture is ready."""
    _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

    def __init__(self):
        super().__init__()
        self.done = threading.Event()

    def ActivateCompleted(self, this, operation):
        self.done.set()
        return 0


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.c_void_p)]


class _PropVariantBlob(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                ("r3", ctypes.c_ushort), ("blob", _Blob)]


class _ProcessLoopbackParams(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("pid", wintypes.DWORD), ("mode", wintypes.DWORD)]


def _engine_format():
    from pycaw.api.audioclient.depend import WAVEFORMATEX
    f = WAVEFORMATEX()
    f.wFormatTag, f.nChannels, f.nSamplesPerSec = 3, 2, ENGINE_RATE     # 32-bit float stereo
    f.wBitsPerSample, f.nBlockAlign, f.nAvgBytesPerSec, f.cbSize = 32, 8, ENGINE_RATE * 8, 0
    return f


def _endpoint(flow, dev_id):
    return next(d for d in _active_endpoints(flow) if d.GetId() == dev_id)


class _Capture:
    """Sound captured as it plays: one app (and its child processes), or a microphone."""

    def __init__(self, pid=None, mic_id=None):
        from pycaw.api.audioclient import IAudioClient
        if pid is not None:
            params = _ProcessLoopbackParams(1, pid, 0)           # 1 = process loopback, 0 = include children
            pv = _PropVariantBlob()
            pv.vt = 65                                           # VT_BLOB
            pv.blob.size, pv.blob.data = ctypes.sizeof(params), ctypes.cast(ctypes.pointer(params), ctypes.c_void_p)
            done = _ActivationDone()
            op = ctypes.POINTER(IActivateAudioInterfaceAsyncOperation)()
            activate = ctypes.WinDLL("Mmdevapi.dll").ActivateAudioInterfaceAsync
            activate.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(GUID), ctypes.POINTER(_PropVariantBlob),
                                 ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(IActivateAudioInterfaceAsyncOperation))]
            activate.restype = comtypes.HRESULT
            activate("VAD\\Process_Loopback", ctypes.byref(IAudioClient._iid_), ctypes.byref(pv),
                     done.QueryInterface(IActivateAudioInterfaceCompletionHandler), ctypes.byref(op))
            if not done.done.wait(5):
                raise OSError("Windows didn't start the app capture")
            hr, unknown = op.GetActivateResult()
            if hr != 0:
                raise OSError(hr, "Windows refused the app capture")
            self.client = unknown.QueryInterface(IAudioClient)
            flags = AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        else:
            self.client = _endpoint(E_CAPTURE, mic_id).Activate(IAudioClient._iid_, CLSCTX_ALL, None).QueryInterface(IAudioClient)
            flags = AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        fmt = _engine_format()
        self.client.Initialize(AUDCLNT_SHAREMODE_SHARED,
                               flags | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY,
                               2_000_000, 0, ctypes.byref(fmt), None)
        self.event = win32event.CreateEvent(None, False, False, None)
        self.client.SetEventHandle(int(self.event))
        self.cap = self.client.GetService(ctypes.byref(IAudioCaptureClient._iid_)).QueryInterface(IAudioCaptureClient)
        self.client.Start()

    def wait(self, ms):
        win32event.WaitForSingleObject(self.event, ms)

    def read(self):
        """[(when its first frame was captured, perf_counter ns), frames] for what has arrived."""
        out = []
        while self.cap.GetNextPacketSize():
            data, frames, flags, _pos, qpc = self.cap.GetBuffer()
            if frames:
                if flags & AUDCLNT_BUFFERFLAGS_SILENT:
                    arr = np.zeros((frames, 2), np.float32)
                else:
                    arr = np.frombuffer(ctypes.string_at(data, frames * 8), np.float32).reshape(-1, 2).copy()
                out.append((qpc * 100, arr))
            self.cap.ReleaseBuffer(frames)
        return out

    def close(self):
        try:
            self.client.Stop()
        except Exception:
            pass


class _Playback:
    """Our own stream straight to one speaker (not the default), kept at a steady depth so its
    delay stays put: depth = ENGINE_QUEUE plus this speaker's line-up delay."""

    def __init__(self, dev_id, depth):
        from pycaw.api.audioclient import IAudioClient
        self.client = _endpoint(E_RENDER, dev_id).Activate(IAudioClient._iid_, CLSCTX_ALL, None).QueryInterface(IAudioClient)
        fmt = _engine_format()
        self.client.Initialize(AUDCLNT_SHAREMODE_SHARED,
                               AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY,
                               max(2_000_000, int(depth * 2 * 10_000_000 / ENGINE_RATE)), 0, ctypes.byref(fmt), None)
        self.size = self.client.GetBufferSize()
        self.out = self.client.GetService(ctypes.byref(IAudioRenderClient._iid_)).QueryInterface(IAudioRenderClient)
        self.depth = depth
        self.pending = np.zeros((0, 2), np.float32)
        self.started = False
        self.after_gap = False          # the next sound fades in (it follows silence we filled)
        self.peak = 0.0                 # loudest sample we sent (to check each speaker really plays)
        self.dropouts = self.filled = self.trimmed = 0

    def queued(self):
        return self.client.GetCurrentPadding() + len(self.pending)

    def push(self, frames):
        self.pending = np.concatenate([self.pending, frames]) if len(self.pending) else frames

    def push_sound(self, frames):
        """The app's sound (not filler silence): fades in if it follows a gap, so it never clicks."""
        if self.after_gap and len(frames):
            ramp = np.clip(np.arange(len(frames)) / ENGINE_FADE, 0, 1).astype(np.float32)
            frames = frames * ramp[:, None]
            self.after_gap = False
        if len(frames):
            self.peak = max(self.peak, float(np.abs(frames).max()))
        self.push(frames)

    def fade_out(self):
        """End our sound within 10 ms: fade what we still hold and drop the rest (it's older than
        what the app is about to play itself, so playing it would sound doubled)."""
        held = self.pending[:ENGINE_FADE]
        ramp = np.clip(1 - (np.arange(len(held)) + 1) / max(1, len(held)), 0, 1).astype(np.float32)
        self.pending = held * ramp[:, None]

    def steady(self, playing):
        """Top up with silence if it ran low (the app paused, or a hiccup), trim if it ran long
        (the speakers' clocks drift apart): the delay, and so the line-up, stays the same."""
        q = self.queued()
        # Before our sound starts it's only silence, so keep it exactly at depth: the sound then
        # starts with the full delay (and margin). While playing, only a real stall gets filled.
        if q < (self.depth - ENGINE_RATE * 20 // 1000 if playing else self.depth):
            if playing:          # a stall (e.g. the app reconnecting): fade out what's left, not a click
                self.fade_out()
                self.after_gap = True
                self.filled += 1
            self.push(np.zeros((self.depth - self.queued(), 2), np.float32))
        elif playing and q > self.depth + ENGINE_RATE * 25 // 1000 and len(self.pending):
            # Only while our sound plays: silence queued on purpose (the line-up's timed clicks)
            # must stay exactly as long as it is.
            cut = min(len(self.pending), q - self.depth)
            before = self.pending
            self.pending = before[cut:]
            n = min(ENGINE_FADE, cut, len(self.pending))
            if n:
                # Dropping samples corrects clock drift, but a hard splice can click.
                ramp = np.linspace(0, 1, n, dtype=np.float32)[:, None]
                self.pending[:n] = before[:n] * (1 - ramp) + self.pending[:n] * ramp
            self.trimmed += 1

    def pump(self, playing=False):
        pad = self.client.GetCurrentPadding()
        if self.started and pad == 0 and playing:
            self.dropouts += 1
        n = min(self.size - pad, len(self.pending), max(0, ENGINE_WRITE_AHEAD - pad))
        if n > 0:
            ctypes.memmove(self.out.GetBuffer(n), self.pending[:n].tobytes(), n * 8)
            self.out.ReleaseBuffer(n, 0)
            self.pending = self.pending[n:]
        if not self.started and pad + max(n, 0) >= min(self.depth, ENGINE_WRITE_AHEAD):
            self.client.Start()
            self.started = True

    def close(self):
        try:
            self.client.Stop()
        except Exception:
            pass


def _pro_audio_priority():
    """The scheduling Windows gives music software, so the sound never waits on other work."""
    try:
        ctypes.WinDLL("avrt").AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(wintypes.DWORD(0)))
    except OSError:
        pass


class LevelSteps:
    """
    The app's level (a share of its own) by captured-sample position. Windows applies a level asked
    for right after a captured chunk exactly ENGINE_STEP_CHUNKS chunks + ENGINE_STEP_OFFSET samples
    later, as one jump (measured; now and then a chunk later, which step_here / step_landed catch).
    So we know the level of every sample we capture, and can undo it exactly: our copy has no
    steps in it.
    """

    def __init__(self):
        self.steps = []           # [where it lands, (left, right) shares], in the order asked

    def add(self, at, shares):
        """Returns the step, to move it later (two can land at the same spot)."""
        self.steps.append([at, shares])
        return self.steps[-1]

    def level(self, n):
        """The exact (left, right) shares at each position (n: array): frames x 2. Where two land
        together, the later-asked wins."""
        out = np.ones((len(n), 2), np.float32)
        for at, shares in self.steps:
            out[n >= at] = shares
        return out


def app_share(gain):
    """The step of the app's own level nearest to the share of the sound its speakers should play."""
    return min(ENGINE_SHARES, key=lambda share: abs(share - gain))


def app_shares(gain, pan):
    """
    The app's own (left, right) level steps, for its screen's share of the sound and where the
    window leans (-1 left .. 1 right): the far side down to ENGINE_PAN_DEPTH at most. Silent only
    both together (that drop is the one checked before we boost anything).
    """
    if app_share(gain) == ENGINE_DUCK:
        return (ENGINE_DUCK, ENGINE_DUCK)
    lean = (1 - (1 - ENGINE_PAN_DEPTH) * max(0.0, pan), 1 - (1 - ENGINE_PAN_DEPTH) * max(0.0, -pan))
    return tuple(max(ENGINE_RAMP[-1], app_share(gain * side)) for side in lean)


def next_shares(now, want):
    """One step from `now` toward `want`, each side: small steps (one big jump clicks), and silent
    only both together."""
    out = []
    for cur, goal in zip(now, want):
        i = ENGINE_SHARES.index(cur)
        out.append(ENGINE_SHARES[i + 1] if goal < cur else ENGINE_SHARES[i - 1] if goal > cur else cur)
    if ENGINE_DUCK in out and out != [ENGINE_DUCK, ENGINE_DUCK]:
        out = [max(v, ENGINE_RAMP[-1]) for v in out]
    return tuple(out)


def step_here(sound, i, ratio, other=1.0):
    """
    Did the app's level step by `ratio` (new / old) at sample i of this captured sound, rather than
    by `other` (what's there if it lands a chunk later: nothing, or an earlier step that's late
    too)? Music is smooth from one sample to the next, so the right answer leaves the sound smooth
    there once undone, and the wrong one leaves a jump. Too close to call (the sound is near zero
    there, so a wrong guess barely clicks): yes, as planned.
    """
    if i < 2 or i + 2 > len(sound):
        return True
    x = sound[i - 2:i + 2].sum(1)

    def rough(y):
        return abs(y[2] - 2 * y[1] + y[0]) + abs(y[3] - 2 * y[2] + y[1])

    def undone(r):
        y = x.copy()
        y[2:] /= r
        return y

    return not rough(undone(other)) < 0.5 * rough(undone(ratio))


def step_landed(before, after):
    """
    Did the app's sound really drop to ENGINE_DUCK where we expect? `before` and `after`: the
    captured sound just before and after that spot, each with the level we think it has undone.
    If the drop hasn't landed, undoing it makes `after` ~80 times too loud: the burst this guards
    against. Music doesn't jump 18 dB within a few milliseconds.
    """
    ra = float(np.sqrt(np.mean(after ** 2))) if len(after) else 0.0
    rb = float(np.sqrt(np.mean(before ** 2))) if len(before) else 0.0
    return ra < 1e-3 or ra < 8 * rb


class SlideEngine:
    """
    Spreads one app's sound over the speakers while its window is dragged. Runs on its own thread
    (multithreaded COM, "Pro Audio" priority), woken by each captured packet (~10 ms).
    The router thread sets `mix` ({speaker id: (pan, share)}) about 60 times a second: `home`'s
    share sets the app's own level there, the other speakers (`delays`' keys) get our copy. Then it
    calls hand_back() after the drop, or stop() to end at once. Either way the app's levels are put
    back (levels: {speaker id: original levels}, written down by the router beforehand). If it
    can't be sure of the app's level, it hands back by itself and sets `fell_back`.
    """

    def __init__(self, pid, levels, delays, home=None, remember=None):
        self.pid, self.levels, self.delays, self.home = pid, dict(levels), dict(delays), home
        self.remember = remember          # (speaker id, levels) -> saved?, for speakers the app moves to
        self.mix = {}
        self.tracked = {}                 # {speaker id: {session id: control}}: the streams we turned down
        self.refused = set()              # speakers whose levels couldn't be written down: left alone
        self.restored = set()             # speakers whose levels were put back
        self.fell_back = None             # why it gave up, if it did
        self.share = (1.0, 1.0)           # the (left, right) shares of its own level the app was last asked for
        self.steps = LevelSteps()
        self.received = 0                 # captured samples so far: positions in LevelSteps
        self.watch_until = 0.0            # look for the app's streams very often until then (after a move)
        self.stats = {"took_over_ms": None, "dropouts": 0, "gaps_filled": 0, "trimmed": 0, "skipped": 0,
                      "loudest": {}}
        self.done = threading.Event()
        self._hand_back = self._stop = False
        self.thread = threading.Thread(target=self._run, name="slide engine", daemon=True)

    def start(self):
        self.thread.start()

    def hand_back(self):
        self._hand_back = True

    def stop(self):
        self._stop = True

    def _find_sessions(self) -> bool:
        """
        Turn the app down on each of its sound streams we don't cover yet: all of them at the start,
        any it opens or reopens later, and on speakers it moves to (written down first). Returns
        False if one wouldn't stay down: then we can't be sure we're the only one playing it.
        """
        for dev, sessions in app_channels(self.pid).items():
            if self.home is not None and dev != self.home:
                continue              # only its own speakers' level is ours to change
            for sid, vol in sessions.items():
                if self._stop:
                    return False
                try:
                    lv = channel_levels(vol)
                except Exception:
                    return False     # cannot establish that this stream is under our control
                if sid in self.tracked.get(dev, {}):
                    if not looks_set(lv, self.levels[dev], self.share):
                        return False
                    continue
                if self.watch_until:
                    continue          # moved: a new stream on its new speakers plays by itself (ours then stops)
                if dev not in self.levels:
                    if dev in self.refused or len(lv) != 2 or max(lv) - min(lv) > 0.001:
                        return False
                    if not (self.remember and self.remember(dev, lv)):
                        self.refused.add(dev)    # never turn anything down we couldn't put back after a crash
                        return False
                    self.levels[dev] = lv
                want = self.levels[dev]
                if not looks_set(lv, want, self.share):   # (already there: Windows kept our level for a reopened stream)
                    if len(lv) != len(want) or any(abs(a - b) > 0.001 for a, b in zip(lv, want)):
                        return False  # leave their setting alone and give up playback takeover
                    if self._stop:
                        return False
                    self.tracked.setdefault(dev, {})[sid] = vol
                    try:
                        set_channel_levels(vol, [v * s for v, s in zip(want, self.share)])
                        if not looks_set(channel_levels(vol), want, self.share):
                            return False
                    except Exception:
                        return False
                self.tracked.setdefault(dev, {})[sid] = vol
        return True

    def _put_back(self, found):
        """The original levels back on every stream that's still turned down by us (one changed since,
        by you or another program, is left as it is). Returns the speakers where nothing failed."""
        ok = set()
        for dev, sessions in found.items():
            if dev not in self.levels:
                continue
            fine = True
            for vol in sessions.values():
                try:
                    restore_channel_levels(vol, self.levels[dev])
                except Exception:
                    fine = False
            if fine:
                ok.add(dev)
        return ok

    def _set_all(self, share):
        """One step: these (left, right) shares of the app's own level on every stream we cover.
        False if one didn't take."""
        self.share = share
        for dev, sessions in self.tracked.items():
            for vol in sessions.values():
                set_channel_levels(vol, [v * s for v, s in zip(self.levels[dev], share)])
                if not looks_set(channel_levels(vol), self.levels[dev], share):
                    return False
        return True

    def _restore_all(self) -> None:
        self._put_back(self.tracked)                          # quick: the ones we know
        found = {dev: dict(sessions) for dev, sessions in self.tracked.items()}
        for dev, sessions in app_channels(self.pid).items():
            found.setdefault(dev, {}).update(sessions)
        self.restored = self._put_back(found)

    def _run(self):
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass
        _pro_audio_priority()
        switch, collecting = sys.getswitchinterval(), gc.isenabled()
        sys.setswitchinterval(0.001)    # Python lets a waiting thread in every 1 ms instead of 5,
        gc.disable()                    # and doesn't pause to tidy memory: either stalled us up to ~19 ms
        cap, outs = None, {}
        try:
            cap = _Capture(pid=self.pid)
            for dev, ms in self.delays.items():
                if self._stop:
                    return
                outs[dev] = _Playback(dev, ENGINE_QUEUE + int(ms * ENGINE_RATE / 1000))
            for o in outs.values():
                o.steady(False)
                o.pump()
            if self._stop:
                return                    # paused, quit or ended while starting: change nothing
            # Establish a real reference before touching the original. A capture that
            # starts late or stays silent must not leave the app reduced while we wait.
            deadline = time.monotonic() + ENGINE_TAKEOVER_NS / 1e9
            baseline = None
            while not self._stop and not self._hand_back and time.monotonic() < deadline:
                cap.wait(4)
                packets = cap.read()
                for o in outs.values():
                    o.steady(False)       # keep our streams fed (with silence) meanwhile
                    o.pump()
                if packets:
                    chunk = packets[-1][1]
                    rms = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) else 0.0
                    if rms > 1e-4:
                        baseline = rms
                        break
            if self._stop or self._hand_back or baseline is None:
                self.fell_back = "capture wasn't ready before takeover"
                return
            if not self._find_sessions() or not self.tracked:
                self.fell_back = "couldn't find the app's sound"
                return
            self._loop(cap, outs)
        except Exception:
            log.exception("Slide sound stopped")
        finally:
            try:
                self._restore_all()
            except Exception:
                log.exception("Couldn't put the app's levels back (the next check will)")
            for dev, o in outs.items():
                self.stats["dropouts"] += o.dropouts
                self.stats["gaps_filled"] += o.filled
                self.stats["trimmed"] += o.trimmed
                self.stats["loudest"][dev] = round(o.peak, 4)
                o.close()
            if cap:
                cap.close()
            sys.setswitchinterval(switch)
            if collecting:
                gc.enable()
            self.done.set()

    def _give_up(self, why):
        """Not sure we're the only one playing the app: hand it back (fading ours out) and let the
        usual switch on drop do the rest."""
        if not self.fell_back:
            self.fell_back = why
        self._hand_back = True

    def _loop(self, cap, outs):
        steps = self.steps
        final = None              # [step, tries]: a drop to ENGINE_DUCK, until the sound shows it landed
        checked = []              # steps already checked where they landed
        recent = np.zeros((0, 2), np.float32)   # the last captured sound, its level undone
        last = {dev: (0.0, 0.0) for dev in outs}
        first_ask, loud, finish_by = None, 0, None
        check_at = time.monotonic() + ENGINE_SESSION_CHECK
        while not self._stop:
            cap.wait(4)                                  # each captured chunk, and at least every 4 ms
            packets = cap.read()
            now = time.monotonic()
            if self._hand_back and finish_by is None:
                finish_by = now + ENGINE_FINISH_SECONDS
            if self.fell_back:
                final = None          # gave up: no more waiting on a drop, the app comes back up
            mix = {} if self.fell_back else dict(self.mix)   # (and ours fades out)
            # The app's own sound follows its screen's share of the window (and where it leans), a
            # small step per chunk.
            pan, gain = mix.get(self.home, (0.0, 0.0))
            want = (1.0, 1.0) if self.fell_back else app_shares(gain, pan)
            if packets and final is None and want != self.share:
                t_last, a_last = packets[-1]
                chunk = len(a_last)
                late = time.perf_counter_ns() - (t_last + chunk * 1e9 / ENGINE_RATE)
                if not ENGINE_ASK_ON_TIME_NS <= late <= ENGINE_ASK_LATE_NS:
                    # Right after a chunk, so we know where it lands (too close to call: the next one).
                    share = next_shares(self.share, want)
                    received = self.received + sum(len(a) for _t, a in packets)
                    at = received + ENGINE_STEP_CHUNKS * chunk + ENGINE_STEP_OFFSET + (chunk if late > ENGINE_ASK_LATE_NS else 0)
                    step = steps.add(at, share)
                    first_ask = received if first_ask is None else first_ask
                    if share == (ENGINE_DUCK, ENGINE_DUCK):
                        final = [step, 0]
                    try:
                        took = self._set_all(share)
                    except Exception:
                        took = False
                    if not took:
                        if self.fell_back:
                            return
                        self._give_up("the app's level wouldn't change")
            # (Not while a drop to ENGINE_DUCK is unconfirmed: a check takes ~5 ms.)
            if (now >= check_at or now < self.watch_until) and final is None:
                check_at = now + ENGINE_SESSION_CHECK
                if not self._find_sessions():
                    if self.fell_back:
                        return
                    self._give_up("a sound stream of the app wouldn't stay turned down")
            if not packets:
                for o in outs.values():
                    o.pump(True)
                if finish_by is not None and now > finish_by:
                    break
                continue
            arr = np.concatenate([a for _t, a in packets])
            chunk = len(packets[-1][1])
            n = np.arange(self.received, self.received + len(arr))
            self.received += len(arr)
            level = steps.level(n)
            # Windows now and then applies a step a chunk later than asked for. Check each one where
            # it should land, so the level we undo jumps where the sound really does.
            for step in steps.steps:
                if n[0] <= step[0] <= n[-1] and step[1] != (ENGINE_DUCK, ENGINE_DUCK) and step not in checked:
                    checked.append(step)
                    i, at = step[0] - int(n[0]), np.array([step[0]])
                    before, here = steps.level(at - 1)[0], steps.level(at)[0]
                    step[0] += chunk
                    late = steps.level(at)[0]          # the level there if this one lands a chunk later
                    step[0] -= chunk
                    side = int(np.argmax(np.abs(np.log(here / late))))   # judged where the two differ most
                    if here[side] != late[side] and not step_here(
                            arr[:, [side]], i, float(here[side] / before[side]), float(late[side] / before[side])):
                        step[0] += chunk     # this one's late (each lands on time or late on its own)
                        self.stats["late_steps"] = self.stats.get("late_steps", 0) + 1
                        level = steps.level(n)
            if final is not None and final[0][0] < n[-1]:
                i = max(0, final[0][0] - int(n[0]))
                before = np.concatenate([recent, arr[:i] / level[:i]])[-256:]
                if step_landed(before, arr[i:i + 256] / ENGINE_DUCK):
                    self.stats["took_over_ms"] = round((final[0][0] - first_ask) * 1000 / ENGINE_RATE, 1)   # first ask to silent
                    final = None
                else:
                    # Not there yet: expect it a chunk later, and meanwhile take this sound as still at
                    # the level before. Not then either: give up.
                    final[0][0] += chunk
                    final[1] += 1
                    self.stats["late_steps"] = self.stats.get("late_steps", 0) + 1
                    level = steps.level(n)
                    if final[1] > 1:
                        self._give_up("the app's level didn't drop where expected")
            sound = arr / level
            recent = sound[-256:]
            if self.watch_until and float(np.abs(sound).max()) > 2:
                # Moved, and already playing at full on its new speakers by itself: stop ours now
                # (what we still hold would replay the last ~65 ms over it: an echo).
                self.stats["back_at_full"] = True
                break
            if float(np.abs(sound).max()) > 2:   # still loud (e.g. a stream the app just reopened): never boost it
                self.stats["skipped"] += len(sound)
                sound = np.zeros_like(sound)
                loud += len(arr)
                if loud >= ENGINE_LOST_FRAMES:
                    self._give_up("the app's sound came back up to full volume")
            else:
                loud = 0
            for dev, o in outs.items():          # (only the other screens' speakers)
                x1, g1 = mix.get(dev, (0.0, 0.0))
                x0, g0 = last[dev]
                o.push_sound(pan_stereo(sound, x0, x1, g0, g1))
                last[dev] = (x1, g1)
                o.steady(True)
                o.pump(True)
            if finish_by is not None:
                back = self.share == (1.0, 1.0) and all(at <= n[-1] for at, _s in steps.steps)
                if (back and all(g < 1e-3 for _x, g in last.values())) or now > finish_by:
                    break
        if self._stop:
            return
        # Done: fade what we still hold, and let it play out.
        for o in outs.values():
            o.fade_out()
        end = time.monotonic() + 0.5
        while time.monotonic() < end and any(o.queued() for o in outs.values()):
            for o in outs.values():
                o.pump()
            time.sleep(0.003)


CLICK = (np.random.default_rng(7).uniform(-1, 1, 240) * np.hanning(240)).astype(np.float32)   # 5 ms noise burst


def line_up_speakers(output_ids, mic_id):
    """
    How long each speaker's sound takes to reach you ({speaker id: ms}, missing if unclear): each
    one plays a short click at a known moment and the laptop's mic times its arrival. Four rounds,
    the first only warming the speakers up; the median of the rest. Nothing from the mic is kept.
    Runs on its own thread (multithreaded COM).
    """
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except OSError:
        pass
    outs = {dev: _Playback(dev, ENGINE_QUEUE) for dev in output_ids}
    mic = _Capture(mic_id=mic_id)
    found = {dev: [] for dev in outs}
    try:
        def idle(seconds, packets=None):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                for o in outs.values():
                    o.steady(False)
                    o.pump()
                got = mic.read()
                if packets is not None:
                    packets += got
                time.sleep(0.003)

        idle(0.4)
        spacing = 0.5
        for round_no in range(4):
            asked = time.perf_counter_ns()
            when = {}
            for i, (dev, o) in enumerate(outs.items()):
                when[dev] = 0.25 + spacing * i
                o.push(np.zeros((max(0, int(when[dev] * ENGINE_RATE) - o.queued()), 2), np.float32))
                o.push(np.stack([CLICK * 0.5, CLICK * 0.5], 1))
            packets = []
            idle(0.25 + spacing * len(outs) + 0.3, packets)
            if round_no == 0 or not packets:
                continue
            arrivals = click_arrivals(packets, asked, when)
            for dev, ms in arrivals.items():
                found[dev].append(ms)
    finally:
        mic.close()
        for o in outs.values():
            o.close()
    return {dev: round(float(np.median(v)), 1) for dev, v in found.items() if len(v) >= 2}


def click_arrivals(packets, asked_ns, when):
    """From mic packets, when each speaker's click arrived, in ms after it was due ({speaker: ms}).
    Only clear ones count (a peak well above everything else in its window)."""
    sig = np.concatenate([a.mean(1) for _t, a in packets])
    times = np.concatenate([t + np.arange(len(a)) * 1e9 / ENGINE_RATE for t, a in packets])
    corr = np.abs(np.correlate(sig, CLICK, "valid"))
    times = times[:len(corr)]
    out = {}
    for dev, due in when.items():
        idx = np.where((times >= asked_ns + (due - 0.02) * 1e9) & (times < asked_ns + (due + 0.3) * 1e9))[0]
        if not len(idx):
            continue
        best = idx[np.argmax(corr[idx])]
        if corr[best] >= 8 * (np.median(corr[idx]) + 1e-12):
            out[dev] = (times[best] - asked_ns) / 1e6 - due * 1000
    return out


class PolicyConfig:
    """
    Sets an app's output or mic directly through Windows' undocumented per-app endpoint
    API (IAudioPolicyConfigFactory, as EarTrumpet does), in a few ms.
    Must be created and used on the same COM-initialised thread.
    """
    CLASS_ID = "Windows.Media.Internal.AudioPolicyConfig"
    # The interface's IID (and so its layout) changed in Windows 10 build 21390.
    IID = "{ab3d4648-e242-459f-b02f-541c70306324}"
    IID_OLD = "{2a59116d-6c4f-45e0-a74f-707e3fef9258}"
    SET_PERSISTED_DEFAULT = 25   # vtable slot: IUnknown(3) + IInspectable(3) + 19 others
    CLEAR_ALL_PERSISTED = 27     # after GetPersistedDefaultAudioEndpoint (26)
    PREFIX = "\\\\?\\SWD#MMDEVAPI#"
    SUFFIX = {E_RENDER: "#{e6327cad-dcec-4949-ae8a-991e976a79d2}",
              E_CAPTURE: "#{2eef81be-33fa-4800-9670-1cd474972c3f}"}

    def __init__(self):
        self._combase = cb = ctypes.windll.combase
        cb.WindowsCreateString.argtypes = [wintypes.LPCWSTR, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        cb.WindowsCreateString.restype = ctypes.HRESULT
        cb.WindowsDeleteString.argtypes = [ctypes.c_void_p]
        cb.RoGetActivationFactory.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        cb.RoGetActivationFactory.restype = ctypes.HRESULT

        iid = GUID(self.IID if sys.getwindowsversion().build >= 21390 else self.IID_OLD)
        self._factory = ctypes.c_void_p()
        name = self._hstring(self.CLASS_ID)
        try:
            cb.RoGetActivationFactory(name, ctypes.byref(iid), ctypes.byref(self._factory))
        finally:
            cb.WindowsDeleteString(name)
        vtbl = ctypes.cast(self._factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        self._set = ctypes.WINFUNCTYPE(
            ctypes.HRESULT, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_int, ctypes.c_void_p
        )(vtbl[self.SET_PERSISTED_DEFAULT])
        self._clear_all = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p)(vtbl[self.CLEAR_ALL_PERSISTED])
        self._defaults = None   # IPolicyConfig, for Windows' own default output; made on first use

    def set_default_output(self, device_id):
        """
        Windows' default output (what the volume slider, volume keys and speaker icon control).
        Only the console and multimedia roles: the communications one, which calls use, is left alone.
        """
        if self._defaults is None:
            self._defaults = comtypes.CoCreateInstance(CLSID_CPolicyConfigClient, IPolicyConfig, CLSCTX_ALL)
        for role in (0, 1):
            self._defaults.SetDefaultEndpoint(device_id, role)

    def reset_all_apps(self):
        """Put every app's output and mic back on Default (same as Volume mixer -> Reset)."""
        self._clear_all(self._factory)

    def _hstring(self, s):
        h = ctypes.c_void_p()
        self._combase.WindowsCreateString(s, len(s), ctypes.byref(h))
        return h

    def set_app_device(self, pid, device_id, flow=E_RENDER):
        """device_id like {0.0.0.00000000}.{guid} (output) or {0.0.1...} (mic). Raises OSError."""
        h = self._hstring(self.PREFIX + device_id + self.SUFFIX[flow])
        try:
            for role in (0, 1, 2):   # console, multimedia, communications
                self._set(self._factory, pid, flow, role, h)
        finally:
            self._combase.WindowsDeleteString(h)


# ---------------------------------------------------------------- monitors & windows

def list_monitors():
    """
    [{key, device, label, pnp, members, width, height, x, y, primary}]
    In duplicate (mirror) mode several monitors share one desktop area, so every window is on
    all of them. That area becomes one screen: key "DUPLICATE|<monitor key>|<monitor key>", pnp "".
    """
    mons = []
    for hmon, _hdc, _rect in win32api.EnumDisplayMonitors(None, None):
        info = win32api.GetMonitorInfo(hmon)
        device = info["Device"]                     # e.g. \\.\DISPLAY1
        members = []                                # [(key, pnp, label)] showing this desktop area
        for i in range(8):
            try:
                dd = win32api.EnumDisplayDevices(device, i)
            except Exception:
                break
            if dd.DeviceID and dd.StateFlags & DISPLAY_DEVICE_ACTIVE:   # e.g. MONITOR\BNQ78E5\{...}\0001
                parts = dd.DeviceID.split("\\")
                members.append((dd.DeviceID, parts[1] if len(parts) > 1 else "", dd.DeviceString or device))
        if len(members) > 1:
            key = DUPLICATE + "|".join(sorted(k for k, _, _ in members))
            pnp, label = "", "Duplicated screens"
        elif members:
            key, pnp, label = members[0]
        else:
            key, pnp, label = device, "", device
        l, t, r, b = info["Monitor"]
        mons.append({
            "key": key, "device": device, "label": label, "pnp": pnp,
            "members": [k for k, _, _ in members],
            "width": r - l, "height": b - t, "x": l, "y": t,
            "primary": bool(info["Flags"] & MONITORINFOF_PRIMARY),
        })
    return mons


def monitor_name(pnp):
    """Model name from the screen's EDID, e.g. "BenQ GW2480"; built-in laptop panels usually have none."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            rf"SYSTEM\CurrentControlSet\Enum\DISPLAY\{pnp}") as k:
            for i in range(winreg.QueryInfoKey(k)[0]):
                try:
                    with winreg.OpenKey(k, winreg.EnumKey(k, i) + r"\Device Parameters") as p:
                        edid = winreg.QueryValueEx(p, "EDID")[0]
                except OSError:
                    continue
                for o in (54, 72, 90, 108):          # the four 18-byte descriptor blocks
                    if edid[o:o + 4] == b"\0\0\0\xfc":  # 0xFC = monitor name
                        return edid[o + 5:o + 18].split(b"\n")[0].decode("ascii", "replace").strip()
    except OSError:
        pass
    return ""


def _pnp_code(monitor_key):
    """MONITOR\\BNQ78E7\\{...}\\0001 -> BNQ78E7"""
    parts = monitor_key.split("\\")
    return parts[1] if len(parts) > 1 else ""


_builtin = {}   # model code -> is it a built-in laptop panel


def is_builtin_screen(pnp):
    """Laptop panels connect internally (eDP/LVDS), which Windows reports as output technology 0x80000000."""
    if pnp not in _builtin:
        try:
            import win32com.client
            wmi = win32com.client.GetObject(r"winmgmts:root\wmi")
            for c in wmi.ExecQuery("SELECT InstanceName, VideoOutputTechnology FROM WmiMonitorConnectionParams"):
                code = c.InstanceName.split("\\")[1]   # DISPLAY\SDC4161\... -> SDC4161
                _builtin[code] = (c.VideoOutputTechnology & 0xFFFFFFFF) == 0x80000000
        except Exception:
            pass
        _builtin.setdefault(pnp, False)
    return _builtin[pnp]


def _pnp_title(pnp):
    if is_builtin_screen(pnp):
        return "Laptop screen"
    return monitor_name(pnp) or f"Screen [{pnp}]"


def screen_title(m):
    if m["key"].startswith(DUPLICATE):   # e.g. "BenQ GW2480 + Laptop screen", external first
        pnps = sorted((_pnp_code(k) for k in m["members"]), key=is_builtin_screen)
        return " + ".join(_pnp_title(p) for p in pnps)
    if not m["pnp"]:
        return m["label"]
    return _pnp_title(m["pnp"])


def describe_monitor(m):
    bits = [screen_title(m)]
    if m["pnp"]:
        bits.append(f"[{m['pnp']}]")
    bits.append(f"{m['width']}x{m['height']} at ({m['x']},{m['y']})")
    if m["primary"]:
        bits.append("- main display")
    return " ".join(bits)


def _is_cloaked(hwnd):
    """Hidden UWP shells / windows on other virtual desktops report as cloaked."""
    try:
        val = ctypes.c_int(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val))
        return val.value != 0
    except Exception:
        return False


class Win:
    __slots__ = ("hwnd", "area", "minimised", "title")

    def __init__(self, hwnd, area, minimised, title):
        self.hwnd, self.area, self.minimised, self.title = hwnd, area, minimised, title


def windows_by_pid():
    """
    Real top-level windows, including minimised ones: {pid: [Win]}
    (Windows closed to the tray are hidden, so they're not listed - the
    'remember last screen' fallback covers those.)
    """
    out = {}

    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if win32gui.GetWindow(hwnd, win32con.GW_OWNER):
                return True
            if win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOOLWINDOW:
                return True
            title = win32gui.GetWindowText(hwnd)
            if not title or _is_cloaked(hwnd):
                return True
            minimised = bool(win32gui.IsIconic(hwnd))
            if minimised:
                # size it by where it'll restore to
                l, t, r, b = win32gui.GetWindowPlacement(hwnd)[4]
            else:
                l, t, r, b = win32gui.GetWindowRect(hwnd)
            area = max(0, r - l) * max(0, b - t)
            if area:
                _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
                out.setdefault(pid, []).append(Win(hwnd, area, minimised, title))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def process_name(pid):
    try:
        return psutil.Process(pid).name()
    except Exception:
        return ""


OWN_EXE = os.path.normcase(sys.executable)


def same_program_as_us(pid):
    """Windows keeps each program file's speaker and mic, not each process's: moving another copy of
    the program we run in (pythonw.exe, for the Python version) would move our own sound too, and
    our own view of Windows' default, which then looks like a pick in the sound menu."""
    try:
        return os.path.normcase(psutil.Process(pid).exe()) == OWN_EXE
    except Exception:
        return False


def pid_chain(pid):
    """[(pid, name)] - the pid itself, then its parents (browsers play audio from a child process)."""
    chain = [(pid, process_name(pid))]
    try:
        for p in psutil.Process(pid).parents()[:MAX_PARENT_HOPS]:
            n = p.name()
            if n.lower() in STOP_PARENTS:
                break
            chain.append((p.pid, n))
    except Exception:
        pass
    return chain


def pick_window(chain_pids, wins, fg_hwnd):
    """Focused window if it's theirs, else biggest normal window, else biggest minimised one."""
    for p in chain_pids:
        lst = wins.get(p)
        if not lst:
            continue
        for w in lst:
            if w.hwnd == fg_hwnd:
                return w.hwnd
        normal = [w for w in lst if not w.minimised]
        return max(normal or lst, key=lambda w: w.area).hwnd
    return None


# ---------------------------------------------------------------- browser extension listener

class AudibleStore:
    """What the browser extension tells us: which browser windows are playing sound right now."""

    def __init__(self):
        self.lock = threading.Lock()
        self.on_update = lambda: None
        self.windows = {}      # (browser, windowId) -> {"activeTitle": ...}
        self.first_seen = {}   # (browser, windowId) -> time it started playing
        self.updated = {}      # browser -> last report time

    def update(self, payload):
        now = time.time()
        browser = str(payload.get("browser") or "browser")
        keys = set()
        with self.lock:
            for w in payload.get("windows", []):
                k = (browser, w.get("windowId"))
                keys.add(k)
                self.first_seen.setdefault(k, now)
                self.windows[k] = w
            for k in [k for k in self.windows if k[0] == browser and k not in keys]:
                del self.windows[k]
                self.first_seen.pop(k, None)
            first = browser not in self.updated
            self.updated[browser] = now
        if first:
            log.info("Browser extension connected: %s", browser)
        self.on_update()   # a tab started/stopped playing -> re-check right away

    def audible(self):
        """[(started_at, activeTitle, browser)] for fresh reports."""
        now = time.time()
        with self.lock:
            return [(self.first_seen[k], (w.get("activeTitle") or "").strip(), k[0])
                    for k, w in self.windows.items()
                    if now - self.updated.get(k[0], 0) < EXTENSION_MAX_AGE]

    def connected(self):
        """Browsers whose helper has reported recently (it checks in every 30 s)."""
        now = time.time()
        with self.lock:
            return sorted(b for b, t in self.updated.items() if now - t < EXTENSION_MAX_AGE)


def start_extension_listener(store, port):
    class Handler(BaseHTTPRequestHandler):
        def _from_extension(self):
            # Browsers stamp every request with its origin. Only extensions have chrome-extension://
            # (Chrome, Edge, Brave...), so a web page can't feed us fake "this window is playing" reports.
            origin = self.headers.get("Origin", "")
            if origin.startswith("chrome-extension://"):
                return origin
            log.debug("Ignored a report from %r (not a browser extension)", origin)
            self.send_response(403)
            self.end_headers()
            return None

        def _ok(self, origin):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_OPTIONS(self):
            origin = self._from_extension()
            if origin:
                self._ok(origin)

        def do_POST(self):
            if self.path != "/audible":
                self.send_response(404)
                self.end_headers()
                return
            origin = self._from_extension()
            if not origin:
                return
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 200_000)
                store.update(json.loads(self.rfile.read(n) or b"{}"))
            except Exception:
                pass
            self._ok(origin)

        def log_message(self, *args):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)   # localhost only
    except OSError as e:
        log.warning("Browser-extension listener couldn't start on port %s: %s", port, e)
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Listening for the browser extension on 127.0.0.1:%s", port)
    return server


# ---------------------------------------------------------------- window event hooks

_WinEventProc = ctypes.WINFUNCTYPE(
    None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
    wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)


def start_window_hooks(router):
    """
    Listen for windows being moved, dropped, restored or focused, and wake the
    router instantly. While a window is being dragged, routing waits until it's
    dropped, so no delay-based debounce is needed.
    Returns True if the hooks are running.
    """
    ready = threading.Event()
    result = {"ok": False}

    def thread():
        user32 = ctypes.windll.user32
        user32.SetWinEventHook.restype = wintypes.HANDLE
        user32.SetWinEventHook.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, _WinEventProc,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]

        def on_event(_hook, event, hwnd, id_object, id_child, _thread, _time):
            if event == EVENT_SYSTEM_MOVESIZESTART:
                router.drag_hwnd = hwnd
                router.dragging = True
                router.drag_started = time.monotonic()
                router.wake.set()   # so "Slide sound while dragging" starts right away
                return
            if event == EVENT_SYSTEM_MOVESIZEEND:
                router.dragging = False
                router.wake.set()
                return
            if event == EVENT_OBJECT_LOCATIONCHANGE and (id_object != OBJID_WINDOW or id_child != 0):
                return  # caret / cursor / child-control movement - ignore
            router.wake.set()

        proc = _WinEventProc(on_event)
        router._hook_proc = proc  # keep a reference so it isn't garbage-collected
        hooks = []
        for lo, hi in [(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
                       (EVENT_SYSTEM_MOVESIZESTART, EVENT_SYSTEM_MOVESIZEEND),
                       (EVENT_SYSTEM_MINIMIZEEND, EVENT_SYSTEM_MINIMIZEEND),
                       (EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_LOCATIONCHANGE)]:
            h = user32.SetWinEventHook(lo, hi, None, proc, 0, 0,
                                       WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)
            if h:
                hooks.append(h)
        result["ok"] = bool(hooks)
        ready.set()
        if not hooks:
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    threading.Thread(target=thread, daemon=True).start()
    ready.wait(3)
    return result["ok"]


# ---------------------------------------------------------------- restarting stubborn apps

def restart_app(pid):
    """Close an app (whole process tree) and start it again with the same command line."""
    p = psutil.Process(pid)
    name = p.name().lower()
    root = p
    while True:
        par = root.parent()
        if par and par.name().lower() == name:
            root = par
        else:
            break
    cmd, cwd = root.cmdline(), root.cwd()
    procs = [root] + root.children(recursive=True)
    for q in procs:
        try:
            q.terminate()
        except Exception:
            pass
    _gone, alive = psutil.wait_procs(procs, timeout=5)
    for q in alive:
        try:
            q.kill()
        except Exception:
            pass
    time.sleep(1)
    subprocess.Popen(cmd, cwd=cwd, close_fds=True,
                     creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)


# ---------------------------------------------------------------- the router

class Router:
    def __init__(self, store=None):
        self.store = store
        self.paused = False
        self.reset_requested = False
        self.restarting = False
        self.stop_event = threading.Event()
        self.wake = threading.Event()   # set by window events / the extension for an instant re-check
        self.dragging = False
        self.drag_started = 0.0
        self.drag_hwnd = None           # the window being dragged (set by the window hooks)
        self.slide = None               # the sound sliding with a dragged window (see _slide_step)
        self.slide_stopping = None      # (engine, exe) of one that was told to stop but is still finishing
        self.window_of = {}             # pid -> the window its sound follows, as of the last check
        self.slide_restore_at = 0.0     # last check for left/right levels to put back (see _restore_slide_journal)
        self.debounce = True            # only needed if window hooks aren't available
        self.cfg = load_config()
        self.state = load_state()
        self.state.setdefault("last_screen", {})
        self.state.setdefault("screens", {})   # monitor key -> {"output"/"input": device id} picked in the tray
        self.pending = {}       # pid -> device id seen once (debounce while dragging)
        self.routed = {}        # pid -> (device id, time we switched it)
        self.routed_in = {}     # pid -> mic id we last set for it
        self.warned = set()     # pids we've already flagged as stuck
        self.device_to_key = {} # \\.\DISPLAYn -> monitor key
        self.chains = {}        # pid -> pid_chain(pid); walking parents is ~100 ms, so do it once per process
        self.policy = None      # PolicyConfig, created on the router thread in run()
        self.mon_refresh = 0.0
        self.dev_refresh = 0.0
        self.screens = []       # [(key, title)] paired screens that are connected, left to right
        self.outputs = []       # list_devices(E_RENDER) without call-mode outputs
        self.inputs = []        # list_devices(E_CAPTURE)
        self.default_mic = None
        self.default_output = None
        self.unpaired_since = {}        # monitor key -> when a not-yet-paired screen was first seen
        self.monitor_names = []         # lower-case model names of connected monitors, for friendly names
        self.first_run = False          # set by main() when there were no settings yet
        self.targets = {}       # monitor key -> (output device, mic device) in use right now
        self.healed = {}        # monitor key -> id of the same-named device used since its paired id vanished
        self.moved_logged = {}  # paired monitor key -> new key it was matched to (log once)
        self.failed_notified = set()   # (app, device id) switches we've already told the user failed
        self.missing_since = {}        # monitor key -> when an app first wanted its missing speaker
        self.missing_notified = set()
        self.failures = {}             # (pid, flow) -> (device id, attempts, last try) for failed switches
        self.last_helper = None
        self.notify = lambda msg: log.info("NOTICE: %s", msg)
        self.on_change = lambda: None   # set by the tray to rebuild its menu and tooltip
        self.last_summary = None
        self.update = None              # {"version", "url"} when a newer release exists
        self.pinned = {}                # pid -> output we set for it explicitly (so it ignores the default)
        self.default_failed = set()     # outputs Windows refused as default (until they reconnect)
        self.expected_default = None    # the default output as we last set or saw it
        self.connected_at = {}          # output id -> when it (re)connected
        self.devices_listed = False     # True after the first device scan since start
        self.new_headphones = []        # Bluetooth outputs that just connected (see _headphones_connected)
        self.last_fg = None
        self.last_app_window = None     # the app window you were last in (not the taskbar/flyouts)

    # -- per-screen output / mic

    def choose(self, key, kind, device_id):
        """Tray pick for a screen; kind is "output" or "input". None = back to the default."""
        paired = self.paired_output(key) if kind == "output" else None
        if paired and device_id == paired["id"]:
            device_id = None
        with _state_lock:
            screen = self.state["screens"].setdefault(key, {})
            if device_id:
                screen[kind] = device_id
            else:
                screen.pop(kind, None)
            save_state(self.state)
        self.wake.set()

    def set_paused(self, paused):
        """Pausing puts every app back on Default (otherwise they'd stay on whatever we last set)."""
        self.paused = paused
        self.reset_requested = paused
        log.info("Paused" if paused else "Resumed")
        self.wake.set()
        self.on_change()   # tooltip shows "(paused)"

    def helper_status(self):
        """For the tray: is the browser helper reporting?"""
        if not self.store:
            return "Browser helper: off"
        browsers = self.store.connected()
        return f"Browser helper: connected ({', '.join(browsers)})" if browsers else "Browser helper: not connected"

    def summary(self):
        """Tray tooltip: each screen's speaker. Windows cuts tooltips at 127 characters."""
        lines = [APP_NAME + (" (paused)" if self.paused else "")]
        for key, title in self.screens:
            out = self.targets.get(key, (None, None))[0]
            name = short_device_name(out) if out else "no speaker"
            lines.append(f"{title.replace(' screen', '')}: {name}")
        text = "\n".join(lines)
        return text if len(text) <= 127 else text[:126] + "…"

    def _reset_all_apps(self):
        self.reset_requested = False
        self._slide_end(wait=True)               # finish restoring levels before changing routing
        self._restore_slide_journal(force=True)
        try:
            self.policy.reset_all_apps()
        except OSError as e:
            log.warning("Couldn't reset apps: %s", e)
            self.notify("Couldn't put apps back on their normal speakers. To do it by hand: "
                        "Settings → System → Sound → Volume mixer → Reset.")
            return
        # forget what we set, so resuming re-routes everything instead of waiting on stale entries
        self.pending.clear()
        self.routed.clear()
        self.routed_in.clear()
        self.pinned.clear()
        self.warned.clear()
        self.failures.clear()
        log.info("All apps back on Default")
        self._restore_default()

    # -- update notice

    def check_for_update(self):
        if not self.cfg.get("check_for_updates", True):
            return
        rel = latest_release()
        if not rel or version_tuple(rel["version"]) <= version_tuple(__version__):
            return
        self.update = rel
        self.on_change()   # shows "Update available" in the menu
        if self.state.get("update_notified") != rel["version"]:   # one notification per new version
            with _state_lock:
                self.state["update_notified"] = rel["version"]
                save_state(self.state)
            log.info("Update available: %s", rel["version"])
            self.notify(f"Audio Follow {rel['version']} is out. To get it, right-click the speaker icon "
                        f"→ Update available.")

    def set_update_checks(self, on):
        """Tray "Check for updates" checkbox."""
        with _config_lock:
            self.cfg["check_for_updates"] = on
            try:
                save_config(self.cfg)
            except OSError:
                log.exception("Couldn't save the update setting")
        if on:
            threading.Thread(target=self.check_for_update, daemon=True).start()
        else:
            self.update = None
        self.on_change()

    def update_loop(self):
        """Runs in its own thread: first check shortly after start, then about once a day."""
        if self.stop_event.wait(UPDATE_FIRST_CHECK_SECONDS):
            return
        while True:
            try:
                self.check_for_update()
            except Exception:
                log.exception("Update check failed")
            if self.stop_event.wait(UPDATE_CHECK_SECONDS):
                return

    def choice(self, key, kind):
        return self.state["screens"].get(key, {}).get(kind)

    def auto_mic(self, out):
        """A Bluetooth headset's own mic when it's the screen's output, otherwise the usual non-Bluetooth mic."""
        if out and out["bluetooth"] and out["base"]:
            for d in self.inputs:
                if d["bluetooth"] and d["base"] == out["base"]:
                    return d
        normal = [d for d in self.inputs if not d["bluetooth"]]
        return next((d for d in normal if d["id"] == self.default_mic), normal[0] if normal else None)

    def pairing(self, key):
        """
        The --setup entry for a screen. A duplicated pair that --setup didn't pair itself uses an
        external member's pairing (duplicating usually means watching/presenting on the big screen).
        Its tray picks are still remembered separately, under its own key.
        """
        pairs = self.cfg["monitors"]
        if key in pairs:
            return pairs[key]
        if key and key.startswith(DUPLICATE):
            members = sorted((k for k in key[len(DUPLICATE):].split("|") if k in pairs),
                             key=lambda k: is_builtin_screen(_pnp_code(k)))
            return pairs[members[0]] if members else None
        return None

    def paired_output(self, key):
        """
        The screen's paired speaker. Audio driver updates can recreate a device under a new id
        (and renumber it, "2 - BenQ" -> "3 - BenQ"), so if the id is gone, fall back to the one
        connected output with the same name.
        """
        pair = self.pairing(key)
        if not pair:
            return None
        for d in self.outputs:
            if d["id"] == pair["id"]:
                return d
        same = [d for d in self.outputs if _plain_name(d["name"]) == _plain_name(pair.get("name", ""))]
        if len(same) != 1:
            return None   # not connected (e.g. the monitor is asleep), or ambiguous
        if self.healed.get(key) != same[0]["id"]:
            self.healed[key] = same[0]["id"]
            log.info("Paired speaker %s was replaced by Windows - now using %s", pair.get("name"), same[0]["name"])
            with _config_lock:
                pair.update(id=same[0]["id"], name=same[0]["name"])   # remember it, so this is a one-off
                try:
                    save_config(self.cfg)
                except OSError:
                    log.exception("Couldn't save the updated pairing")
        return same[0]

    def _targets_for(self, key):
        outs = {d["id"]: d for d in self.outputs}
        ins = {d["id"]: d for d in self.inputs}
        # A picked device that's disconnected falls back to the paired one, and comes back on reconnect.
        out = outs.get(self.choice(key, "output")) or self.paired_output(key)
        mic = ins.get(self.choice(key, "input")) or self.auto_mic(out)
        return out, mic

    def _update_targets(self):
        keys = list(self.cfg["monitors"]) + [k for k, _ in self.screens if k not in self.cfg["monitors"]]
        targets = {key: self._targets_for(key) for key in keys}
        for key, (out, _mic) in targets.items():
            if out:   # speaker is back: a later outage gets its own notice
                self.missing_since.pop(key, None)
                self.missing_notified.discard(key)
        if targets == self.targets:
            return
        titles = dict(self.screens)
        for key, (out, mic) in targets.items():
            if self.targets.get(key) != (out, mic) and key in titles:
                log.info("%s: output %s, mic %s", titles[key],
                         out["name"] if out else "none", mic["name"] if mic else "none")
        self.targets = targets
        self.on_change()

    # -- helpers

    def _refresh_monitors(self):
        now = time.monotonic()
        if now - self.mon_refresh > 5:
            mons = list_monitors()
            moved = self._moved_screens(mons)
            for m in mons:
                m["key"] = moved.get(m["key"], m["key"])
            self._pair_new_screens(mons, now)
            self.device_to_key = {m["device"]: m["key"] for m in mons}
            screens = [(m["key"], screen_title(m)) for m in sorted(mons, key=lambda m: m["x"])
                       if self.pairing(m["key"])]
            if screens != self.screens:
                self.screens = screens
                self.on_change()
            self.mon_refresh = now

    def _pair_new_screens(self, mons, now):
        """Screens seen for the first time get a best-guess speaker, changeable from the tray."""
        names = [monitor_name(p).lower() for m in mons
                 for p in ([_pnp_code(k) for k in m["members"]] or [m["pnp"]]) if p and not is_builtin_screen(p)]
        self.monitor_names = names
        for m in mons:
            key = m["key"]
            if self.pairing(key):
                self.unpaired_since.pop(key, None)
                continue
            since = self.unpaired_since.setdefault(key, now)
            if now - since < NEW_SCREEN_SECONDS or not self.outputs:
                continue   # a just-plugged monitor's speakers can show up a moment after the picture
            usual = self.state.get("windows_default") or self.default_output   # before we moved it
            d = guess_speaker(m, self.outputs, usual, names)
            if not d:
                continue
            with _config_lock:
                self.cfg["monitors"][key] = {"label": describe_monitor(m), "id": d["id"], "name": d["name"]}
                try:
                    save_config(self.cfg)
                except OSError:
                    log.exception("Couldn't save the pairing")
            title = screen_title(m)
            log.info("Paired %s with %s", title, d["name"])
            if not self.first_run:   # on the first run the welcome message covers it
                self.notify(f"{title} will play through {friendly_name(d, names)}. To change it, right-click "
                            f"the speaker icon by the clock and pick {title} → Speakers.")

    def _moved_screens(self, mons):
        """
        {connected key: paired key} for screens that came back under a new key, e.g. the BenQ on
        another port shows up as MONITOR\\BNQ78E7\\...\\0002. Matched by model code, only when
        exactly one missing pairing and one unpaired screen share it (two identical monitors: no guess).
        """
        paired = self.cfg["monitors"]
        connected = {m["key"] for m in mons}
        missing = [k for k in paired if k not in connected]
        unpaired = [m for m in mons if m["key"] not in paired and m["pnp"]]
        moved = {}
        for m in unpaired:
            same = [k for k in missing if _pnp_code(k) == m["pnp"]]
            twins = [u for u in unpaired if u["pnp"] == m["pnp"]]
            if len(same) == 1 and len(twins) == 1:
                moved[m["key"]] = same[0]
                if self.moved_logged.get(same[0]) != m["key"]:
                    self.moved_logged[same[0]] = m["key"]
                    log.info("Screen %s is back under a new id - treating it as the paired one. "
                             "(It keeps its speakers and picks.)", m["pnp"])
        return moved

    def _refresh_devices(self):
        now = time.monotonic()
        if now - self.dev_refresh > DEVICE_REFRESH_SECONDS:
            before = {d["id"] for d in self.outputs + self.inputs}
            # Call-mode ("Hands-Free") outputs are left out: they'd always sound like a phone call.
            self.outputs = [d for d in list_devices(E_RENDER) if not d["hands_free"]]
            self.inputs = list_devices(E_CAPTURE)
            appeared = {d["id"] for d in self.outputs + self.inputs} - before
            self.default_failed -= appeared   # one Windows refused as default gets a new try when it reconnects
            for (pid, flow), f in [(k, f) for k, f in self.failures.items() if f[0] in appeared]:
                # A device that (re)connected gets fresh tries. For speakers, also forget the failed
                # switch itself, or it would count as done and never be tried again.
                del self.failures[(pid, flow)]
                if flow == E_RENDER and self.routed.get(pid, (None,))[0] == f[0]:
                    del self.routed[pid]
            self.default_mic = default_device_id(E_CAPTURE)
            self.default_output = default_device_id(E_RENDER)
            # Speakers already there when we start didn't just connect, so a sound-menu pick in the
            # first seconds after a start counts as yours.
            first = not self.devices_listed
            since = float("-inf") if first else now
            self.devices_listed = True
            if not first or self.first_run:   # headphones there at a start didn't just connect,
                # except on a brand-new install, where they should be used straight away
                self.new_headphones += [d for d in self.outputs if d["bluetooth"] and d["id"] in appeared]
            self.dev_refresh = now
            for d in self.outputs:
                self.connected_at.setdefault(d["id"], since)
            for dev_id in [i for i in self.connected_at if i not in {d["id"] for d in self.outputs}]:
                del self.connected_at[dev_id]   # disconnected: reconnecting counts as just connected
            self._adopt_default_pick(now)

    def _headphones_connected(self):
        """
        Bluetooth headphones that just connected: every screen plays on them, as Windows itself
        would. A screen's Speakers pick changes that until they next connect; while they're
        disconnected each screen uses its usual speakers.
        """
        if not self.screens:
            return   # just after a start: wait until the screens are known
        ids = {d["id"] for d in self.outputs}
        for d in [d for d in self.new_headphones if d["id"] in ids]:
            for key, _title in self.screens:
                self.choose(key, "output", d["id"])
            log.info("%s connected: every screen now plays on them", d["name"])
            with _state_lock:
                known = self.state.setdefault("known_headphones", [])
                first_time = d["id"] not in known
                if first_time:
                    known.append(d["id"])
                    save_state(self.state)
            if first_time:   # Windows shows its own "connected" popup, so only explain it once
                name = friendly_name(d, self.monitor_names)
                self.notify(f"{name} connected, so every screen now plays on them. To change a screen, "
                            f"right-click the speaker icon by the clock and pick its Speakers.")
        self.new_headphones = []

    def _adopt_default_pick(self, now):
        """
        The default output changed without us. Whatever it changed to is what Windows would be
        using without Audio Follow, so it's what Pause/Quit put back.
        If you picked it in Windows' own sound menu (the > next to the volume slider), it also
        becomes the speakers of the screen you're in, as if picked in our tray, instead of being
        undone. Not when Windows changed it itself: a device just connected, or ours went away.
        """
        new, ours = self.default_output, self.expected_default
        if not new or not ours or new == ours:
            return
        self.expected_default = new
        with _state_lock:   # Windows (or you) changed it: that's what Pause/Quit should go back to
            self.state["windows_default"] = new
            save_state(self.state)
        ids = {d["id"] for d in self.outputs}
        if new not in ids or ours not in ids or now - self.connected_at.get(new, now) < JUST_CONNECTED_SECONDS:
            return
        # Not in any window yet (e.g. just after a start): the screen you opened the sound menu on.
        key = self._active_screen() or self._cursor_screen()
        title = dict(self.screens).get(key)
        name = next(d["name"] for d in self.outputs if d["id"] == new)
        if title:
            log.info("Picked %s in Windows' sound menu: %s now plays on it", name, title)
            self.choose(key, "output", new)
        else:
            log.info("%s became the default, but not on a known screen: left as it is", name)

    def _key_for_window(self, hwnd):
        # For a minimised window this uses where it'll restore to.
        hmon = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        return self.device_to_key.get(win32api.GetMonitorInfo(hmon)["Device"])

    def _remember(self, app, key):
        if app and key and self.state["last_screen"].get(app) != key:
            with _state_lock:
                self.state["last_screen"][app] = key
                save_state(self.state)

    def _browser_window(self, chain, wins):
        """The browser window that's actually playing, per the extension (newest wins)."""
        if not self.store:
            return None
        exes = {n.lower() for _, n in chain}
        # Only this browser's own reports: a YouTube tab playing in Edge mustn't steer a silent
        # Chrome window that happens to show the same title.
        audible = [(started, title) for started, title, browser in self.store.audible()
                   if title and report_from(browser, exes)]
        chain_pids = [p for p, _ in chain]
        if not audible:
            return None
        cands = [w for p in chain_pids for w in wins.get(p, [])]
        best = None
        for started, title in audible:
            for w in cands:
                if w.title.startswith(title):
                    if best is None or started > best[0]:
                        best = (started, w.hwnd)
                    break
        return best[1] if best else None

    def _route_mic(self, pid, name, mic, now):
        """Give an app its screen's mic, retrying a failed switch a few times."""
        if self.routed_in.get(pid) == mic["id"]:
            self._settled(pid, E_CAPTURE, mic["id"])
            return
        if self._try_now(pid, E_CAPTURE, mic["id"], now) and self._switch(pid, name, mic, E_CAPTURE, now):
            self.routed_in[pid] = mic["id"]

    def _settled(self, pid, flow, tid):
        """The app is on the device it should be on: failed tries at another one no longer count,
        so picking that one again later gets fresh tries."""
        f = self.failures.get((pid, flow))
        if f and f[0] != tid:
            del self.failures[(pid, flow)]

    def _try_now(self, pid, flow, tid, now):
        """First try at a switch, or a retry of a failed one: a few seconds apart, a few times."""
        f = self.failures.get((pid, flow))
        if not f or f[0] != tid:
            return True
        return f[1] < SWITCH_TRIES and now - f[2] >= RETRY_SECONDS

    def _switch(self, pid, name, target, flow, now, tell=True):
        """One try at a switch, keeping count of failures. Only the last failed try tells the user."""
        f = self.failures.get((pid, flow))
        tries = f[1] + 1 if f and f[0] == target["id"] else 1
        ok = self._route(pid, name, target, flow, last_try=tell and tries >= SWITCH_TRIES)
        if ok:
            self.failures.pop((pid, flow), None)
        else:
            self.failures[(pid, flow)] = (target["id"], tries, now)
        return ok

    def _route(self, pid, name, target, flow=E_RENDER, last_try=True):
        start = time.perf_counter()
        arrow = "->" if flow == E_RENDER else "mic ->"
        try:
            self.policy.set_app_device(pid, target["id"], flow)
        except OSError as e:
            if not any(d["id"] == target["id"] for d in list_devices(flow)):
                # It disconnected since the last device check (e.g. earbuds turned off): re-check now
                # so the screen falls back straight away. Nothing for the user to do.
                log.info("%s disconnected before %s could switch to it", target["name"], name or "?")
                self.dev_refresh = 0.0
                self.wake.set()
                return False
            log.warning("Couldn't route %s (pid %s) %s %s: %s", name or "?", pid, arrow, target["name"], e)
            if last_try and (name, target["id"]) not in self.failed_notified:
                self.failed_notified.add((name, target["id"]))
                app = name.removesuffix(".exe") if name else "An app"
                self.notify(f"Couldn't move {app} to {friendly_name(target, self.monitor_names)}. "
                            f"Closing and reopening {app} usually fixes it.")
            return False
        log.info("%s (pid %s) %s %s (%.0f ms)", name or "?", pid, arrow, target["name"],
                 (time.perf_counter() - start) * 1000)
        return True

    def _speaker_missing(self, key, app):
        """An app wants this screen's speaker but there isn't one. Tell the user once, after a grace period."""
        titles = dict(self.screens)
        if key not in titles:
            return   # screen unplugged (e.g. laptop on the go): nothing's wrong
        since = self.missing_since.setdefault(key, time.monotonic())
        if time.monotonic() - since > MISSING_NOTIFY_SECONDS and key not in self.missing_notified:
            self.missing_notified.add(key)
            speaker = self.pairing(key).get("name", "its paired speaker")
            log.warning("%s's speaker (%s) isn't available; %s can't be switched", titles[key], speaker, app)
            self.notify(f"{titles[key]}'s speakers aren't available, so {app.removesuffix('.exe')} is "
                        f"playing somewhere else. To pick other speakers: right-click the speaker icon "
                        f"→ {titles[key]} → Speakers.")

    def _handle_stuck(self, pid, name, app, target):
        speaker = friendly_name(target, self.monitor_names)
        nice = app.removesuffix(".exe")
        restartable = {x.lower() for x in self.cfg.get("restart_to_switch", [])}
        if app.lower() in restartable and app.lower() not in BROWSER_EXES:
            log.info("%s ignored the switch - restarting it", app)
            self.notify(f"Restarting {nice} so it plays on {speaker}.")

            def do_restart():
                try:
                    restart_app(pid)
                except Exception:
                    log.exception("Restart of %s failed", app)
                    self.notify(f"Couldn't restart {nice}. Close and reopen it to move its sound.")
            threading.Thread(target=do_restart, daemon=True).start()
        else:
            log.info("%s ignored the switch to %s", app, speaker)
            self.notify(f"{nice} is still playing on its old speakers. Close and reopen {nice} "
                        f"to move it to {speaker}.")

    # -- the Windows volume slider

    def _note_foreground(self, fg):
        """Remember the app window you're in. Clicking the volume flyout or taskbar doesn't count."""
        if not fg or fg == self.last_fg:
            return
        self.last_fg = fg
        try:
            if win32gui.GetClassName(fg) in SHELL_CLASSES:
                return
            pid = win32process.GetWindowThreadProcessId(fg)[1]
        except Exception:
            return
        if pid != os.getpid() and process_name(pid).lower() not in SHELL_EXES:
            self.last_app_window = fg

    def _active_screen(self):
        hwnd = self.last_app_window
        try:
            return self._key_for_window(hwnd) if hwnd and win32gui.IsWindow(hwnd) else None
        except Exception:
            return None

    def _cursor_screen(self):
        try:
            hmon = win32api.MonitorFromPoint(win32api.GetCursorPos(), win32con.MONITOR_DEFAULTTONEAREST)
            return self.device_to_key.get(win32api.GetMonitorInfo(hmon)["Device"])
        except Exception:
            return None

    def _follow_default(self):
        """
        Make the speakers of the screen you're in Windows' default output, so the volume slider,
        volume keys and speaker icon are about what you're hearing. Apps aren't moved by this:
        each one is pinned to its own screen's speakers (see _route_output).
        """
        if self.expected_default is None:
            # At start or after Resume, before we've set it: a later change to it is then a pick,
            # even when it already was the right one and we never needed to set it.
            self.expected_default = self.default_output
        out = self.targets.get(self._active_screen(), (None, None))[0]
        if not out or out["id"] == self.default_output or out["id"] in self.default_failed:
            return
        if self.default_output and "windows_default" not in self.state:
            with _state_lock:   # Windows' own choice, for Pause/Quit (kept across restarts and crashes)
                self.state["windows_default"] = self.default_output
                save_state(self.state)
        try:
            self.policy.set_default_output(out["id"])
        except Exception as e:
            self.default_failed.add(out["id"])
            log.warning("Couldn't make %s the default output: %s", out["name"], e)
            return
        self.default_output = self.expected_default = out["id"]
        log.info("Default output -> %s (the screen you're in)", out["name"])

    def _restore_default(self):
        """Pause/Quit: Windows' default output goes back to what Windows itself would be using."""
        original = self.state.get("windows_default")
        self.expected_default = None
        if not original:
            return
        if any(d["id"] == original for d in list_devices(E_RENDER)) and original != default_device_id(E_RENDER):
            try:
                self.policy.set_default_output(original)
                log.info("Default output back to what it was")
            except Exception as e:
                log.warning("Couldn't put the default output back: %s", e)
        with _state_lock:
            self.state.pop("windows_default", None)
            save_state(self.state)

    # -- "Slide sound while dragging"

    def set_slide(self, on, key="slide_sound"):
        """Tray "Slide sound while dragging" checkbox (and "Left/right follows the window": slide_pan)."""
        with _config_lock:
            self.cfg[key] = on
            try:
                save_config(self.cfg)
            except OSError:
                log.exception("Couldn't save the slide setting")
        self.on_change()

    def _slide_journal(self, entries):
        """
        Write down left/right levels ({"app.exe|speaker id": levels}) before changing them. Windows
        keeps an app's levels per speaker, even after the app restarts, so a crash mid-drag would
        otherwise leave it leaning to one side for good. Returns whether it's safely on disk: if
        not, nothing may be turned down.
        """
        with _state_lock:
            journal = self.state.setdefault("slide_journal", {})
            new = {k: v for k, v in entries.items() if k not in journal}
            if not new:
                return True
            journal.update(new)
            if save_state(self.state):
                return True
            for k in new:
                journal.pop(k, None)
            return False

    def _slide_forget(self, keys):
        with _state_lock:
            journal = self.state.get("slide_journal", {})
            if any(k in journal for k in keys):
                for k in keys:
                    journal.pop(k, None)
                save_state(self.state)

    def _restore_slide_journal(self, force=False):
        """
        Put back levels a slide wrote down but didn't put back itself (Audio Follow closed or crashed
        mid-drag). An app that isn't running keeps its entry until it next has sound. Levels changed
        since (by you or another program) are left as they are.
        """
        if self.slide_stopping:
            engine, exe = self.slide_stopping
            if not engine.done.is_set():
                return            # it's still putting levels back itself
            self.slide_stopping = None
            self._slide_forget([f"{exe}|{d}" for d in engine.restored])
        journal = self.state.get("slide_journal")
        now = time.monotonic()
        if not journal or self.slide or (not force and now - self.slide_restore_at < 5):
            return
        self.slide_restore_at = now
        done = []
        for pid in list_sessions(E_RENDER):
            exe = process_name(pid).lower()
            if not any(k.startswith(exe + "|") for k in journal):
                continue
            for dev_id, sessions in app_channels(pid).items():
                k = f"{exe}|{dev_id}"
                if k in journal:
                    try:
                        for vol in sessions.values():
                            restore_channel_levels(vol, journal[k])
                        done.append(k)
                    except Exception:
                        pass
        if done:
            log.info("Put left/right levels back for %s", ", ".join(sorted({k.split("|")[0] for k in done})))
            self._slide_forget(done)

    def _slide_begin(self, now):
        """
        A drag just started: if something is playing in that window, write down its left/right
        levels (so nothing can be left turned down) and start the engine, which spreads its sound.
        """
        hwnd = self.drag_hwnd
        self.slide = sl = {"hwnd": hwnd, "engine": None, "phase": "drag", "mix": {}, "rect": None,
                           "last": now, "begun": now, "dropped": 0.0}
        pids = [p for p, w in self.window_of.items() if w == hwnd]
        if not pids or not ENGINE_SUPPORTED:
            return
        try:
            rect, by_device = physical_rects(hwnd)
        except Exception:
            return
        screens = {self.device_to_key[d]: r for d, r in by_device.items() if self.pairing(self.device_to_key.get(d))}
        outputs = {k: (self.targets.get(k, (None, None))[0] or {}).get("id") for k in screens}
        outputs = {k: d for k, d in outputs.items() if d}
        if not outputs:
            return
        sessions = list_sessions(E_RENDER)
        for pid in pids:
            info = sessions.get(pid)
            if not info or not info["active"]:
                continue   # not playing: nothing to hear
            try:
                streams = [(d, channel_levels(v)) for d, ss in app_channels(pid).items() for v in ss.values()]
            except Exception:
                continue
            levels = dict(streams)     # one per speaker (every stream there must match it)
            dev = next(iter(info["active"]))
            if len(levels.get(dev, [])) != 2 or any(len(lv) != 2 or max(lv) - min(lv) > 0.001 or
                                                    abs(lv[0] - levels[d][0]) > 0.001 for d, lv in streams):
                continue   # not stereo, or already uneven (your own balance, or a leftover): leave it alone
            copies = sorted(set(outputs.values()) - {dev})   # ours only plays on the other screens' speakers
            if not copies:
                return     # every screen uses the app's own speakers: nothing to slide to
            exe = process_name(pid).lower()
            if not self._slide_journal({f"{exe}|{d}": lv for d, lv in levels.items()}):   # before anything changes
                log.warning("Couldn't save %s's levels, so its sound switches on drop instead of sliding", exe)
                return
            latency = self.cfg.get("speaker_latency_ms", {})
            devs = sorted(set(outputs.values()))
            lined_up = all(d in latency for d in devs)
            # Each speaker playing ours waits for the slowest of them, so the same moment reaches you
            # from all of them. (Never to match the app's own: ours is already ~65 ms behind it.)
            delays = {d: (max(latency[x] for x in copies) - latency[d]) if lined_up else 0.0 for d in copies}
            engine = SlideEngine(pid, levels, delays, home=dev,
                                 remember=lambda d, lv, exe=exe: self._slide_journal({f"{exe}|{d}": lv}))
            sl.update(engine=engine, pid=pid, exe=exe, name=(self.chains.get(pid) or [(pid, exe)])[0][1],
                      dev=dev, screens=screens, outputs=outputs, lined_up=lined_up, rect=rect)
            sl["pan"] = self.cfg.get("slide_pan", False)
            engine.mix = sl["mix"] = desk_mix(rect, screens, outputs, lined_up, sl["pan"])
            engine.start()
            return   # one app per window; any others there switch on drop as usual

    def _slide_step(self):
        """
        "Slide sound while dragging": about 60 times a second while a playing window is dragged,
        tell the engine where the window is (desk_mix). After the drop: move the app to the new
        screen's speakers (still turned down, so the reconnect is covered), ease the sound to even
        there, then hand it back. Returns True while it's busy (the usual check waits).
        """
        now = time.monotonic()
        dragging = self.dragging and now - self.drag_started < MAX_DRAG_SECONDS
        if self.slide is None:
            if not (dragging and self.drag_hwnd and self.cfg.get("slide_sound")) or self.slide_stopping:
                return False
            self._slide_begin(now)
        sl = self.slide
        engine = sl["engine"]
        if engine is None:
            if not dragging:
                self.slide = None    # nothing was playing in that window
            return False
        if engine.done.is_set():
            self._slide_end()        # finished, gave up or couldn't start: its levels are back
            if dragging:
                self.slide = {"engine": None}   # this drag goes on without it: the app switches on drop as usual
            return False
        dt, sl["last"] = now - sl["last"], now
        if sl["phase"] == "drag":
            rect = None
            if dragging:
                try:
                    rect = physical_rects(sl["hwnd"])[0]
                except Exception:
                    pass             # the window closed
            if rect is not None:
                sl["rect"] = rect
                want = desk_mix(rect, sl["screens"], sl["outputs"], sl["lined_up"], sl["pan"])
            else:
                want = self._slide_drop(now)
        else:
            want = sl["target"]
            if sl["phase"] == "drop" and now - sl["dropped"] >= ENGINE_HANDBACK_SECONDS:
                engine.hand_back()
                sl["phase"] = "handback"
        glide = 1 - math.exp(-dt / SLIDE_GLIDE_SECONDS) if dt > 0 else 1.0
        mix = {}
        for dev in set(sl["mix"]) | set(want):
            x0, g0 = sl["mix"].get(dev, (want.get(dev, (0.0, 0.0))[0], 0.0))   # a speaker joining starts silent
            x1, g1 = want.get(dev, (x0, 0.0))                                  # one leaving fades out where it is
            mix[dev] = (x0 + (x1 - x0) * glide, g0 + (g1 - g0) * glide)
        sl["mix"] = engine.mix = mix
        return True

    def _slide_drop(self, now):
        """Dropped: the sound goes to the screen holding most of the window, even, and the app is
        moved there now, while it's still turned down."""
        sl = self.slide
        sl["phase"], sl["dropped"] = "drop", now
        rect = sl["rect"]
        key = max(sl["screens"], key=lambda k: _overlap(rect, sl["screens"][k])) if rect else None
        out = self.targets.get(key, (None, None))[0] if key else None
        sl["target"] = {sl["dev"]: (0.0, 1.0)}
        if out and out["id"] != sl["dev"]:
            sl["engine"].watch_until = now + 1.5   # turn it down on its new speakers as soon as it's there
            if self._switch(sl["pid"], sl["name"], out, E_RENDER, now, tell=False):
                self.routed[sl["pid"]] = (out["id"], now)
                self.pinned[sl["pid"]] = out["id"]
                sl["dev"], sl["target"] = out["id"], {out["id"]: (0.0, 1.0)}
            # else: hand back where it is; the usual check tries the move again
        elif out:
            sl["target"] = {out["id"]: (0.0, 1.0)}
        return sl["target"]

    def _slide_end(self, wait: bool = False) -> None:
        """Stop the engine (straight away on Pause, Quit or an error) and forget the levels it put back."""
        if wait and self.slide_stopping:
            self.slide_stopping[0].done.wait(SLIDE_STOP_SECONDS)
            self._restore_slide_journal(force=True)
        sl, self.slide = self.slide, None
        engine = sl and sl["engine"]
        if not engine:
            return
        if not engine.done.is_set():
            engine.stop()
            if not engine.done.wait(SLIDE_STOP_SECONDS if wait else 1.0):
                # Still starting (or putting levels back): keep it until it's done, and keep its
                # notes, so nothing forgets what it may still change. See _restore_slide_journal.
                log.warning("Slide sound for %s is still stopping", sl["name"])
                self.slide_stopping = (engine, sl["exe"])
                return
        self._slide_forget([f"{sl['exe']}|{d}" for d in engine.restored])
        if engine.fell_back:
            log.info("Slide sound gave up on %s (%s): it switches on drop as usual", sl["name"], engine.fell_back)
        s = engine.stats
        names = {d["id"]: friendly_name(d, self.monitor_names) for d in self.outputs}
        log.info("Slid %s: %.1f s, took over after %s ms, %d dropouts, %d gaps filled, %d trims, %d skipped, "
                 "lined up: %s, loudest: %s", sl["name"], time.monotonic() - sl["begun"], s["took_over_ms"],
                 s["dropouts"], s["gaps_filled"], s["trimmed"], s["skipped"], "yes" if sl["lined_up"] else "no",
                 ", ".join(f"{names.get(d, d)} {v}" for d, v in s.get("loudest", {}).items()))

    def line_up(self):
        """
        Tray "Line up speakers": time how long each screen's speakers take to reach you (clicks and
        the laptop mic), so sliding sound can play on two at once without sounding doubled.
        """
        devs = sorted({out["id"] for out, _mic in self.targets.values() if out})
        mic = self.auto_mic(None)
        if len(devs) < 2 or not mic:
            self.notify("Lining up needs two sets of speakers and the laptop's mic.")
            return

        def work():
            try:
                found = line_up_speakers(devs, mic["id"])
            except Exception:
                log.exception("Lining up speakers failed")
                found = {}
            if set(found) != set(devs):
                log.info("Lining up speakers: only heard %s", found)
                self.notify("Couldn't hear every speaker's clicks clearly. Turn the volume up a little and try again.")
                return
            with _config_lock:
                self.cfg["speaker_latency_ms"] = {**self.cfg.get("speaker_latency_ms", {}), **found}
                try:
                    save_config(self.cfg)
                except OSError:
                    log.exception("Couldn't save the speaker line-up")
            log.info("Lined up speakers (ms until they reach you): %s", found)
            self.notify("Speakers lined up. Sliding sound now crosses between screens without an echo.")

        threading.Thread(target=work, name="line up speakers", daemon=True).start()

    # -- main loop

    def tick(self):
        if self._slide_step():
            return  # a playing window is being dragged with "Slide sound while dragging" on
        if self.dragging and time.monotonic() - self.drag_started < MAX_DRAG_SECONDS:
            return  # wait until the window is dropped
        self._restore_slide_journal()
        self._note_foreground(win32gui.GetForegroundWindow())   # a sound-menu pick goes to the screen you're in
        self._refresh_devices()    # first: pairing a new screen needs the current speakers
        self._refresh_monitors()
        self._headphones_connected()
        self._update_targets()
        self._follow_default()
        # The menu lists every speaker and mic, so one (dis)connecting or being renamed rebuilds it
        # too, even when no screen's speakers change (e.g. headphones you've used before).
        shown = (self.summary(), self.helper_status(), [(d["id"], d["name"]) for d in self.outputs + self.inputs])
        if shown != self.last_summary:   # e.g. a speaker pick, or the browser helper (dis)connected
            self.last_summary = shown
            self.on_change()
        sessions = list_sessions(E_RENDER)
        # Apps that play or record get their mic set too, so the right one is ready before a call starts.
        pids = set(sessions) | set(list_sessions(E_CAPTURE))
        pids = {p for p in pids if p != os.getpid() and not same_program_as_us(p)}
        self._forget_gone(sessions, pids)
        if not pids:
            return
        wins = windows_by_pid()
        fg = win32gui.GetForegroundWindow()
        now = time.monotonic()

        for pid in pids:
            found = self._screen_for(pid, wins, fg)
            if not found:
                continue
            name, app, key = found
            out, mic = self.targets.get(key, (None, None))
            if mic:
                self._route_mic(pid, name, mic, now)
            if out and pid in sessions:
                self._route_output(pid, name, app, out, sessions[pid], now)
            elif pid in sessions:
                self._speaker_missing(key, app)


    def _forget_gone(self, sessions, pids):
        """
        Forget apps that stopped playing or closed. Done every check, also when nothing at all is
        playing: Windows reuses process ids, and a new app mustn't inherit a closed one's records.
        """
        for pid in [p for p in self.pending if p not in sessions]:
            del self.pending[pid]
        for pid in [p for p in self.routed if p not in sessions]:
            del self.routed[pid]
        for pid in [p for p in self.pinned if p not in sessions]:
            del self.pinned[pid]
        for k in [k for k in self.failures if k[0] not in pids]:
            del self.failures[k]
        for pid in [p for p in self.routed_in if p not in pids]:
            del self.routed_in[pid]
        for pid in [p for p in self.chains if p not in pids]:
            del self.chains[pid]   # also guards against a reused pid getting a stale chain
        for pid in [p for p in self.window_of if p not in pids]:
            del self.window_of[pid]
        self.warned &= set(sessions)

    def _screen_for(self, pid, wins, fg):
        """(process name, app name, monitor key) for an audio app, or None to leave it alone."""
        chain = self.chains.get(pid)
        if chain is None:
            chain = self.chains[pid] = pid_chain(pid)
        name = chain[0][1]
        app = chain[-1][1] or name          # top-level app, e.g. chrome.exe / Spotify.exe
        ignore = {x.lower() for x in self.cfg.get("ignore", [])}
        if name.lower() in ignore or app.lower() in ignore:
            return None
        chain_pids = [p for p, _ in chain]
        is_browser = any(n.lower() in BROWSER_EXES for _, n in chain)

        hwnd = self._browser_window(chain, wins) if is_browser else None
        if not hwnd:
            hwnd = pick_window(chain_pids, wins, fg)
        if hwnd:
            self.window_of[pid] = hwnd

        remember = self.cfg.get("remember_last_screen", True)
        key = self._key_for_window(hwnd) if hwnd else None
        if key and remember:
            self._remember(app, key)
        elif not key and remember:
            key = self.state["last_screen"].get(app)   # closed to tray etc.
        if not self.pairing(key):
            return None  # unpaired screen / never seen
        return name, app, key

    def _route_output(self, pid, name, app, target, info, now):
        tid = target["id"]
        current = info["active"] or info["endpoints"]
        if tid in current:
            self.pending.pop(pid, None)
            self.routed.pop(pid, None)
            self.warned.discard(pid)
            self._settled(pid, E_RENDER, tid)
            if self.pinned.get(pid) != tid and self._try_now(pid, E_RENDER, tid, now):
                # It's on the right speakers only because they're the default. Pin it there, or it
                # would follow the default to the other screen's speakers as you click between screens.
                if self._switch(pid, name, target, E_RENDER, now, tell=False):
                    self.pinned[pid] = tid
            return

        r = self.routed.get(pid)
        if r and r[0] == tid:
            if (pid, E_RENDER) in self.failures:
                if not self._try_now(pid, E_RENDER, tid, now):
                    return   # the switch failed: wait to try again (or we've given up)
            else:
                # already switched it - is it still playing on the old speakers?
                if info["active"] and now - r[1] > STUCK_SECONDS and pid not in self.warned:
                    self.warned.add(pid)
                    self._handle_stuck(pid, name, app, target)
                return

        if self.debounce and self.pending.get(pid) != tid:
            self.pending[pid] = tid  # no window hooks: wait one more tick so a half-dragged window doesn't flip-flop
            return

        self.pending.pop(pid, None)
        self.routed[pid] = (tid, now)   # recorded even on failure: retries are paced by _try_now
        if self._switch(pid, name, target, E_RENDER, now):
            self.pinned[pid] = tid
            self.warned.discard(pid)
        else:
            self.warned.add(pid)        # it failed, it didn't "ignore" the switch - no stuck notice

    def run(self):
        comtypes.CoInitialize()
        try:
            self.policy = PolicyConfig()
        except OSError as e:
            log.error("Can't switch app audio on this Windows version: %s", e)
            comtypes.CoUninitialize()
            return
        log.info("Started")
        try:
            while not self.stop_event.is_set():
                if self.reset_requested:
                    self._reset_all_apps()
                if not self.paused:
                    try:
                        self.tick()
                    except Exception:
                        log.exception("Tick failed")
                        self._slide_end()   # never leave an app turned down because of an error
                if self.slide and self.slide["engine"]:
                    time.sleep(SLIDE_FRAME_SECONDS)   # sliding: next step soon (time.sleep is high-resolution)
                    self.wake.clear()
                    continue
                # sleep until the next poll, or wake instantly on a window/extension event
                if self.wake.wait(float(self.cfg.get("poll_seconds", 1.0))):
                    time.sleep(COALESCE_SECONDS)
                self.wake.clear()
            if self.restarting:
                self._slide_end(wait=True)
            else:   # quitting: don't leave apps pinned to our last choices
                self._reset_all_apps()  # (a restart re-routes them in a moment, so skip the blip)
        finally:
            comtypes.CoUninitialize()
            log.info("Stopped")


# ---------------------------------------------------------------- setup / list

def print_detected():
    comtypes.CoInitialize()
    mons = list_monitors()
    devs = [d for d in list_devices(E_RENDER) if not d["hands_free"]]
    print("\nScreens:")
    for i, m in enumerate(mons, 1):
        print(f"  {i}. {describe_monitor(m)}")
    print("\nSpeakers / outputs:")
    for i, d in enumerate(devs, 1):
        print(f"  {i}. {d['name']}")
    print("\nMics (pick these per screen from the tray menu):")
    for d in list_devices(E_CAPTURE):
        print(f"  - {d['name']}")
    print()
    return mons, devs


def launch_command():
    """How to start Audio Follow in the tray: the exe itself, or pythonw + this script."""
    if FROZEN:
        return [sys.executable]
    return [os.path.join(os.path.dirname(sys.executable), "pythonw.exe"), os.path.abspath(__file__)]


def shortcut_path(folder):
    """Where the "Startup" or "Desktop" shortcut lives."""
    import win32com.client
    return os.path.join(win32com.client.Dispatch("WScript.Shell").SpecialFolders(folder), f"{APP_NAME}.lnk")


def make_shortcut(folder):
    """Create/refresh a shortcut that starts this copy of Audio Follow. Returns True on success."""
    import win32com.client
    cmd = launch_command()
    path = shortcut_path(folder)
    try:
        lnk = win32com.client.Dispatch("WScript.Shell").CreateShortcut(path)
        lnk.TargetPath = cmd[0]
        lnk.Arguments = subprocess.list2cmdline(cmd[1:])
        lnk.WorkingDirectory = BASE_DIR
        lnk.Description = "Audio Follow tray app"
        lnk.Save()
        print(f"Saved {path}")
        return True
    except Exception as e:   # e.g. Controlled Folder Access protecting the Desktop
        log.warning("Couldn't save %s: %s", path, e)
        print(f"Couldn't save {path}: {e}")
        return False


def install_shortcuts():
    """Point the Startup and desktop shortcuts at this copy of Audio Follow (after a move or upgrade)."""
    for folder in ("Startup", "Desktop"):
        make_shortcut(folder)
    print(f"Both run: {subprocess.list2cmdline(launch_command())}")


def starts_with_windows():
    return os.path.exists(shortcut_path("Startup"))


def set_start_with_windows(on):
    """Tray checkbox: add or remove the Startup shortcut (the desktop one is left alone)."""
    if on:
        make_shortcut("Startup")
    else:
        try:
            os.remove(shortcut_path("Startup"))
        except FileNotFoundError:
            pass


def open_console():
    """
    The exe (and pythonw) have no console, but --setup, --list and --install need one to talk to
    you: open a console window. Returns True if one was opened (close it with close_console).
    """
    k32 = ctypes.windll.kernel32
    if k32.GetConsoleWindow():
        return False   # started from a terminal: use it
    k32.AllocConsole()
    k32.SetConsoleTitleW(APP_NAME)
    sys.stdout = sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
    sys.stdin = open("CONIN$", "r", encoding="utf-8")
    return True


def close_console(opened, wait=True):
    if not opened:
        return
    if wait:
        input("\nPress Enter to close this window...")
    sys.stdout = sys.stderr = sys.stdin = None   # print() is a no-op without a console
    ctypes.windll.kernel32.FreeConsole()


def run_setup():
    mons, devs = print_detected()
    if not devs:
        print("No active audio outputs found. Is the monitor connected over HDMI?")
        return
    print("Tip: pick the speakers each screen plays through. A monitor's own speakers are usually listed\n"
          "under its name (via HDMI/DisplayPort); a laptop's are usually 'Speakers (...)'.\n")

    cfg = load_config()
    cfg["monitors"] = {}
    for m in mons:
        while True:
            ans = input(f"Speaker for '{describe_monitor(m)}' "
                        f"(1-{len(devs)}, Enter to skip): ").strip()
            if not ans:
                break
            if ans.isdigit() and 1 <= int(ans) <= len(devs):
                d = devs[int(ans) - 1]
                cfg["monitors"][m["key"]] = {
                    "label": describe_monitor(m),
                    "id": d["id"], "name": d["name"],
                }
                break
            print("  Not a valid number, try again.")
    try:
        save_config(cfg)
    except OSError as e:
        print(f"\nCouldn't save {CONFIG_PATH}: {e}\nIf this folder is inside Documents or Desktop, "
              "Windows' ransomware protection may be blocking it: move Audio Follow elsewhere (see README).")
        return
    print(f"\nSaved to {CONFIG_PATH}")


# ---------------------------------------------------------------- tray

def _make_icon():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 62, 62), radius=12, fill=(27, 42, 74, 255))
    d.polygon([(14, 26), (24, 26), (36, 16), (36, 48), (24, 38), (14, 38)], fill=(240, 180, 41, 255))
    d.arc((30, 20, 50, 44), start=-50, end=50, fill=(255, 255, 255, 255), width=3)
    d.arc((34, 14, 58, 50), start=-50, end=50, fill=(255, 255, 255, 255), width=3)
    return img


def run_tray(router, worker):
    import pystray

    def toggle_pause(icon, item):
        router.set_paused(not router.paused)

    def quit_app(icon, item):
        router.stop_event.set()
        router.wake.set()
        icon.stop()

    def restart(icon, item):
        router.restarting = True   # main() relaunches once the tray has closed
        quit_app(icon, item)

    def pick(key, kind, device_id):
        return lambda icon, item: router.choose(key, kind, device_id)

    def labels(devices):
        """Friendly names, falling back to Windows' full name where two would look the same."""
        names = [friendly_name(d, router.monitor_names) for d in devices]
        return [n if names.count(n) == 1 else d["name"] for n, d in zip(names, devices)]

    def device_items(key, kind):
        """Radio list of devices for one screen; built fresh each time the menu is rebuilt."""
        out, mic = router.targets.get(key, (None, None))
        if kind == "output":
            return [pystray.MenuItem(label, pick(key, kind, d["id"]), radio=True,
                                     checked=lambda item, i=d["id"]: bool(out) and out["id"] == i)
                    for d, label in zip(router.outputs, labels(router.outputs))]
        chosen = router.choice(key, "input")
        chosen = chosen if any(d["id"] == chosen for d in router.inputs) else None
        auto = router.auto_mic(out)
        auto_label = friendly_name(auto, router.monitor_names) if auto else "none"
        items = [pystray.MenuItem(f"Automatic ({auto_label})", pick(key, kind, None), radio=True,
                                  checked=lambda item: chosen is None)]
        items += [pystray.MenuItem(label, pick(key, kind, d["id"]), radio=True,
                                   checked=lambda item, i=d["id"]: chosen == i)
                  for d, label in zip(router.inputs, labels(router.inputs))]
        return items

    def screen_items():
        return [pystray.MenuItem(title, pystray.Menu(
                    pystray.MenuItem("Speakers", pystray.Menu(lambda key=key: device_items(key, "output"))),
                    pystray.MenuItem("Microphone", pystray.Menu(lambda key=key: device_items(key, "input")))))
                for key, title in router.screens]

    def update_items():
        """ "Update available (1.2.0)" at the top of the menu, only while a newer release exists."""
        rel = router.update
        if not rel:
            return []
        return [pystray.MenuItem(f"Update available ({rel['version']})",
                                 lambda icon, item: webbrowser.open(rel["url"])),
                pystray.Menu.SEPARATOR]

    menu = pystray.Menu(lambda: update_items() + screen_items() + [
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Start with Windows", lambda icon, item: set_start_with_windows(not starts_with_windows()),
                         checked=lambda item: starts_with_windows()),
        pystray.MenuItem("Paused", toggle_pause, checked=lambda item: router.paused),
        pystray.MenuItem("More", pystray.Menu(   # rarely needed, kept out of the way
            pystray.MenuItem("Check for updates",
                             lambda icon, item: router.set_update_checks(not router.cfg.get("check_for_updates", True)),
                             checked=lambda item: router.cfg.get("check_for_updates", True)),
            pystray.MenuItem("Slide sound while dragging",          # needs Windows 11's per-app capture
                             lambda icon, item: router.set_slide(not router.cfg.get("slide_sound")),
                             checked=lambda item: router.cfg.get("slide_sound", False),
                             visible=ENGINE_SUPPORTED),
            pystray.MenuItem("Left/right follows the window",
                             lambda icon, item: router.set_slide(not router.cfg.get("slide_pan"), "slide_pan"),
                             checked=lambda item: router.cfg.get("slide_pan", False),
                             visible=lambda item: ENGINE_SUPPORTED and router.cfg.get("slide_sound", False)),
            pystray.MenuItem("Line up speakers (plays clicks, uses the mic)", lambda icon, item: router.line_up(),
                             visible=lambda item: ENGINE_SUPPORTED and router.cfg.get("slide_sound", False)),
            pystray.MenuItem("Open log", lambda icon, item: os.startfile(LOG_PATH)),
            pystray.MenuItem(lambda item: router.helper_status(), None, enabled=False),
            pystray.MenuItem("Restart", restart),   # also how edits to the settings file take effect
        )),
        pystray.MenuItem("Quit", quit_app),
    ])
    icon = pystray.Icon("audio_follow", _make_icon(), APP_NAME, menu)
    def refresh_menu():
        # Called from the router thread when devices or screens change. If the menu happens
        # to be open, Windows just closes it.
        try:
            icon.update_menu()
            icon.title = router.summary()   # hover text
        except Exception:
            log.exception("Couldn't refresh the tray menu")
    router.on_change = refresh_menu
    router.last_summary = None   # the router may have checked before the tray existed: refresh on its next check

    def notify(msg):
        log.info("NOTICE: %s", msg)
        try:
            icon.notify(msg, APP_NAME)
        except Exception:
            pass
    router.notify = notify

    def setup(icon):   # runs once the tray icon exists
        icon.visible = True
        if router.first_run:
            notify("Audio Follow is running. Each app's sound now follows its window to that screen's "
                   "speakers. Right-click this speaker icon to change a screen's speakers or mic.")
        elif config_recovered:
            notify("Audio Follow's settings file was damaged, so it started with fresh settings: your "
                   "screens are being matched with their speakers again. The old file was kept as "
                   "audio_follow_config.broken.json.")

    icon.run(setup=setup)
    worker.join(QUIT_SECONDS)   # audio restoration should finish before exit or launching the replacement
    if worker.is_alive():
        log.warning("Gave up waiting for the sound to be put back: the next start does it")


# ---------------------------------------------------------------- main

def error_box(msg):
    try:
        win32api.MessageBox(0, msg, APP_NAME, win32con.MB_ICONERROR)
    except Exception:
        pass
    print(msg, file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="Make app audio follow the screen it's on.")
    ap.add_argument("--setup", action="store_true", help="pair each screen with a speaker")
    ap.add_argument("--console", action="store_true", help="run in the terminal with live logs")
    ap.add_argument("--list", action="store_true", help="print detected screens and speakers")
    ap.add_argument("--install", action="store_true",
                    help="(re)create the Startup and desktop shortcuts for this folder and Python")
    args = ap.parse_args()

    for flag, action in ((args.install, install_shortcuts), (args.list, print_detected), (args.setup, run_setup)):
        if flag:
            opened = open_console()
            try:
                action()
                if args.setup:
                    print("If Audio Follow is running, restart it (tray -> More -> Restart) to use the new pairing.")
            finally:
                close_console(opened)
            return
    if args.console:
        open_console()   # the exe has none of its own; closing this window quits Audio Follow

    os.makedirs(DATA_DIR, exist_ok=True)
    handlers = [logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=1_000_000, backupCount=1, encoding="utf-8")]
    if args.console:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s  %(levelname)s  %(message)s", datefmt="%H:%M:%S")

    # one copy at a time
    _mutex = win32event.CreateMutex(None, False, "AudioFollow_SingleInstance")
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        error_box("Audio Follow is already running. Look for the speaker icon by the clock "
                  "(it may be under the ^ arrow).")
        return

    first_run = not (os.path.exists(CONFIG_PATH) or os.path.exists(LEGACY_CONFIG_PATH))
    cfg = load_config()

    try:
        PolicyConfig()   # fail now with a message box rather than silently in the background
    except OSError as e:
        error_box("Audio Follow can't switch app audio on this version of Windows, so it has "
                  f"nothing to do and will close.\n\n(Technical detail: {e})")
        return

    if first_run:
        save_config(cfg)     # so the next start isn't a first run, even before any screen is paired
        install_shortcuts()  # start with Windows + desktop shortcut; untick in the tray menu
        log.info("First run: screens will be paired automatically")

    store = server = None
    port = int(cfg.get("extension_port") or 0)
    if port:
        store = AudibleStore()
        server = start_extension_listener(store, port)

    router = Router(store)
    router.first_run = first_run
    if store:
        store.on_update = router.wake.set
    if start_window_hooks(router):
        router.debounce = False
        log.info("Window hooks on - switching as soon as a window is dropped")
    else:
        log.warning("Window hooks unavailable - falling back to polling")
    worker = threading.Thread(target=router.run, daemon=True)
    worker.start()
    threading.Thread(target=router.update_loop, daemon=True).start()

    use_tray = not args.console
    if use_tray:
        try:
            import pystray  # noqa: F401
        except ImportError:
            use_tray = False
            log.warning("pystray not installed - running without a tray icon")

    if use_tray:
        run_tray(router, worker)
        if router.restarting:
            # Free the single-instance lock and the extension port first, or the new copy
            # would see "already running" / fail to listen.
            if server:
                server.shutdown()
                server.server_close()
            _mutex.Close()
            subprocess.Popen([*launch_command(), *sys.argv[1:]], cwd=BASE_DIR,
                             close_fds=True, creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
            log.info("Restarting")
    else:
        print("Audio Follow running. Drag windows between screens. Ctrl+C to stop.")
        try:
            while worker.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            router.stop_event.set()
            router.wake.set()
            worker.join()


if __name__ == "__main__":
    main()
