local ADDON, ns = ...

-- Full Auction House scan, and the "Auction Avatar" tab inside the Auction House window.
-- Built for WoW Forever, which uses the modern Auction House (AuctionHouseFrame, C_AuctionHouse).

local CHUNK_SIZE = 1000
local NAME_BATCH = 200          -- item-data requests sent per frame
local NAME_WAIT = 10            -- seconds to wait for missing item names
local SCAN_COOLDOWN = 15 * 60   -- Blizzard allows one full scan (ReplicateItems) about every 15 minutes
local TAB_ID = "AuctionAvatar"
local TAB_TEXT = "Auction Avatar"

local ahOpen = false
local scanning = false    -- waiting for or reading scan results
local processing = false  -- reading results
local generation = 0      -- bumped to abort an in-progress scan
local house               -- which Auction House is open: "Alliance", "Horde" or "Neutral"
local page                -- the frame shown when our tab is selected
local ownTab              -- our tab button, when we made it ourselves (not through LibAHTab)

-- ---------------------------------------------------------------------------
-- Small helpers

local function SetStatus(text)
  if page then page.status:SetText(text or "") end
end

local function SetProgress(done, total)
  if not page then return end
  if total and total > 0 then
    page.progress:SetMinMaxValues(0, total)
    page.progress:SetValue(done)
    page.progress:Show()
  else
    page.progress:Hide()
  end
end

local function CooldownLeft()
  local last = AuctionAvatarDB.lastScanRequest or 0
  return math.max(0, last + SCAN_COOLDOWN - time())
end

local function CountPrices()
  local n = 0
  for _ in pairs(ns.prices) do n = n + 1 end
  return n
end

-- ---------------------------------------------------------------------------
-- Uploading. WoW only writes addon data to disk on a UI reload or logout. The Upload
-- button reloads the UI; the companion app then sees the saved scan and uploads it.

-- WoW Forever has an Alliance and a Horde Auction House on each ruleset, plus the neutral
-- (cross-faction) one. The auctioneer's faction tells them apart: faction houses have
-- Alliance or Horde auctioneers, the neutral house doesn't.
local function DetectHouse()
  if UnitExists("npc") then
    local faction = UnitFactionGroup("npc")
    if faction == "Alliance" or faction == "Horde" then return faction end
    return "Neutral"
  end
  return UnitFactionGroup("player") or "Neutral"
end

function ns.CurrentHouse()
  return ahOpen and house or nil
end

-- Where scans of the open Auction House are saved and shared, e.g. "US PvE-Neutral".
local function HouseKey()
  return ns.RulesetName() .. "-" .. (house or UnitFactionGroup("player") or "Neutral")
end

local function HasPendingScan()
  for _, scan in pairs(AuctionAvatarDB.scans) do
    if scan.pending then return true end
  end
  return false
end

function ns.UploadNow()
  if not HasPendingScan() then
    ns.Print("Nothing new to upload. Run a Full Scan first.")
    return
  end
  ReloadUI()
end

-- ---------------------------------------------------------------------------
-- Scanning

-- listings = { unitPrice1, count1, unitPrice2, count2, ... } for one item.
-- Returns min, total quantity, median and max unit price. The median is weighted by
-- quantity, so a stack of 20 counts 20 times.
local function Summarize(listings)
  local pairsList, total = {}, 0
  for i = 1, #listings, 2 do
    pairsList[#pairsList + 1] = { listings[i], listings[i + 1] }
    total = total + listings[i + 1]
  end
  table.sort(pairsList, function(a, b) return a[1] < b[1] end)
  local half, seen, median = total / 2, 0, pairsList[#pairsList][1]
  for _, p in ipairs(pairsList) do
    seen = seen + p[2]
    if seen >= half then
      median = p[1]
      break
    end
  end
  return pairsList[1][1], total, median, pairsList[#pairsList][1]
end

-- names = { [itemID] = { name, quality } } for the website's price search.
local function FinishScan(results, names)
  local now = time()
  local parts, count = {}, 0
  for itemID, listings in pairs(results) do
    local low, qty, median, high = Summarize(listings)
    count = count + 1
    parts[count] = itemID .. ":" .. low .. ":" .. qty .. ":" .. now .. ":" .. median .. ":" .. high
  end

  -- Tooltips only use your own faction's Auction House. A neutral scan is only shared.
  local mineForTooltips = (house == UnitFactionGroup("player"))
  if mineForTooltips then
    wipe(ns.prices) -- a full scan replaces everything: items not in it have sold or expired
    for itemID, listings in pairs(results) do
      local low, qty, median, high = Summarize(listings)
      ns.prices[itemID] = { low, qty, now, median, high }
    end
    ns.newestScan = now
  end

  AuctionAvatarDB.scans[HouseKey()] = {
    ruleset = ns.RulesetName(),
    faction = house,
    scannedAt = now,
    data = table.concat(parts, ";"),
    names = (function()
      local lines = {}
      for itemID, n in pairs(names or {}) do
        lines[#lines + 1] = itemID .. "\t" .. n[2] .. "\t" .. n[1]
      end
      return table.concat(lines, "\n")
    end)(),
    pending = true,  -- cleared after the next reload, once it has been written to disk
  }

  scanning, processing = false, false
  SetProgress(nil)
  if mineForTooltips then
    SetStatus(("Scanned %d items. Click Upload to share them (the UI reloads for a moment)."):format(count))
    ns.Print(("Scan complete: %d items. Click Upload on the Auction Avatar tab, or type /aav upload."):format(count))
  else
    SetStatus(("Scanned %d items from the %s Auction House. Click Upload to share them on the website. They don't change your tooltips."):format(count, house))
    ns.Print(("Scan complete: %d items from the %s Auction House. Click Upload to share them on the website; your tooltips keep using %s prices."):format(count, house, UnitFactionGroup("player") or "your faction's"))
  end
  ns.UpdatePage()
end

-- The scan only gives names for items the client already has cached. Ask the game
-- to load the rest (like Auctionator does), then save once they arrive or time runs out.
local nameWaiter -- called with the itemID from ITEM_DATA_LOAD_RESULT while names load

local function CachedName(itemID)
  local getInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
  if not getInfo then return nil end
  local name, _, quality = getInfo(itemID)
  if type(name) == "string" and name ~= "" then return name, quality end
end

local function LoadMissingNames(results, names, myGen, done)
  local missing, left = {}, {}
  for itemID in pairs(results) do
    if not names[itemID] then
      local name, quality = CachedName(itemID)
      if name then
        names[itemID] = { name, quality or 1 }
      else
        missing[#missing + 1] = itemID
        left[itemID] = true
      end
    end
  end
  local total, remaining = #missing, #missing
  if total == 0 or not (C_Item and C_Item.RequestLoadItemDataByID) then
    done()
    return
  end

  local finished = false
  local function Resolve(itemID)
    if not left[itemID] then return end
    local name, quality = CachedName(itemID)
    if name then
      names[itemID] = { name, quality or 1 }
      left[itemID] = nil
      remaining = remaining - 1
    end
  end
  local function Finish()
    if finished then return end
    finished = true
    nameWaiter = nil
    if myGen ~= generation then return end -- aborted (AH closed)
    done()
  end

  nameWaiter = function(itemID)
    if myGen ~= generation then return Finish() end
    Resolve(itemID)
    if remaining == 0 then Finish() end
  end

  -- Send requests in batches so the game doesn't stall.
  local sent = 0
  local function sendBatch()
    if finished or myGen ~= generation then return end
    for n = sent + 1, math.min(sent + NAME_BATCH, total) do
      C_Item.RequestLoadItemDataByID(missing[n])
    end
    sent = math.min(sent + NAME_BATCH, total)
    if sent < total then C_Timer.After(0, sendBatch) end
  end
  sendBatch()

  -- Check every half second (in case an event is missed) until done or out of time.
  local started = time()
  local function poll()
    if finished then return end
    if myGen ~= generation then return Finish() end
    for itemID in pairs(left) do Resolve(itemID) end
    SetStatus(("Loading item names: %d / %d"):format(total - remaining, total))
    SetProgress(total - remaining, total)
    if remaining == 0 or time() - started >= NAME_WAIT then
      Finish()
    else
      C_Timer.After(0.5, poll)
    end
  end
  poll()
end

local function ReadResults()
  local myGen = generation
  local total = C_AuctionHouse.GetNumReplicateItems() or 0
  local results = {}
  local names = {}
  local i = 0

  local function step()
    if myGen ~= generation then return end -- aborted (AH closed)
    local stop = math.min(i + CHUNK_SIZE, total) - 1
    for idx = i, stop do
      local name, _, count, quality, _, _, _, _, _, buyout, _, _, _, _, _, _, itemID = C_AuctionHouse.GetReplicateItemInfo(idx)
      -- The AH sometimes returns entries for items that don't exist; skip them.
      if itemID and buyout and buyout > 0 and count and count > 0 and C_Item.DoesItemExistByID(itemID) then
        local listings = results[itemID]
        if not listings then
          listings = {}
          results[itemID] = listings
        end
        listings[#listings + 1] = math.floor(buyout / count)
        listings[#listings + 1] = count
        if not names[itemID] and type(name) == "string" and name ~= "" then
          names[itemID] = { name, quality or 1 }
        end
      end
    end
    i = stop + 1
    if i < total then
      SetStatus(("Reading auctions: %d / %d"):format(i, total))
      SetProgress(i, total)
      C_Timer.After(0, step)
    else
      LoadMissingNames(results, names, myGen, function() FinishScan(results, names) end)
    end
  end

  step()
end

function ns.StartScan()
  if scanning then
    ns.Print("A scan is already running.")
    return
  end
  if not ahOpen then
    ns.Print("Open the Auction House first.")
    return
  end
  local wait = CooldownLeft()
  if wait > 0 then
    ns.Print(("Blizzard allows one full scan every 15 minutes. Next scan in %d:%02d."):format(math.floor(wait / 60), wait % 60))
    return
  end

  scanning = true
  AuctionAvatarDB.lastScanRequest = time()
  SetStatus("Waiting for the Auction House...")
  ns.Print("Full scan started.")
  ns.UpdatePage()
  C_AuctionHouse.ReplicateItems()

  -- If the server ignores the request, don't wait forever.
  local myGen = generation
  C_Timer.After(90, function()
    if scanning and not processing and generation == myGen then
      scanning = false
      SetStatus("The Auction House didn't respond. Try again in a few minutes.")
      ns.UpdatePage()
    end
  end)
end

local function AbortScan()
  if not scanning then return end
  generation = generation + 1
  scanning, processing = false, false
  SetProgress(nil)
  ns.Print("Scan stopped because the Auction House was closed.")
end

-- ---------------------------------------------------------------------------
-- The page shown under our tab

function ns.UpdatePage()
  if not page then return end
  local mine = AuctionAvatarDB.scans[HouseKey()]
  local myFaction = UnitFactionGroup("player") or ""

  page.heading:SetText(("%s · %s Auction House"):format(ns.RulesetName(), house or myFaction))

  if mine and mine.data and mine.data ~= "" then
    local _, separators = mine.data:gsub(";", "")
    page.last:SetText(("Your last scan: %s ago, %d items%s."):format(
      ns.FormatAge(mine.scannedAt), separators + 1, mine.pending and " (not uploaded yet)" or ", saved for the app to upload"))
  else
    page.last:SetText("")
  end

  if house and house ~= myFaction then
    page.loaded:SetText(("Scans here go to the website under %s. Your tooltips use %s prices."):format(HouseKey(), myFaction))
  else
    -- How old the loaded prices are, so players can see whether the app is keeping up.
    page.loaded:SetText(("Prices loaded: %d items, updated %s."):format(
      CountPrices(), ns.newestScan and (ns.FormatAge(ns.newestScan) .. " ago") or "never (is the Auction Avatar app running?)"))
  end

  local wait = CooldownLeft()
  if scanning then
    page.scan:Disable()
    page.scan:SetText("Scanning...")
  elseif wait > 0 then
    page.scan:Disable()
    page.scan:SetText(("Next scan in %d:%02d"):format(math.floor(wait / 60), wait % 60))
  else
    page.scan:Enable()
    page.scan:SetText("Full Scan")
  end

  if HasPendingScan() and not scanning then
    page.upload:Enable()
  else
    page.upload:Disable()
  end
end

local function Text(parent, template, width)
  local fs = parent:CreateFontString(nil, "OVERLAY", template)
  if width then fs:SetWidth(width) end
  fs:SetJustifyH("LEFT")
  return fs
end

local function CreatePage()
  -- Same area Auctionator's tabs use: the Auction House body, between the title and the bottom bar.
  page = CreateFrame("Frame", "AuctionAvatarPage", AuctionHouseFrame, "InsetFrameTemplate")
  page:SetPoint("LEFT", 4, 0)
  page:SetPoint("RIGHT", -4, 0)
  page:SetPoint("TOP", 0, -60)
  page:SetPoint("BOTTOM", 0, 27)
  page:Hide()

  local content = CreateFrame("Frame", nil, page)
  content:SetSize(460, 320)
  content:SetPoint("TOP", 0, -40)

  local title = Text(content, "GameFontNormalHuge")
  title:SetPoint("TOPLEFT")
  title:SetText("Auction Avatar")

  page.heading = Text(content, "GameFontNormal", 460)
  page.heading:SetPoint("TOPLEFT", title, "BOTTOMLEFT", 0, -6)

  local intro = Text(content, "GameFontHighlight", 460)
  intro:SetPoint("TOPLEFT", page.heading, "BOTTOMLEFT", 0, -12)
  intro:SetText("Your prices come from Blizzard's Auction House data every hour, through the Auction Avatar app. No scanning needed. Want prices from right now? Scan here and upload: everyone on your ruleset and faction gets them too.")

  page.scan = CreateFrame("Button", nil, content, "UIPanelButtonTemplate")
  page.scan:SetSize(170, 28)
  page.scan:SetPoint("TOPLEFT", intro, "BOTTOMLEFT", 0, -18)
  page.scan:SetText("Full Scan")
  page.scan:SetScript("OnClick", ns.StartScan)

  page.upload = CreateFrame("Button", nil, content, "UIPanelButtonTemplate")
  page.upload:SetSize(170, 28)
  page.upload:SetPoint("LEFT", page.scan, "RIGHT", 12, 0)
  page.upload:SetText("Upload")
  page.upload:SetScript("OnClick", ns.UploadNow)

  page.progress = CreateFrame("StatusBar", nil, content)
  page.progress:SetSize(460, 10)
  page.progress:SetPoint("TOPLEFT", page.scan, "BOTTOMLEFT", 0, -14)
  page.progress:SetStatusBarTexture("Interface\\TargetingFrame\\UI-StatusBar")
  page.progress:SetStatusBarColor(0.25, 0.55, 1)
  local track = page.progress:CreateTexture(nil, "BACKGROUND")
  track:SetAllPoints()
  track:SetColorTexture(1, 1, 1, 0.08)
  page.progress:Hide()

  page.status = Text(content, "GameFontHighlight", 460)
  page.status:SetPoint("TOPLEFT", page.scan, "BOTTOMLEFT", 0, -34)

  page.last = Text(content, "GameFontDisable", 460)
  page.last:SetPoint("TOPLEFT", page.status, "BOTTOMLEFT", 0, -24)

  page.loaded = Text(content, "GameFontDisable", 460)
  page.loaded:SetPoint("TOPLEFT", page.last, "BOTTOMLEFT", 0, -6)

  local hint = Text(content, "GameFontDisableSmall", 460)
  hint:SetPoint("TOPLEFT", page.loaded, "BOTTOMLEFT", 0, -18)
  hint:SetText("Scanning is optional. Blizzard allows one full scan every 15 minutes. Keep the Auction Avatar app running: it downloads new prices every hour and sends your uploads.")

  page:SetScript("OnShow", ns.UpdatePage)
  -- Keep the "Next scan in" countdown ticking while the tab is open.
  local elapsed = 0
  page:SetScript("OnUpdate", function(_, dt)
    elapsed = elapsed + dt
    if elapsed >= 1 then
      elapsed = 0
      if not processing then ns.UpdatePage() end
    end
  end)
end

-- ---------------------------------------------------------------------------
-- The tab button, added after Buy / Sell / Auctions the same way Auctionator does it.
-- If Auctionator (or another addon) has loaded LibAHTab, use it so all addon tabs line
-- up in one row. Otherwise do the same thing ourselves: the button sits on its own
-- holder frame next to Blizzard's tabs, and is NOT added to AuctionHouseFrame.Tabs,
-- which would taint Blizzard's code (and break bag actions until a reload).

local function SelectOwnTab()
  AuctionHouseFrame:SetDisplayMode({})   -- hides all of Blizzard's Auction House pages
  AuctionHouseFrame.displayMode = nil
  for _, t in ipairs(AuctionHouseFrame.Tabs) do
    PanelTemplates_DeselectTab(t)
  end
  PanelTemplates_SelectTab(ownTab)
  AuctionHouseFrame:SetTitle(TAB_TEXT)
  page:Show()
end

local function CreateOwnTab()
  local holder = CreateFrame("Frame", nil, AuctionHouseFrame)
  holder:SetSize(10, 10)
  holder:SetPoint("TOPLEFT", AuctionHouseFrame.Tabs[#AuctionHouseFrame.Tabs], "TOPRIGHT")

  ownTab = CreateFrame("Button", "AuctionAvatarTab", holder, "AuctionHouseFrameDisplayModeTabTemplate")
  ownTab:SetText(TAB_TEXT)
  PanelTemplates_TabResize(ownTab, 20, nil, 70)
  ownTab:SetPoint("TOPLEFT", holder, "TOPLEFT", 3, 0)
  PanelTemplates_DeselectTab(ownTab)
  ownTab:SetScript("OnClick", SelectOwnTab)

  -- Clicking Buy / Sell / Auctions switches Blizzard's display mode: hide our page.
  hooksecurefunc(AuctionHouseFrame, "SetDisplayMode", function(_, mode)
    if mode ~= nil and #mode > 0 then
      page:Hide()
      PanelTemplates_DeselectTab(ownTab)
    end
  end)
end

local function CreateTab()
  if page then return end
  CreatePage()
  local LibAHTab = LibStub and LibStub("LibAHTab-1-0", true)
  if LibAHTab then
    LibAHTab:CreateTab(TAB_ID, page, TAB_TEXT, TAB_TEXT)
  else
    CreateOwnTab()
  end
end

-- ---------------------------------------------------------------------------
-- Events

local events = CreateFrame("Frame")
events:RegisterEvent("PLAYER_INTERACTION_MANAGER_FRAME_SHOW")
events:RegisterEvent("PLAYER_INTERACTION_MANAGER_FRAME_HIDE")
events:RegisterEvent("REPLICATE_ITEM_LIST_UPDATE")
events:RegisterEvent("ITEM_DATA_LOAD_RESULT")

events:SetScript("OnEvent", function(_, event, paneType)
  if event == "ITEM_DATA_LOAD_RESULT" then
    if nameWaiter then nameWaiter(paneType) end -- first argument is the itemID here
    return
  end
  if event == "PLAYER_INTERACTION_MANAGER_FRAME_SHOW" and paneType == Enum.PlayerInteractionType.Auctioneer then
    ahOpen = true
    house = DetectHouse()
    CreateTab()
    ns.UpdatePage()
  elseif event == "PLAYER_INTERACTION_MANAGER_FRAME_HIDE" and paneType == Enum.PlayerInteractionType.Auctioneer then
    ahOpen = false
    AbortScan()
    SetStatus("")
  elseif event == "REPLICATE_ITEM_LIST_UPDATE" and scanning and not processing then
    processing = true
    ReadResults()
  end
end)
