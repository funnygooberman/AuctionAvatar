"""Auction Avatar companion app, for WoW: Forever only.

WoW addons can't use the internet, so this runs alongside the game and:
  * Installs/updates the addon from the bundled addon/AuctionAvatar folder, if present.
  * Downloads: fetches the latest prices from the server and writes
    Interface/AddOns/AuctionAvatar/Data.lua, which the addon loads on login or /reload.
    The server reads Blizzard's Auction House data every hour, so no one has to scan.
  * Uploads (optional): watches WTF/Account/*/SavedVariables/AuctionAvatar.lua for scans
    players made themselves (written when you /reload or log out) and sends them to the
    server, for prices fresher than Blizzard's hourly data.
  * Reports usage: a random install id (made here, not tied to any account), the app version,
    the OS, and the rulesets played. This powers the server's usage dashboard.
  * Updates itself: checks the server for a newer release at startup and every few hours, and
    if there is one, replaces this app and the bundled addon, then restarts.

It shows a small window with its status, a log, and a button to choose the WoW folder. Without
tkinter, or with --console, it runs in the terminal instead.

Standard library only (the Mac build also bundles certifi for HTTPS certificates). Run:  python auction_avatar.py   (config.json next to this file)
"""

import glob
import gzip
import json
import os
import platform
import queue
import re
import shutil
import stat
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from datetime import datetime

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    import tkinter.font as tkfont
except ImportError:  # no Tk: run in the terminal
    tk = None



def _find_mac_app():
    """The .app bundle this runs from (…/AuctionAvatar.app/Contents/MacOS/AuctionAvatar), or None."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    macos_dir = os.path.dirname(os.path.abspath(sys.executable))
    app = os.path.dirname(os.path.dirname(macos_dir))
    return app if os.path.basename(macos_dir) == "MacOS" and app.endswith(".app") else None


MAC_APP = _find_mac_app()
# The folder with config.json, state.json and the bundled addon: next to the exe, or next to the .app.
BASE_DIR = os.path.dirname(MAC_APP) if MAC_APP else os.path.dirname(
    os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
# Files bundled inside the app (the window icon): PyInstaller unpacks them to sys._MEIPASS.
RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
LOG_PATH = os.path.join(BASE_DIR, "AuctionAvatar.log")
ADDON_NAME = "AuctionAvatar"
APP_VERSION = "dev"  # replaced with the release tag by the build
UPLOAD_RETRY_DELAY = 600  # seconds to wait after a failed or rate-limited upload
UPDATE_CHECK_INTERVAL = 6 * 3600
PING_INTERVAL = 300  # usage check-ins stay every 5 minutes, however often prices are checked
FROZEN = getattr(sys, "frozen", False)  # running as the built app (not from source)
# Which download this app updates from. The Intel Mac build reports x86_64 even under Rosetta.
PLATFORM = {"win32": "windows", "darwin": "mac-intel" if platform.machine() == "x86_64" else "mac"}.get(sys.platform)
EXE_NAME = "AuctionAvatar.exe" if sys.platform == "win32" else "AuctionAvatar"
# The Windows app is AuctionAvatar.exe plus a folder with its files, named after the version
# (app-1.0.17). Up to v1.0.16 it was a single exe that unpacked itself into a temp folder on every
# start, which antivirus programs mistake for malware. A single-file build is still made, only so
# those versions can update: it replaces itself with the folder build (see check_for_update).
SINGLE_FILE = (FROZEN and sys.platform == "win32"
               and os.path.dirname(os.path.realpath(RESOURCE_DIR)) != os.path.realpath(BASE_DIR))


def make_ssl_context():
    """Certificates for HTTPS. The Mac app's bundled Python can't find the system's trusted
    certificates (CERTIFICATE_VERIFY_FAILED), so outside Windows use the certifi bundle that the
    build includes, or macOS's own /etc/ssl/cert.pem. Windows uses its certificate store."""
    if sys.platform != "win32":
        try:
            import certifi  # bundled into the Mac build
            return ssl.create_default_context(cafile=certifi.where()), "certifi"
        except Exception:
            pass
        if os.path.exists("/etc/ssl/cert.pem"):
            return ssl.create_default_context(cafile="/etc/ssl/cert.pem"), "/etc/ssl/cert.pem"
    return ssl.create_default_context(), "system"


SSL_CONTEXT, SSL_SOURCE = make_ssl_context()


class FatalError(Exception):
    """A problem the app can't carry on from, like a missing config.json or WoW folder."""


_ui_queue = None  # set by the window; log lines and status changes go to it
_log_lock = threading.Lock()


def log(msg: str) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    if sys.stdout:  # the windowed Windows app has no console
        print(line, flush=True)
    with _log_lock:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d} {line}\n")
        except OSError:
            pass
    if _ui_queue is not None:
        _ui_queue.put(("log", line))


def status(key: str, value) -> None:
    """Tells the window about a change it shows, like the last upload. Ignored in the terminal."""
    if _ui_queue is not None:
        _ui_queue.put(("status", key, value))


def trim_log() -> None:
    """Keeps the log file small: past 1 MB the old one is set aside and a new one started."""
    try:
        if os.path.getsize(LOG_PATH) > 1_000_000:
            os.replace(LOG_PATH, LOG_PATH + ".old")
    except OSError:
        pass


def save_config(updates: dict) -> None:
    """Changes only the given keys in config.json; the rest stays as the player left it."""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        on_disk = json.load(f)
    on_disk.update(updates)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(on_disk, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


# Auction Avatar is for WoW: Forever only: the addon goes into its folder and nowhere else.
FOREVER_FOLDER = "_forever_"


def is_forever_dir(path: str) -> bool:
    return os.path.basename(os.path.normpath(path)).lower() == FOREVER_FOLDER


def wow_install_roots() -> list[str]:
    if sys.platform == "darwin":
        return ["/Applications/World of Warcraft", os.path.expanduser("~/Applications/World of Warcraft")]
    roots = []
    for drive in "CDEFG":
        roots += [rf"{drive}:\Program Files (x86)\World of Warcraft",
                  rf"{drive}:\Program Files\World of Warcraft",
                  rf"{drive}:\World of Warcraft",
                  rf"{drive}:\Games\World of Warcraft"]
    return roots


def detect_wow_dir():
    """Finds WoW: Forever's folder: first one with this addon installed, else the first that exists."""
    candidates = [os.path.join(root, FOREVER_FOLDER) for root in wow_install_roots()]
    for path in candidates:
        if os.path.isdir(os.path.join(path, "Interface", "AddOns", ADDON_NAME)):
            return path
    for path in candidates:
        if os.path.isdir(path):
            return path
    return None


def looks_like_game_folder(path: str) -> bool:
    return any(os.path.exists(os.path.join(path, n)) for n in ("Interface", "WTF")) or bool(
        glob.glob(os.path.join(path, "Wow*.exe")) + glob.glob(os.path.join(path, "World of Warcraft*.app")))


def resolve_wow_dir(path: str):
    """Turns a folder the player picked into WoW: Forever's folder (.../_forever_), or None.
    Accepts that folder itself, the World of Warcraft folder above it, or Interface/AddOns."""
    path = os.path.normpath(path)
    for _ in range(2):  # picked Interface or Interface/AddOns: go up to the game folder
        if os.path.basename(path).lower() in ("addons", "interface"):
            path = os.path.dirname(path)
    forever = os.path.join(path, FOREVER_FOLDER)
    if os.path.isdir(forever):  # the World of Warcraft folder
        return forever
    return path if is_forever_dir(path) and looks_like_game_folder(path) else None


def bundled_addon_dir():
    path = os.path.join(BASE_DIR, "addon", ADDON_NAME)
    return path if os.path.isdir(path) else None


def install_addon(wow_dir: str) -> bool:
    """Copies the bundled addon into the game's AddOns folder if it's missing or different.
    Keeps an existing Data.lua (downloaded prices). Returns True if anything was copied."""
    src = bundled_addon_dir()
    if not src:
        return False
    dst = os.path.join(wow_dir, "Interface", "AddOns", ADDON_NAME)
    changed = []
    for dirpath, _, filenames in os.walk(src):
        rel = os.path.relpath(dirpath, src)
        for name in filenames:
            s = os.path.join(dirpath, name)
            d = os.path.normpath(os.path.join(dst, rel, name))
            if os.path.exists(d):
                if name == "Data.lua" and rel == ".":
                    continue
                with open(s, "rb") as a, open(d, "rb") as b:
                    if a.read() == b.read():
                        continue
            changed.append((s, d))
    for s, d in changed:
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copy2(s, d)
    return bool(changed)


# --------------------------------------------------------------------------- Lua parsing

class LuaParser:
    """Minimal parser for WoW SavedVariables files (tables, strings, numbers, booleans, nil).

    The file is decoded as latin-1 so \\ddd byte escapes map 1:1; strings are re-decoded as UTF-8.
    """

    ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v",
               "\\": "\\", '"': '"', "'": "'", "\n": "\n"}

    def __init__(self, text: str):
        self.s, self.i, self.n = text, 0, len(text)

    def parse_file(self) -> dict:
        out = {}
        while True:
            self.skip()
            if self.i >= self.n:
                return out
            name = self.ident()
            self.skip()
            self.expect("=")
            out[name] = self.value()

    def skip(self) -> None:
        s = self.s
        while self.i < self.n:
            if s[self.i].isspace():
                self.i += 1
            elif s.startswith("--", self.i):
                j = s.find("\n", self.i)
                self.i = self.n if j < 0 else j + 1
            else:
                break

    def expect(self, ch: str) -> None:
        self.skip()
        if self.s[self.i:self.i + 1] != ch:
            raise ValueError(f"Expected {ch!r} at {self.i}")
        self.i += 1

    def ident(self) -> str:
        start = self.i
        while self.i < self.n and (self.s[self.i].isalnum() or self.s[self.i] == "_"):
            self.i += 1
        if start == self.i:
            raise ValueError(f"Expected identifier at {self.i}")
        return self.s[start:self.i]

    def value(self):
        self.skip()
        c = self.s[self.i]
        if c == "{":
            return self.table()
        if c in "\"'":
            return self.string()
        for word, val in (("true", True), ("false", False), ("nil", None)):
            if self.s.startswith(word, self.i):
                self.i += len(word)
                return val
        return self.number()

    def number(self):
        start = self.i
        while self.i < self.n and self.s[self.i] in "0123456789+-.eExXabcdefABCDEF":
            self.i += 1
        tok = self.s[start:self.i]
        try:
            return int(tok, 0) if tok.lstrip("-").lower().startswith("0x") else (
                int(tok) if tok.lstrip("-").isdigit() else float(tok))
        except ValueError:
            raise ValueError(f"Bad number {tok!r} at {start}")

    def string(self) -> str:
        q = self.s[self.i]
        self.i += 1
        out = []
        while True:
            c = self.s[self.i]
            if c == q:
                self.i += 1
                break
            if c == "\\":
                self.i += 1
                e = self.s[self.i]
                if e.isdigit():
                    j = self.i
                    while j < self.n and j < self.i + 3 and self.s[j].isdigit():
                        j += 1
                    out.append(chr(int(self.s[self.i:j])))
                    self.i = j
                    continue
                out.append(self.ESCAPES.get(e, e))
                self.i += 1
            else:
                out.append(c)
                self.i += 1
        return "".join(out).encode("latin-1").decode("utf-8", errors="replace")

    def table(self):
        self.i += 1
        result, arr = {}, []
        while True:
            self.skip()
            c = self.s[self.i]
            if c == "}":
                self.i += 1
                break
            if c == "[":
                self.i += 1
                key = self.value()
                self.expect("]")
                self.expect("=")
                result[key] = self.value()
            else:
                save = self.i
                if c.isalpha() or c == "_":
                    name = self.ident()
                    self.skip()
                    if self.s[self.i:self.i + 1] == "=" and self.s[self.i:self.i + 2] != "==":
                        self.i += 1
                        result[name] = self.value()
                    else:
                        self.i = save
                        arr.append(self.value())
                else:
                    arr.append(self.value())
            self.skip()
            if self.s[self.i:self.i + 1] in (",", ";"):
                self.i += 1
        if arr and not result:
            return arr
        for idx, v in enumerate(arr, 1):
            result[idx] = v
        return result


def parse_saved_variables(path: str) -> dict:
    with open(path, "rb") as f:
        return LuaParser(f.read().decode("latin-1")).parse_file()


def lua_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


# --------------------------------------------------------------------------- HTTP

def os_description() -> str:
    if sys.platform == "darwin":
        return f"macOS {platform.mac_ver()[0]} ({platform.machine()})".replace("macOS  ", "macOS ")
    if sys.platform == "win32":
        release = platform.release()
        try:  # Windows 11 still reports release "10"; the build number tells them apart.
            if release == "10" and int(platform.version().split(".")[2]) >= 22000:
                release = "11"
        except (IndexError, ValueError):
            pass
        return f"Windows {release} ({platform.machine()})"
    return f"{platform.system()} {platform.release()} ({platform.machine()})"


def http_json(url: str, payload=None, api_key: str = "", timeout: int = 60, extra_headers=None):
    headers = {"Accept-Encoding": "gzip", "User-Agent": f"AuctionAvatar-Companion/{APP_VERSION}"}
    headers.update(extra_headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["X-Api-Key"] = api_key
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        return json.loads(body.decode("utf-8"))


# --------------------------------------------------------------------------- Server address

def follow_server_move(config: dict) -> None:
    """If the server says it has a new main address, saves it to config.json and uses it.
    The old address keeps working, so any failure here just leaves things as they are."""
    current = config["server_url"].rstrip("/")
    try:
        new = (http_json(f"{current}/api/downloads", timeout=20).get("server_url") or "").rstrip("/")
        if not new or new == current:
            return
        new_parts, cur_parts = urllib.parse.urlsplit(new), urllib.parse.urlsplit(current)
        if new_parts.scheme not in ("https", cur_parts.scheme) or not new_parts.netloc:
            return  # never move from HTTPS to plain HTTP
        if not http_json(f"{new}/health", timeout=20).get("ok"):
            return
        save_config({"server_url": new})
    except Exception:
        return
    config["server_url"] = new
    log(f"The server moved to {new}; config.json is updated.")


# --------------------------------------------------------------------------- Self-update

def parse_version(v):
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", (v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def extract_zip(zip_path: str, dest: str) -> None:
    """Unzips like macOS does: keeps symlinks and file permissions, which a .app needs (its code
    signature breaks without them). zipfile.extractall does neither. Refuses paths and links that
    would land outside dest."""
    os.makedirs(dest, exist_ok=True)
    dest_real = os.path.realpath(dest)

    def inside(path: str) -> bool:
        real = os.path.realpath(path)
        return real == dest_real or real.startswith(dest_real + os.sep)

    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            if not inside(os.path.join(dest, info.filename)):
                raise ValueError(f"unsafe path in update: {info.filename}")
        for info in z.infolist():
            path = os.path.join(dest, info.filename)
            mode = info.external_attr >> 16
            if info.is_dir():
                os.makedirs(path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if stat.S_ISLNK(mode) and sys.platform != "win32":
                target = z.read(info).decode("utf-8")
                if os.path.isabs(target) or not inside(os.path.join(os.path.dirname(path), target)):
                    raise ValueError(f"unsafe link in update: {info.filename}")
                os.symlink(target, path)
                continue
            with z.open(info) as src, open(path, "wb") as out:
                shutil.copyfileobj(src, out)
            if mode & 0o777 and sys.platform != "win32":
                os.chmod(path, mode & 0o777)


def app_folders(path: str) -> list[str]:
    """The Windows app's file folders (app-<version>) in path. base_library.zip is in every one."""
    return [name for name in os.listdir(path)
            if name.startswith("app-") and os.path.isfile(os.path.join(path, name, "base_library.zip"))]


def cleanup_after_update() -> None:
    """Removes leftovers from a previous update (the old app is kept until the new one starts)."""
    names = [EXE_NAME + ".old", ".update", ".update.zip", "AuctionAvatar.app.old"]
    if FROZEN and sys.platform == "win32" and not SINGLE_FILE:
        names += [name for name in app_folders(BASE_DIR) if name != os.path.basename(RESOURCE_DIR)]
    for name in names:
        path = os.path.join(BASE_DIR, name)
        for _ in range(10):  # the old process may take a moment to exit
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                elif os.path.exists(path):
                    os.remove(path)
                break
            except OSError:
                time.sleep(0.5)


def check_for_update(server: str, manual: bool = False) -> None:
    """If the server has a newer release, installs it and restarts. Returns if there's nothing to do
    or the update failed (it's tried again later). manual: the player asked, so say what happened."""
    current = parse_version(APP_VERSION)
    if not (FROZEN and PLATFORM and current):
        if manual:
            log("Updates only work in the downloaded app.")
        return  # running from source, or a dev build
    try:
        latest_tag = http_json(f"{server}/api/downloads", timeout=20).get("version")
    except Exception as e:
        if manual:
            log(f"Couldn't check for updates: {e}")
        return
    latest = parse_version(latest_tag)
    # A single-file Windows app also "updates" to the folder build of its own version.
    if not latest or latest < current or (latest == current and not SINGLE_FILE):
        if manual:
            log(f"You have the latest version ({APP_VERSION}).")
        return

    if latest == current:
        log("Switching Auction Avatar to its new folder layout...")
    else:
        log(f"Updating Auction Avatar from {APP_VERSION} to {latest_tag}...")
    status("update_note", f"Updating to {latest_tag}...")
    zip_path = os.path.join(BASE_DIR, ".update.zip")
    work = os.path.join(BASE_DIR, ".update")
    try:
        # format=app: this app can install a Mac .app. Older Mac apps can't, and the server sends
        # them a script that does it instead (see the server's download_bundle).
        # format=folder: this app can install the Windows folder build. Older ones get a single exe.
        url = f"{server}/download/{PLATFORM}?update=1" + (
            "&format=app" if MAC_APP else "&format=folder" if sys.platform == "win32" else "")
        req = urllib.request.Request(url, headers={"User-Agent": f"AuctionAvatar-Companion/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=300, context=SSL_CONTEXT) as resp, open(zip_path, "wb") as f:
            shutil.copyfileobj(resp, f)
        if os.path.isdir(work):
            shutil.rmtree(work)
        extract_zip(zip_path, work)

        app_name = os.path.basename(MAC_APP) if MAC_APP else None
        wanted = app_name or EXE_NAME
        # The bundle's top folder: the one holding the app (a folder for a .app, a file otherwise).
        root = next((d for d, dirs, files in os.walk(work) if wanted in (dirs if app_name else files)), None)
        if not root or not os.path.isdir(os.path.join(root, "addon", ADDON_NAME)):
            raise ValueError("the download doesn't look like an Auction Avatar bundle")
        if latest == current and not app_folders(root):
            raise ValueError("the server doesn't have the folder version yet")

        # The addon and readme first; the app last, so a failure leaves a working app behind.
        addon_dst = os.path.join(BASE_DIR, "addon", ADDON_NAME)
        if os.path.isdir(addon_dst):
            shutil.rmtree(addon_dst)
        shutil.copytree(os.path.join(root, "addon", ADDON_NAME), addon_dst, symlinks=True)
        if os.path.exists(os.path.join(root, "README.txt")):
            shutil.copy2(os.path.join(root, "README.txt"), os.path.join(BASE_DIR, "README.txt"))

        if MAC_APP:
            relaunch = install_mac_app(os.path.join(root, app_name))
        else:
            if sys.platform == "win32":
                install_app_folder(root)  # before the exe, which needs it to start
            relaunch = install_exe(os.path.join(root, EXE_NAME))
    except Exception as e:
        log(f"Update failed: {e}. Trying again later.")
        status("update_note", None)
        shutil.rmtree(work, ignore_errors=True)
        try:
            os.remove(zip_path)
        except OSError:
            pass
        return

    shutil.rmtree(work, ignore_errors=True)
    try:
        os.remove(zip_path)
    except OSError:
        pass
    log(f"Updated to {latest_tag}. Restarting...")
    relaunch()


def install_app_folder(root: str) -> None:
    """Puts the new version's files next to the current ones, which stay until the new app starts."""
    for name in app_folders(root):
        dst = os.path.join(BASE_DIR, name)
        if os.path.isdir(dst):  # left by an update that failed halfway
            shutil.rmtree(dst)
        shutil.copytree(os.path.join(root, name), dst)


def install_exe(new_exe: str):
    """Puts a new exe in place of this one. Returns how to start it."""
    exe = os.path.join(BASE_DIR, EXE_NAME)
    old_exe = exe + ".old"
    if os.path.exists(old_exe):
        os.remove(old_exe)
    if sys.platform == "win32":
        os.replace(exe, old_exe)  # Windows can rename a running program, not overwrite it
        try:
            shutil.move(new_exe, exe)
        except Exception:
            os.replace(old_exe, exe)
            raise
    else:
        os.chmod(new_exe, 0o755)
        os.replace(new_exe, exe)
    return lambda: restart(exe)


def install_mac_app(new_app: str):
    """Swaps this .app for the new one. macOS lets a running app's bundle be moved aside."""
    old_app = MAC_APP + ".old"
    if os.path.exists(old_app):
        shutil.rmtree(old_app)
    os.replace(MAC_APP, old_app)
    try:
        shutil.move(new_app, MAC_APP)
    except Exception:
        shutil.rmtree(MAC_APP, ignore_errors=True)
        os.replace(old_app, MAC_APP)
        raise

    def relaunch():
        subprocess.Popen(["open", "-n", MAC_APP])  # the old bundle is removed by the new app
        os._exit(0)
    return relaunch


def restart(exe: str) -> None:
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # the new app must unpack itself, not reuse our files
    env.pop("_MEIPASS2", None)
    if sys.stdout:
        sys.stdout.flush()
    if sys.platform == "win32":
        subprocess.Popen([exe], cwd=BASE_DIR, env=env)  # the new app opens its own window
        os._exit(0)
    os.execve(exe, [exe], env)  # a Mac app run from Terminal: replace this process


# --------------------------------------------------------------------------- Mac: App Translocation

RELAUNCH_MARKER = os.path.join(os.path.expanduser("~"), ".auctionavatar-relaunch")


def translocated_original(path: str):
    """For an app macOS is running from a hidden copy (App Translocation), the real location.
    Uses Security.framework's SecTranslocateCreateOriginalPathForURL, as other Mac updaters do."""
    import ctypes
    cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    sec = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Security.framework/Security")
    cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
    cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
    cf.CFURLGetFileSystemRepresentation.restype = ctypes.c_bool
    cf.CFURLGetFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_char_p, ctypes.c_long]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    sec.SecTranslocateCreateOriginalPathForURL.restype = ctypes.c_void_p
    sec.SecTranslocateCreateOriginalPathForURL.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    raw = path.encode("utf-8")
    url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), True)
    if not url:
        return None
    try:
        original = sec.SecTranslocateCreateOriginalPathForURL(url, None)
    finally:
        cf.CFRelease(url)
    if not original:
        return None
    try:
        buf = ctypes.create_string_buffer(4096)
        ok = cf.CFURLGetFileSystemRepresentation(original, True, buf, len(buf))
    finally:
        cf.CFRelease(original)
    return buf.value.decode("utf-8") if ok else None


def leave_translocation():
    """A downloaded app opened for the first time runs from a hidden read-only copy, where it can't
    see config.json or update itself. Clears the download quarantine from its real folder and opens
    it from there. Returns an error message if that wasn't possible (or None if not translocated)."""
    if not MAC_APP or "/AppTranslocation/" not in MAC_APP:
        return None
    try:  # if this just happened and we're still translocated, stop rather than loop
        if time.time() - os.path.getmtime(RELAUNCH_MARKER) < 60:
            raise RuntimeError("still running from a temporary copy after reopening")
    except OSError:
        pass
    try:
        original = translocated_original(MAC_APP)
        if not original or not os.path.isdir(original):
            raise RuntimeError("couldn't find where the app is")
        subprocess.run(["xattr", "-dr", "com.apple.quarantine", os.path.dirname(original)],
                       check=True, capture_output=True, timeout=60)
        with open(RELAUNCH_MARKER, "w") as f:
            f.write(original)
        subprocess.Popen(["open", "-n", original])
        os._exit(0)
    except Exception as e:
        return (f"macOS is running Auction Avatar from a temporary copy ({e}). In Terminal, run:\n"
                f"  xattr -dr com.apple.quarantine <the AuctionAvatar folder>\n"
                "then open the app again.")


# --------------------------------------------------------------------------- App

class Companion:
    def __init__(self, config: dict, stop=None):
        self.stop = stop or threading.Event()  # set to end run(), e.g. when the WoW folder changes
        self.update_now = threading.Event()   # set by the window's "Check for updates" button
        self.wow_dir = config["wow_dir"]
        self.server = config["server_url"].rstrip("/")
        self.api_key = config.get("api_key", "").strip()
        self.download_interval = int(config.get("download_interval_seconds", 60))
        if self.download_interval == 300:
            self.download_interval = 60  # 300 was the old default; a value someone chose stays
        self.check_interval = min(int(config.get("check_interval_seconds", 3)), 3)  # pick up scans quickly
        self.auto_update = config.get("auto_update", True) is not False
        self.next_update_check = time.time() + UPDATE_CHECK_INTERVAL
        self.data_lua = os.path.join(self.wow_dir, "Interface", "AddOns", ADDON_NAME, "Data.lua")
        self.mtimes: dict[str, float] = {}
        self.upload_retry_at = 0.0
        self.next_download = 0.0
        self.next_ping = 0.0
        self.state = {"uploaded": {}, "version": 0}
        if os.path.exists(STATE_PATH):
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                self.state.update(json.load(f))
        if not self.state.get("install_id"):
            self.state["install_id"] = uuid.uuid4().hex
            self.save_state()
        self.install_id = self.state["install_id"]

    def save_state(self) -> None:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=2)
        os.replace(tmp, STATE_PATH)

    # ---- upload
    def saved_variables_files(self) -> list[str]:
        return glob.glob(os.path.join(self.wow_dir, "WTF", "Account", "*", "SavedVariables", ADDON_NAME + ".lua"))

    def realms_played(self) -> list[str]:
        realms = set()
        for path in self.saved_variables_files():
            try:
                db = parse_saved_variables(path).get("AuctionAvatarDB") or {}
            except Exception:
                continue
            for section in ("seen", "scans"):
                if isinstance(db.get(section), dict):
                    realms.update(k for k in db[section] if isinstance(k, str))
        return sorted(realms)[:20]

    def last_played(self) -> str | None:
        """The ruleset key (like "US PvE-Horde") logged into most recently, or None."""
        best, best_at = None, 0
        for path in self.saved_variables_files():
            try:
                seen = (parse_saved_variables(path).get("AuctionAvatarDB") or {}).get("seen")
            except Exception:
                continue
            if isinstance(seen, dict):
                for key, at in seen.items():
                    if isinstance(key, str) and isinstance(at, (int, float)) and at > best_at:
                        best, best_at = key, at
        return best

    def ping(self) -> None:
        """Usage report for the dashboard. Failures are ignored; it never blocks prices."""
        if time.time() < self.next_ping:
            return
        self.next_ping = time.time() + PING_INTERVAL
        try:
            http_json(f"{self.server}/api/ping", {
                "install_id": self.install_id,
                "version": APP_VERSION,
                "os": os_description(),
                "realms": self.realms_played(),
            }, timeout=15)
        except Exception:
            pass

    def check_uploads(self) -> None:
        if not self.api_key or time.time() < self.upload_retry_at:
            return
        for path in self.saved_variables_files():
            mtime = os.path.getmtime(path)
            if self.mtimes.get(path) == mtime:
                continue
            try:
                db = parse_saved_variables(path).get("AuctionAvatarDB") or {}
            except Exception as e:  # file may be mid-write; retry next tick
                log(f"Couldn't read {path}: {e}")
                continue
            for realm_key, scan in (db.get("scans") or {}).items():
                scanned_at = int(scan.get("scannedAt") or 0)
                if scanned_at <= self.state["uploaded"].get(realm_key, 0) or not scan.get("data"):
                    continue
                payload = {"realm_key": realm_key, "scanned_at": scanned_at, "data": scan["data"]}
                if isinstance(scan.get("names"), str) and scan["names"]:
                    payload["names"] = scan["names"]  # item names, for the website's price search
                try:
                    res = http_json(f"{self.server}/api/scans", payload,
                                    api_key=self.api_key, extra_headers={"X-Install-Id": self.install_id})
                    self.state["uploaded"][realm_key] = scanned_at
                    self.save_state()
                    log(f"Uploaded scan for {realm_key}: {res.get('items')} items")
                    status("upload", {"realm": realm_key, "items": res.get("items"), "at": time.time()})
                    self.next_download = 0.0  # fetch the merged prices right away
                except urllib.error.HTTPError as e:
                    detail = e.read().decode(errors="replace")
                    if e.code == 429 or e.code >= 500:
                        # Server busy or rate limited: try again in a while, not every few seconds.
                        log(f"Upload for {realm_key} delayed (HTTP {e.code}); retrying in "
                            f"{UPLOAD_RETRY_DELAY // 60} minutes.")
                        self.upload_retry_at = time.time() + UPLOAD_RETRY_DELAY
                        return
                    # Rejected (bad key, invalid or too old scan): don't retry this scan.
                    log(f"Upload rejected for {realm_key}: HTTP {e.code} {detail}")
                    status("upload", {"realm": realm_key, "error": "rejected by the server", "at": time.time()})
                    self.state["uploaded"][realm_key] = scanned_at
                    self.save_state()
                except Exception as e:
                    log(f"Upload failed for {realm_key}: {e}; retrying in {UPLOAD_RETRY_DELAY // 60} minutes.")
                    self.upload_retry_at = time.time() + UPLOAD_RETRY_DELAY
                    return
            if not self.upload_item_info(db.get("itemInfo")):
                return
            self.mtimes[path] = mtime

    def upload_item_info(self, info) -> bool:
        """Sends item details the addon looked up in game, for items Blizzard's data doesn't know.
        Returns False if the server should be left alone for a while."""
        if not isinstance(info, dict) or not isinstance(info.get("data"), str) or not info["data"]:
            return True
        at = int(info.get("at") or 0)
        if at <= int(self.state.get("item_info_uploaded", 0)):
            return True
        try:
            res = http_json(f"{self.server}/api/iteminfo",
                            {"locale": str(info.get("locale") or "")[:10], "items": info["data"]},
                            api_key=self.api_key)
            log(f"Sent details for {res.get('received')} items looked up in game "
                f"({res.get('accepted')} new to the server).")
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                self.upload_retry_at = time.time() + UPLOAD_RETRY_DELAY
                return False
            log(f"Item details rejected: HTTP {e.code}")
        except Exception as e:
            log(f"Couldn't send item details: {e}; retrying in {UPLOAD_RETRY_DELAY // 60} minutes.")
            self.upload_retry_at = time.time() + UPLOAD_RETRY_DELAY
            return False
        self.state["item_info_uploaded"] = at
        self.save_state()
        return True

    # ---- download
    def download(self) -> None:
        self.ping()
        # A new app version may write Data.lua differently, so it downloads everything once.
        current = os.path.exists(self.data_lua) and self.state.get("data_app_version") == APP_VERSION
        since = self.state.get("version", 0) if current else 0
        try:
            res = http_json(f"{self.server}/api/prices?since={since}")
        except Exception as e:
            log(f"Download failed: {e}")
            status("offline", str(e))
            return
        status("offline", None)
        status("checked_at", time.time())
        if res.get("realms") is None:
            return  # unchanged
        self.write_data_lua(res)
        self.state["version"] = res["version"]
        self.state["data_app_version"] = APP_VERSION
        self.save_state()
        log(f"Downloaded prices for {len(res['realms'])} ruleset(s). /reload in game to load them.")
        status("prices", {"at": time.time(), "rulesets": len(res["realms"])})

    def write_data_lua(self, res: dict) -> None:
        if not os.path.isdir(os.path.dirname(self.data_lua)):
            raise FatalError(f"Addon folder not found: {os.path.dirname(self.data_lua)}\n"
                             f"Choose your WoW folder again, or check wow_dir in config.json.")
        lines = [
            f"-- Generated by the Auction Avatar companion app at {datetime.now():%Y-%m-%d %H:%M:%S}.",
            "-- Do not edit; it is overwritten.",
            "AuctionAvatar_ServerData = {",
            f"  version = {int(res['version'])},",
            f"  updated = {int(res.get('generated_at', time.time()))},",
            "  realms = {",
        ]
        for realm_key, data in sorted(res["realms"].items()):
            lines.append(f"    [{lua_string(realm_key)}] = {lua_string(data)},")
        lines.append("  },")
        # Items Blizzard's data doesn't know; the addon looks them up in game for the website.
        lookup = res.get("lookup")
        if isinstance(lookup, str) and re.fullmatch(r"[0-9,]*", lookup):
            lines.append(f"  lookup = {lua_string(lookup)},")
        lines += ["}", ""]
        tmp = self.data_lua + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines))
        os.replace(tmp, self.data_lua)

    def run(self) -> None:
        log(f"WoW folder: {self.wow_dir}")
        log(f"Server: {self.server}")
        log(f"Version: {APP_VERSION}" + ("" if self.auto_update else " (automatic updates off)"))
        log("Uploading: " + ("enabled" if self.api_key else "disabled (no api_key; download only)"))
        log("Sends anonymous usage data (random ID, app version, OS, rulesets played). See README.txt.")
        while not self.stop.is_set():
            try:
                self.check_uploads()
                if time.time() >= self.next_download:
                    self.download()
                    self.next_download = time.time() + self.download_interval
                manual = self.update_now.is_set()
                if manual or (self.auto_update and time.time() >= self.next_update_check):
                    self.update_now.clear()
                    self.next_update_check = time.time() + UPDATE_CHECK_INTERVAL
                    check_for_update(self.server, manual=manual)
            except FatalError:
                raise
            except Exception as e:  # keep running; the next round may work
                log(f"Unexpected error: {e!r}")
            self.stop.wait(self.check_interval)


def load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        keep = ("Keep AuctionAvatar in the AuctionAvatar folder it came in, next to config.json. "
                if MAC_APP else "")
        raise FatalError(f"Missing {CONFIG_PATH}.\n{keep}"
                         f"Or download Auction Avatar again from the website; the download includes it.")
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = json.load(f)
    except ValueError as e:
        raise FatalError(f"config.json isn't valid ({e}). Download Auction Avatar again from the website.")
    if not config.get("server_url"):
        raise FatalError("config.json has no server_url. Download Auction Avatar again from the website.")
    return config


def run_services(config: dict, stop: threading.Event, register=None) -> None:
    """Everything the app does once it knows the WoW folder; returns when stop is set."""
    cleanup_after_update()
    follow_server_move(config)
    status("server", config["server_url"].rstrip("/"))
    if config.get("auto_update", True) is not False:
        check_for_update(config["server_url"].rstrip("/"))  # restarts the app if it updated
    if stop.is_set():
        return
    if install_addon(config["wow_dir"]):
        log(f"Installed the Auction Avatar addon into {os.path.join(config['wow_dir'], 'Interface', 'AddOns')}")
        log("If WoW is open, restart it so the addon shows up.")
    companion = Companion(config, stop)
    if register:
        register(companion)
    companion.run()


def run_console() -> None:
    try:
        problem = leave_translocation()
        if problem:
            raise FatalError(problem)
        config = load_config()
        if not config.get("wow_dir"):
            found = detect_wow_dir()
            if not found:
                raise FatalError("Couldn't find your WoW: Forever folder.\n"
                                 "Open config.json in a text editor and set wow_dir to your game folder, e.g.\n"
                                 r"  C:\\Program Files (x86)\\World of Warcraft\\_forever_" "\n"
                                 "  /Applications/World of Warcraft/_forever_")
            config["wow_dir"] = found
        if not os.path.isdir(config["wow_dir"]):
            raise FatalError(f"WoW folder not found: {config['wow_dir']}\nCheck wow_dir in config.json.")
        if not is_forever_dir(config["wow_dir"]):
            raise FatalError(f"Auction Avatar is only for WoW: Forever, and {config['wow_dir']} isn't its folder.\n"
                             "Set wow_dir in config.json to the _forever_ folder inside World of Warcraft.")
        run_services(config, threading.Event())
    except KeyboardInterrupt:
        pass
    except FatalError as e:
        print(e, file=sys.stderr)
        if FROZEN and sys.stdin:
            input("\nPress Enter to close...")
        sys.exit(1)


def self_test(out_path) -> None:
    """Used by the build: checks HTTPS and Tk work in the packaged app. The windowed Windows app
    has no console, so the result can go to a file."""
    lines = []
    try:
        with urllib.request.urlopen("https://github.com", timeout=30, context=SSL_CONTEXT) as resp:
            lines.append(f"https: ok ({SSL_SOURCE}) {resp.status}")
    except Exception as e:
        lines.append(f"https: FAILED {e!r}")
    try:
        lines.append(f"tcl: {tk.Tcl().eval('info patchlevel')}" if tk else "tcl: FAILED tkinter missing")
    except Exception as e:
        lines.append(f"tcl: FAILED {e!r}")
    text = "\n".join(lines) + "\n"
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
    if sys.stdout:
        print(text, end="", flush=True)


# --------------------------------------------------------------------------- Window

def ago(ts: float) -> str:
    s = max(0, time.time() - ts)
    if s < 10:
        return "just now"
    if s < 60:
        return f"{int(s)} seconds ago"
    if s < 3600:
        m = int(s // 60)
        return f"{m} minute{'s' if m != 1 else ''} ago"
    return f"at {datetime.fromtimestamp(ts):%H:%M}"


def open_folder(path: str) -> None:
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


# Colors, matching the website. The window follows the system's light or dark setting.
THEMES = {
    "light": {
        "bg": "#f4f5f9", "card": "#ffffff", "border": "#e3e5ee", "text": "#111827", "muted": "#6b7280",
        "accent": "#4f46e5", "accent_hover": "#4338ca", "accent_text": "#ffffff",
        "subtle": "#eceef5", "subtle_hover": "#e0e3ee", "log_bg": "#fafbfd", "log_text": "#374151",
        "hint_bg": "#eef2ff", "hint_text": "#3730a3",
        "ok": "#16a34a", "warn": "#d97706", "bad": "#dc2626", "idle": "#9ca3af",
    },
    "dark": {
        "bg": "#0f1115", "card": "#171a21", "border": "#272b36", "text": "#e5e7eb", "muted": "#9aa1ad",
        "accent": "#6366f1", "accent_hover": "#818cf8", "accent_text": "#ffffff",
        "subtle": "#232733", "subtle_hover": "#2d3241", "log_bg": "#13161c", "log_text": "#c3c8d2",
        "hint_bg": "#1e1b4b", "hint_text": "#c7d2fe",
        "ok": "#22c55e", "warn": "#f59e0b", "bad": "#f87171", "idle": "#6b7280",
    },
}


def system_dark(root=None) -> bool:
    """Whether the system is set to dark mode (Windows: apps; macOS: appearance)."""
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
                return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
        except OSError:
            return False
    if sys.platform == "darwin":
        if root is not None:
            try:  # Tk 8.6.10+ knows the window's appearance
                return bool(int(root.tk.call("::tk::unsupported::MacWindowStyle", "isdark", root._w)))
            except (tk.TclError, ValueError):
                pass
        try:
            out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                 capture_output=True, text=True, timeout=5).stdout
            return out.strip() == "Dark"
        except Exception:
            return False
    return False


def set_windows_title_bar(root, dark: bool) -> None:
    """Windows 10 and 11 draw the title bar light unless told otherwise."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE; 19 on Windows 10 before 20H1
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value),
                                                         ctypes.sizeof(value)) == 0:
                break
    except Exception:
        pass


class AppWindow:
    """The app's window. The syncing runs on a worker thread; it sends log lines and status changes
    through a queue, which the window reads a few times a second (Tk isn't thread-safe)."""

    def __init__(self, root):
        global _ui_queue
        self.root = root
        self.queue = queue.Queue()
        _ui_queue = self.queue
        self.info = {}          # latest status values from the worker
        self.config = None
        self.companion = None
        self.stop = None
        self.needs_folder = False
        self.started_at = time.time()
        self.painted = []       # (widget, {option: color name}) to recolor when the theme changes
        self.dark = system_dark(root)
        self.colors = THEMES["dark" if self.dark else "light"]

        root.withdraw()  # build and color everything before showing it, so it doesn't flash
        root.title("Auction Avatar")
        root.minsize(600, 560)
        root.protocol("WM_DELETE_WINDOW", self.quit)

        base = tkfont.nametofont("TkDefaultFont").actual()
        family = base["family"]
        body = abs(base["size"]) + (1 if sys.platform == "win32" else 0)
        self.fonts = {
            "body": tkfont.Font(family=family, size=body),
            "bold": tkfont.Font(family=family, size=body, weight="bold"),
            "small": tkfont.Font(family=family, size=body - 1),
            "label": tkfont.Font(family=family, size=body - 1, weight="bold"),
            "headline": tkfont.Font(family=family, size=body + 3, weight="bold"),
            "title": tkfont.Font(family=family, size=body + 6, weight="bold"),
            "mono": tkfont.Font(family=next((f for f in ("Consolas", "Menlo", "SF Mono")
                                             if f in tkfont.families(root)),
                                            tkfont.nametofont("TkFixedFont").actual()["family"]), size=body - 1),
        }
        self.style = ttk.Style(root)
        self.style.theme_use("clam")  # the one ttk theme that lets every color be set

        outer = self.frame(root, "bg", padx=22, pady=18)
        outer.pack(fill="both", expand=True)

        # Header: logo, name, version
        head = self.frame(outer, "bg")
        head.pack(fill="x")
        self.logo = self.load_logo()
        if self.logo:
            self.paint(tk.Label(head, image=self.logo, bd=0), bg="bg").pack(side="left", padx=(0, 10))
        self.paint(tk.Label(head, text="Auction Avatar", font=self.fonts["title"]), bg="bg", fg="text").pack(side="left")
        self.paint(tk.Label(head, text="for WoW: Forever", font=self.fonts["body"]),
                   bg="bg", fg="muted").pack(side="left", padx=(10, 0), pady=(6, 0))
        pill = self.paint(tk.Label(head, text=f"Version {APP_VERSION}", font=self.fonts["small"], padx=10, pady=3),
                          bg="subtle", fg="muted")
        pill.pack(side="right")

        # Status card: a colored dot, a headline and what it means
        status_card = self.card(outer)
        status_card.pack(fill="x", pady=(16, 0))
        inner = self.frame(status_card, "card", padx=18, pady=16)
        inner.pack(fill="x")
        self.dot = self.paint(tk.Canvas(inner, width=16, height=16, highlightthickness=0, bd=0), bg="card")
        self.dot.pack(side="left", anchor="n", pady=(7, 0))
        self.dot_shape = self.dot.create_oval(2, 2, 14, 14, width=0)
        text_col = self.frame(inner, "card")
        text_col.pack(side="left", fill="x", expand=True, padx=(12, 0))
        self.headline = self.paint(tk.Label(text_col, font=self.fonts["headline"], anchor="w"), bg="card", fg="text")
        self.headline.pack(fill="x")
        self.detail = self.paint(tk.Label(text_col, font=self.fonts["body"], anchor="w", justify="left",
                                          wraplength=420), bg="card", fg="muted")
        self.detail.pack(fill="x", pady=(2, 0))
        # Wrap text to the space there is (fixed pixel widths wrap too early on scaled screens).
        text_col.bind("<Configure>", lambda e: self.detail.configure(wraplength=max(200, e.width - 4)))
        self.primary_btn = ttk.Button(inner, text="Choose WoW folder", style="Accent.TButton",
                                      command=self.choose_folder)

        # Details card: one row per thing the app does
        details = self.card(outer)
        details.pack(fill="x", pady=(12, 0))
        self.values = {}
        rows = [("prices", "PRICES", None), ("scans", "YOUR SCANS", None),
                ("wow", "WOW FOLDER", ("Change", self.choose_folder)),
                ("updates", "UPDATES", ("Check now", self.check_updates))]
        self.row_buttons = {}
        for n, (key, label, button) in enumerate(rows):
            if n:
                self.paint(tk.Frame(details, height=1), bg="border").pack(fill="x", padx=18)
            row = self.frame(details, "card", padx=18, pady=11)
            row.pack(fill="x")
            row.columnconfigure(1, weight=1)
            self.paint(tk.Label(row, text=label, font=self.fonts["label"], width=12, anchor="nw"),
                       bg="card", fg="muted").grid(row=0, column=0, sticky="nw", pady=(1, 0))
            value = self.paint(tk.Label(row, font=self.fonts["body"], anchor="w", justify="left", wraplength=330),
                               bg="card", fg="text")
            value.grid(row=0, column=1, sticky="w", padx=(8, 8))
            self.values[key] = value
            btn = None
            if button:
                btn = ttk.Button(row, text=button[0], style="Subtle.TButton", command=button[1])
                btn.grid(row=0, column=2, sticky="e")
                self.row_buttons[key] = btn

            def rewrap(e, value=value, btn=btn, row=row):
                label_w = row.grid_bbox(0, 0)[2]
                value.configure(wraplength=max(160, e.width - label_w - (btn.winfo_width() if btn else 0) - 60))
            row.bind("<Configure>", rewrap)

        # Banner for new prices
        self.hint = self.frame(outer, "hint_bg", padx=14, pady=9)
        self.paint(tk.Label(self.hint, text="New prices downloaded. Type /reload in game to load them.",
                            font=self.fonts["bold"], anchor="w"), bg="hint_bg", fg="hint_text").pack(fill="x")

        # Folder buttons
        self.actions = self.frame(outer, "bg")
        self.actions.pack(fill="x", pady=(12, 0))
        ttk.Button(self.actions, text="Open addon folder", style="Subtle.TButton",
                   command=self.open_addon_folder).pack(side="left")
        ttk.Button(self.actions, text="Open app folder", style="Subtle.TButton",
                   command=lambda: open_folder(BASE_DIR)).pack(side="left", padx=(8, 0))
        ttk.Button(self.actions, text="Open market", style="Subtle.TButton",
                   command=self.open_market).pack(side="right")

        # Activity log
        log_card = self.card(outer)
        log_card.pack(fill="both", expand=True, pady=(12, 0))
        self.paint(tk.Label(log_card, text="ACTIVITY", font=self.fonts["label"], anchor="w", padx=18, pady=10),
                   bg="card", fg="muted").pack(fill="x")
        log_body = self.frame(log_card, "card", padx=12)
        log_body.pack(fill="both", expand=True, pady=(0, 12))
        self.log_text = self.paint(tk.Text(log_body, height=7, width=72, wrap="word", state="disabled",
                                           relief="flat", bd=0, highlightthickness=0, font=self.fonts["mono"],
                                           padx=8, pady=6),
                                   bg="log_bg", fg="log_text", selectbackground="accent",
                                   selectforeground="accent_text", insertbackground="text")
        scroll = ttk.Scrollbar(log_body, command=self.log_text.yview, style="Log.Vertical.TScrollbar")
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

        self.apply_theme()
        self.refresh()
        root.deiconify()
        set_windows_title_bar(root, self.dark)
        root.after(50, self.start)
        root.after(200, self.poll)
        root.after(3000, self.watch_theme)

    # ---- theme
    def paint(self, widget, **options):
        """Remembers which theme colors a widget uses, and applies them."""
        self.painted.append((widget, options))
        widget.configure(**{k: self.colors[v] for k, v in options.items()})
        return widget

    def frame(self, parent, bg: str, **kw):
        return self.paint(tk.Frame(parent, bd=0, **kw), bg=bg)

    def card(self, parent):
        return self.paint(tk.Frame(parent, bd=0, highlightthickness=1), bg="card", highlightbackground="border",
                          highlightcolor="border")

    def load_logo(self):
        # Images don't scale with the screen like text does, so pick the size that matches.
        scale = self.root.winfo_fpixels("1i") / 96
        size = 64 if scale >= 1.75 else 48 if scale >= 1.25 else 32
        path = os.path.join(RESOURCE_DIR, "icons", f"header-{size}.png")
        try:
            return tk.PhotoImage(file=path) if os.path.exists(path) else None
        except tk.TclError:
            return None

    def apply_theme(self) -> None:
        c = self.colors
        self.root.configure(bg=c["bg"])
        for widget, options in self.painted:
            widget.configure(**{k: c[v] for k, v in options.items()})
        st = self.style
        for name, bg, hover, fg in (("Accent.TButton", c["accent"], c["accent_hover"], c["accent_text"]),
                                    ("Subtle.TButton", c["subtle"], c["subtle_hover"], c["text"])):
            st.configure(name, background=bg, foreground=fg, bordercolor=bg, lightcolor=bg, darkcolor=bg,
                         focuscolor=bg, font=self.fonts["bold" if name.startswith("Accent") else "body"],
                         padding=(14, 6), relief="flat", borderwidth=0)
            st.map(name, background=[("disabled", c["subtle"]), ("pressed", hover), ("active", hover)],
                   foreground=[("disabled", c["muted"])],
                   bordercolor=[("pressed", hover), ("active", hover)],
                   lightcolor=[("pressed", hover), ("active", hover)],
                   darkcolor=[("pressed", hover), ("active", hover)],
                   focuscolor=[("active", hover)])
        st.configure("Log.Vertical.TScrollbar", troughcolor=c["log_bg"], background=c["subtle"],
                     bordercolor=c["log_bg"], lightcolor=c["subtle"], darkcolor=c["subtle"],
                     arrowcolor=c["muted"], gripcount=0, arrowsize=12, relief="flat")
        st.map("Log.Vertical.TScrollbar", background=[("active", c["subtle_hover"])])

    def watch_theme(self) -> None:
        dark = system_dark(self.root)
        if dark != self.dark:
            self.dark = dark
            self.colors = THEMES["dark" if dark else "light"]
            self.apply_theme()
            self.refresh()
            set_windows_title_bar(self.root, dark)
            # Windows only redraws the title bar when the window changes; nudge it.
            w, h = self.root.winfo_width(), self.root.winfo_height()
            self.root.geometry(f"{w + 1}x{h}")
            self.root.after(50, lambda: self.root.geometry(f"{w}x{h}"))
        self.root.after(3000, self.watch_theme)

    # ---- worker
    def start(self) -> None:
        log(f"Auction Avatar {APP_VERSION} starting.")
        problem = leave_translocation()  # exits and reopens the app if it fixed things
        if problem:
            self.fail(problem)
            self.row_buttons["wow"].state(["disabled"])
            return
        try:
            self.config = load_config()
        except FatalError as e:
            self.fail(str(e))
            self.row_buttons["wow"].state(["disabled"])
            return
        wow = self.config.get("wow_dir") or detect_wow_dir()
        if not wow or not os.path.isdir(wow):
            self.need_folder("Couldn't find WoW: Forever." if not wow else f"WoW folder not found: {wow}.")
            return
        if not is_forever_dir(wow):
            self.need_folder(f"Auction Avatar is only for WoW: Forever, and {os.path.normpath(wow)} isn't its folder.")
            return
        self.config["wow_dir"] = wow
        self.launch()

    def launch(self) -> None:
        self.info.pop("error", None)
        self.needs_folder = False
        self.stop = threading.Event()
        self.companion = None
        config, stop = dict(self.config), self.stop

        def work():
            try:
                # Only the current sync counts; an old one being replaced may still be finishing.
                run_services(config, stop, register=lambda c: stop is self.stop and setattr(self, "companion", c))
            except FatalError as e:
                log(str(e))
                status("error", str(e))
            except Exception as e:
                log(f"Unexpected error: {e!r}")
                status("error", f"Unexpected error: {e}")

        threading.Thread(target=work, daemon=True, name="sync").start()
        self.refresh()

    def fail(self, message: str) -> None:
        log(message)
        self.info["error"] = message
        self.refresh()

    def need_folder(self, message: str) -> None:
        log(message + " Click Choose WoW folder to pick your game folder.")
        self.info["error"] = message + " Choose WoW: Forever's folder (_forever_ inside World of Warcraft)."
        self.needs_folder = True
        self.refresh()

    # ---- buttons
    def choose_folder(self) -> None:
        start = (self.config or {}).get("wow_dir") or ("/Applications" if sys.platform == "darwin" else "C:\\")
        picked = filedialog.askdirectory(parent=self.root, title="Choose your WoW: Forever folder",
                                         initialdir=start if os.path.isdir(start) else None, mustexist=True)
        if not picked:
            return
        wow = resolve_wow_dir(picked)
        if not wow:
            messagebox.showerror("Not WoW: Forever", "That isn't WoW: Forever's folder. Auction Avatar "
                                 "only works with WoW: Forever.\n\nPick the World of Warcraft folder, or the "
                                 "_forever_ folder inside it.", parent=self.root)
            return
        try:
            save_config({"wow_dir": wow})
        except (OSError, ValueError) as e:
            messagebox.showerror("Couldn't save", f"Couldn't save config.json: {e}", parent=self.root)
            return
        log(f"WoW folder set to {wow}")
        if self.stop:
            self.stop.set()  # the old sync ends at its next pause
        self.config["wow_dir"] = wow
        self.launch()

    def check_updates(self) -> None:
        if self.companion:
            log("Checking for updates...")
            self.companion.update_now.set()

    def open_market(self) -> None:
        """Opens the website's market page, on the ruleset last uploaded or played here."""
        server = (self.info.get("server") or (self.config or {}).get("server_url") or "").rstrip("/")
        if not server.startswith(("https://", "http://")):
            messagebox.showinfo("Not connected yet", "The app isn't connected to the price server yet.",
                                parent=self.root)
            return
        url = server + "/market"
        realm = (self.info.get("upload") or {}).get("realm")
        if not realm and self.companion:
            try:
                realm = self.companion.last_played()
            except Exception:
                realm = None
        if realm:
            url += "?ruleset=" + urllib.parse.quote(realm)
        webbrowser.open(url)

    def open_addon_folder(self) -> None:
        wow = (self.config or {}).get("wow_dir")
        path = wow and os.path.join(wow, "Interface", "AddOns", ADDON_NAME)
        if path and os.path.isdir(path):
            open_folder(path)
        else:
            messagebox.showinfo("Not installed yet", "The addon isn't installed yet. Choose your WoW folder first.",
                                parent=self.root)

    def quit(self) -> None:
        if self.stop:
            self.stop.set()
        self.root.destroy()

    # ---- display
    def poll(self) -> None:
        lines = []
        try:
            while True:
                item = self.queue.get_nowait()
                if item[0] == "log":
                    lines.append(item[1])
                else:
                    self.info[item[1]] = item[2]
        except queue.Empty:
            pass
        if lines:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            excess = int(self.log_text.index("end-1c").split(".")[0]) - 500
            if excess > 0:
                self.log_text.delete("1.0", f"{excess}.0")
            self.log_text.configure(state="disabled")
            self.log_text.see("end")
        self.refresh()
        self.root.after(250, self.poll)

    def refresh(self) -> None:
        i, c = self.info, self.colors
        if i.get("error"):
            dot, headline, detail = c["bad"], "Needs your attention", i["error"]
        elif self.companion is None:
            dot, headline, detail = c["idle"], "Starting...", "Getting things ready."
        elif i.get("offline"):
            dot, headline, detail = (c["warn"], "Can't reach the price server",
                                     "Retrying every minute. The prices you already have still work.")
        else:
            server = urllib.parse.urlsplit(i.get("server", "")).netloc or "the price server"
            dot, headline, detail = (c["ok"], "Running",
                                     f"Connected to {server}. Keep this window open while you play.")
        self.dot.itemconfigure(self.dot_shape, fill=dot)
        self.headline.configure(text=headline)
        self.detail.configure(text=detail)
        if self.needs_folder:
            self.primary_btn.pack(side="right", anchor="center", padx=(12, 0))
        else:
            self.primary_btn.pack_forget()
        self.row_buttons["updates"].state(["!disabled"] if self.companion else ["disabled"])

        wow = (self.config or {}).get("wow_dir")
        self.values["wow"].configure(text=os.path.normpath(wow) if wow else "Not set")

        prices = i.get("prices")
        if prices:
            text = f"Downloaded {ago(prices['at'])} for {prices['rulesets']} ruleset" + (
                "s" if prices["rulesets"] != 1 else "") + "."
            if i.get("checked_at") and i["checked_at"] - prices["at"] > 5:
                text += f" Checked again {ago(i['checked_at'])}."
        elif i.get("checked_at"):
            text = f"Up to date. Checked {ago(i['checked_at'])}."
        else:
            text = "Not checked yet."
        self.values["prices"].configure(text=text)
        if prices and prices["at"] > self.started_at + 5:
            if not self.hint.winfo_ismapped():
                self.hint.pack(fill="x", pady=(12, 0), before=self.actions)
        elif self.hint.winfo_ismapped():
            self.hint.pack_forget()

        up = i.get("upload")
        if up and up.get("error"):
            text = f"Scan for {up['realm']} {up['error']} ({ago(up['at'])}). See Activity below."
        elif up:
            items = f"{up['items']:,} items" if isinstance(up.get("items"), int) else "done"
            text = f"Uploaded {up['realm']} ({items}) {ago(up['at'])}."
        else:
            text = "None needed: prices come from Blizzard every hour. Full Scan in game is optional."
        self.values["scans"].configure(text=text)

        auto = (self.config or {}).get("auto_update", True) is not False
        self.values["updates"].configure(text=i.get("update_note") or (
            "Automatic. The app updates itself and restarts." if auto else "Automatic updates are off."))


def run_gui() -> bool:
    """Runs the window until it's closed. False if it couldn't open (no display, or Tk broken)."""
    if sys.platform == "win32":
        try:  # sharp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    try:
        root = tk.Tk()
    except tk.TclError as e:
        log(f"Couldn't open the window ({e}); running in the terminal instead.")
        return False
    icon = os.path.join(RESOURCE_DIR, "icons", "window.png")
    if os.path.exists(icon):
        try:  # title bar and taskbar; the app file itself gets its icon from the build
            root.icon_image = tk.PhotoImage(file=icon)  # kept on root, or Tk drops it
            root.iconphoto(True, root.icon_image)
        except tk.TclError:
            pass
    AppWindow(root)
    root.mainloop()
    return True


def main() -> None:
    if "--self-test" in sys.argv:
        idx = sys.argv.index("--self-test")
        self_test(sys.argv[idx + 1] if idx + 1 < len(sys.argv) else None)
        return
    if "--check-https" in sys.argv:  # older builds' check; kept for compatibility
        self_test(None)
        return
    trim_log()
    if MAC_APP and "/AppTranslocation/" not in MAC_APP:
        try:
            os.remove(RELAUNCH_MARKER)  # reopened from the real folder: done with it
        except OSError:
            pass
    if tk is None or "--console" in sys.argv:
        run_console()
        return
    if not run_gui():
        run_console()


if __name__ == "__main__":
    main()
