local ADDON, ns = ...

-- ns.prices[itemID] = { minUnitBuyout, quantityListed, seenAt, medianUnitBuyout, maxUnitBuyout }
-- (prices in copper; median and max are nil for data from older versions)
ns.prices = {}
-- Time of the newest scan in the loaded prices (yours or anyone's on your ruleset), or nil.
ns.newestScan = nil

local DEFAULTS = {
  scans = {},       -- [rulesetKey] = { ruleset, faction, scannedAt, data = "id:price:qty:ts;...", pending }
  seen = {},        -- [rulesetKey] = last login time; the companion reports these for usage stats
  settings = {
    showQuantity = true,
    showAge = true,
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

local function LoadPrices()
  local key = ns.RulesetKey()
  wipe(ns.prices)
  ns.newestScan = nil

  -- 1) Prices downloaded from the server by the companion app.
  local server = AuctionAvatar_ServerData
  if type(server) == "table" and type(server.realms) == "table" then
    ns.MergePriceString(server.realms[key])
  end

  -- 2) This player's own most recent scan (may be newer than the server's copy).
  local mine = AuctionAvatarDB.scans[key]
  if mine then
    ns.MergePriceString(mine.data)
  end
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
  -- A scan made before this reload/login has now been written to disk for the app.
  local mine = AuctionAvatarDB.scans[key]
  if mine then mine.pending = nil end
  LoadPrices()
end)

SLASH_AUCTIONAVATAR1 = "/aav"
SlashCmdList.AUCTIONAVATAR = function(msg)
  msg = ((msg or ""):lower()):match("^%s*(.-)%s*$")
  if msg == "scan" then
    ns.StartScan()
  elseif msg == "upload" then
    ns.UploadNow()
  elseif msg == "" or msg == "status" then
    local key = ns.RulesetKey()
    local mine = AuctionAvatarDB.scans[key]
    ns.Print(("Ruleset: %s | %d items with prices"):format(key, CountPrices()))
    ns.Print("Newest scan on your ruleset: " .. (ns.newestScan and (ns.FormatAge(ns.newestScan) .. " ago") or "none yet (is the companion app running?)"))
    ns.Print("Your last scan: " .. (mine and (ns.FormatAge(mine.scannedAt) .. " ago") or "never"))
  else
    ns.Print("/aav status - show data status")
    ns.Print("/aav scan - full AH scan (AH must be open)")
    ns.Print("/aav upload - send your last scan now (reloads the UI)")
  end
end
