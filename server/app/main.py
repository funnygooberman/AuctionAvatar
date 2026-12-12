"""AuctionPriceSync price server.

POST /api/scans   upload a scan (needs X-Api-Key header matching UPLOAD_API_KEYS)
GET  /api/prices  download latest prices for all realms (public; ?since=<version> to skip if unchanged)
GET  /api/realms  summary per realm
GET  /api/downloads  files available in DOWNLOADS_DIR
GET  /           website
GET  /config.json  companion config pre-filled with this server's URL
GET  /downloads/<file>
GET  /health
"""

import os
import re
import sqlite3
import threading
import time
from contextlib import closing

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

DB_PATH = os.environ.get("DB_PATH", "prices.db")
UPLOAD_KEYS = {k.strip() for k in os.environ.get("UPLOAD_API_KEYS", "").split(",") if k.strip()}
MAX_AGE_DAYS = int(os.environ.get("MAX_AGE_DAYS", "14"))
DOWNLOADS_DIR = os.environ.get("DOWNLOADS_DIR", "downloads")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
ENTRY_RE = re.compile(r"(\d+):(\d+):(\d+):(\d+)")

app = FastAPI(title="AuctionPriceSync")
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.mount("/downloads", StaticFiles(directory=DOWNLOADS_DIR, check_dir=False), name="downloads")

_write_lock = threading.Lock()
_cache: dict = {"version": None, "payload": None}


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
            """
        )


init_db()


class ScanUpload(BaseModel):
    realm_key: str = Field(min_length=3, max_length=120)
    scanned_at: int
    data: str = Field(max_length=20_000_000)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/config.json", include_in_schema=False)
def companion_config(request: Request):
    server_url = PUBLIC_URL or str(request.base_url).rstrip("/")
    config = {
        "wow_dir": "",
        "server_url": server_url,
        "api_key": "",
        "download_interval_seconds": 300,
        "check_interval_seconds": 10,
    }
    return JSONResponse(config, headers={"Content-Disposition": 'attachment; filename="config.json"'})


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
    return {"version": version, "files": files}


@app.post("/api/scans")
def upload_scan(scan: ScanUpload, x_api_key: str = Header(default="")):
    if not UPLOAD_KEYS or x_api_key not in UPLOAD_KEYS:
        raise HTTPException(status_code=401, detail="Invalid API key")

    now = int(time.time())
    if scan.scanned_at > now + 3600:
        raise HTTPException(status_code=400, detail="scanned_at is in the future; check your PC clock")

    rows = []
    for m in ENTRY_RE.finditer(scan.data):
        item_id, price, qty, seen = map(int, m.groups())
        rows.append((scan.realm_key, item_id, price, qty, min(seen, now)))
    if not rows:
        raise HTTPException(status_code=400, detail="No price entries in data")

    with _write_lock, closing(connect()) as conn, conn:
        conn.executemany(
            """
            INSERT INTO prices (realm_key, item_id, min_buyout, quantity, seen_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (realm_key, item_id) DO UPDATE SET
                min_buyout = excluded.min_buyout,
                quantity   = excluded.quantity,
                seen_at    = excluded.seen_at
            WHERE excluded.seen_at >= prices.seen_at
            """,
            rows,
        )
        conn.execute(
            "INSERT INTO scans (realm_key, scanned_at, item_count, uploaded_at) VALUES (?, ?, ?, ?)",
            (scan.realm_key, scan.scanned_at, len(rows), now),
        )
    _cache["version"] = None
    return {"ok": True, "items": len(rows)}


@app.get("/api/prices")
def get_prices(since: int = 0):
    with closing(connect()) as conn:
        version = conn.execute("SELECT COALESCE(MAX(id), 0) FROM scans").fetchone()[0]
        if since and since >= version:
            return {"version": version, "realms": None}
        if _cache["version"] == version:
            return _cache["payload"]

        cutoff = int(time.time()) - MAX_AGE_DAYS * 86400
        realms: dict[str, list[str]] = {}
        for realm_key, item_id, price, qty, seen in conn.execute(
            "SELECT realm_key, item_id, min_buyout, quantity, seen_at FROM prices WHERE seen_at >= ?",
            (cutoff,),
        ):
            realms.setdefault(realm_key, []).append(f"{item_id}:{price}:{qty}:{seen}")

    payload = {
        "version": version,
        "generated_at": int(time.time()),
        "realms": {k: ";".join(v) for k, v in realms.items()},
    }
    _cache.update(version=version, payload=payload)
    return payload


@app.get("/api/realms")
def get_realms():
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT realm_key, COUNT(*), MAX(seen_at) FROM prices GROUP BY realm_key ORDER BY realm_key"
        ).fetchall()
    return [{"realm_key": r[0], "items": r[1], "last_seen": r[2]} for r in rows]
