local ADDON, ns = ...

-- Blizzard's WoW: Forever game data doesn't know every item, so the website can't show an icon,
-- category or vendor price for some. The server lists those items with the prices (lookup in
-- Data.lua); this looks them up in the game client and saves what it finds in
-- AuctionAvatarDB.itemInfo, which the companion app sends to the server after a /reload or logout.
-- It runs quietly a few items at a time, a little while after login.

local BATCH = 20        -- items per step
local STEP = 0.5        -- seconds between steps
local PASSES = 3        -- items the client hasn't loaded yet are tried again, up to this many times
local START_DELAY = 15  -- seconds after login, so it stays out of the way of loading in

local GetInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
local Exists = C_Item and C_Item.DoesItemExistByID

-- Tabs, line breaks and "|" (color codes) would break the line format.
local function Clean(value)
  return (tostring(value or ""):gsub("[\t\r\n|]", " "))
end

-- "itemID<TAB>quality<TAB>classID<TAB>class<TAB>subclass<TAB>iconFileID<TAB>itemLevel<TAB>sellPrice<TAB>name",
-- or nil if the client hasn't loaded the item yet (asking starts loading it).
local function Line(id)
  local name, _, quality, itemLevel, _, className, subclassName, _, _, icon, sellPrice, classID = GetInfo(id)
  if not name then return nil end
  return table.concat({
    id, quality or "", classID or "", Clean(className), Clean(subclassName),
    type(icon) == "number" and icon or "", itemLevel or "", sellPrice or "", Clean(name),
  }, "\t")
end

local function Save(lines)
  local sorted = {}
  for _, line in pairs(lines) do sorted[#sorted + 1] = line end
  table.sort(sorted)
  local data = table.concat(sorted, "\n")
  local old = AuctionAvatarDB.itemInfo
  -- A new time only when something changed, so the app doesn't send the same details again.
  if type(old) ~= "table" or old.data ~= data then
    AuctionAvatarDB.itemInfo = { at = time(), locale = GetLocale(), data = data }
  end
end

local function Run()
  local server = AuctionAvatar_ServerData
  local list = type(server) == "table" and type(server.lookup) == "string" and server.lookup or ""
  local todo = {}
  for id in list:gmatch("%d+") do todo[#todo + 1] = tonumber(id) end
  if #todo == 0 then
    AuctionAvatarDB.itemInfo = nil  -- the server has everything
    return
  end

  local lines, missing, pass, i = {}, {}, 1, 0
  local function Step()
    for _ = 1, BATCH do
      i = i + 1
      local id = todo[i]
      if not id then break end
      if not (Exists and not Exists(id)) then
        local line = Line(id)
        if line then lines[id] = line else missing[#missing + 1] = id end
      end
    end
    if i < #todo then
      C_Timer.After(STEP, Step)
      return
    end
    Save(lines)
    if #missing > 0 and pass < PASSES then
      -- Give the client a few seconds to load the rest, then try those again.
      todo, missing, i, pass = missing, {}, 0, pass + 1
      C_Timer.After(5, Step)
    end
  end
  Step()
end

local frame = CreateFrame("Frame")
frame:RegisterEvent("PLAYER_LOGIN")
frame:SetScript("OnEvent", function()
  C_Timer.After(START_DELAY, function()
    if type(AuctionAvatarDB) == "table" then Run() end
  end)
end)
