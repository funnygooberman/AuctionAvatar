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

  tooltip:AddDoubleLine("AH lowest buyout:", GetMoneyString(p[1], true),
    GOLD[1], GOLD[2], GOLD[3], WHITE[1], WHITE[2], WHITE[3])
  if p[4] then
    tooltip:AddDoubleLine("AH median:", GetMoneyString(p[4], true),
      GOLD[1], GOLD[2], GOLD[3], WHITE[1], WHITE[2], WHITE[3])
  end
  if p[5] then
    tooltip:AddDoubleLine("AH highest:", GetMoneyString(p[5], true),
      GOLD[1], GOLD[2], GOLD[3], WHITE[1], WHITE[2], WHITE[3])
  end

  local settings = AuctionAvatarDB and AuctionAvatarDB.settings or {}
  local info = {}
  if settings.showQuantity ~= false then info[#info + 1] = p[2] .. " listed" end
  if settings.showAge ~= false then info[#info + 1] = "updated " .. ns.FormatAge(p[3]) .. " ago" end
  if #info > 0 then
    tooltip:AddLine(table.concat(info, ", "), GREY[1], GREY[2], GREY[3])
  end
end

local function ItemIDFromLink(link)
  return link and tonumber(link:match("item:(%d+)"))
end

-- One hook covers every tooltip that shows an item (bags, AH, chat links, ...).
TooltipDataProcessor.AddTooltipPostCall(Enum.TooltipDataType.Item, function(tooltip, data)
  if tooltip:IsForbidden() then return end
  local itemID = data and data.id
  if not itemID and tooltip.GetItem then
    itemID = ItemIDFromLink(select(2, tooltip:GetItem()))
  end
  AddPriceLines(tooltip, itemID)
end)
