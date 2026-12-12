"""Checks what Blizzard's API offers for WoW: Forever's Auction Houses, before the server relies on it.

On the droplet, with BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET in .env:
    docker compose exec api python -m app.blizzard_probe

It lists the rulesets and auction houses, downloads each house once, and compares its items and
prices with the newest player scans in the database, to show which house is which ruleset key.
It changes nothing and prints no keys.
"""

import base64
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

REGION = (os.environ.get("BLIZZARD_REGION", "").strip() or "us").lower()
CLIENT_ID = os.environ.get("BLIZZARD_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("BLIZZARD_CLIENT_SECRET", "").strip()
DB_PATH = os.environ.get("DB_PATH", "prices.db")
DYNAMIC = f"dynamic-forever-{REGION}"
STATIC = f"static-forever-{REGION}"


def request(url: str, token: str = "", data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "AuctionAvatar-probe/1.0", **(headers or {})})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            body = res.read()
            return res.status, dict(res.headers), body, time.time() - started
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read() or b"", time.time() - started


def api(token: str, path: str, namespace: str):
    sep = "&" if "?" in path else "?"
    status, headers, body, secs = request(
        f"https://{REGION}.api.blizzard.com{path}{sep}namespace={namespace}&locale=en_US", token)
    try:
        data = json.loads(body) if body else None
    except ValueError:
        data = None
    return status, headers, data, len(body), secs


def summarize(entries: list, unit_key: str) -> dict:
    """item id -> (lowest unit price, quantity) from auction entries"""
    out: dict[int, list] = {}
    for a in entries:
        item = a.get("item") or {}
        item_id, qty = item.get("id"), a.get("quantity") or 0
        price = a.get(unit_key)
        if unit_key == "buyout" and price and qty:
            price = price // qty  # buyout is for the whole stack
        if not item_id or not price or not qty:
            continue
        cur = out.setdefault(item_id, [price, 0])
        cur[0] = min(cur[0], price)
        cur[1] += qty
    return out


def main() -> int:
    if not (CLIENT_ID and CLIENT_SECRET):
        print("Set BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET in .env, then run docker compose up -d first.")
        return 1
    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    status, _, body, _ = request("https://oauth.battle.net/token", data=b"grant_type=client_credentials",
                                 headers={"Authorization": f"Basic {basic}",
                                          "Content-Type": "application/x-www-form-urlencoded"})
    if status != 200:
        print(f"Couldn't get a token: HTTP {status}. Check the client ID and secret.")
        return 1
    token = json.loads(body)["access_token"]
    print(f"Token OK. Region {REGION}, namespace {DYNAMIC}\n")

    status, _, data, _, _ = api(token, "/data/wow/ruleset/index", DYNAMIC)
    print(f"Rulesets (HTTP {status}):")
    rulesets = (data or {}).get("rulesets") or (data or {}).get("results") or []
    for r in rulesets:
        print("  ", json.dumps(r)[:160])
    if not rulesets:
        print("   ", json.dumps(data)[:400])
    ruleset_ids = [r.get("id") for r in rulesets if isinstance(r, dict) and r.get("id")] or [2]

    status, _, data, _, _ = api(token, f"/data/wow/ruleset/{ruleset_ids[0]}/auctions/", DYNAMIC)
    houses = (data or {}).get("auctions") or []
    print(f"\nAuction houses listed under ruleset {ruleset_ids[0]} (HTTP {status}):")
    for h in houses:
        print(f"   {h.get('id')}: {h.get('name')}")
    if not houses:
        print("   ", json.dumps(data)[:400])
        return 1

    # Newest player scans in the database, to tell the houses apart
    known: dict[str, dict[int, tuple]] = {}
    if os.path.isfile(DB_PATH):
        conn = sqlite3.connect(DB_PATH)
        for realm_key, item_id, mn, qty in conn.execute(
                "SELECT realm_key, item_id, min_buyout, quantity FROM prices WHERE seen_at >= ?",
                (int(time.time()) - 3 * 86400,)):
            known.setdefault(realm_key, {})[item_id] = (mn, qty)
        conn.close()
    print(f"\nPlayer scans from the last 3 days in the database: "
          + (", ".join(f"{k} ({len(v)} items)" for k, v in sorted(known.items())) or "none"))

    print(f"\nEach house (from ruleset {ruleset_ids[0]}):")
    for h in houses:
        hid = h.get("id")
        status, headers, data, size, secs = api(token, f"/data/wow/ruleset/{ruleset_ids[0]}/auctions/{hid}", DYNAMIC)
        auctions = (data or {}).get("auctions") or []
        c_status, _, c_data, c_size, c_secs = api(
            token, f"/data/wow/ruleset/{ruleset_ids[0]}/auctions/{hid}/commodities", DYNAMIC)
        commodities = (c_data or {}).get("auctions") or []
        items = summarize(auctions, "buyout")
        for item_id, (price, qty) in summarize(commodities, "unit_price").items():
            cur = items.setdefault(item_id, [price, 0])
            cur[0] = min(cur[0], price)
            cur[1] += qty
        modified = headers.get("Last-Modified") or headers.get("last-modified") or "?"
        print(f"\n   {hid} {h.get('name')}: HTTP {status}/{c_status}, {len(auctions)} auctions + "
              f"{len(commodities)} commodities, {len(items)} items, {(size + c_size) / 1e6:.1f} MB "
              f"in {secs + c_secs:.0f}s, Last-Modified {modified}")
        if auctions[:1]:
            print("     first auction:", json.dumps(auctions[0])[:200])
        if commodities[:1]:
            print("     first commodity:", json.dumps(commodities[0])[:200])
        # How well it matches each ruleset key's player scan: shared items, and how often the
        # lowest price is within 10%.
        matches = []
        for realm_key, scan in known.items():
            shared = set(scan) & set(items)
            if not shared:
                continue
            close = sum(1 for i in shared if abs(scan[i][0] - items[i][0]) <= 0.1 * max(scan[i][0], 1))
            matches.append((len(shared) / max(len(set(scan) | set(items)), 1), close / len(shared), realm_key))
        for overlap, close, realm_key in sorted(matches, reverse=True)[:3]:
            print(f"     vs {realm_key}: {overlap:.0%} of items shared, {close:.0%} of shared lowest prices within 10%")

    status, _, data, _, _ = api(token, "/data/wow/item/2589", STATIC)
    print(f"\nItem lookup 2589 in {STATIC}: HTTP {status} {json.dumps(data)[:200] if data else ''}")
    status, _, data, _, _ = api(token, "/data/wow/media/item/2589", STATIC)
    print(f"Item media 2589: HTTP {status} {json.dumps(data)[:240] if data else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
