// Shared by the price search and the market page: money, item icons, trend lines and the item
// panel (price history charts). Everything is built with DOM calls and textContent: item names
// come from players' scans.
"use strict";
(function () {
  const AA = (window.AA = {});
  const SVG_NS = "http://www.w3.org/2000/svg";

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function svg(tag, attrs) {
    const e = document.createElementNS(SVG_NS, tag);
    for (const k in attrs || {}) e.setAttribute(k, attrs[k]);
    return e;
  }
  AA.el = el;

  AA.ago = function (epoch) {
    const s = Math.max(0, Date.now() / 1000 - epoch);
    if (s < 3600) return Math.max(1, Math.floor(s / 60)) + " min ago";
    if (s < 86400) return Math.floor(s / 3600) + " h ago";
    const d = Math.floor(s / 86400);
    return d + (d === 1 ? " day ago" : " days ago");
  };
  AA.freshness = function (epoch) {
    const h = (Date.now() / 1000 - epoch) / 3600;
    return h < 3 ? "var(--ok)" : h < 24 ? "var(--warn)" : "var(--old)";
  };
  AA.splitKey = function (key) {
    const i = key.lastIndexOf("-");
    return i > 0 ? [key.slice(0, i), key.slice(i + 1)] : [key, ""];
  };
  AA.rulesetLabel = function (key) {
    const [name, faction] = AA.splitKey(key);
    return `${name} · ${faction}`;
  };
  AA.qualityClass = q => "q" + Math.min(7, Math.max(0, q ?? 1));
  AA.dayLabel = function (day, long) {
    return new Date(day * 86400000).toLocaleDateString([], long
      ? { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" }
      : { month: "short", day: "numeric", timeZone: "UTC" });
  };

  function coins(copper) {
    const g = Math.floor(copper / 10000), s = Math.floor(copper / 100) % 100, c = copper % 100;
    const parts = [];
    if (g) parts.push([g.toLocaleString(), "g"]);
    if (s || (g && c)) parts.push([s, "s"]);
    if (c || !parts.length) parts.push([c, "c"]);
    // Above 100 gold the copper is noise: drop it.
    if (g >= 100 && parts.length === 3) parts.pop();
    return parts;
  }
  /** Coins as colored spans, e.g. 1g 12s 40c */
  AA.money = function (copper) {
    const wrap = el("span", "money");
    if (copper == null) { wrap.appendChild(el("span", "none", "–")); return wrap; }
    for (const [n, unit] of coins(Math.round(copper))) {
      const span = el("span", "coin " + unit, String(n));
      span.appendChild(el("i", null, unit));
      wrap.appendChild(span);
    }
    return wrap;
  };
  AA.moneyText = copper => copper == null ? "–" : coins(Math.round(copper)).map(([n, u]) => n + u).join(" ");
  /** Short form for chart axes: 12g, 1.5g, 45s, 30c */
  AA.moneyShort = function (copper) {
    if (copper >= 10000) return +(copper / 10000).toFixed(copper % 10000 ? 1 : 0) + "g";
    if (copper >= 100) return +(copper / 100).toFixed(copper % 100 ? 1 : 0) + "s";
    return Math.round(copper) + "c";
  };
  AA.count = n => n >= 10000 ? (n / 1000).toFixed(n >= 100000 ? 0 : 1).replace(/\.0$/, "") + "K" : n.toLocaleString();
  AA.pct = function (change) {
    const v = Math.abs(change) * 100;
    const text = v < 10 ? v.toFixed(1).replace(/\.0$/, "") : Math.round(v).toLocaleString();
    return (change > 0 ? "+" : change < 0 ? "−" : "") + text + "%";
  };
  /** A signed change with an up or down arrow, so it never depends on color alone */
  AA.delta = function (change, text) {
    const cls = change > 0.0005 ? "up" : change < -0.0005 ? "down" : "flat";
    return el("span", "delta " + cls, text ?? AA.pct(change));
  };

  AA.icon = function (item, large) {
    const img = el("img", "item-icon " + AA.qualityClass(item.quality) + (large ? " lg" : ""));
    img.alt = "";
    img.loading = "lazy";
    img.decoding = "async";
    img.width = img.height = large ? 52 : 28;
    img.src = item.icon ? `/icons/${encodeURIComponent(item.icon)}.jpg` : "/assets/icon-unknown.svg";
    img.addEventListener("error", () => { img.src = "/assets/icon-unknown.svg"; }, { once: true });
    return img;
  };

  /** A small trend line of daily prices. Returns null with fewer than two days. */
  AA.spark = function (values, width, height) {
    width = width || 64; height = height || 22;
    const pts = values.map((v, i) => [i, v]).filter(p => p[1] != null);
    if (pts.length < 2) return null;
    const lo = Math.min(...pts.map(p => p[1])), hi = Math.max(...pts.map(p => p[1]));
    const x = i => 2 + (i / (values.length - 1)) * (width - 4);
    const y = v => hi === lo ? height / 2 : 3 + (1 - (v - lo) / (hi - lo)) * (height - 6);
    let d = "", prev = null;
    for (const [i, v] of pts) {
      d += (prev != null && i === prev + 1 ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1);
      prev = i;
    }
    const s = svg("svg", { class: "spark", width, height, viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true" });
    s.appendChild(svg("path", { d }));
    const last = pts[pts.length - 1];
    s.appendChild(svg("circle", { cx: x(last[0]), cy: y(last[1]), r: 2.5 }));
    return s;
  };

  // ------------------------------------------------------------------ item panel

  function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    const f = raw / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p;
  }
  function ticks(max, count, integer) {
    let step = niceStep(Math.max(max, integer ? 1 : 1e-9) / count);
    if (integer) step = Math.max(1, Math.round(step));
    const top = Math.max(step, Math.ceil(max / step) * step);
    const out = [];
    for (let v = 0; v <= top + step / 2; v += step) out.push(v);
    return out;
  }
  /** A column with a 4px rounded top and a square foot on the baseline */
  function barPath(x, y, w, h) {
    const r = Math.min(4, w / 2, h);
    return `M${x} ${y + h}V${y + r}Q${x} ${y} ${x + r} ${y}H${x + w - r}Q${x + w} ${y} ${x + w} ${y + r}V${y + h}Z`;
  }

  /** Draws at the real width (in CSS pixels), so text stays the same size on phones. */
  function drawCharts(history, width) {
    const W = Math.max(280, Math.round(width || 660)), L = 54, R = 12, plotW = W - L - R;
    const first = history[0].day, last = history[history.length - 1].day;
    const n = last - first + 1;
    const byDay = new Map(history.map(h => [h.day, h]));
    const slot = plotW / n;
    const cx = i => L + (i + 0.5) * slot;

    // Price per item: median and lowest, one money axis
    const PH = 176, PT = 8, PB = 166;
    const priceMax = Math.max(...history.map(h => Math.max(h.min, h.median ?? h.min)));
    const pt = ticks(priceMax * 1.05, 4);
    const py = v => PB - (v / pt[pt.length - 1]) * (PB - PT);
    const price = svg("svg", { viewBox: `0 0 ${W} ${PH}`, role: "img",
      "aria-label": "Median and lowest price per item by day. The table below has every value." });
    for (const t of pt) {
      price.appendChild(svg("line", { class: t ? "gridline" : "baseline", x1: L, x2: W - R, y1: py(t), y2: py(t) }));
      const label = svg("text", { x: L - 8, y: py(t) + 4, "text-anchor": "end" });
      label.textContent = AA.moneyShort(t);
      price.appendChild(label);
    }
    const series = [["median", "var(--series-1)"], ["min", "var(--series-2)"]];
    for (const [key, color] of series) {
      let d = "";
      const lone = [];
      for (let i = 0; i < n; i++) {
        const h = byDay.get(first + i);
        const v = h && (key === "median" ? h.median ?? h.min : h.min);
        if (v == null) continue;
        const hasPrev = byDay.has(first + i - 1), hasNext = byDay.has(first + i + 1);
        d += (hasPrev ? "L" : "M") + cx(i).toFixed(1) + " " + py(v).toFixed(1);
        if (!hasPrev && !hasNext) lone.push([i, v]);
      }
      price.appendChild(svg("path", { class: "line", d, stroke: color }));
      for (const [i, v] of lone) price.appendChild(svg("circle", { class: "dot", cx: cx(i), cy: py(v), r: 4, fill: color }));
      const h = history[history.length - 1];
      const v = key === "median" ? h.median ?? h.min : h.min;
      price.appendChild(svg("circle", { class: "dot", cx: cx(n - 1), cy: py(v), r: 4, fill: color }));
    }

    // Listed: one column per day
    const QH = 100, QT = 6, QB = 74;
    const qt = ticks(Math.max(...history.map(h => h.qty)) * 1.05, 2, true);
    const qy = v => QB - (v / qt[qt.length - 1]) * (QB - QT);
    const qty = svg("svg", { viewBox: `0 0 ${W} ${QH}`, role: "img",
      "aria-label": "Items listed by day. The table below has every value." });
    for (const t of qt) {
      qty.appendChild(svg("line", { class: t ? "gridline" : "baseline", x1: L, x2: W - R, y1: qy(t), y2: qy(t) }));
      const label = svg("text", { x: L - 8, y: qy(t) + 4, "text-anchor": "end" });
      label.textContent = AA.count(t);
      qty.appendChild(label);
    }
    const bw = Math.max(1, Math.min(24, slot - 2));
    const bars = [];
    for (let i = 0; i < n; i++) {
      const h = byDay.get(first + i);
      if (!h || !h.qty) { bars.push(null); continue; }
      const top = qy(h.qty);
      const bar = svg("path", { class: "bar", d: barPath(cx(i) - bw / 2, top, bw, QB - top) });
      qty.appendChild(bar);
      bars.push(bar);
    }
    const step = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(plotW / 90))));
    for (let i = n - 1; i >= 0; i -= step) {
      const label = svg("text", { x: cx(i), y: QH - 6, "text-anchor": "middle" });
      label.textContent = AA.dayLabel(first + i);
      qty.appendChild(label);
    }

    // Crosshair across both charts, with one tooltip for every value that day
    const wrap = el("div", "chart");
    wrap.tabIndex = 0;
    wrap.setAttribute("aria-label", "Price history. Use the arrow keys to read each day.");
    const crossP = svg("line", { class: "cross", y1: PT, y2: PB, visibility: "hidden" });
    const crossQ = svg("line", { class: "cross", y1: QT, y2: QB, visibility: "hidden" });
    price.appendChild(crossP);
    qty.appendChild(crossQ);
    const tip = el("div", "tip");
    tip.hidden = true;
    const legendTop = el("div", "ip-section");
    legendTop.append(el("span", null, "Price per item"), legend([["Median", "var(--series-1)"], ["Lowest", "var(--series-2)"]]));
    const legendBottom = el("div", "ip-section");
    legendBottom.appendChild(el("span", null, "Listed"));
    wrap.append(legendTop, price, legendBottom, qty, tip);

    let current = null;
    function show(i) {
      i = Math.max(0, Math.min(n - 1, i));
      current = i;
      for (const c of [crossP, crossQ]) { c.setAttribute("x1", cx(i)); c.setAttribute("x2", cx(i)); c.setAttribute("visibility", "visible"); }
      bars.forEach((b, j) => b && b.classList.toggle("on", j === i));
      const h = byDay.get(first + i);
      tip.textContent = "";
      tip.appendChild(el("div", "tip-day", AA.dayLabel(first + i, true)));
      if (!h) tip.appendChild(el("div", null, "No scan this day"));
      else {
        for (const [label, value, color] of [["Median", AA.moneyText(h.median ?? h.min), "var(--series-1)"],
                                              ["Lowest", AA.moneyText(h.min), "var(--series-2)"],
                                              ["Listed", h.qty.toLocaleString(), "var(--series-3)"]]) {
          const row = el("div", "tip-row");
          const key = el("i"); key.style.background = color;
          row.append(key, el("b", null, value), el("span", null, label));
          tip.appendChild(row);
        }
      }
      tip.hidden = false;
      const width = wrap.clientWidth;
      const px = (cx(i) / W) * width;
      tip.style.top = "28px";
      tip.style.left = (px + 14 + 170 > width ? Math.max(0, px - 14 - tip.offsetWidth) : px + 14) + "px";
    }
    function hide() {
      current = null;
      tip.hidden = true;
      crossP.setAttribute("visibility", "hidden"); crossQ.setAttribute("visibility", "hidden");
      bars.forEach(b => b && b.classList.remove("on"));
    }
    wrap.addEventListener("pointermove", e => {
      const rect = price.getBoundingClientRect();
      const fx = ((e.clientX - rect.left) / rect.width) * W;
      show(Math.floor((fx - L) / slot));
    });
    wrap.addEventListener("pointerleave", hide);
    wrap.addEventListener("blur", hide);
    wrap.addEventListener("focus", () => show(n - 1));
    wrap.addEventListener("keydown", e => {
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        show((current ?? n - 1) + (e.key === "ArrowLeft" ? -1 : 1));
      }
    });
    return wrap;
  }

  function legend(items) {
    const box = el("span", "legend");
    for (const [label, color] of items) {
      const s = el("span");
      const key = el("i"); key.style.background = color;
      s.append(key, label);
      box.appendChild(s);
    }
    return box;
  }

  function stat(label, value) {
    const box = el("div", "ip-stat");
    box.appendChild(el("span", null, label));
    const b = el("b");
    b.appendChild(value instanceof Node ? value : document.createTextNode(value));
    box.appendChild(b);
    return box;
  }

  function renderItem(body, data, ruleset) {
    body.textContent = "";
    const head = el("div", "ip-head");
    const titles = el("div");
    titles.appendChild(el("h2", "ip-name " + AA.qualityClass(data.quality), data.name || `Item #${data.id}`));
    const sub = [[data.category, data.subcategory].filter(Boolean).join(" › "),
                 data.item_level ? `Item level ${data.item_level}` : "", AA.rulesetLabel(ruleset)].filter(Boolean);
    titles.appendChild(el("div", "ip-sub", sub.join(" · ")));
    head.append(AA.icon(data, true), titles);
    body.appendChild(head);

    const c = data.current;
    const stats = el("div", "ip-stats");
    stats.append(
      stat("Lowest buyout", c ? AA.money(c.min) : "Not listed"),
      stat("Median", c ? AA.money(c.median ?? c.min) : "–"),
      stat("Listed", c ? c.qty.toLocaleString() : "0"),
      stat("Sells to a vendor for", data.vendor ? AA.money(data.vendor) : data.vendor === 0 ? "Can't be sold" : "Not known yet"),
    );
    body.appendChild(stats);
    if (c) body.appendChild(el("p", "ip-note", `Updated ${AA.ago(c.seen)}. Prices are per item.`));

    const h = data.history;
    if (h.length) {
      const slotEl = el("div");
      body.appendChild(slotEl);
      slotEl.replaceWith(drawCharts(h, slotEl.clientWidth));
      if (h.length < 3) body.appendChild(el("p", "ip-note", "Price history builds up one day at a time as players scan. Check back in a few days."));
      const details = el("details", "ip-table");
      details.appendChild(el("summary", null, "Show as a table"));
      const table = el("table");
      const hr = el("tr");
      for (const t of ["Day", "Lowest", "Median", "Listed"]) hr.appendChild(el("th", null, t));
      table.appendChild(hr);
      for (const row of [...h].reverse()) {
        const tr = el("tr");
        tr.append(el("td", null, AA.dayLabel(row.day, true)), el("td", null, AA.moneyText(row.min)),
                  el("td", null, AA.moneyText(row.median ?? row.min)), el("td", null, row.qty.toLocaleString()));
        table.appendChild(tr);
      }
      details.appendChild(table);
      body.appendChild(details);
    } else {
      body.appendChild(el("p", "ip-note", "No price history on this ruleset yet."));
    }

    const links = el("div", "ip-links");
    const search = el("a", null, "Find it in the price search");
    search.href = `/prices?ruleset=${encodeURIComponent(ruleset)}&q=${data.id}`;
    const wowhead = el("a", null, "More about it on Wowhead");
    wowhead.href = `https://www.wowhead.com/classic/item=${data.id}`;
    wowhead.target = "_blank"; wowhead.rel = "noopener";
    links.append(search, wowhead);
    body.appendChild(links);
  }

  let dialog, request = 0;
  /** Opens the item panel: the item's price, vendor price and daily history on one ruleset. */
  AA.openItem = async function (ruleset, id) {
    if (!dialog) {
      dialog = el("dialog", "item-panel");
      dialog.setAttribute("aria-label", "Item details");
      dialog.addEventListener("click", e => { if (e.target === dialog) dialog.close(); });
      document.body.appendChild(dialog);
    }
    const mine = ++request;
    dialog.textContent = "";
    const close = el("button", "ip-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Close");
    close.addEventListener("click", () => dialog.close());
    const body = el("div", "ip-body");
    body.appendChild(el("p", "ip-note", "Loading…"));
    dialog.append(close, body);
    if (!dialog.open) dialog.showModal();
    try {
      const res = await fetch(`/api/item?ruleset=${encodeURIComponent(ruleset)}&id=${encodeURIComponent(id)}`);
      if (!res.ok) throw new Error(res.status);
      const data = await res.json();
      if (mine === request) renderItem(body, data, ruleset);
    } catch (e) {
      if (mine === request) body.firstChild.textContent = "Couldn't load this item. Try again in a moment.";
    }
  };
})();
