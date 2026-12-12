local ADDON, ns = ...

-- Full-AH scanning.
--  * Classic-style clients: QueryAuctionItems(..., getAll = true). Blizzard allows this
--    once every ~15 minutes, and it returns every auction in one list.
--  * Retail-style clients: C_AuctionHouse.ReplicateItems(), the modern equivalent.
-- Results are processed in chunks across frames so the client doesn't freeze or disconnect.

local CHUNK_SIZE = 1000

local ahOpen = false
local scanMode = nil      -- nil | "legacy" | "modern"
local processing = false
local generation = 0      -- bumped to abort an in-progress scan
local button, status

local function SetStatus(text)
  if status then status:SetText(text or "") end
end

local function FinishScan(results)
  local now = time()
  local parts, count = {}, 0
  for itemID, r in pairs(results) do
    count = count + 1
    parts[count] = itemID .. ":" .. r[1] .. ":" .. r[2] .. ":" .. now
    ns.prices[itemID] = { r[1], r[2], now }
  end

  AuctionAvatarDB.scans[ns.RealmKey()] = {
    realm = GetRealmName(),
    faction = UnitFactionGroup("player"),
    scannedAt = now,
    data = table.concat(parts, ";"),
  }

  scanMode, processing = nil, false
  SetStatus(("Scanned %d items"):format(count))
  ns.Print(("Scan complete: %d unique items."):format(count))
  ns.Print("Type /reload (or log out) to save the scan so the companion app can upload it.")
end

-- getInfo(index) must return the standard GetAuctionItemInfo tuple.
local function ProcessAll(total, firstIndex, getInfo)
  local myGen = generation
  local results = {}
  local i, last = firstIndex, firstIndex + total - 1

  local function step()
    if myGen ~= generation then return end -- aborted (AH closed)
    local stop = math.min(i + CHUNK_SIZE - 1, last)
    for idx = i, stop do
      local _, _, count, _, _, _, _, _, _, buyout, _, _, _, _, _, _, itemID = getInfo(idx)
      if itemID and buyout and buyout > 0 and count and count > 0 then
        local unit = math.floor(buyout / count)
        local r = results[itemID]
        if not r then
          results[itemID] = { unit, count }
        else
          if unit < r[1] then r[1] = unit end
          r[2] = r[2] + count
        end
      end
    end
    i = stop + 1
    if i <= last then
      SetStatus(("Processing %d / %d"):format(i - firstIndex, total))
      C_Timer.After(0, step)
    else
      FinishScan(results)
    end
  end

  step()
end

function ns.StartScan()
  if scanMode then
    ns.Print("A scan is already running.")
    return
  end
  if not ahOpen then
    ns.Print("Open the Auction House first.")
    return
  end

  if QueryAuctionItems then
    local _, canQueryAll = CanSendAuctionQuery()
    if not canQueryAll then
      ns.Print("Blizzard only allows a full scan about once every 15 minutes. Try again later.")
      return
    end
    scanMode = "legacy"
    SetStatus("Waiting for server...")
    ns.Print("Full scan started. The game may freeze for a few seconds; that's normal.")
    QueryAuctionItems("", nil, nil, 0, false, nil, true, false, nil)
  elseif C_AuctionHouse and C_AuctionHouse.ReplicateItems then
    scanMode = "modern"
    SetStatus("Waiting for server...")
    ns.Print("Full scan started.")
    C_AuctionHouse.ReplicateItems()
  else
    ns.Print("This client has no full-scan API I know how to use.")
    return
  end

  -- If the game ignores the request (e.g. scanned too recently), don't wait forever.
  local myGen = generation
  C_Timer.After(90, function()
    if scanMode and not processing and generation == myGen then
      scanMode = nil
      SetStatus("")
      ns.Print("The AH didn't respond. Full scans are limited to about once every 15 minutes; try again later.")
    end
  end)
end

local function CreateScanButton()
  if button then return end
  local parent = AuctionFrame or AuctionHouseFrame
  if not parent then return end

  button = CreateFrame("Button", "AuctionAvatarScanButton", parent, "UIPanelButtonTemplate")
  button:SetSize(110, 22)
  -- Adjust if it overlaps something in your client's AH layout.
  button:SetPoint("TOPRIGHT", parent, "TOPRIGHT", -40, -14)
  button:SetText("Full Scan")
  button:SetScript("OnClick", ns.StartScan)

  status = button:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  status:SetPoint("RIGHT", button, "LEFT", -8, 0)
end

local events = CreateFrame("Frame")
events:RegisterEvent("AUCTION_HOUSE_SHOW")
events:RegisterEvent("AUCTION_HOUSE_CLOSED")
events:RegisterEvent("AUCTION_ITEM_LIST_UPDATE")
if C_AuctionHouse and C_AuctionHouse.ReplicateItems then
  events:RegisterEvent("REPLICATE_ITEM_LIST_UPDATE")
end

events:SetScript("OnEvent", function(_, event)
  if event == "AUCTION_HOUSE_SHOW" then
    ahOpen = true
    CreateScanButton()
  elseif event == "AUCTION_HOUSE_CLOSED" then
    ahOpen = false
    if scanMode then
      generation = generation + 1
      scanMode, processing = nil, false
      SetStatus("")
      ns.Print("Scan aborted because the Auction House was closed.")
    end
  elseif event == "AUCTION_ITEM_LIST_UPDATE" and scanMode == "legacy" and not processing then
    processing = true
    -- Give the client a moment to finish populating the list.
    C_Timer.After(0.5, function()
      if scanMode ~= "legacy" then return end
      local _, total = GetNumAuctionItems("list")
      ProcessAll(total or 0, 1, function(i) return GetAuctionItemInfo("list", i) end)
    end)
  elseif event == "REPLICATE_ITEM_LIST_UPDATE" and scanMode == "modern" and not processing then
    processing = true
    local total = C_AuctionHouse.GetNumReplicateItems()
    ProcessAll(total or 0, 0, C_AuctionHouse.GetReplicateItemInfo)
  end
end)
