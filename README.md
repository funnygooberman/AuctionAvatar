# Auction Avatar

Shows Auction House prices under every item tooltip in WoW: Forever. A server you host reads every
Auction House from Blizzard's API each hour; players can also run a **Full Scan** in game and share
it for prices fresher than the hourly update.

**WoW: Forever only.** The addon, the app and the server work only with WoW: Forever, and every piece
of data comes from it: prices from WoW: Forever's Auction Houses (Blizzard's data or players' scans),
and item icons, categories and vendor prices from Blizzard's WoW: Forever game data. Nothing comes from
Classic, Classic Era, Anniversary, retail or third-party sites.

## How it fits together

WoW addons **cannot access the internet**. Blizzard blocks it. Like TradeSkillMaster, this project
uses a small companion program that runs next to the game and moves data through files:

```
 Blizzard API (hourly) ─────────────────────────────────────────────────────────────────────▶ server
 Scan in AH ─▶ Upload (reload) ─▶ SavedVariables/AuctionAvatar.lua ─▶ companion ─▶ POST /api/scans ─▶ server  (optional)
 Tooltip   ◀─ login/reload ◀─ AddOns/AuctionAvatar/Data.lua ◀─ companion ◀─ GET /api/prices ◀─ server
```

| Folder | What it is |
|---|---|
| `addon/AuctionAvatar/` | The WoW addon |
| `companion/` | Companion app (Python, standard library only). Every user runs it. Built for Windows and Macs (Apple Silicon and Intel). |
| `server/` | API server and website (FastAPI + SQLite) plus Docker/Caddy files for DigitalOcean |
| `.github/workflows/` | Builds the downloads and publishes them as a GitHub Release |

---

## 1. The addon

Players don't install it by hand: the companion app copies it into WoW (see section 3). To install
it manually, copy `addon/AuctionAvatar` into
`C:\Program Files (x86)\World of Warcraft\_forever_\Interface\AddOns\`.

**Check the interface version** after a WoW patch. In game, type `/dump select(4, GetBuildInfo())`. If that number
   isn't on the `## Interface:` line in `AuctionAvatar.toc`, add it. Otherwise the addon shows as
   "out of date".

In game:
- Hover any item to see its lowest, median and highest AH buyout (per item), how many are listed,
  and when it was scanned. The median is weighted by quantity, so one overpriced listing doesn't skew it.
  The scan time is when a player last scanned that item. It doesn't change when the app downloads
  prices, so players can tell when it's worth running their own scan. The Auction Avatar tab and
  `/aav status` show the newest scan on your ruleset. Tooltips use the newest full scan only (the
  downloaded one or your own, whichever is newer), so items that have sold out since don't show.
- The Auction House gets an **Auction Avatar tab** next to Buy / Sell / Auctions, added the
  same way Auctionator adds its tabs. If Auctionator is installed, the tab goes in the same row
  as Auctionator's. Click **Full Scan** on that tab, or type `/aav scan`. Blizzard allows one full
  scan every 15 minutes, and the button shows when the next one is available.
- After a scan, click **Upload** on the tab (or type `/aav upload`). WoW only writes addon data
  to disk on a UI reload or logout, so Upload reloads the UI. The companion picks up the saved
  scan within about 3 seconds and uploads it. Logging out works too.
- WoW Forever has no realms. Everyone on the same ruleset (PvE, PvP, RP, RPPvP or Hardcore),
  faction and region shares one Auction House, so prices are kept per ruleset and faction, for
  example `US PvE-Horde`.
- Each ruleset also has a neutral (cross-faction) Auction House. The addon tells which house is
  open from the auctioneer's faction (Alliance or Horde auctioneers mean a faction house,
  anything else the neutral one) and shows it on the tab. Neutral scans are saved and shared as
  `US PvE-Neutral`: they go to the website, but tooltips only ever use your own faction's prices.
- After login or `/reload`, one chat line says whether new prices were loaded, or that prices on
  your ruleset are more than 3 hours old and a Full Scan would help (at most once an hour). It
  stays quiet when nothing changed. `/aav messages` turns it off or on.
- `/aav status` shows how many prices are loaded and how old they are.

## 2. Host the server on DigitalOcean

1. Create a droplet. The cheapest Ubuntu one is enough. Pick a "Docker" image from the Marketplace,
   or install Docker yourself.
2. Point a domain at it, for example an `A` record for `prices.yourdomain.com` set to the droplet's
   IP. Caddy uses it to get a free HTTPS certificate automatically.
3. On the droplet:
   ```bash
   git clone <your repo> aps && cd aps/server     # or scp the server folder up
   cp .env.example .env
   openssl rand -hex 16                           # paste into PUBLIC_UPLOAD_KEY in .env
   openssl rand -hex 32                           # paste into UPLOAD_API_KEYS in .env
   nano .env                                      # set DOMAIN and both keys
   docker compose up -d --build
   ```
4. Check it: open `https://prices.yourdomain.com`. You should see the website.

To move to a new domain, point it at the droplet, then in `.env` set `DOMAIN` to the new one,
`PUBLIC_URL` to `https://<new domain>`, and `OLD_DOMAINS` to the old one. Browsers visiting
the old domain are redirected to the new one. Installed companion apps still reach the server
through the old domain. On start, each one asks the server for its address, checks that the new
domain works, and saves it to its config.json. Apps older than this change first update
themselves, then switch on the next start. Keep the old domain running for any that never update.

The database is stored in `server/data/prices.db` on the droplet. Back it up if you care about it.

### The website

The server's home page has one download each for Windows and Mac, setup steps, and a list of
rulesets with price data. Each download is a zip containing the companion app, the addon, and a
readme. The server adds a `config.json` to the zip as it's downloaded, already filled in with your
server's address and the shared upload key, so players don't need to edit anything.

The **Prices** page (`/prices`) lets anyone search a ruleset's items by name or item ID, and sort
by lowest, median or highest price, quantity listed, or scan time. A status bar shows when the
newest scan on that ruleset was made; the home page shows the newest scan on any ruleset. Item
names and quality come from players' scans (apps from v1.0.3 on send them), so items from older
scans show only their ID until someone scans again. After reading a scan, the addon asks the game
to load any item names it doesn't have yet and waits up to 10 seconds for them before saving.

The **Market** page (`/market`) shows, per ruleset and category: vendor flips, deals, rising and
falling prices, items selling out or flooding the market, and the biggest markets. Clicking an
item on either page opens its daily price history. The server keeps one snapshot per item per day
for `HISTORY_DAYS` (default 90), so price changes appear after a day of scans.

### Prices from Blizzard's API

The server reads WoW: Forever's Auction Houses from Blizzard's API: every ruleset's Alliance, Horde
and Blackwater house. It checks every 5 minutes (`AH_CHECK_INTERVAL`) and downloads a house only when
Blizzard has published new data, about once an hour. Each house is stored like a full scan, so
history, the market page and the companion's downloads work the same way. Player scans are still
accepted; whichever is newer sets the prices.

It also looks up item icons, categories and vendor prices in WoW: Forever's game data
(`static-forever-us`) in the background, most-listed items first, and keeps them (icons in
`data/icons`). Nothing is filled in from other versions of WoW. The market page says while lookups
are still running.

Blizzard's WoW: Forever game data doesn't know every item. Those items go out with the prices
(`lookup` in `Data.lua`); the addon looks them up in the WoW: Forever game client a little while after
login (`ItemInfo.lua`) and saves the icon, category, level and vendor price, and the companion sends
them to `POST /api/iteminfo` after a `/reload` or logout. Only items Blizzard's data didn't know are
filled in, and the first answer for each counts. Category names are only taken from English game
clients; others get the English name Blizzard's data uses for the same category.

**Setup:**
1. Log in at [develop.battle.net](https://develop.battle.net), open **API Access**, and create a
   client. Any name works; the redirect URL isn't used, so `https://localhost` is fine.
2. Put its ID and secret in `.env` as `BLIZZARD_CLIENT_ID` and `BLIZZARD_CLIENT_SECRET`, then run
   `docker compose up -d`.
3. Check it's working: `docker compose logs api | grep -E "Blizzard AH|Item info"`.
4. `docker compose exec api python -m app.blizzard_probe` lists the Auction Houses and compares each
   with recent player scans, if Blizzard ever changes how they're numbered.

The API isn't documented by Blizzard and may change. Which house belongs to which ruleset is in
`AH_HOUSES` in `server/app/main.py`. Without the keys, prices come only from player scans, and there
are no item icons, categories or vendor prices.

### Publishing a new version for download

The download files are built by GitHub Actions ([.github/workflows/release.yml](.github/workflows/release.yml)),
so you don't need a Mac to build the Mac app.

1. Push a version tag from your PC:
   ```
   git tag v0.2.0
   git push origin v0.2.0
   ```
   GitHub builds `AuctionAvatar-Windows.zip`, `AuctionAvatar-macOS-arm64.zip` (Apple Silicon), `AuctionAvatar-macOS-x86_64.zip` (Intel), and
   an addon-only zip, in about 5 minutes (see the repo's **Actions** tab). It then publishes them as
   a **Release**.
2. On the droplet, copy them onto the website:
   ```bash
   cd aps/server && ./fetch-downloads.sh
   ```
   Set `GITHUB_REPO` in `.env` first. If the repo is private, also set `GITHUB_TOKEN` to a
   fine-grained token with read-only **Contents** access to the repo.

Players don't need to download anything again: running apps check the server for a newer
version at startup and every 6 hours, and update themselves and the addon (see section 3). This
works for apps from v1.0.0 on, as long as the tag looks like `v1.2.3`.

The download buttons stay greyed out until the files are there.

**Who can do what:**
- **Download** (`GET /api/prices`) is public.
- **Upload** works for every player. Their `config.json` contains `PUBLIC_UPLOAD_KEY`.
  - That key ships inside every download, so treat it as public. It keeps out random bots, not
    determined people.
  - The server protects itself instead. Each IP address gets `UPLOADS_PER_HOUR_PER_IP` uploads
    (default 6). Impossible prices, quantities and item IDs are dropped, and so are scans older
    than 2 days or from the future.
  - Each upload is logged in the `scans` table with an anonymous uploader ID: a hash of the IP
    address, not the address itself.
  - If the key gets abused, change `PUBLIC_UPLOAD_KEY` in `.env` and restart. Downloads made
    after that contain the new key.
- **Your own keys** (`UPLOAD_API_KEYS`) skip the rate limit. Never give them out.

Prices are stored per **ruleset and faction** (for example `US PvE-Horde`). A Full Scan is a snapshot of the whole
Auction House, so each new scan replaces that ruleset's prices: items it didn't see (sold or expired) are removed
from the website and downloads straight away. A scan that arrives after a newer one for the same ruleset is
counted but doesn't change prices. On rulesets nobody scans anymore, prices older than `MAX_AGE_DAYS` (default 14)
are hidden, and an hourly cleanup deletes them from the database.
Item names are kept, so an item that comes back shows its name straight away.

## Usage dashboard

A private dashboard on its own domain shows how many people use Auction Avatar and how:
- active players (24 hours, 7 days, and the selected period), new players, and all-time players;
- downloads per day by platform, and scans uploaded per day;
- operating systems and app versions in use;
- rulesets players log into and scan;
- a searchable list of players: when each was first and last seen, days active, scans
  uploaded, OS, app version, and rulesets.

**Setup on the droplet:**
1. In Cloudflare, add an `A` record for the dashboard, for example `dashboard` pointing at the
   droplet's IP.
2. In `.env`, set `ADMIN_DOMAIN` (for example `dashboard.funnygoob.dev`) and `ADMIN_PASSWORD`.
   Generate the password with `openssl rand -base64 24`.
3. Run `docker compose up -d --build`. Open `https://<ADMIN_DOMAIN>` and log in as `admin` with
   that password.

The public site returns 404 for `/admin`, so the dashboard is only reachable on its own domain.
With no `ADMIN_PASSWORD`, the dashboard is turned off.

**What's collected:** the companion sends a check-in every 5 minutes with:
- a random install ID, made on the player's computer and not tied to any account;
- the app version and operating system;
- the rulesets and factions the player has logged into.

Website downloads are counted per platform per day. IP addresses are only stored as salted
hashes, used to limit uploads and fake installs; the hash can't be turned back into the address.
No character names, account names or raw IP addresses are stored. One computer can create at most
`NEW_INSTALLS_PER_IP_PER_DAY` (default 5) new installs a day, so the counts can't easily be
inflated.

Players who used the companion before v0.4.0 don't check in, so they only show up after they
update.

## 3. Run the companion app (every user)

Players download the zip for their system, unzip it, and run `AuctionAvatar.exe` on Windows or
`AuctionAvatar.app` on Mac. It opens a small window (tkinter) showing its status, the WoW folder with
a button to change it, the last price download and upload, and a log. The log is also written to
`AuctionAvatar.log` next to the app. On start, the app:
1. finds WoW: Forever's folder (`_forever_`), or asks the player to choose it. Other versions of WoW
   are refused;
2. checks for a newer version (see below);
3. copies the bundled addon into `Interface/AddOns`, if it's missing or out of date;
4. uploads the player's scans and downloads everyone's prices.

**Automatic updates.** At startup and every 6 hours the app compares its version with the one
the server offers (`/api/downloads`, from `downloads/version.txt`). If the server's is newer, it
downloads the bundle for its platform, replaces the bundled addon, the readme and itself, and
restarts. The new app then installs the new addon into WoW. `config.json` and `state.json` are
kept. If anything goes wrong, the old app keeps running and tries again later. Updates aren't
counted as website downloads on the dashboard. Players can turn this off with
`"auto_update": false` in `config.json`.

`config.json` settings, all filled in by the website:
- `server_url`: your server.
- `api_key`: the shared upload key.
- `wow_dir`: empty means find it automatically. It searches the usual install folders on Windows,
  and `/Applications/World of Warcraft` on Mac. If it isn't found, the window asks the player to
  choose the folder, and saves it here.
- `auto_update`: `true` (the default) to update automatically.

If an upload is rate limited or the server is down, the app waits 10 minutes before trying
again.

It downloads new prices every minute and rewrites `Data.lua`. The addon loads that file on
login, or when you `/reload`.

To run from source instead: `python companion/auction_avatar.py`, with `config.json` next to the
script. It needs Python 3.9 or newer, standard library only (with tkinter for the window). Add
`--console` to run without the window.

The apps aren't code-signed. Windows SmartScreen shows a warning. On Mac, players allow the app
once under System Settings › Privacy & Security › Open Anyway; the website explains both. The
first time a downloaded Mac app opens, macOS runs it from a hidden read-only copy (App
Translocation), where it can't find `config.json` or update itself. The app detects this, clears
the download quarantine from its folder, and reopens itself from there.

The Windows app is `AuctionAvatar.exe` plus a folder with its files (`app-<version>`). Up to v1.0.16
it was a single exe that unpacked itself into a temp folder on every start, and Microsoft Defender
flagged it as `Trojan:Win32/Cloxer` (a false positive). Players download
`AuctionAvatar-Windows-folder.zip`. `AuctionAvatar-Windows.zip` is still a single exe, only because the
updater in those versions can't install a folder: it updates them, then switches itself to the folder
version. If Defender flags a release again, submit its exe as a software developer at
https://www.microsoft.com/wdsi/filesubmission ("Incorrectly detected as malware").

Mac apps from before the `.app` (v1.0.9 and older) can't install one by themselves. When they
ask for an update, the server sends them a small script in place of the app, which downloads
`AuctionAvatar.app` next to `config.json` and opens it.

## Limitations

- Prices are tracked per item ID. Random-suffix variants (for example "…of the Bear") share one
  price.
- The price shown is the lowest **buyout per unit**. Bid-only auctions are ignored.
- New prices show up in game only after login or `/reload`, because addons can't load files while
  the game is running.
- A new addon version reaches a running game after a `/reload`, or a restart if its file list changed.
