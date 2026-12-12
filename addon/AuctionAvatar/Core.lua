local ADDON, ns = ...

-- ns.prices[itemID] = { unitMinBuyout (copper), quantityListed, seenAt (epoch seconds) }
ns.prices = {}

local DEFAULTS = {
  scans = {},       -- [realmKey] = { realm, faction, scannedAt, data = "id:price:qty:ts;..." }
  seen = {},        -- [realmKey] = last login time; the companion reports these realms for usage stats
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

-- Prices are tracked per realm and faction, since each faction has its own AH.
function ns.RealmKey()
  return (GetRealmName() or "Unknown") .. "-" .. (UnitFactionGroup("player") or "Neutral")
end

-- Merges an "id:price:qty:ts;..." string into ns.prices, keeping the newer entry per item.
function ns.MergePriceString(s)
  if type(s) ~= "string" then return 0 end
  local prices, n = ns.prices, 0
  for id, price, qty, ts in s:gmatch("(%d+):(%d+):(%d+):(%d+)") do
    id, ts = tonumber(id), tonumber(ts)
    local cur = prices[id]
    if not cur or cur[3] < ts then
      prices[id] = { tonumber(price), tonumber(qty), ts }
      n = n + 1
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
  local key = ns.RealmKey()
  wipe(ns.prices)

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
  AuctionAvatarDB.seen[ns.RealmKey()] = time()
  LoadPrices()
end)

SLASH_AUCTIONAVATAR1 = "/aav"
SlashCmdList.AUCTIONAVATAR = function(msg)
  msg = ((msg or ""):lower()):match("^%s*(.-)%s*$")
  if msg == "scan" then
    ns.StartScan()
  elseif msg == "" or msg == "status" then
    local key = ns.RealmKey()
    local server = AuctionAvatar_ServerData
    local serverTime = server and server.updated or 0
    local mine = AuctionAvatarDB.scans[key]
    ns.Print(("Realm: %s | %d items with prices"):format(key, CountPrices()))
    ns.Print("Server data: " .. (serverTime > 0 and (ns.FormatAge(serverTime) .. " old") or "none (is the companion app running?)"))
    ns.Print("Your last scan: " .. (mine and (ns.FormatAge(mine.scannedAt) .. " ago") or "never"))
  else
    ns.Print("/aav status - show data status")
    ns.Print("/aav scan - full AH scan (AH must be open)")
  end
end
