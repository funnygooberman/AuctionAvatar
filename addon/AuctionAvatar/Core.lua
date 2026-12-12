local ADDON, ns = ...

-- ns.prices[itemID] = { minUnitBuyout, quantityListed, seenAt, medianUnitBuyout, maxUnitBuyout }
-- (prices in copper; median and max are nil for data from older versions)
ns.prices = {}
-- Time of the newest scan in the loaded prices (yours or anyone's on your ruleset), or nil.
ns.newestScan = nil

local DEFAULTS = {
  scans = {},       -- [houseKey] = { ruleset, faction, scannedAt, data, names, pending }; houseKey like "US PvE-Neutral"
  seen = {},        -- [rulesetKey] = last login time; the companion reports these for usage stats
  lastNewest = {},  -- [rulesetKey] = newest scan time we've already told the player about
  lastNudge = {},   -- [rulesetKey] = when we last warned about old prices (at most once an hour)
  settings = {
    showQuantity = true,
    showAge = true,
    loginMessage = true,  -- chat message about new or old prices after login / reload
  },
}

local function DeepCopy(t)
  if type(t) ~= "table" then return t end
  local out = {}
  for k, v in pairs(t) do out[k] = DeepCopy(v) end
  return out
end

local function ApplyDefaults(db, defaults)
  for k, v in pairs(defaults) do
    if db[k] == nil then
      db[k] = DeepCopy(v)
    elseif type(v) == "table" and type(db[k]) == "table" then
      ApplyDefaults(db[k], v)
    end
  end
end

function ns.Print(...)
  print("|cff33ccffAuction Avatar|r:", ...)
end

-- WoW Forever has no realms. Everyone on the same ruleset, faction and region shares one
-- Auction House, so prices are kept per "<region> <ruleset>-<faction>", e.g. "US PvE-Horde".
function ns.RulesetName()
  local pvp = C_GameRules.IsGameRuleActive(Enum.GameRule.PvPRuleset)
  local rp = C_GameRules.IsGameRuleActive(Enum.GameRule.RPRuleset)
  local rule
  if pvp and rp then
    rule = "RPPvP"
  elseif pvp then
    rule = "PvP"
  elseif rp then
    rule = "RP"
  elseif C_GameRules.IsGameRuleActive(Enum.GameRule.HardcoreRuleset) then
    rule = "Hardcore"
  else
    rule = "PvE"
  end
  return (GetCurrentRegionName() or "US") .. " " .. rule
end

function ns.RulesetKey()
  return ns.RulesetName() .. "-" .. (UnitFactionGroup("player") or "Neutral")
end

-- Merges an "id:min:qty:ts[:median:max];..." string into ns.prices, keeping the newer entry per item.
function ns.MergePriceString(s)
  if type(s) ~= "string" then return 0 end
  local prices, n = ns.prices, 0
  for entry in s:gmatch("[^;]+") do
    local id, price, qty, ts, median, high = entry:match("^(%d+):(%d+):(%d+):(%d+):?(%d*):?(%d*)$")
    if id then
      id, ts = tonumber(id), tonumber(ts)
      if not ns.newestScan or ts > ns.newestScan then ns.newestScan = ts end
      local cur = prices[id]
      if not cur or cur[3] < ts then
        prices[id] = { tonumber(price), tonumber(qty), ts, tonumber(median), tonumber(high) }
        n = n + 1
      end
    end
  end
  return n
end

function ns.FormatAge(ts)
  local d = time() - (ts or 0)
  if d < 0 then d = 0 end
  if d < 3600 then
    return math.floor(d / 60) .. "m"
  elseif d < 86400 then
    return math.floor(d / 3600) .. "h"
  end
  return math.floor(d / 86400) .. "d"
end

local function CountPrices()
  local n = 0
  for _ in pairs(ns.prices) do n = n + 1 end
  return n
end

-- The newest scan time in a price string, or 0.
local function NewestIn(s)
  local newest = 0
  if type(s) == "string" then
    for entry in s:gmatch("[^;]+") do
      local ts = tonumber(entry:match("^%d+:%d+:%d+:(%d+)"))
      if ts and ts > newest then newest = ts end
    end
  end
  return newest
end

local function LoadPrices()
  local key = ns.RulesetKey()
  wipe(ns.prices)
  ns.newestScan = nil

  -- Each full scan is a snapshot of the whole Auction House, so use whichever is newer:
  -- the prices downloaded by the companion app, or this player's own last scan. Never
  -- combine them, or items that have sold since the older one would still show.
  local server = AuctionAvatar_ServerData
  local serverData = type(server) == "table" and type(server.realms) == "table" and server.realms[key] or nil
  local mine = AuctionAvatarDB.scans[key]
  if mine and type(mine.data) == "string" and (mine.scannedAt or 0) > NewestIn(serverData) then
    ns.MergePriceString(mine.data)
  else
    ns.MergePriceString(serverData)
  end
end

local STALE_AFTER = 3 * 3600  -- Blizzard updates hourly, so prices older than this mean the app isn't running
local NUDGE_EVERY = 3600      -- don't repeat that nudge on every /reload

-- One chat line after login or /reload: new prices, old prices, or a scan that's on its way up.
-- Prices normally come from Blizzard's Auction House data (hourly), downloaded by the app.
local function LoginMessage(key, justUploaded)
  if justUploaded then
    ns.Print("Your scan is saved. The app uploads it in a few seconds, so everyone on " .. justUploaded .. " gets it.")
  elseif not ns.newestScan then
    ns.Print("No prices yet for " .. key .. ". Start the Auction Avatar app: it downloads prices from Blizzard's Auction House data every hour, then /reload.")
  elseif ns.newestScan > (AuctionAvatarDB.lastNewest[key] or 0) and time() - ns.newestScan < STALE_AFTER then
    ns.Print(("New prices loaded for %s, from %s ago."):format(key, ns.FormatAge(ns.newestScan)))
  elseif time() - ns.newestScan >= STALE_AFTER and time() - (AuctionAvatarDB.lastNudge[key] or 0) >= NUDGE_EVERY then
    AuctionAvatarDB.lastNudge[key] = time()
    ns.Print(("Prices on %s are %s old. Check that the Auction Avatar app is running, then /reload. (Want them right now? Click Full Scan on the Auction Avatar tab.)"):format(key, ns.FormatAge(ns.newestScan)))
  end
  if ns.newestScan then AuctionAvatarDB.lastNewest[key] = ns.newestScan end
end

local loader = CreateFrame("Frame")
loader:RegisterEvent("PLAYER_LOGIN")
loader:SetScript("OnEvent", function()
  AuctionAvatarDB = AuctionAvatarDB or {}
  ApplyDefaults(AuctionAvatarDB, DEFAULTS)
  AuctionAvatarDB.settings.autoUpload = nil  -- old setting, no longer used
  -- Older versions keyed by realm name, which is empty on Forever ("-Alliance").
  for k in pairs(AuctionAvatarDB.seen) do
    if k:sub(1, 1) == "-" then AuctionAvatarDB.seen[k] = nil end
  end
  for k in pairs(AuctionAvatarDB.scans) do
    if k:sub(1, 1) == "-" then AuctionAvatarDB.scans[k] = nil end
  end
  local key = ns.RulesetKey()
  AuctionAvatarDB.seen[key] = time()
  -- Scans made before this reload/login have now been written to disk for the app.
  local justUploaded
  for houseKey, scan in pairs(AuctionAvatarDB.scans) do
    if scan.pending then
      justUploaded = justUploaded and (justUploaded .. " and " .. houseKey) or houseKey
      scan.pending = nil
    end
  end
  LoadPrices()
  if AuctionAvatarDB.settings.loginMessage ~= false then
    -- Wait a few seconds so the line isn't buried in the login messages.
    C_Timer.After(4, function() LoginMessage(key, justUploaded) end)
  end
end)

SLASH_AUCTIONAVATAR1 = "/aav"
SlashCmdList.AUCTIONAVATAR = function(msg)
  msg = ((msg or ""):lower()):match("^%s*(.-)%s*$")
  if msg == "scan" then
    ns.StartScan()
  elseif msg == "messages" then
    local on = AuctionAvatarDB.settings.loginMessage == false
    AuctionAvatarDB.settings.loginMessage = on
    ns.Print("Messages after login and /reload are now " .. (on and "on." or "off."))
  elseif msg == "upload" then
    ns.UploadNow()
  elseif msg == "" or msg == "status" then
    local key = ns.RulesetKey()
    local mine = AuctionAvatarDB.scans[key]
    ns.Print(("Ruleset: %s | %d items with prices"):format(key, CountPrices()))
    ns.Print("Prices updated: " .. (ns.newestScan and (ns.FormatAge(ns.newestScan) .. " ago") or "not yet (is the Auction Avatar app running?)"))
    if mine then ns.Print("Your last scan: " .. ns.FormatAge(mine.scannedAt) .. " ago") end
    if ns.CurrentHouse() then
      ns.Print("Auction House open: " .. ns.CurrentHouse() .. (ns.CurrentHouse() ~= UnitFactionGroup("player") and " (scans go to the website only)" or ""))
    end
  else
    ns.Print("/aav status - show data status")
    ns.Print("/aav scan - optional: scan the AH yourself for up-to-the-minute prices (AH must be open)")
    ns.Print("/aav upload - send your last scan now (reloads the UI)")
    ns.Print("/aav messages - turn the price message after login and /reload on or off")
  end
end
