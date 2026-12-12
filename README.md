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
| `companion/` | Companion app (Python, standard library only). Every user runs it. Built for Windows and Apple Silicon Macs. |
| `server/` | API server and website (FastAPI + SQLite) plus Docker/Caddy files for DigitalOcean |
| `.github/workflows/` | Builds the downloads and publishes them as a GitHub Release |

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
4. Check it: open `https://prices.yourdomain.com`. You should see the website.

The database is stored in `server/data/prices.db` on the droplet. Back it up if you care about it.

### The website

The server's home page lets players download the addon and companion app, gives setup steps for
Windows and Mac, offers a `config.json` already pointed at your server, and lists which realms have
price data.

### Publishing a new version for download

The download files are built by GitHub Actions ([.github/workflows/release.yml](.github/workflows/release.yml)),
so you don't need a Mac to build the Mac app.

1. Push a version tag from your PC:
   ```
   git tag v0.2.0
   git push origin v0.2.0
   ```
   GitHub builds the addon zip, the Windows companion, and the Apple Silicon Mac companion (about
   5 minutes, under the repo's **Actions** tab). It then publishes them as a **Release**.
2. On the droplet, copy them onto the website:
   ```bash
   cd aps/server && ./fetch-downloads.sh
   ```
   Set `GITHUB_REPO` in `.env` first. If the repo is private, also set `GITHUB_TOKEN` to a
   fine-grained token with read-only **Contents** access to the repo.

The download buttons stay greyed out until the files are there.

**Who can do what:**
- **Download** (`GET /api/prices`) is public, so any addon user can fetch prices.
- **Upload** needs a key from `UPLOAD_API_KEYS`. Give keys only to people you trust to scan.
  Use comma-separated keys to give each scanner their own.

Prices are stored per **realm and faction**. Items not seen in any scan for `MAX_AGE_DAYS`
(default 14) are left out of downloads.

## 3. Run the companion app (every user)

Players should follow the steps on the website: download the companion for Windows or Mac, plus
`config.json`, and put them in the same folder.

`config.json` settings:
- `server_url`: your server. It's already filled in when downloaded from the website.
- `wow_dir`: leave empty to find it automatically. It searches the usual install locations on
  Windows and `/Applications/World of Warcraft` on Mac, for a game folder that has the addon
  installed. Otherwise set it to the game folder, for example `...\World of Warcraft\_classic_era_`.
- `api_key`: **leave empty for normal users.** Only scanners need an upload key.

It downloads new prices every 5 minutes and rewrites `Data.lua`. The addon loads that file on
login, or when you `/reload`.

To run from source instead: `python companion/aps_companion.py`, with `config.json` next to the
script. It needs Python 3.9 or newer, standard library only.

The apps aren't code-signed. Windows SmartScreen shows a warning, and on Mac players run
`xattr -dr com.apple.quarantine .` in the app's folder once. The website explains both.

## Limitations

- Prices are tracked per item ID. Random-suffix variants (for example "…of the Bear") share one
  price.
- The price shown is the lowest **buyout per unit**. Bid-only auctions are ignored.
- New prices show up in game only after login or `/reload`, because addons can't load files while
  the game is running.
- The Full Scan button's position may need adjusting for your client's AH layout. See
  `SetPoint` in `Scanner.lua`.
