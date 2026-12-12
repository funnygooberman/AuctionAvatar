"""AuctionPriceSync companion app.

WoW addons can't use the internet, so this runs alongside the game and:
  * Uploads: watches WTF/Account/*/SavedVariables/AuctionPriceSync.lua for new scans
    (written when you /reload or log out) and sends them to the server.
    Only needed if you scan; requires "api_key" in config.json.
  * Downloads: fetches the latest prices from the server every few minutes and writes
    Interface/AddOns/AuctionPriceSync/Data.lua, which the addon loads on login or /reload.

Standard library only. Run:  python aps_companion.py   (config.json next to this file)
"""

import glob
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
ADDON_NAME = "AuctionPriceSync"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


WOW_FLAVORS = ["_classic_era_", "_anniversary_", "_classic_", "_retail_"]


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
    """Finds the game flavor folder that has this addon installed."""
    for root in wow_install_roots():
        for flavor in WOW_FLAVORS:
            path = os.path.join(root, flavor)
            if os.path.isdir(os.path.join(path, "Interface", "AddOns", ADDON_NAME)):
                return path
    return None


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

def http_json(url: str, payload=None, api_key: str = "", timeout: int = 60):
    headers = {"Accept-Encoding": "gzip", "User-Agent": "AuctionPriceSync-Companion/0.1"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["X-Api-Key"] = api_key
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        return json.loads(body.decode("utf-8"))


# --------------------------------------------------------------------------- App

class Companion:
    def __init__(self, config: dict):
        self.wow_dir = config["wow_dir"]
        self.server = config["server_url"].rstrip("/")
        self.api_key = config.get("api_key", "").strip()
        self.download_interval = int(config.get("download_interval_seconds", 300))
        self.check_interval = int(config.get("check_interval_seconds", 10))
        self.data_lua = os.path.join(self.wow_dir, "Interface", "AddOns", ADDON_NAME, "Data.lua")
        self.mtimes: dict[str, float] = {}
        self.state = {"uploaded": {}, "version": 0}
        if os.path.exists(STATE_PATH):
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                self.state.update(json.load(f))

    def save_state(self) -> None:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=2)
        os.replace(tmp, STATE_PATH)

    # ---- upload
    def check_uploads(self) -> None:
        if not self.api_key:
            return
        pattern = os.path.join(self.wow_dir, "WTF", "Account", "*", "SavedVariables", ADDON_NAME + ".lua")
        for path in glob.glob(pattern):
            mtime = os.path.getmtime(path)
            if self.mtimes.get(path) == mtime:
                continue
            try:
                db = parse_saved_variables(path).get("AuctionPriceSyncDB") or {}
            except Exception as e:  # file may be mid-write; retry next tick
                log(f"Couldn't read {path}: {e}")
                continue
            ok = True
            for realm_key, scan in (db.get("scans") or {}).items():
                scanned_at = int(scan.get("scannedAt") or 0)
                if scanned_at <= self.state["uploaded"].get(realm_key, 0) or not scan.get("data"):
                    continue
                try:
                    res = http_json(f"{self.server}/api/scans",
                                    {"realm_key": realm_key, "scanned_at": scanned_at, "data": scan["data"]},
                                    api_key=self.api_key)
                    self.state["uploaded"][realm_key] = scanned_at
                    self.save_state()
                    log(f"Uploaded scan for {realm_key}: {res.get('items')} items")
                except urllib.error.HTTPError as e:
                    log(f"Upload failed for {realm_key}: HTTP {e.code} {e.read().decode(errors='replace')}")
                    ok = e.code < 500 and e.code != 429  # retry server errors later
                except Exception as e:
                    log(f"Upload failed for {realm_key}: {e}")
                    ok = False
            if ok:
                self.mtimes[path] = mtime

    # ---- download
    def download(self) -> None:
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
        log(f"Downloaded prices for {len(res['realms'])} realm(s). /reload in game to load them.")

    def write_data_lua(self, res: dict) -> None:
        if not os.path.isdir(os.path.dirname(self.data_lua)):
            raise SystemExit(f"Addon folder not found: {os.path.dirname(self.data_lua)}\n"
                             f"Check wow_dir in config.json and that the addon is installed.")
        lines = [
            f"-- Generated by the AuctionPriceSync companion app at {datetime.now():%Y-%m-%d %H:%M:%S}.",
            "-- Do not edit; it is overwritten.",
            "AuctionPriceSync_ServerData = {",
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
        log("Uploading: " + ("enabled" if self.api_key else "disabled (no api_key; download only)"))
        next_download = 0.0
        while True:
            self.check_uploads()
            if time.time() >= next_download:
                self.download()
                next_download = time.time() + self.download_interval
            time.sleep(self.check_interval)


def main() -> None:
    if not os.path.exists(CONFIG_PATH):
        raise SystemExit(f"Missing {CONFIG_PATH}.\n"
                         f"Download config.json from the AuctionPriceSync website and put it next to this app.")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)
    if not config.get("server_url"):
        raise SystemExit("config.json has no server_url.")
    if not config.get("wow_dir"):
        found = detect_wow_dir()
        if not found:
            raise SystemExit("Couldn't find your WoW folder with the AuctionPriceSync addon installed.\n"
                             "Install the addon first, or set wow_dir in config.json to your game folder, e.g.\n"
                             r"  C:\Program Files (x86)\World of Warcraft\_classic_era_" "\n"
                             "  /Applications/World of Warcraft/_classic_era_")
        config["wow_dir"] = found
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
