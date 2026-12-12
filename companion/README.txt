Auction Avatar
==============

Windows
  1. Double-click AuctionAvatar.exe. A window opens; leave it open while you play.
     If Windows SmartScreen stops it, click "More info", then "Run anyway".
  2. Start WoW (or restart it if it was already open).

Mac
  1. macOS blocks apps that aren't from the App Store or signed by Apple. To allow it,
     the first time, open Terminal in this folder and run:
         xattr -dr com.apple.quarantine .
         ./AuctionAvatar
     A window opens; leave it open while you play. After the first time you can
     double-click AuctionAvatar in Finder instead. A Terminal window opens alongside it;
     leave that open too.
  2. Start WoW (or restart it if it was already open).

The window shows what the app is doing: your WoW folder, when prices were last
downloaded, and your last uploaded scan. When it says new prices were downloaded,
type /reload in game to load them.

The app installs the addon into WoW for you, downloads new prices every minute,
and uploads your own Auction House scans. It also keeps itself and the addon up to date:
when there's a new version it updates and restarts on its own. Type /reload in game
afterwards. To turn updates off, set "auto_update" to false in config.json.

In game
  - Hover over any item to see its lowest buyout.
  - Open the Auction House, click the "Auction Avatar" tab at the bottom, then
    "Full Scan". When it finishes, click "Upload". The game reloads for a moment
    so the app can send your scan to everyone on your ruleset and faction.
  - /aav status shows whether prices loaded.

Usage data
  While it runs, the app sends some anonymous usage data about every 5 minutes, so we
  can see how many people use Auction Avatar:
    - a random ID made on this computer (not linked to your account or characters)
    - the app version and your operating system
    - the rulesets and factions you've logged into (like US PvE-Horde)
  It never sends character names, account names, or your IP address, though a scrambled
  version of your IP is kept to stop spam. Closing the app stops it.

Source code
  The app isn't code-signed, so Windows and macOS warn about it. All of its code is
  public, so you can check what it does: https://github.com/funnygooberman/AuctionAvatar

If the app can't find your WoW folder, click "Choose..." in its window and pick your
World of Warcraft folder. To change it later, click "Change...".

If something goes wrong, AuctionAvatar.log in this folder has the app's full log.
