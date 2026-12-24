"""Auction Avatar price server.

POST /api/scans          upload a scan (X-Api-Key: PUBLIC_UPLOAD_KEY or one of UPLOAD_API_KEYS)
GET  /api/prices         latest prices for all realms (?since=<version> to skip if unchanged)
GET  /api/realms         summary per ruleset (items, newest scan)
GET  /api/items          search one ruleset's prices (?ruleset=&q=&sort=&dir=&limit=&offset=)
GET  /prices             price search page
GET  /api/market         one ruleset's market: price and supply changes, deals, vendor flips (?ruleset=&cat=)
GET  /api/item           one item's info, price and daily history (?ruleset=&id=)
GET  /market             market page
GET  /icons/{name}.jpg   item icons (looked up in the background and kept; see BLIZZARD_CLIENT_ID)

With Blizzard API keys, every Auction House is also read from Blizzard each hour and stored like a
trusted full scan (see AH_HOUSES).
GET  /api/downloads      files available in DOWNLOADS_DIR
GET  /download/{platform}  windows|mac: complete bundle with config.json added
GET  /config.json        companion config for this server
POST /api/ping           companion usage report (install id, version, OS, realms)
GET  /                   website
GET  /admin/             usage dashboard (HTTP Basic auth, ADMIN_PASSWORD)
GET  /admin/api/summary  dashboard data
GET  /health

Each new full scan replaces its ruleset's prices: items it didn't see are removed. A public-key
scan with far fewer items than the ruleset has only updates its own items (MIN_FULL_SCAN_SHARE).
Every hour, prices not seen in a scan for MAX_AGE_DAYS are deleted (rulesets nobody scans anymore).
"""

import gzip
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
import zipfile
from collections import deque
from contextlib import closing

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

DB_PATH = os.environ.get("DB_PATH", "prices.db")
# Private keys (yours): no rate limit. Never shipped to players.
UPLOAD_KEYS = {k.strip() for k in os.environ.get("UPLOAD_API_KEYS", "").split(",") if k.strip()}
# Shared key that goes into every player's config.json. Treat it as public.
PUBLIC_UPLOAD_KEY = os.environ.get("PUBLIC_UPLOAD_KEY", "").strip()
UPLOADS_PER_HOUR_PER_IP = int(os.environ.get("UPLOADS_PER_HOUR_PER_IP", "6"))
MAX_AGE_DAYS = int(os.environ.get("MAX_AGE_DAYS", "14"))
DOWNLOADS_DIR = os.environ.get("DOWNLOADS_DIR", "downloads")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
NEW_INSTALLS_PER_IP_PER_DAY = int(os.environ.get("NEW_INSTALLS_PER_IP_PER_DAY", "5"))
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
# Daily price snapshots for the market page's charts and price changes are kept this long.
HISTORY_DAYS = int(os.environ.get("HISTORY_DAYS", "90"))
# Auction Avatar is for WoW: Forever only, and every piece of data comes from WoW: Forever:
# prices from Blizzard's WoW: Forever Auction House data (and the addon, which only runs there),
# and item icons, categories and vendor prices from Blizzard's WoW: Forever game data. Nothing is
# taken from Classic, Classic Era, retail or third-party sites, even for items Forever's data
# doesn't know yet; those show without an icon until it does.
# BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET are free, from https://develop.battle.net.
BLIZZARD_CLIENT_ID = os.environ.get("BLIZZARD_CLIENT_ID", "").strip()
BLIZZARD_CLIENT_SECRET = os.environ.get("BLIZZARD_CLIENT_SECRET", "").strip()
BLIZZARD_REGION = (os.environ.get("BLIZZARD_REGION", "").strip() or "us").lower()
BLIZZARD_NAMESPACE = f"static-forever-{BLIZZARD_REGION}"  # WoW: Forever's items and their icons
USE_BLIZZARD = bool(BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET)
ITEM_INFO_SOURCE = "WoW Forever"
ICON_URL = f"https://render.worldofwarcraft.com/forever-{BLIZZARD_REGION}/icons/56/{{icon}}.jpg"
ICON_DIR = os.environ.get("ICON_DIR") or os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "icons")
# Item lookups (two requests each) run on this many threads at once, each waiting this many seconds
# before a lookup. Blizzard allows 100 requests a second; this stays well under it.
ITEM_INFO_WORKERS = max(1, int(os.environ.get("ITEM_INFO_WORKERS", "8")))
ITEM_INFO_DELAY = float(os.environ.get("ITEM_INFO_DELAY", "0.1"))

# id:min:qty:seen, optionally followed by :median:max (unit prices in copper)
ENTRY_RE = re.compile(r"(\d+):(\d+):(\d+):(\d+)(?::(\d+):(\d+))?")
MAX_ENTRIES = 250_000
MAX_ITEM_ID = 10_000_000
MAX_PRICE = 100_000_000_000   # 10 million gold, in copper
MAX_QUANTITY = 10_000_000
MAX_SCAN_AGE = 2 * 86400      # reject scans older than 2 days
MAX_CLOCK_AHEAD = 600         # allow players' PC clocks to run up to 10 minutes fast
MAX_UPLOAD_BYTES = 32_000_000 # whole request body; Caddy enforces the same limit
# A scan with fewer than this share of a ruleset's current items doesn't remove the rest
# (stops one bogus upload from wiping real prices). Trusted keys aren't limited.
MIN_FULL_SCAN_SHARE = 0.3
MIN_ITEMS_FOR_SHARE_CHECK = 100
CLEANUP_INTERVAL = 3600       # how often prices not seen in MAX_AGE_DAYS are deleted
INSTALL_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# What the addon's ns.RulesetKey() can produce: "<region> <ruleset>-<faction>", e.g. "US PvP-Horde".
RULESET_RE = re.compile(r"^(US|EU|KR|TW|CN) (PvE|PvP|RP|RPPvP|Hardcore)-(Alliance|Horde|Neutral)$")

BUNDLES = {
    "windows": "AuctionAvatar-Windows.zip",
    "mac": "AuctionAvatar-macOS-arm64.zip",          # Apple Silicon
    "mac-intel": "AuctionAvatar-macOS-x86_64.zip",
}
# The Windows app as an exe plus a folder of files, which is what players download. The single-file
# exe in BUNDLES["windows"] is only for apps up to v1.0.16, whose updater can only replace the exe;
# it then switches itself to this one.
WINDOWS_FOLDER_BUNDLE = "AuctionAvatar-Windows-folder.zip"

app = FastAPI(title="Auction Avatar")
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.mount("/downloads", StaticFiles(directory=DOWNLOADS_DIR, check_dir=False), name="downloads")
ASSETS_DIR = os.path.join(STATIC_DIR, "assets")  # favicons and the app screenshot
app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")

_write_lock = threading.Lock()
_cache: dict = {}            # the built price list: version, body, gzip
_build_lock = threading.Lock()
_bundle_cache: dict = {}
_upload_times: dict[str, deque] = {}
_rate_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with closing(connect()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS prices (
                realm_key  TEXT    NOT NULL,
                item_id    INTEGER NOT NULL,
                min_buyout INTEGER NOT NULL,
                quantity   INTEGER NOT NULL,
                seen_at    INTEGER NOT NULL,
                PRIMARY KEY (realm_key, item_id)
            );
            CREATE TABLE IF NOT EXISTS scans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                realm_key   TEXT    NOT NULL,
                scanned_at  INTEGER NOT NULL,
                item_count  INTEGER NOT NULL,
                uploaded_at INTEGER NOT NULL
            );
            -- Usage tracking (one row per companion install; ids are random, made on the player's PC)
            CREATE TABLE IF NOT EXISTS installs (
                install_id  TEXT PRIMARY KEY,
                first_seen  INTEGER NOT NULL,
                last_seen   INTEGER NOT NULL,
                os          TEXT,
                app_version TEXT,
                ip_hash     TEXT,
                syncs       INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS activity (
                install_id TEXT NOT NULL,
                day        TEXT NOT NULL,
                PRIMARY KEY (install_id, day)
            );
            CREATE TABLE IF NOT EXISTS install_realms (
                install_id TEXT NOT NULL,
                realm_key  TEXT NOT NULL,
                last_seen  INTEGER NOT NULL,
                PRIMARY KEY (install_id, realm_key)
            );
            CREATE TABLE IF NOT EXISTS downloads (
                day      TEXT NOT NULL,
                platform TEXT NOT NULL,
                count    INTEGER NOT NULL,
                PRIMARY KEY (day, platform)
            );
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            -- Item names and quality, as reported by players' scans (for the website)
            CREATE TABLE IF NOT EXISTS items (
                item_id    INTEGER PRIMARY KEY,
                name       TEXT    NOT NULL,
                quality    INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            -- One snapshot per ruleset, day (days since 1970, UTC) and item: the day's last scan.
            CREATE TABLE IF NOT EXISTS price_history (
                realm_key     TEXT    NOT NULL,
                day           INTEGER NOT NULL,
                item_id       INTEGER NOT NULL,
                min_buyout    INTEGER NOT NULL,
                median_buyout INTEGER,
                quantity      INTEGER NOT NULL,
                PRIMARY KEY (realm_key, day, item_id)
            );
            CREATE INDEX IF NOT EXISTS price_history_item ON price_history (realm_key, item_id, day);
            -- Totals of each day's snapshot, per ruleset.
            CREATE TABLE IF NOT EXISTS history_days (
                realm_key TEXT    NOT NULL,
                day       INTEGER NOT NULL,
                items     INTEGER NOT NULL,
                listings  INTEGER NOT NULL,
                value     INTEGER NOT NULL,
                PRIMARY KEY (realm_key, day)
            );
            """
        )
        item_cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
        for col, kind in [("icon", "TEXT"), ("class_id", "INTEGER"), ("class_name", "TEXT"),
                          ("subclass_name", "TEXT"), ("item_level", "INTEGER"), ("vendor_price", "INTEGER"),
                          ("info_at", "INTEGER"), ("info_ok", "INTEGER")]:
            if col not in item_cols:
                conn.execute(f"ALTER TABLE items ADD COLUMN {col} {kind}")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(scans)")}
        if "uploader" not in cols:
            conn.execute("ALTER TABLE scans ADD COLUMN uploader TEXT")
        if "install_id" not in cols:
            conn.execute("ALTER TABLE scans ADD COLUMN install_id TEXT")
        price_cols = {r[1] for r in conn.execute("PRAGMA table_info(prices)")}
        if "median_buyout" not in price_cols:
            conn.execute("ALTER TABLE prices ADD COLUMN median_buyout INTEGER")
        if "max_buyout" not in price_cols:
            conn.execute("ALTER TABLE prices ADD COLUMN max_buyout INTEGER")
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('hash_salt', ?)", (secrets.token_hex(16),))
        # Before 2026-12, a block page from Wowhead counted as "item not found", which waits a week.
        # Give those items one fresh try.
        if conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('item_info_retry_1', '1')").rowcount:
            conn.execute("UPDATE items SET info_at = NULL WHERE info_ok = 0")
        # Vendor price 0 ("can't be sold to vendors") used to be stored as unknown: look those items up again.
        if conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('vendor_zero_1', '1')").rowcount:
            conn.execute("UPDATE items SET info_at = NULL WHERE info_ok = 1 AND vendor_price IS NULL")
        # Item info from anywhere but WoW: Forever's own data (older versions could use Wowhead's
        # Classic database) is looked up again, so everything shown comes from WoW: Forever.
        old_source = conn.execute("SELECT value FROM meta WHERE key = 'item_info_source'").fetchone()
        if old_source and old_source[0] != ITEM_INFO_SOURCE:
            conn.execute("UPDATE items SET info_at = NULL, info_ok = NULL")
            if old_source[0] != "Blizzard":  # icons from elsewhere go too
                conn.execute("UPDATE items SET icon = NULL")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('item_info_source', ?)", (ITEM_INFO_SOURCE,))


init_db()

with closing(connect()) as _conn:
    HASH_SALT = _conn.execute("SELECT value FROM meta WHERE key = 'hash_salt'").fetchone()[0]


def ip_hash(ip: str) -> str:
    # Salted so the stored value can't be turned back into the IP address.
    return hashlib.sha256(f"{HASH_SALT}:{ip}".encode()).hexdigest()[:16]


def utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def clean_text(s: str, limit: int) -> str:
    return "".join(c for c in s if c.isprintable())[:limit]


def client_ip(request: Request) -> str:
    # Behind Cloudflare the real visitor IP is in CF-Connecting-IP; otherwise uvicorn's
    # --proxy-headers has already put the forwarded IP in request.client.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def check_rate_limit(ip: str) -> None:
    now = time.time()
    with _rate_lock:
        times = _upload_times.setdefault(ip, deque())
        while times and times[0] < now - 3600:
            times.popleft()
        if len(times) >= UPLOADS_PER_HOUR_PER_IP:
            raise HTTPException(status_code=429, detail="Too many uploads; try again later")
        times.append(now)


def build_config(request: Request) -> dict:
    return {
        "wow_dir": "",
        "server_url": PUBLIC_URL or str(request.base_url).rstrip("/"),
        "api_key": PUBLIC_UPLOAD_KEY,
        "download_interval_seconds": 60,
        "check_interval_seconds": 3,
        "auto_update": True,
    }


class ScanUpload(BaseModel):
    realm_key: str = Field(min_length=3, max_length=120)
    scanned_at: int
    data: str = Field(max_length=20_000_000)
    # Optional item names: one "itemID<TAB>quality<TAB>name" per line (newer apps send it)
    names: str | None = Field(default=None, max_length=10_000_000)


def parse_names(text: str) -> list[tuple[int, str, int]]:
    out = []
    for line in text.split("\n"):
        parts = line.split("\t", 2)
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        item_id, quality, name = int(parts[0]), int(parts[1]), parts[2].strip()
        if not (0 < item_id <= MAX_ITEM_ID and 0 <= quality <= 8 and 0 < len(name) <= 120):
            continue
        if any(ord(c) < 32 or c == "|" for c in name):  # "|" starts WoW color codes
            continue
        out.append((item_id, name, quality))
        if len(out) > MAX_ENTRIES:
            break
    return out


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    # Browsers ask for this path on their own, so it's served here too, not only under /assets.
    return FileResponse(os.path.join(ASSETS_DIR, "favicon.ico"), headers={"Cache-Control": "public, max-age=86400"})


@app.get("/apple-touch-icon.png", include_in_schema=False)
def apple_touch_icon():
    return FileResponse(os.path.join(ASSETS_DIR, "apple-touch-icon.png"),
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/prices", include_in_schema=False)
def prices_page():
    return FileResponse(os.path.join(STATIC_DIR, "prices.html"))


@app.get("/market", include_in_schema=False)
def market_page():
    return FileResponse(os.path.join(STATIC_DIR, "market.html"))


@app.get("/config.json", include_in_schema=False)
def companion_config(request: Request):
    return JSONResponse(build_config(request),
                        headers={"Content-Disposition": 'attachment; filename="config.json"'})


SAFE_URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d+)?(/[A-Za-z0-9._\-/]*)?$")


def mac_migration_script(server_url: str, platform: str) -> bytes:
    """Sent to Mac companions from before the .app (v1.0.9 and older) in place of the app. Their
    updater only knows how to replace a single program file; it puts this script there and runs
    it. The script downloads the new .app, puts it next to config.json and opens it."""
    url = f"{server_url}/download/{platform}?update=1&format=app"
    if not SAFE_URL_RE.match(server_url):
        raise HTTPException(status_code=500, detail="Server address isn't usable in the update script")
    return f"""#!/bin/sh
# Auction Avatar: moves this install to the new Mac app (AuctionAvatar.app).
DIR="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
echo "Installing the new Auction Avatar app..."
if curl -fsSL '{url}' -o "$TMP/update.zip" && ditto -x -k "$TMP/update.zip" "$TMP/x" \\
   && [ -d "$TMP/x/AuctionAvatar/AuctionAvatar.app" ]; then
  rm -rf "$DIR/AuctionAvatar.app"
  ditto "$TMP/x/AuctionAvatar/AuctionAvatar.app" "$DIR/AuctionAvatar.app"
  rm -rf "$TMP"
  rm -f "$0"
  open "$DIR/AuctionAvatar.app"
  echo "Done. Auction Avatar is now an app: from now on, open AuctionAvatar in this folder."
  echo "You can close this window."
else
  rm -rf "$TMP"
  echo "Couldn't install the new app. Download Auction Avatar again from {server_url}"
fi
""".encode("utf-8")


@app.get("/download/{platform}", include_in_schema=False)
def download_bundle(platform: str, request: Request, update: int = 0, fmt: str = Query("", alias="format")):
    """Serves the platform bundle with a ready-to-use config.json added inside it.
    ?update=1 is the companion updating itself; those aren't counted as website downloads.
    Mac updates without ?format=app come from apps older than the .app; see mac_migration_script.
    Windows updates without ?format=folder come from single-file apps; see WINDOWS_FOLDER_BUNDLE."""
    name = BUNDLES.get(platform)
    if not name:
        raise HTTPException(status_code=404, detail="Unknown platform")
    src = os.path.join(DOWNLOADS_DIR, name)
    if platform == "windows" and (not update or fmt == "folder"):
        folder_src = os.path.join(DOWNLOADS_DIR, WINDOWS_FOLDER_BUNDLE)
        if os.path.isfile(folder_src):  # releases before v1.0.17 don't have it
            src = folder_src
    if not os.path.isfile(src):
        raise HTTPException(status_code=404, detail="Not available yet")

    config = build_config(request)
    config_bytes = json.dumps(config, indent=2).encode("utf-8")
    legacy = bool(update) and platform.startswith("mac") and fmt != "app"
    cache_key = (os.path.getmtime(src), config_bytes)
    cached = _bundle_cache.get((src, legacy, platform))
    if not cached or cached[0] != cache_key:
        buf = io.BytesIO()
        with zipfile.ZipFile(src) as zin, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
            root = "AuctionAvatar"
            has_app = False
            for info in zin.infolist():
                path = info.filename.replace("\\", "/")
                if path.endswith("/config.json") or path == "config.json":
                    continue
                if "/" in path:
                    root = path.split("/", 1)[0]
                if legacy and "/AuctionAvatar.app/" in path + "/":
                    has_app = True
                    continue  # the old updater can't install it; the script below fetches it
                info.filename = path
                zout.writestr(info, zin.read(info))  # keeps permissions and symlinks (a .app needs both)

            def add(path: str, data: bytes, mode: int) -> None:
                # Regular files, written as Unix like the rest of the zip. Without the file-type
                # bits (S_IFREG), macOS's Archive Utility can refuse to unzip them.
                entry = zipfile.ZipInfo(path, date_time=time.localtime()[:6])
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.create_system = 3
                entry.external_attr = (stat.S_IFREG | mode) << 16
                zout.writestr(entry, data)

            add(f"{root}/config.json", config_bytes, 0o644)
            if legacy and has_app:
                add(f"{root}/AuctionAvatar", mac_migration_script(config["server_url"], platform), 0o755)
        _bundle_cache[(src, legacy, platform)] = (cache_key, buf.getvalue())
        cached = _bundle_cache[(src, legacy, platform)]

    if update:
        return Response(cached[1], media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})
    with _write_lock, closing(connect()) as conn, conn:
        conn.execute(
            "INSERT INTO downloads (day, platform, count) VALUES (?, ?, 1) "
            "ON CONFLICT (day, platform) DO UPDATE SET count = count + 1",
            (utc_day(time.time()), platform),
        )
    return Response(cached[1], media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/downloads")
def list_downloads():
    files = []
    version = None
    if os.path.isdir(DOWNLOADS_DIR):
        for name in sorted(os.listdir(DOWNLOADS_DIR)):
            path = os.path.join(DOWNLOADS_DIR, name)
            if name == "version.txt":
                with open(path, "r", encoding="utf-8") as f:
                    version = f.read().strip() or None
            elif os.path.isfile(path) and not name.startswith("."):
                st = os.stat(path)
                files.append({"name": name, "size": st.st_size, "modified": int(st.st_mtime)})
    # The address companions should use. When it's set and differs from the one a companion has
    # saved, the companion switches to it (see follow_server_move in the companion).
    return {"version": version, "files": files, "server_url": PUBLIC_URL or None}


@app.post("/api/scans")
async def upload_scan(request: Request, x_api_key: str = Header(default=""),
                      x_install_id: str = Header(default="")):
    # The key is checked before the body is read, so requests without one cost almost nothing.
    trusted = bool(x_api_key) and x_api_key in UPLOAD_KEYS
    public = bool(PUBLIC_UPLOAD_KEY) and x_api_key == PUBLIC_UPLOAD_KEY
    if not (trusted or public):
        raise HTTPException(status_code=401, detail="Invalid API key")

    ip = client_ip(request)
    if not trusted:
        check_rate_limit(ip)

    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Upload too large")
    try:
        scan = ScanUpload.model_validate_json(bytes(body))
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors(include_url=False, include_context=False, include_input=False))
    # The database work blocks, so it runs on a worker thread like the other endpoints.
    return await run_in_threadpool(store_scan, scan, ip, trusted, x_install_id)


# ---- item info from the game client
# Blizzard's WoW: Forever game data doesn't know every item. The addon looks those items up in the
# WoW: Forever game client itself (the list goes out with the prices), and the app sends what it
# finds here. Only items Blizzard's data didn't know are filled in, and only the first answer counts.

class ItemInfoUpload(BaseModel):
    # "en" if the client's language is English: only then are category names used, so the
    # website's categories stay in one language.
    locale: str = Field(default="", max_length=10)
    # One "itemID<TAB>quality<TAB>classID<TAB>class<TAB>subclass<TAB>iconFileID<TAB>itemLevel<TAB>sellPrice<TAB>name" per line
    items: str = Field(max_length=2_000_000)


MAX_ITEM_INFO_LINES = 10_000
GAME_INFO = 2  # items.info_ok for item info that came from the game client


def parse_item_info_lines(text: str, english: bool) -> list[dict]:
    out = []

    def num(v: str, high: int) -> int | None:
        return int(v) if v.isdigit() and int(v) <= high else None

    def text_ok(v: str, limit: int) -> str | None:
        v = clean_text(v.strip(), limit)
        return v if v and "|" not in v else None

    for line in text.split("\n")[:MAX_ITEM_INFO_LINES]:
        f = line.split("\t")
        if len(f) != 9:
            continue
        item_id = num(f[0], MAX_ITEM_ID)
        if not item_id:
            continue
        icon = f[5] if f[5].isdigit() and len(f[5]) <= 10 else None
        out.append({
            "id": item_id,
            "quality": num(f[1], 8),
            "class_id": num(f[2], 100),
            "class_name": text_ok(f[3], 60) if english else None,
            "subclass_name": text_ok(f[4], 60) if english else None,
            "icon": icon,
            "item_level": num(f[6], 1000),
            "vendor_price": num(f[7], MAX_PRICE),  # 0: can't be sold to vendors
            "name": text_ok(f[8], 120),
        })
    return out


@app.post("/api/iteminfo")
async def upload_item_info(request: Request, x_api_key: str = Header(default="")):
    trusted = bool(x_api_key) and x_api_key in UPLOAD_KEYS
    public = bool(PUBLIC_UPLOAD_KEY) and x_api_key == PUBLIC_UPLOAD_KEY
    if not (trusted or public):
        raise HTTPException(status_code=401, detail="Invalid API key")
    if not trusted:
        check_rate_limit(client_ip(request))
    body = await request.body()
    if len(body) > 2_100_000:
        raise HTTPException(status_code=413, detail="Upload too large")
    try:
        upload = ItemInfoUpload.model_validate_json(body)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors(include_url=False, include_context=False, include_input=False))
    return await run_in_threadpool(store_item_info, upload)


def store_item_info(upload: ItemInfoUpload) -> dict:
    global _info_version
    rows = parse_item_info_lines(upload.items, upload.locale.lower().startswith("en"))
    now = int(time.time())
    accepted = 0
    with _write_lock, closing(connect()) as conn, conn:
        # English category names Blizzard gave other items, for clients in other languages
        classes = dict(conn.execute("SELECT class_id, MIN(class_name) FROM items WHERE info_ok = 1 "
                                    "AND class_id IS NOT NULL AND class_name IS NOT NULL GROUP BY class_id"))
        for r in rows:
            class_name = r["class_name"] or classes.get(r["class_id"])
            cur = conn.execute(
                "UPDATE items SET icon = ?, class_id = ?, class_name = ?, subclass_name = ?, item_level = ?, "
                "vendor_price = ?, quality = COALESCE(?, quality), name = CASE WHEN name = '' THEN COALESCE(?, '') "
                "ELSE name END, info_at = ?, info_ok = ? WHERE item_id = ? AND info_ok = 0",
                (r["icon"], r["class_id"] if class_name else None, class_name, r["subclass_name"], r["item_level"],
                 r["vendor_price"], r["quality"], r["name"], now, GAME_INFO, r["id"]))
            accepted += cur.rowcount
    _health["items"]["game_last"] = {"at": now, "received": len(rows), "accepted": accepted}
    if accepted:
        _info_version += 1
        print(f"Item info (game client): {accepted} of {len(rows)} items filled in", flush=True)
    return {"accepted": accepted, "received": len(rows)}


def store_scan(scan: ScanUpload, ip: str, trusted: bool, x_install_id: str, uploader: str | None = None) -> dict:
    if not RULESET_RE.match(scan.realm_key):
        raise HTTPException(status_code=400, detail="Unknown ruleset")
    now = int(time.time())
    if scan.scanned_at > now + MAX_CLOCK_AHEAD:
        raise HTTPException(status_code=400, detail="scanned_at is in the future; check your PC clock")
    if scan.scanned_at < now - MAX_SCAN_AGE:
        raise HTTPException(status_code=400, detail="Scan is too old")
    # Never let a scan count as newer than the moment it arrived; otherwise a future-dated
    # scan would stop real scans from replacing its prices.
    scanned_at = min(scan.scanned_at, now)

    rows = []
    for m in ENTRY_RE.finditer(scan.data):
        item_id, price, qty, seen = map(int, m.groups()[:4])
        if not (0 < item_id <= MAX_ITEM_ID and 0 < price <= MAX_PRICE and 0 < qty <= MAX_QUANTITY):
            continue
        seen = min(seen, now)
        if seen < now - MAX_SCAN_AGE:
            continue
        median = high = None
        if m.group(5) is not None:
            median, high = int(m.group(5)), int(m.group(6))
            if not (price <= median <= high <= MAX_PRICE):
                median = high = None
        rows.append((scan.realm_key, item_id, price, qty, seen, median, high))
        if len(rows) > MAX_ENTRIES:
            raise HTTPException(status_code=413, detail="Too many entries")
    if not rows:
        raise HTTPException(status_code=400, detail="No valid price entries in data")

    names = parse_names(scan.names) if scan.names else []
    uploader = uploader or ("trusted" if trusted else ip_hash(ip))
    install_id = x_install_id if INSTALL_ID_RE.match(x_install_id) else None
    removed = 0
    with _write_lock, closing(connect()) as conn, conn:
        # A full scan is a snapshot of the whole Auction House. Only the newest scan for a ruleset
        # sets its prices: anything it didn't see has sold or expired, so it's removed. An older scan
        # that arrives late is recorded but doesn't touch prices (it would bring back sold items).
        newest = conn.execute("SELECT MAX(scanned_at) FROM scans WHERE realm_key = ?",
                              (scan.realm_key,)).fetchone()[0]
        current = newest is None or scanned_at >= newest
        full = True
        if current and not trusted:
            existing = conn.execute("SELECT COUNT(*) FROM prices WHERE realm_key = ?",
                                    (scan.realm_key,)).fetchone()[0]
            distinct = len({r[1] for r in rows})
            if existing >= MIN_ITEMS_FOR_SHARE_CHECK and distinct < existing * MIN_FULL_SCAN_SHARE:
                full = False  # far smaller than what's there: update its items, remove nothing
        if current:
            conn.executemany(
                """
                INSERT INTO prices (realm_key, item_id, min_buyout, quantity, seen_at, median_buyout, max_buyout)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (realm_key, item_id) DO UPDATE SET
                    min_buyout    = excluded.min_buyout,
                    quantity      = excluded.quantity,
                    seen_at       = excluded.seen_at,
                    median_buyout = excluded.median_buyout,
                    max_buyout    = excluded.max_buyout
                WHERE excluded.seen_at >= prices.seen_at
                """,
                rows,
            )
        if current and full:
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS scan_items (item_id INTEGER PRIMARY KEY)")
            conn.execute("DELETE FROM scan_items")
            conn.executemany("INSERT OR IGNORE INTO scan_items VALUES (?)", [(r[1],) for r in rows])
            removed = conn.execute(
                "DELETE FROM prices WHERE realm_key = ? AND item_id NOT IN (SELECT item_id FROM scan_items)",
                (scan.realm_key,),
            ).rowcount
        if current:
            record_history(conn, scan.realm_key, scanned_at // 86400, rows, full)
        if names:
            conn.executemany(
                "INSERT INTO items (item_id, name, quality, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (item_id) DO UPDATE SET name = excluded.name, quality = excluded.quality, "
                "updated_at = excluded.updated_at",
                [(i, n, q, now) for i, n, q in names],
            )
        version = conn.execute(
            "INSERT INTO scans (realm_key, scanned_at, item_count, uploaded_at, uploader, install_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (scan.realm_key, scanned_at, len(rows), now, uploader, install_id),
        ).lastrowid
    # Rebuild the price list in the background, so it's ready before players' apps ask for it.
    threading.Thread(target=refresh_prices, args=(version,), daemon=True).start()
    return {"ok": True, "items": len(rows), "removed": removed, "current": current, "full": full}


def record_history(conn: sqlite3.Connection, realm_key: str, day: int, rows: list, full: bool) -> None:
    """Makes this scan the day's snapshot for its items. After a full scan, items it didn't see
    are dropped from the day's snapshot too: they sold or expired."""
    conn.executemany(
        "INSERT INTO price_history (realm_key, day, item_id, min_buyout, median_buyout, quantity) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (realm_key, day, item_id) DO UPDATE SET "
        "min_buyout = excluded.min_buyout, median_buyout = excluded.median_buyout, quantity = excluded.quantity",
        [(realm_key, day, r[1], r[2], r[5], r[3]) for r in rows],
    )
    if full:
        conn.execute("DELETE FROM price_history WHERE realm_key = ? AND day = ? "
                     "AND item_id NOT IN (SELECT item_id FROM scan_items)", (realm_key, day))
    conn.execute(
        "INSERT OR REPLACE INTO history_days (realm_key, day, items, listings, value) "
        "SELECT ?, ?, COUNT(*), COALESCE(SUM(quantity), 0), "
        "COALESCE(SUM(COALESCE(median_buyout, min_buyout) * quantity), 0) "
        "FROM price_history WHERE realm_key = ? AND day = ?", (realm_key, day, realm_key, day))


def cleanup_old_prices() -> int:
    """Deletes prices not seen in a scan for MAX_AGE_DAYS (they're already hidden everywhere), and
    price history older than HISTORY_DAYS. Item names and the upload log are kept."""
    now = int(time.time())
    cutoff = now - MAX_AGE_DAYS * 86400
    oldest_day = now // 86400 - HISTORY_DAYS
    with _write_lock, closing(connect()) as conn, conn:
        conn.execute("DELETE FROM price_history WHERE day < ?", (oldest_day,))
        conn.execute("DELETE FROM history_days WHERE day < ?", (oldest_day,))
        return conn.execute("DELETE FROM prices WHERE seen_at < ?", (cutoff,)).rowcount


def _cleanup_loop() -> None:
    while True:
        try:
            removed = cleanup_old_prices()
            if removed:
                print(f"Cleanup: removed {removed} prices not seen in {MAX_AGE_DAYS} days", flush=True)
        except Exception as e:
            print(f"Cleanup failed: {e}", flush=True)
        time.sleep(CLEANUP_INTERVAL)


threading.Thread(target=_cleanup_loop, daemon=True, name="cleanup").start()


def refresh_prices(version: int) -> None:
    try:
        if _cache.get("version", -1) < version:
            build_prices()
    except Exception:
        pass  # the next download builds it instead


def build_prices() -> dict:
    """Builds the full price list once per new scan and keeps it, plain and gzipped.
    Only one thread builds at a time; the others wait and then reuse its result,
    instead of every waiting request building its own copy."""
    global _cache
    with _build_lock:
        realms: dict[str, list[str]] = {}
        with closing(connect()) as conn:
            version = conn.execute("SELECT COALESCE(MAX(id), 0) FROM scans").fetchone()[0]
            if _cache.get("version", -1) >= version:
                return _cache  # someone else already built this (or a newer) version
            cutoff = int(time.time()) - MAX_AGE_DAYS * 86400
            for realm_key, item_id, price, qty, seen, median, high in conn.execute(
                "SELECT realm_key, item_id, min_buyout, quantity, seen_at, median_buyout, max_buyout "
                "FROM prices WHERE seen_at >= ?",
                (cutoff,),
            ):
                entry = f"{item_id}:{price}:{qty}:{seen}"
                if median is not None and high is not None:
                    entry += f":{median}:{high}"
                realms.setdefault(realm_key, []).append(entry)
            # Items with prices that Blizzard's game data doesn't know: the addon looks them up in game.
            lookup = [str(r[0]) for r in conn.execute(
                "SELECT DISTINCT p.item_id FROM prices p JOIN items i ON i.item_id = p.item_id "
                "WHERE p.seen_at >= ? AND i.info_ok = 0 ORDER BY p.item_id LIMIT ?", (cutoff, MAX_ITEM_INFO_LINES))]
        body = json.dumps({
            "version": version,
            "generated_at": int(time.time()),
            "realms": {k: ";".join(v) for k, v in realms.items()},
            "lookup": ",".join(lookup),
        }, separators=(",", ":")).encode("utf-8")
        built = {"version": version, "body": body, "gzip": gzip.compress(body, compresslevel=6)}
        _cache = built  # replaced in one step, so readers never see a half-built copy
        return built


@app.get("/api/prices")
def get_prices(request: Request, since: int = 0):
    with closing(connect()) as conn:
        version = conn.execute("SELECT COALESCE(MAX(id), 0) FROM scans").fetchone()[0]
    if since and since >= version:
        return {"version": version, "realms": None}

    cached = _cache
    if cached.get("version", -1) < version:
        cached = build_prices()
    headers = {"Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", "").lower():
        headers["Content-Encoding"] = "gzip"
        return Response(cached["gzip"], media_type="application/json", headers=headers)
    return Response(cached["body"], media_type="application/json", headers=headers)


@app.get("/api/realms")
def get_realms():
    """One row per ruleset: items with current prices, and when the newest scan was made."""
    cutoff = int(time.time()) - MAX_AGE_DAYS * 86400
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT realm_key, COUNT(*), MAX(seen_at) FROM prices WHERE seen_at >= ? "
            "GROUP BY realm_key ORDER BY realm_key", (cutoff,)
        ).fetchall()
        scans = {rk: (last, n) for rk, last, n in conn.execute(
            "SELECT realm_key, MAX(scanned_at), COUNT(*) FROM scans GROUP BY realm_key")}
    return [{"realm_key": rk, "items": n, "last_seen": last_seen,
             "last_scan": scans.get(rk, (last_seen, 0))[0], "scans": scans.get(rk, (None, 0))[1]}
            for rk, n, last_seen in rows]


ITEM_SORTS = {"name": "COALESCE(i.name, '~')", "min": "p.min_buyout", "median": "p.median_buyout",
              "max": "p.max_buyout", "qty": "p.quantity", "seen": "p.seen_at"}


@app.get("/api/items")
def search_items(ruleset: str, q: str = "", sort: str = "name", dir: str = "asc",
                 limit: int = 50, offset: int = 0):
    """Searches one ruleset's current prices by item name or ID, for the website."""
    order = ITEM_SORTS.get(sort)
    if not order:
        raise HTTPException(status_code=400, detail="Unknown sort")
    direction = "DESC" if dir.lower() == "desc" else "ASC"
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    where = ["p.realm_key = ?", "p.seen_at >= ?"]
    args: list = [ruleset, int(time.time()) - MAX_AGE_DAYS * 86400]
    q = q.strip()[:100]
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        if q.isdigit():
            where.append("(i.name LIKE ? ESCAPE '\\' OR p.item_id = ?)")
            args += [like, int(q)]
        else:
            where.append("i.name LIKE ? ESCAPE '\\'")
            args.append(like)
    base = "FROM prices p LEFT JOIN items i ON i.item_id = p.item_id WHERE " + " AND ".join(where)
    with closing(connect()) as conn:
        total = conn.execute("SELECT COUNT(*) " + base, args).fetchone()[0]
        rows = conn.execute(
            "SELECT p.item_id, i.name, i.quality, p.min_buyout, p.median_buyout, p.max_buyout, "
            f"p.quantity, p.seen_at, i.icon {base} ORDER BY {order} IS NULL, {order} {direction}, p.item_id "
            "LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
    return {
        "total": total,
        "items": [{"id": r[0], "name": r[1], "quality": r[2], "min": r[3], "median": r[4],
                   "max": r[5], "qty": r[6], "seen": r[7], "icon": r[8]} for r in rows],
    }


# --------------------------------------------------------------------------- item info (icons)

ICON_RE = re.compile(r"^[a-z0-9_\-]{1,100}$")
_info_version = 0           # bumped when item info arrives, so cached market pages pick it up
# What the background jobs did last, for the admin dashboard. Kept in memory, so it starts empty
# after a restart.
_health: dict = {"ah": {"houses": {}}, "items": {}}


def note_error(job: str, message: str) -> None:
    _health[job].update(error=message[:300], error_at=int(time.time()))
_icon_lock = threading.Lock()
_icon_failed: dict[str, float] = {}


class _Backoff(Exception):
    pass


class _NotFound(Exception):
    pass


def _http_get(url: str, limit: int, headers: dict | None = None, data: bytes | None = None) -> bytes:
    import urllib.error
    import urllib.request
    agent = "AuctionAvatar/1.0" + (f" (+{PUBLIC_URL})" if PUBLIC_URL else "")
    req = urllib.request.Request(url, data=data, headers={"User-Agent": agent, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            if res.status != 200:
                # e.g. 202 with an empty body: a firewall's bot check instead of the data
                raise ValueError(f"HTTP {res.status} instead of the data (probably a bot check)")
            return res.read(limit)
    except urllib.error.HTTPError as e:
        if e.code == 429 or e.code >= 500:
            raise _Backoff(f"HTTP {e.code}") from e
        if e.code == 404:
            raise _NotFound() from e
        raise


_blizzard_token = {"value": "", "expires": 0.0}
BLIZZARD_QUALITY = {"POOR": 0, "COMMON": 1, "UNCOMMON": 2, "RARE": 3, "EPIC": 4, "LEGENDARY": 5,
                    "ARTIFACT": 6, "HEIRLOOM": 7}


def blizzard_token(renew: bool = False) -> str:
    import base64
    if renew or not _blizzard_token["value"] or time.time() > _blizzard_token["expires"] - 300:
        basic = base64.b64encode(f"{BLIZZARD_CLIENT_ID}:{BLIZZARD_CLIENT_SECRET}".encode()).decode()
        res = json.loads(_http_get("https://oauth.battle.net/token", 100_000, data=b"grant_type=client_credentials",
                                   headers={"Authorization": f"Basic {basic}",
                                            "Content-Type": "application/x-www-form-urlencoded"}))
        _blizzard_token.update(value=res["access_token"], expires=time.time() + int(res.get("expires_in", 3600)))
    return _blizzard_token["value"]


def blizzard_get(path: str) -> dict:
    import urllib.error
    url = f"https://{BLIZZARD_REGION}.api.blizzard.com{path}?namespace={BLIZZARD_NAMESPACE}&locale=en_US"
    try:
        return json.loads(_http_get(url, 2_000_000, headers={"Authorization": f"Bearer {blizzard_token()}"}))
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
    return json.loads(_http_get(url, 2_000_000, headers={"Authorization": f"Bearer {blizzard_token(renew=True)}"}))


def lookup_blizzard(item_id: int) -> dict | None:
    """One item from WoW: Forever's game data. None if Forever's data doesn't know it."""
    try:
        item = blizzard_get(f"/data/wow/item/{item_id}")
    except _NotFound:
        return None

    def text(value) -> str | None:
        s = clean_text(value.strip(), 60) if isinstance(value, str) else ""
        return s if s and "|" not in s else None

    def number(value) -> int | None:
        return value if isinstance(value, int) and value >= 0 else None

    icon = icon_src = None
    media = item.get("media") if isinstance(item.get("media"), dict) else {}
    try:
        assets = blizzard_get(f"/data/wow/media/item/{number(media.get('id')) or item_id}").get("assets") or []
    except _NotFound:
        assets = []
    for asset in assets:
        url = asset.get("value") if isinstance(asset, dict) and asset.get("key") == "icon" else None
        if isinstance(url, str) and url.startswith("https://render.worldofwarcraft.com/forever-") and url.endswith(".jpg"):
            name = url.rsplit("/", 1)[1][:-4].lower()
            if ICON_RE.match(name):
                icon, icon_src = name, url
    cls = item.get("item_class") if isinstance(item.get("item_class"), dict) else {}
    sub = item.get("item_subclass") if isinstance(item.get("item_subclass"), dict) else {}
    quality = item.get("quality") if isinstance(item.get("quality"), dict) else {}
    return {
        "name": text(item.get("name")),
        "quality": BLIZZARD_QUALITY.get(quality.get("type")),
        "class_id": number(cls.get("id")),
        "class_name": text(cls.get("name")),
        "subclass_name": text(sub.get("name")),
        "icon": icon,
        "icon_src": icon_src,
        "item_level": number(item.get("level")),
        # 0: can't be sold to vendors. None: Blizzard didn't say.
        "vendor_price": None if number(item.get("sell_price")) is None else min(item["sell_price"], MAX_PRICE),
    }


def lookup_item(item_id: int) -> dict | None:
    """Item info from WoW: Forever's game data. None if it doesn't know the item; raises on errors."""
    return lookup_blizzard(item_id)


def download_icon(icon: str, url: str | None = None) -> bool:
    """Keeps a copy of an icon in ICON_DIR, so visitors never load it from elsewhere."""
    path = os.path.join(ICON_DIR, icon + ".jpg")
    if os.path.isfile(path):
        return True
    try:
        data = _http_get(url or ICON_URL.format(icon=icon), 200_000)
    except Exception:
        return False
    if not data.startswith(b"\xff\xd8"):  # not a JPEG
        return False
    os.makedirs(ICON_DIR, exist_ok=True)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def fetch_item_info(limit: int = 100) -> int:
    """Looks up items that have prices but no item info yet, the most gold listed first, so the
    market page's lists fill in first. Items the source doesn't know are tried again after a week.
    Returns how many were looked up."""
    global _info_version
    now = int(time.time())
    with closing(connect()) as conn:
        todo = [r[0] for r in conn.execute(
            "SELECT p.item_id FROM prices p LEFT JOIN items i ON i.item_id = p.item_id "
            "WHERE i.item_id IS NULL OR i.info_at IS NULL OR (i.info_ok = 0 AND i.info_at < ?) "
            "GROUP BY p.item_id ORDER BY MAX(p.quantity * COALESCE(p.median_buyout, p.min_buyout)) DESC LIMIT ?",
            (now - 7 * 86400, limit))]
    found = unknown = failed = 0
    last_error = ""

    def look(item_id: int):
        """(info or None, error or None); runs on a worker thread."""
        time.sleep(ITEM_INFO_DELAY)
        try:
            info = lookup_item(item_id)
        except Exception as e:  # _Backoff included: handled below, after the other lookups finish
            return None, e
        if info and info["icon"]:
            download_icon(info["icon"], info.get("icon_src"))
        return info, None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=ITEM_INFO_WORKERS) as pool:
        results = list(zip(todo, pool.map(look, todo)))
    backoff = next((e for _, (_, e) in results if isinstance(e, _Backoff)), None)
    for item_id, (info, error) in results:
        if error:
            if not isinstance(error, _Backoff):
                failed += 1
                last_error = f"{type(error).__name__}: {error}"
            continue
        if info:
            found += 1
        else:
            unknown += 1
        now = int(time.time())
        with _write_lock, closing(connect()) as conn, conn:
            if not info:
                conn.execute("INSERT INTO items (item_id, name, quality, updated_at, info_at, info_ok) "
                             "VALUES (?, '', 1, ?, ?, 0) ON CONFLICT (item_id) DO UPDATE SET "
                             "info_at = excluded.info_at, info_ok = 0", (item_id, now, now))
                continue
            # Names from players' scans win (they're in the players' language); the source's
            # fill in items nobody's scan has named.
            conn.execute(
                "INSERT INTO items (item_id, name, quality, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (item_id) DO UPDATE SET name = CASE WHEN items.name = '' THEN excluded.name "
                "ELSE items.name END", (item_id, info["name"] or "", info["quality"] or 1, now))
            conn.execute(
                "UPDATE items SET icon = ?, class_id = ?, class_name = ?, subclass_name = ?, item_level = ?, "
                "vendor_price = ?, quality = COALESCE(?, quality), info_at = ?, info_ok = 1 WHERE item_id = ?",
                (info["icon"], info["class_id"], info["class_name"], info["subclass_name"],
                 info["item_level"], info["vendor_price"], info["quality"], now, item_id))
    if todo:
        _info_version += 1
        _health["items"]["last_batch"] = {"at": int(time.time()), "found": found, "unknown": unknown, "failed": failed}
        if failed:
            note_error("items", last_error)
        print(f"Item info ({ITEM_INFO_SOURCE}): {found} found, {unknown} unknown, {failed} failed"
              + (f" (last error: {last_error})" if failed else ""), flush=True)
    if backoff:
        raise backoff
    if todo and failed == len(todo):
        raise _Backoff(f"every lookup failed; last error: {last_error}")
    return len(todo)


def _item_info_loop() -> None:
    time.sleep(10)
    while True:
        wait = 300
        try:
            if fetch_item_info():
                wait = 1
            _health["items"].pop("paused_until", None)
        except _Backoff as e:
            print(f"Item info paused for 15 minutes: {e}", flush=True)
            note_error("items", f"Paused for 15 minutes: {e}")
            _health["items"]["paused_until"] = int(time.time()) + 900
            wait = 900
        except Exception as e:
            print(f"Item info failed: {e}", flush=True)
            note_error("items", f"{type(e).__name__}: {e}")
        time.sleep(wait)


if USE_BLIZZARD:
    threading.Thread(target=_item_info_loop, daemon=True, name="item-info").start()


# --------------------------------------------------------------------------- Blizzard auction data

# WoW: Forever's Auction Houses, read from Blizzard's API (undocumented; it may change). Every
# ruleset lists all 15 houses and the API doesn't say which is whose. 111, 114 and 117 were matched
# to US PvE Alliance, Horde and Neutral by comparing them with players' scans (2026-12-12); the
# rest follow the same pattern, which matches the list developers have worked out.
AH_RULESETS = {"PvP": 1, "PvE": 2, "Hardcore": 4, "RP": 3, "RPPvP": 15}
AH_HOUSES = {"PvP": (110, 113, 116), "PvE": (111, 114, 117), "Hardcore": (112, 115, 118),
             "RP": (119, 120, 121), "RPPvP": (123, 124, 125)}
AH_FACTIONS = ("Alliance", "Horde", "Neutral")  # Neutral is the cross-faction Blackwater house
AH_CHECK_INTERVAL = int(os.environ.get("AH_CHECK_INTERVAL", "300"))  # seconds between checks for new data
BLIZZARD_AUCTIONS = USE_BLIZZARD and os.environ.get("BLIZZARD_AUCTIONS", "1").strip() != "0"


def blizzard_dynamic(path: str, if_modified_since: str = "") -> tuple[dict | None, str]:
    """GET from the dynamic-forever namespace. Returns (data, Last-Modified); data is None if
    nothing changed since if_modified_since."""
    import urllib.error
    import urllib.request
    url = f"https://{BLIZZARD_REGION}.api.blizzard.com{path}?namespace=dynamic-forever-{BLIZZARD_REGION}"
    for renew in (False, True):
        headers = {"User-Agent": "AuctionAvatar/1.0", "Accept-Encoding": "gzip",
                   "Authorization": f"Bearer {blizzard_token(renew=renew)}"}
        if if_modified_since:
            headers["If-Modified-Since"] = if_modified_since
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=180) as res:
                body = res.read(MAX_AH_BYTES + 1)
                if len(body) > MAX_AH_BYTES:
                    raise ValueError("response too large")
                if res.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body), res.headers.get("Last-Modified") or ""
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return None, if_modified_since
            if e.code == 401 and not renew:
                continue
            if e.code == 429 or e.code >= 500:
                raise _Backoff(f"HTTP {e.code}") from e
            raise
    raise RuntimeError("unreachable")


MAX_AH_BYTES = 300_000_000


def summarize_house(auctions: list, commodities: list) -> list[str]:
    """Turns one house's listings into scan entries, the same way the addon does: per item, the
    lowest, quantity-weighted median and highest unit price, and the quantity listed."""
    listings: dict[int, list[tuple[int, int]]] = {}

    def add(item, qty, unit):
        item_id = item.get("id") if isinstance(item, dict) else None
        if isinstance(item_id, int) and isinstance(qty, int) and isinstance(unit, int) and qty > 0 and unit > 0:
            listings.setdefault(item_id, []).append((unit, qty))

    for a in auctions:
        if isinstance(a, dict) and isinstance(a.get("buyout"), int) and isinstance(a.get("quantity"), int) and a["quantity"] > 0:
            add(a.get("item"), a["quantity"], a["buyout"] // a["quantity"])  # bid-only auctions have no buyout
    for c in commodities:
        if isinstance(c, dict):
            add(c.get("item"), c.get("quantity"), c.get("unit_price"))
    now = int(time.time())
    entries = []
    for item_id, rows in listings.items():
        rows.sort()
        total = sum(q for _, q in rows)
        seen, median = 0, rows[-1][0]
        for price, qty in rows:
            seen += qty
            if seen >= total / 2:
                median = price
                break
        entries.append(f"{item_id}:{rows[0][0]}:{total}:{now}:{median}:{rows[-1][0]}")
    return entries


def fetch_auction_houses() -> int:
    """Stores a snapshot of every house that has new data since the last check. Returns how many."""
    from email.utils import parsedate_to_datetime
    region = BLIZZARD_REGION.upper()
    index, _ = blizzard_dynamic("/data/wow/ruleset/index")
    available = {r.get("id") for r in (index or {}).get("rulesets", []) if isinstance(r, dict)}
    stored = 0
    for ruleset, ruleset_id in AH_RULESETS.items():
        if ruleset_id not in available:
            continue
        for faction, house in zip(AH_FACTIONS, AH_HOUSES[ruleset]):
            realm_key = f"{region} {ruleset}-{faction}"
            meta_key = f"ah_modified_{region}_{house}"
            with closing(connect()) as conn:
                row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
            last = row[0] if row else ""
            base = f"/data/wow/ruleset/{ruleset_id}/auctions/{house}"
            try:
                data, modified = blizzard_dynamic(base, last)
                if data is None:
                    continue  # nothing new
                commodities, c_modified = blizzard_dynamic(base + "/commodities")
                entries = summarize_house(data.get("auctions") or [], (commodities or {}).get("auctions") or [])
                data = commodities = None  # free the big lists before storing
                times = []
                for value in (modified, c_modified):
                    try:
                        times.append(int(parsedate_to_datetime(value).timestamp()))
                    except (TypeError, ValueError):
                        pass
                scanned_at = min(max(times, default=int(time.time())), int(time.time()))
                if entries:
                    result = store_scan(ScanUpload(realm_key=realm_key, scanned_at=scanned_at, data=";".join(entries)),
                                        "", True, "", uploader="blizzard")
                    stored += 1
                    print(f"Blizzard AH: {realm_key} (house {house}): {result['items']} items, "
                          f"{result['removed']} removed", flush=True)
                _health["ah"]["houses"][realm_key] = {"house": house, "ok": True, "at": int(time.time())}
            except _Backoff:
                raise
            except Exception as e:
                print(f"Blizzard AH: {realm_key} (house {house}) failed: {type(e).__name__}: {e}", flush=True)
                _health["ah"]["houses"][realm_key] = {"house": house, "ok": False, "at": int(time.time()),
                                                      "error": f"{type(e).__name__}: {e}"[:300]}
                note_error("ah", f"{realm_key} (house {house}): {type(e).__name__}: {e}")
                continue
            with _write_lock, closing(connect()) as conn, conn:
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (meta_key, modified))
    return stored


def _auction_loop() -> None:
    time.sleep(5)
    while True:
        wait = AH_CHECK_INTERVAL
        try:
            fetch_auction_houses()
            _health["ah"]["checked_at"] = int(time.time())
        except _Backoff as e:
            print(f"Blizzard AH paused for 15 minutes: {e}", flush=True)
            note_error("ah", f"Paused for 15 minutes: {e}")
            wait = 900
        except Exception as e:
            print(f"Blizzard AH check failed: {type(e).__name__}: {e}", flush=True)
            note_error("ah", f"Check failed: {type(e).__name__}: {e}")
        time.sleep(wait)


if BLIZZARD_AUCTIONS:
    threading.Thread(target=_auction_loop, daemon=True, name="blizzard-ah").start()


@app.get("/icons/{name}.jpg", include_in_schema=False)
def item_icon(name: str):
    if not ICON_RE.match(name):
        raise HTTPException(status_code=404)
    path = os.path.join(ICON_DIR, name + ".jpg")
    if not os.path.isfile(path):
        # Only icons the item lookups found are fetched, so this can't be used to fetch anything else.
        with closing(connect()) as conn:
            known = conn.execute("SELECT 1 FROM items WHERE icon = ? LIMIT 1", (name,)).fetchone()
        with _icon_lock:
            recently_failed = time.time() - _icon_failed.get(name, 0) < 3600
        if not known or recently_failed or not download_icon(name):
            with _icon_lock:
                if known:
                    _icon_failed[name] = time.time()
            raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=2592000, immutable"})


# --------------------------------------------------------------------------- market page

MARKET_LIST = 8               # rows per list
MIN_MARKET_PRICE = 100        # 1 silver: cheaper items are left out of most lists
MIN_VENDOR_PROFIT = 100       # vendor flips must make at least 1 silver an item
DEAL_SHARE = 0.7              # a "deal" is listed at 70% or less of its usual price
_market_cache: dict = {}


def _price(min_buyout, median):
    return median if median is not None else min_buyout


def _day_snapshot(conn, realm_key: str, day: int | None) -> dict:
    if day is None:
        return {}
    return {r[0]: r[1:] for r in conn.execute(
        "SELECT item_id, min_buyout, median_buyout, quantity FROM price_history WHERE realm_key = ? AND day = ?",
        (realm_key, day))}


def build_market(realm_key: str, cat: int | None) -> dict:
    now = int(time.time())
    with closing(connect()) as conn:
        cur = {r[0]: r[1:] for r in conn.execute(
            "SELECT item_id, min_buyout, median_buyout, quantity FROM prices WHERE realm_key = ? AND seen_at >= ?",
            (realm_key, now - MAX_AGE_DAYS * 86400))}
        days = conn.execute(
            "SELECT day, items, listings, value FROM history_days WHERE realm_key = ? AND day >= ? ORDER BY day",
            (realm_key, now // 86400 - HISTORY_DAYS)).fetchall()
        newest_day = days[-1][0] if days else now // 86400

        def ref(back: int):
            return max((d[0] for d in days if d[0] <= newest_day - back), default=None)

        refs = {"1d": ref(1), "7d": ref(7)}
        then = {k: _day_snapshot(conn, realm_key, d) for k, d in refs.items()}
        usual = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT item_id, AVG(COALESCE(median_buyout, min_buyout)), COUNT(*) FROM price_history "
            "WHERE realm_key = ? AND day > ? GROUP BY item_id", (realm_key, newest_day - 7))}
        meta = {r[0]: r[1:] for r in conn.execute(
            "SELECT item_id, name, quality, icon, class_id, class_name, vendor_price, info_at FROM items")}
        scan = conn.execute("SELECT MAX(scanned_at), SUM(scanned_at >= ?) FROM scans WHERE realm_key = ?",
                            (now - 86400, realm_key)).fetchone()

    def in_cat(item_id: int) -> bool:
        return cat is None or (item_id in meta and meta[item_id][3] == cat)

    categories: dict[int, list] = {}
    for item_id in cur:
        m = meta.get(item_id)
        if m and m[3] is not None:
            categories.setdefault(m[3], [m[4] or f"Category {m[3]}", 0])[1] += 1

    def card(item_id: int, **extra) -> dict:
        m = meta.get(item_id) or ("", 1, None, None, None, None)
        c = cur.get(item_id)
        out = {"id": item_id, "name": m[0] or None, "quality": m[1], "icon": m[2],
               "min": c[0] if c else None, "price": _price(c[0], c[1]) if c else None, "qty": c[2] if c else 0}
        out.update(extra)
        return out

    def totals(snapshot: dict) -> dict:
        rows = [v for k, v in snapshot.items() if in_cat(k)]
        return {"items": len(rows), "listings": sum(r[2] for r in rows),
                "value": sum(_price(r[0], r[1]) * r[2] for r in rows)}

    periods = {}
    for key, snap in then.items():
        if refs[key] is None:
            periods[key] = None
            continue
        movers, supply = [], []
        for item_id in set(cur) | set(snap):
            if not in_cat(item_id):
                continue
            c, t = cur.get(item_id), snap.get(item_id)
            if c and t:
                p_now, p_then = _price(c[0], c[1]), _price(t[0], t[1])
                if c[2] >= 5 and t[2] >= 5 and min(p_now, p_then) >= MIN_MARKET_PRICE and p_now != p_then:
                    movers.append(((p_now - p_then) / p_then, item_id, p_then))
            q_now, q_then = (c[2] if c else 0), (t[2] if t else 0)
            price = _price(*(c or t)[:2])
            if q_then and max(q_now, q_then) >= 20 and price >= MIN_MARKET_PRICE and q_now != q_then:
                supply.append(((q_now - q_then) / q_then, item_id, q_then, price))
        movers.sort()
        supply.sort(key=lambda s: (s[0], -s[2]))
        periods[key] = {
            "day": refs[key],
            "totals": totals(snap),
            "rising": [card(i, before=p, change=ch) for ch, i, p in reversed(movers[-MARKET_LIST:]) if ch > 0],
            "falling": [card(i, before=p, change=ch) for ch, i, p in movers[:MARKET_LIST] if ch < 0],
            "scarcer": [card(i, before_qty=q, change=ch, last_price=p) for ch, i, q, p in supply[:MARKET_LIST] if ch < 0],
            "flooded": [card(i, before_qty=q, change=ch) for ch, i, q, p in reversed(supply[-MARKET_LIST:]) if ch > 0],
        }

    deals, vendor, markets = [], [], []
    for item_id, (mn, md, qty) in cur.items():
        if not in_cat(item_id):
            continue
        price = _price(mn, md)
        avg, n = usual.get(item_id, (None, 0))
        usual_price = round(avg) if avg and n >= 2 else price
        if qty >= 2 and usual_price >= MIN_MARKET_PRICE and mn <= usual_price * DEAL_SHARE:
            deals.append((usual_price - mn, item_id, usual_price))
        sell = meta.get(item_id, (None,) * 6)[5]
        if sell and sell - mn >= MIN_VENDOR_PROFIT:
            vendor.append((sell - mn, item_id, sell))
        markets.append((price * qty, item_id))
    deals.sort(reverse=True)
    vendor.sort(reverse=True)
    markets.sort(reverse=True)

    lists = {
        "deals": [card(i, usual=u, profit=p) for p, i, u in deals[:MARKET_LIST]],
        "vendor": [card(i, vendor=v, profit=p) for p, i, v in vendor[:MARKET_LIST]],
        "markets": [card(i, value=v) for v, i in markets[:MARKET_LIST]],
    }

    # 14 days of each listed item's price, for the small trend lines
    shown = {r["id"] for rows in lists.values() for r in rows}
    for p in periods.values():
        if p:
            shown |= {r["id"] for k in ("rising", "falling", "scarcer", "flooded") for r in p[k]}
    first = newest_day - 13
    trend: dict[int, list] = {i: [None] * 14 for i in shown}
    if shown:
        with closing(connect()) as conn:
            marks = ",".join("?" * len(shown))
            for item_id, day, mn, md in conn.execute(
                f"SELECT item_id, day, min_buyout, median_buyout FROM price_history WHERE realm_key = ? "
                f"AND day >= ? AND item_id IN ({marks})", (realm_key, first, *shown)):
                trend[item_id][day - first] = _price(mn, md)

    return {
        "ruleset": realm_key,
        "category": cat,
        "newest_scan": scan[0],
        "scans_24h": scan[1] or 0,
        "newest_day": newest_day,
        "history_days": len(days),
        "totals": totals(cur),
        "daily": [{"day": d, "items": i, "listings": l, "value": v} for d, i, l, v in days[-30:]] if cat is None else [],
        "categories": sorted(({"id": k, "name": v[0], "items": v[1]} for k, v in categories.items()),
                             key=lambda c: c["name"].lower()),
        # Items whose icon, category and vendor price haven't been looked up yet
        "info_pending": sum(1 for i in cur if i not in meta or meta[i][6] is None),
        "periods": periods,
        "trend_first_day": first,
        "trends": {str(k): v for k, v in trend.items()},
        **lists,
    }


@app.get("/api/market")
def market(ruleset: str, cat: int | None = None):
    """What's moving on one ruleset: price and supply changes, deals and vendor flips."""
    if not RULESET_RE.match(ruleset):
        raise HTTPException(status_code=400, detail="Unknown ruleset")
    with closing(connect()) as conn:
        version = conn.execute("SELECT COALESCE(MAX(id), 0) FROM scans").fetchone()[0]
    key = (ruleset, cat, version, _info_version, int(time.time()) // 3600)
    cached = _market_cache.get(key)
    if cached is None:
        cached = build_market(ruleset, cat)
        if len(_market_cache) > 200:
            _market_cache.clear()
        _market_cache[key] = cached
    return cached


@app.get("/api/item")
def item_detail(ruleset: str, id: int):
    """One item on one ruleset: its info, current price and daily price history."""
    now = int(time.time())
    with closing(connect()) as conn:
        m = conn.execute(
            "SELECT name, quality, icon, class_name, subclass_name, item_level, vendor_price FROM items "
            "WHERE item_id = ?", (id,)).fetchone()
        p = conn.execute(
            "SELECT min_buyout, median_buyout, max_buyout, quantity, seen_at FROM prices "
            "WHERE realm_key = ? AND item_id = ? AND seen_at >= ?",
            (ruleset, id, now - MAX_AGE_DAYS * 86400)).fetchone()
        history = conn.execute(
            "SELECT day, min_buyout, median_buyout, quantity FROM price_history "
            "WHERE realm_key = ? AND item_id = ? AND day >= ? ORDER BY day",
            (ruleset, id, now // 86400 - HISTORY_DAYS)).fetchall()
    if not (m or p or history):
        raise HTTPException(status_code=404, detail="Unknown item")
    m = m or ("", 1, None, None, None, None, None)
    return {
        "id": id, "name": m[0] or None, "quality": m[1], "icon": m[2], "category": m[3],
        "subcategory": m[4], "item_level": m[5], "vendor": m[6],
        "current": {"min": p[0], "median": p[1], "max": p[2], "qty": p[3], "seen": p[4]} if p else None,
        "history": [{"day": d, "min": mn, "median": md, "qty": q} for d, mn, md, q in history],
    }


# --------------------------------------------------------------------------- usage tracking

class Ping(BaseModel):
    install_id: str = Field(min_length=32, max_length=32)
    version: str = Field(default="", max_length=40)
    os: str = Field(default="", max_length=80)
    realms: list[str] = Field(default_factory=list, max_length=50)


@app.post("/api/ping")
def ping(report: Ping, request: Request):
    """Called by the companion app every few minutes. Powers the usage dashboard."""
    if not INSTALL_ID_RE.match(report.install_id):
        raise HTTPException(status_code=400, detail="Invalid install id")
    now = int(time.time())
    iph = ip_hash(client_ip(request))
    version = clean_text(report.version, 40)
    os_name = clean_text(report.os, 80)
    realms = [r for r in report.realms if RULESET_RE.match(r)][:20]

    with _write_lock, closing(connect()) as conn, conn:
        known = conn.execute("SELECT 1 FROM installs WHERE install_id = ?", (report.install_id,)).fetchone()
        if known:
            conn.execute(
                "UPDATE installs SET last_seen = ?, os = ?, app_version = ?, ip_hash = ?, syncs = syncs + 1 "
                "WHERE install_id = ?",
                (now, os_name, version, iph, report.install_id),
            )
        else:
            # Stop one machine from inventing lots of fake installs.
            recent = conn.execute(
                "SELECT COUNT(*) FROM installs WHERE ip_hash = ? AND first_seen >= ?", (iph, now - 86400)
            ).fetchone()[0]
            if recent >= NEW_INSTALLS_PER_IP_PER_DAY:
                return {"ok": True}
            conn.execute(
                "INSERT INTO installs (install_id, first_seen, last_seen, os, app_version, ip_hash, syncs) "
                "VALUES (?, ?, ?, ?, ?, ?, 1)",
                (report.install_id, now, now, os_name, version, iph),
            )
        conn.execute("INSERT OR IGNORE INTO activity (install_id, day) VALUES (?, ?)",
                     (report.install_id, utc_day(now)))
        conn.executemany(
            "INSERT INTO install_realms (install_id, realm_key, last_seen) VALUES (?, ?, ?) "
            "ON CONFLICT (install_id, realm_key) DO UPDATE SET last_seen = excluded.last_seen",
            [(report.install_id, r, now) for r in realms],
        )
    return {"ok": True}


# --------------------------------------------------------------------------- admin dashboard

_basic = HTTPBasic(realm="Auction Avatar dashboard")


def require_admin(creds: HTTPBasicCredentials = Depends(_basic)) -> None:
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=404)
    user_ok = secrets.compare_digest(creds.username.encode(), b"admin")
    pass_ok = secrets.compare_digest(creds.password.encode(), ADMIN_PASSWORD.encode())
    if not (user_ok and pass_ok):
        time.sleep(1)  # slow down password guessing
        raise HTTPException(status_code=401, detail="Wrong username or password",
                            headers={"WWW-Authenticate": 'Basic realm="Auction Avatar dashboard"'})


@app.get("/admin/", include_in_schema=False, dependencies=[Depends(require_admin)])
def admin_page():
    return FileResponse(os.path.join(STATIC_DIR, "admin.html"), headers={"Cache-Control": "no-store"})


@app.get("/admin/api/summary", include_in_schema=False, dependencies=[Depends(require_admin)])
def admin_summary(days: int = 30):
    days = days if days in (7, 30, 90) else 30
    now = int(time.time())
    since = now - days * 86400
    day_list = [utc_day(now - i * 86400) for i in range(days - 1, -1, -1)]
    first_day = day_list[0]

    with closing(connect()) as conn:
        q = lambda sql, *a: conn.execute(sql, a).fetchall()
        one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]

        kpis = {
            "active_24h": one("SELECT COUNT(*) FROM installs WHERE last_seen >= ?", now - 86400),
            "active_7d": one("SELECT COUNT(DISTINCT install_id) FROM activity WHERE day >= ?", utc_day(now - 6 * 86400)),
            "active_range": one("SELECT COUNT(DISTINCT install_id) FROM activity WHERE day >= ?", first_day),
            "total_installs": one("SELECT COUNT(*) FROM installs"),
            "new_range": one("SELECT COUNT(*) FROM installs WHERE first_seen >= ?", since),
            # Players' own scans; Blizzard's hourly readings are counted under health instead.
            "scans_range": one("SELECT COUNT(*) FROM scans WHERE uploaded_at >= ? AND COALESCE(uploader, '') != 'blizzard'", since),
            "downloads_range": one("SELECT COALESCE(SUM(count), 0) FROM downloads WHERE day >= ?", first_day),
            "realms_fresh": one("SELECT COUNT(DISTINCT realm_key) FROM prices WHERE seen_at >= ?", now - 7 * 86400),
        }

        daily = {d: {"day": d, "active": 0, "new": 0, "scans": 0, "windows": 0, "mac": 0} for d in day_list}
        for d, n in q("SELECT day, COUNT(*) FROM activity WHERE day >= ? GROUP BY day", first_day):
            if d in daily: daily[d]["active"] = n
        for (ts,) in q("SELECT first_seen FROM installs WHERE first_seen >= ?", since):
            d = utc_day(ts)
            if d in daily: daily[d]["new"] += 1
        for (ts,) in q("SELECT uploaded_at FROM scans WHERE uploaded_at >= ? AND COALESCE(uploader, '') != 'blizzard'", since):
            d = utc_day(ts)
            if d in daily: daily[d]["scans"] += 1
        for d, platform, n in q("SELECT day, platform, count FROM downloads WHERE day >= ?", first_day):
            if d in daily and platform in BUNDLES:
                daily[d]["mac" if platform.startswith("mac") else platform] += n  # both Mac builds count as Mac

        breakdown = lambda col: [
            {"label": label or "Unknown", "count": n}
            for label, n in q(f"SELECT {col}, COUNT(*) FROM installs WHERE last_seen >= ? "
                              f"GROUP BY {col} ORDER BY COUNT(*) DESC", since)
        ]
        os_breakdown = breakdown("os")
        version_breakdown = breakdown("app_version")

        realm_scans = {rk: (n, last) for rk, n, last in q(
            "SELECT realm_key, COUNT(*), MAX(uploaded_at) FROM scans WHERE uploaded_at >= ? "
            "AND COALESCE(uploader, '') != 'blizzard' GROUP BY realm_key", since)}
        realm_blizzard = {rk: last for rk, last in q(
            "SELECT realm_key, MAX(scanned_at) FROM scans WHERE uploader = 'blizzard' GROUP BY realm_key")}
        realm_items = {rk: n for rk, n in q(
            "SELECT realm_key, COUNT(*) FROM prices WHERE seen_at >= ? GROUP BY realm_key", now - MAX_AGE_DAYS * 86400)}
        realm_players = {rk: n for rk, n in q(
            "SELECT realm_key, COUNT(DISTINCT install_id) FROM install_realms WHERE last_seen >= ? GROUP BY realm_key",
            since)}
        houses = _health["ah"]["houses"]
        realms = sorted(
            ({"realm_key": rk, "players": realm_players.get(rk, 0), "items": realm_items.get(rk, 0),
              "blizzard_at": realm_blizzard.get(rk), "blizzard_error": (houses.get(rk) or {}).get("error"),
              "scans": realm_scans.get(rk, (0, None))[0], "last_scan": realm_scans.get(rk, (0, None))[1]}
             for rk in set(realm_scans) | set(realm_players) | set(realm_blizzard) | set(realm_items)),
            key=lambda r: r["realm_key"],
        )

        # Item details for items with prices: where they came from
        info = dict(q(
            "SELECT CASE WHEN i.item_id IS NULL OR i.info_at IS NULL THEN 'pending' WHEN i.info_ok = 1 THEN 'blizzard' "
            "WHEN i.info_ok = 2 THEN 'game' ELSE 'waiting' END, COUNT(*) FROM "
            "(SELECT DISTINCT item_id FROM prices WHERE seen_at >= ?) p LEFT JOIN items i ON i.item_id = p.item_id "
            "GROUP BY 1", now - MAX_AGE_DAYS * 86400))
        known = one("SELECT COUNT(*) FROM (SELECT DISTINCT item_id FROM prices WHERE seen_at >= ?) p "
                    "JOIN items i ON i.item_id = p.item_id WHERE i.info_ok IN (1, 2) AND i.icon IS NOT NULL",
                    now - MAX_AGE_DAYS * 86400)
        vendor = one("SELECT COUNT(*) FROM (SELECT DISTINCT item_id FROM prices WHERE seen_at >= ?) p "
                     "JOIN items i ON i.item_id = p.item_id WHERE i.info_ok IN (1, 2) AND i.vendor_price IS NOT NULL",
                     now - MAX_AGE_DAYS * 86400)
        newest_blizzard = one("SELECT MAX(scanned_at) FROM scans WHERE uploader = 'blizzard'")
        blizzard_24h = one("SELECT COUNT(*) FROM scans WHERE uploader = 'blizzard' AND uploaded_at >= ?", now - 86400)

        scans_by_install = {i: n for i, n in q(
            "SELECT install_id, COUNT(*) FROM scans WHERE install_id IS NOT NULL GROUP BY install_id")}
        days_by_install = {i: n for i, n in q(
            "SELECT install_id, COUNT(*) FROM activity WHERE day >= ? GROUP BY install_id", first_day)}
        realms_by_install: dict[str, list[str]] = {}
        for i, rk in q("SELECT install_id, realm_key FROM install_realms ORDER BY last_seen DESC"):
            realms_by_install.setdefault(i, []).append(rk)
        players = [
            {"install_id": i, "first_seen": fs, "last_seen": ls, "os": os_name or "Unknown",
             "version": ver or "Unknown", "syncs": syncs, "scans": scans_by_install.get(i, 0),
             "days_active": days_by_install.get(i, 0), "realms": realms_by_install.get(i, [])}
            for i, fs, ls, os_name, ver, syncs in q(
                "SELECT install_id, first_seen, last_seen, os, app_version, syncs FROM installs "
                "WHERE last_seen >= ? ORDER BY last_seen DESC LIMIT 1000", since)
        ]

    latest = None
    try:
        with open(os.path.join(DOWNLOADS_DIR, "version.txt"), "r", encoding="utf-8") as f:
            latest = f.read().strip().lstrip("v") or None
    except OSError:
        pass
    ah, items = _health["ah"], _health["items"]
    health = {
        "blizzard": {
            "enabled": BLIZZARD_AUCTIONS, "newest": newest_blizzard, "updates_24h": blizzard_24h,
            "checked_at": ah.get("checked_at"), "error": ah.get("error"), "error_at": ah.get("error_at"),
            "houses_ok": sum(1 for h in ah["houses"].values() if h["ok"]),
            "houses_failed": sorted(k for k, h in ah["houses"].items() if not h["ok"]),
        },
        "items": {
            "enabled": USE_BLIZZARD, "blizzard": info.get("blizzard", 0), "game": info.get("game", 0),
            "waiting": info.get("waiting", 0), "pending": info.get("pending", 0), "with_icon": known,
            "with_vendor": vendor, "last_batch": items.get("last_batch"), "game_last": items.get("game_last"),
            "error": items.get("error"), "error_at": items.get("error_at"), "paused_until": items.get("paused_until"),
        },
        "latest_version": latest,
    }
    return {
        "generated_at": now,
        "days": days,
        "health": health,
        "kpis": kpis,
        "daily": [daily[d] for d in day_list],
        "os": os_breakdown,
        "versions": version_breakdown,
        "realms": realms,
        "players": players,
    }
