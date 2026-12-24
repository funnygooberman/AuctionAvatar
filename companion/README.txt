Auction Avatar
==============

For WoW: Forever only. It doesn't work with Classic, Classic Era, Anniversary or retail.

Windows
  1. Double-click AuctionAvatar.exe. A window opens; leave it open while you play.
     Keep AuctionAvatar.exe in this folder: it needs the "app-..." folder next to it.
     If Windows SmartScreen stops it, click "More info", then "Run anyway".
  2. Start WoW (or restart it if it was already open).

Mac
  1. Keep the app in this folder: its settings (config.json) are next to it. Move the
     whole folder if you like, for example into Applications.
  2. Double-click AuctionAvatar. The app isn't signed by Apple, so the first time macOS
     says it can't check it: click Done, then open System Settings > Privacy & Security,
     scroll down, and click "Open Anyway". A window opens; leave it open while you play.
     If "Open Anyway" doesn't appear, open Terminal in this folder and run:
         xattr -dr com.apple.quarantine .
     then double-click AuctionAvatar again.
  3. Start WoW (or restart it if it was already open).

Prices come from Blizzard's own Auction House data, which the Auction Avatar server
reads every hour for every ruleset and faction. You don't need to scan anything.

The window shows what the app is doing: your WoW folder, when prices were last
downloaded, and your last uploaded scan, if any. When it says new prices were
downloaded, type /reload in game to load them.

The app installs the addon into WoW for you, checks for new prices every minute,
and uploads any Auction House scans you make yourself. It also keeps itself and the addon up to date:
when there's a new version it updates and restarts on its own. Type /reload in game
afterwards. To turn updates off, set "auto_update" to false in config.json.

In game
  - Hover over any item to see its lowest buyout.
  - /aav status shows whether prices loaded and how old they are.
  - Optional: for prices from right now instead of the last hourly update, open the
    Auction House, click the "Auction Avatar" tab at the bottom, then "Full Scan".
    When it finishes, click "Upload". The game reloads for a moment so the app can
    send your scan to everyone on your ruleset and faction.

Usage data
  While it runs, the app sends some anonymous usage data about every 5 minutes, so we
  can see how many people use Auction Avatar:
    - a random ID made on this computer (not linked to your account or characters)
    - the app version and your operating system
    - the rulesets and factions you've logged into (like US PvE-Horde)
  It also sends details of items Blizzard's data is missing (icon, category, level and
  vendor price), which the addon looks up in game, with your game's language, so the
  website can show them.
  It never sends character names, account names, or your IP address, though a scrambled
  version of your IP is kept to stop spam. Closing the app stops it.

Source code
  The app isn't code-signed, so Windows and macOS warn about it. All of its code is
  public, so you can check what it does: https://github.com/funnygooberman/AuctionAvatar

If the app can't find your WoW folder, click "Choose..." in its window and pick your
World of Warcraft folder. To change it later, click "Change...".

If something goes wrong, AuctionAvatar.log in this folder has the app's full log.
