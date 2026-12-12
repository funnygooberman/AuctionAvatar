# AuctionPriceSync

Shows the lowest Auction House buyout under every item tooltip, adds a **Full Scan** button to the
Auction House, and shares scan results with everyone through a server you host.

## How it fits together

WoW addons **cannot access the internet**. Blizzard blocks it. Like TradeSkillMaster, this project
uses a small companion program that runs next to the game and moves data through files:

```
 Scan in AH ─▶ /reload ─▶ SavedVariables/AuctionPriceSync.lua ─▶ companion ─▶ POST /api/scans ─▶ server
 Tooltip   ◀─ login/reload ◀─ AddOns/AuctionPriceSync/Data.lua ◀─ companion ◀─ GET /api/prices ◀─ server
```

| Folder | What it is |
|---|---|
| `addon/AuctionPriceSync/` | The WoW addon |
| `companion/` | Companion app (Python, standard library only). Every user runs it. |
| `server/` | API server (FastAPI + SQLite) plus Docker/Caddy files for DigitalOcean |

---

## 1. Install the addon

1. Copy `addon/AuctionPriceSync` into your game's AddOns folder, for example
   `C:\Program Files (x86)\World of Warcraft\_classic_era_\Interface\AddOns\AuctionPriceSync`.
2. **Check the interface version.** In game, type `/dump select(4, GetBuildInfo())`. If that number
   isn't on the `## Interface:` line in `AuctionPriceSync.toc`, add it. Otherwise the addon shows as
   "out of date".

In game:
- Hover any item to see the `AH lowest buyout:` line, how many are listed, and how old the price is.
- Open the AH and click **Full Scan**, or type `/aps scan`. Blizzard allows a full scan about every
  15 minutes. On large Auction Houses the game can freeze for a few seconds during a scan.
- **After a scan, type `/reload`.** The game only writes addon data to disk on reload or logout,
  which is what lets the companion upload it.
- `/aps status` shows how many prices are loaded and how old they are.

## 2. Host the server on DigitalOcean

1. Create a droplet. The cheapest Ubuntu one is enough. Pick a "Docker" image from the Marketplace,
   or install Docker yourself.
2. Point a domain at it, for example an `A` record for `prices.yourdomain.com` set to the droplet's
   IP. Caddy uses it to get a free HTTPS certificate automatically.
3. On the droplet:
   ```bash
   git clone <your repo> aps && cd aps/server     # or scp the server folder up
   cp .env.example .env
   openssl rand -hex 32                           # paste the result into UPLOAD_API_KEYS in .env
   nano .env                                      # set DOMAIN and UPLOAD_API_KEYS
   docker compose up -d --build
   ```
4. Check it: `https://prices.yourdomain.com/health` should return `{"ok":true}`.

The database is stored in `server/data/prices.db` on the droplet. Back it up if you care about it.

**Who can do what:**
- **Download** (`GET /api/prices`) is public, so any addon user can fetch prices.
- **Upload** needs a key from `UPLOAD_API_KEYS`. Give keys only to people you trust to scan.
  Use comma-separated keys to give each scanner their own.

Prices are stored per **realm and faction**. Items not seen in any scan for `MAX_AGE_DAYS`
(default 14) are left out of downloads.

## 3. Run the companion app (every user)

1. Copy `companion/config.example.json` to `companion/config.json` and edit it:
   - `wow_dir`: the game flavor folder, for example `...\World of Warcraft\_classic_era_`. It must
     contain `Interface` and `WTF`.
   - `server_url`: your server, for example `https://prices.yourdomain.com`.
   - `api_key`: **leave empty for normal users.** Only scanners need an upload key.
2. Run `python aps_companion.py` and leave it running while you play.

It downloads new prices every 5 minutes and rewrites `Data.lua`. The addon loads that file on
login, or when you `/reload`.

**Giving it to friends without Python:** build a single .exe with
```
pip install pyinstaller
pyinstaller --onefile companion/aps_companion.py
```
Then send them `dist/aps_companion.exe` plus a `config.json` to put next to it.

## Limitations

- Prices are tracked per item ID. Random-suffix variants (for example "…of the Bear") share one
  price.
- The price shown is the lowest **buyout per unit**. Bid-only auctions are ignored.
- New prices show up in game only after login or `/reload`, because addons can't load files while
  the game is running.
- The Full Scan button's position may need adjusting for your client's AH layout. See
  `SetPoint` in `Scanner.lua`.
