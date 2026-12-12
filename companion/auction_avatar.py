"""Auction Avatar companion app.

WoW addons can't use the internet, so this runs alongside the game and:
  * Installs/updates the addon from the bundled addon/AuctionAvatar folder, if present.
  * Uploads: watches WTF/Account/*/SavedVariables/AuctionAvatar.lua for new scans
    (written when you /reload or log out) and sends them to the server.
  * Downloads: fetches the latest prices from the server every few minutes and writes
    Interface/AddOns/AuctionAvatar/Data.lua, which the addon loads on login or /reload.
  * Reports usage: a random install id (made here, not tied to any account), the app version,
    the OS, and the rulesets played. This powers the server's usage dashboard.
  * Updates itself: checks the server for a newer release at startup and every few hours, and
    if there is one, replaces this app and the bundled addon, then restarts.

Standard library only (the Mac build also bundles certifi for HTTPS certificates). Run:  python auction_avatar.py   (config.json next to this file)
"""

import glob
import gzip
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
ADDON_NAME = "AuctionAvatar"
APP_VERSION = "dev"  # replaced with the release tag by the build
UPLOAD_RETRY_DELAY = 600  # seconds to wait after a failed or rate-limited upload
UPDATE_CHECK_INTERVAL = 6 * 3600
PING_INTERVAL = 300  # usage check-ins stay every 5 minutes, however often prices are checked
FROZEN = getattr(sys, "frozen", False)  # running as the built app (not from source)
# Which download this app updates from. The Intel Mac build reports x86_64 even under Rosetta.
PLATFORM = {"win32": "windows", "darwin": "mac-intel" if platform.machine() == "x86_64" else "mac"}.get(sys.platform)
EXE_NAME = "AuctionAvatar.exe" if sys.platform == "win32" else "AuctionAvatar"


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


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


WOW_FLAVORS = ["_forever_", "_classic_era_", "_anniversary_", "_classic_", "_retail_"]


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
    """Finds the game folder: first one with this addon installed, else the first that exists
    (WoW Forever preferred)."""
    candidates = [os.path.join(root, flavor) for flavor in WOW_FLAVORS for root in wow_install_roots()]
    for path in candidates:
        if os.path.isdir(os.path.join(path, "Interface", "AddOns", ADDON_NAME)):
            return path
    for path in candidates:
        if os.path.isdir(path):
            return path
    return None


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
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            on_disk = json.load(f)  # only change server_url; keep the rest as the player left it
        on_disk["server_url"] = new
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(on_disk, f, indent=2)
        os.replace(tmp, CONFIG_PATH)
    except Exception:
        return
    config["server_url"] = new
    log(f"The server moved to {new}; config.json is updated.")


# --------------------------------------------------------------------------- Self-update

def parse_version(v):
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", (v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def cleanup_after_update() -> None:
    """Removes leftovers from a previous update (the old app is kept until the new one starts)."""
    for name in (EXE_NAME + ".old", ".update", ".update.zip"):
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


def check_for_update(server: str) -> None:
    """If the server has a newer release, installs it and restarts. Returns if there's nothing to do
    or the update failed (it's tried again later)."""
    current = parse_version(APP_VERSION)
    if not (FROZEN and PLATFORM and current):
        return  # running from source, or a dev build
    try:
        latest_tag = http_json(f"{server}/api/downloads", timeout=20).get("version")
    except Exception:
        return
    latest = parse_version(latest_tag)
    if not latest or latest <= current:
        return

    log(f"Updating Auction Avatar from {APP_VERSION} to {latest_tag}...")
    zip_path = os.path.join(BASE_DIR, ".update.zip")
    work = os.path.join(BASE_DIR, ".update")
    exe = os.path.join(BASE_DIR, EXE_NAME)
    old_exe = exe + ".old"
    try:
        req = urllib.request.Request(f"{server}/download/{PLATFORM}?update=1",
                                     headers={"User-Agent": f"AuctionAvatar-Companion/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=300, context=SSL_CONTEXT) as resp, open(zip_path, "wb") as f:
            shutil.copyfileobj(resp, f)
        if os.path.isdir(work):
            shutil.rmtree(work)
        with zipfile.ZipFile(zip_path) as z:
            for info in z.infolist():  # refuse paths that would land outside the work folder
                target = os.path.realpath(os.path.join(work, info.filename))
                if not target.startswith(os.path.realpath(work) + os.sep):
                    raise ValueError(f"unsafe path in update: {info.filename}")
            z.extractall(work)

        root = next((d for d, _, files in os.walk(work) if EXE_NAME in files), None)
        if not root or not os.path.isdir(os.path.join(root, "addon", ADDON_NAME)):
            raise ValueError("the download doesn't look like an Auction Avatar bundle")

        # The addon and readme first; the app last, so a failure leaves a working app behind.
        addon_dst = os.path.join(BASE_DIR, "addon", ADDON_NAME)
        if os.path.isdir(addon_dst):
            shutil.rmtree(addon_dst)
        shutil.copytree(os.path.join(root, "addon", ADDON_NAME), addon_dst)
        if os.path.exists(os.path.join(root, "README.txt")):
            shutil.copy2(os.path.join(root, "README.txt"), os.path.join(BASE_DIR, "README.txt"))

        new_exe = os.path.join(root, EXE_NAME)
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
    except Exception as e:
        log(f"Update failed: {e}. Trying again later.")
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
    restart(exe)


def restart(exe: str) -> None:
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # the new app must unpack itself, not reuse our files
    env.pop("_MEIPASS2", None)
    sys.stdout.flush()
    if sys.platform == "win32":
        subprocess.Popen([exe], cwd=BASE_DIR, env=env)  # shares this console window
        os._exit(0)
    os.execve(exe, [exe], env)  # macOS: replace this process, keeping the Terminal window


# --------------------------------------------------------------------------- App

class Companion:
    def __init__(self, config: dict):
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
                    self.state["uploaded"][realm_key] = scanned_at
                    self.save_state()
                except Exception as e:
                    log(f"Upload failed for {realm_key}: {e}; retrying in {UPLOAD_RETRY_DELAY // 60} minutes.")
                    self.upload_retry_at = time.time() + UPLOAD_RETRY_DELAY
                    return
            self.mtimes[path] = mtime

    # ---- download
    def download(self) -> None:
        self.ping()
        since = self.state.get("version", 0) if os.path.exists(self.data_lua) else 0
        try:
            res = http_json(f"{self.server}/api/prices?since={since}")
        except Exception as e:
            log(f"Download failed: {e}")
            return
        if res.get("realms") is None:
            return  # unchanged
        self.write_data_lua(res)
        self.state["version"] = res["version"]
        self.save_state()
        log(f"Downloaded prices for {len(res['realms'])} ruleset(s). /reload in game to load them.")

    def write_data_lua(self, res: dict) -> None:
        if not os.path.isdir(os.path.dirname(self.data_lua)):
            raise SystemExit(f"Addon folder not found: {os.path.dirname(self.data_lua)}\n"
                             f"Check wow_dir in config.json and that the addon is installed.")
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
        lines += ["  },", "}", ""]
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
        while True:
            self.check_uploads()
            if time.time() >= self.next_download:
                self.download()
                self.next_download = time.time() + self.download_interval
            if self.auto_update and time.time() >= self.next_update_check:
                self.next_update_check = time.time() + UPDATE_CHECK_INTERVAL
                check_for_update(self.server)
            time.sleep(self.check_interval)


def main() -> None:
    if "--check-https" in sys.argv:  # used by the build to make sure HTTPS works in the packaged app
        with urllib.request.urlopen("https://github.com", timeout=30, context=SSL_CONTEXT) as resp:
            print(f"HTTPS OK ({resp.status}), certificates: {SSL_SOURCE}")
        return
    if not os.path.exists(CONFIG_PATH):
        raise SystemExit(f"Missing {CONFIG_PATH}.\n"
                         f"Download Auction Avatar again from the website; the download includes it.")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)
    if not config.get("server_url"):
        raise SystemExit("config.json has no server_url.")
    if not config.get("wow_dir"):
        found = detect_wow_dir()
        if not found:
            raise SystemExit("Couldn't find your World of Warcraft folder.\n"
                             "Open config.json in a text editor and set wow_dir to your game folder, e.g.\n"
                             r"  C:\\Program Files (x86)\\World of Warcraft\\_forever_" "\n"
                             "  /Applications/World of Warcraft/_forever_")
        config["wow_dir"] = found
    if not os.path.isdir(config["wow_dir"]):
        raise SystemExit(f"WoW folder not found: {config['wow_dir']}\nCheck wow_dir in config.json.")

    cleanup_after_update()
    follow_server_move(config)
    if config.get("auto_update", True) is not False:
        check_for_update(config["server_url"].rstrip("/"))  # restarts the app if it updated

    if install_addon(config["wow_dir"]):
        log(f"Installed the Auction Avatar addon into {os.path.join(config['wow_dir'], 'Interface', 'AddOns')}")
        log("If WoW is open, restart it so the addon shows up.")
    try:
        Companion(config).run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            print(e.code if isinstance(e.code, str) else f"Exited with code {e.code}", file=sys.stderr)
            if getattr(sys, "frozen", False):
                input("\nPress Enter to close...")
            sys.exit(1)
