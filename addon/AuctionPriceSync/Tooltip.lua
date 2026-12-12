local ADDON, ns = ...

local GOLD = { 1, 0.82, 0 }
local WHITE = { 1, 1, 1 }
local GREY = { 0.6, 0.6, 0.6 }

local function AddPriceLines(tooltip, itemID)
  if not itemID or not tooltip or not tooltip.AddDoubleLine then return end
  local p = ns.prices[itemID]
  if not p then
    tooltip:AddLine("AH: no price data", GREY[1], GREY[2], GREY[3])
    return
  end

  tooltip:AddDoubleLine("AH lowest buyout:", GetCoinTextureString(p[1]),
    GOLD[1], GOLD[2], GOLD[3], WHITE[1], WHITE[2], WHITE[3])

  local settings = AuctionPriceSyncDB and AuctionPriceSyncDB.settings or {}
  local info = {}
  if settings.showQuantity ~= false then info[#info + 1] = p[2] .. " listed" end
  if settings.showAge ~= false then info[#info + 1] = "seen " .. ns.FormatAge(p[3]) .. " ago" end
  if #info > 0 then
    tooltip:AddLine(table.concat(info, ", "), GREY[1], GREY[2], GREY[3])
  end
end

local function ItemIDFromLink(link)
  return link and tonumber(link:match("item:(%d+)"))
end

if TooltipDataProcessor and Enum and Enum.TooltipDataType then
  -- Newer clients: one hook covers every tooltip that shows an item.
  TooltipDataProcessor.AddTooltipPostCall(Enum.TooltipDataType.Item, function(tooltip, data)
    local itemID = data and data.id
    if not itemID and tooltip.GetItem then
      itemID = ItemIDFromLink(select(2, tooltip:GetItem()))
    end
    AddPriceLines(tooltip, itemID)
  end)
else
  -- Older clients.
  local function OnTooltipSetItem(tooltip)
    AddPriceLines(tooltip, ItemIDFromLink(select(2, tooltip:GetItem())))
  end
  for _, tt in ipairs({ GameTooltip, ItemRefTooltip, ShoppingTooltip1, ShoppingTooltip2 }) do
    if tt then tt:HookScript("OnTooltipSetItem", OnTooltipSetItem) end
  end
end
