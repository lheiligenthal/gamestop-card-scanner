"""
GameStop resale arbitrage finder.

Scrapes GameStop search results for item prices + ship availability,
then looks up what the same items actually sell for on eBay (sold
listings) and what PriceCharting says they're worth, and computes
whether you could buy from GameStop and resell at a profit.

Usage:
    py gamestop_arbitrage.py "mario kart 8 deluxe" "pokemon violet"
    py gamestop_arbitrage.py --max-items 5 --tax 0.07 "zelda tears of the kingdom"
    py gamestop_arbitrage.py --csv results.csv "metroid dread"

Notes:
- This is for personal use. Be polite: the script rate-limits itself.
- Selectors can break when sites redesign. Each scraper fails soft and
  reports what it couldn't get rather than crashing the whole run.
"""

import argparse
import csv
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from urllib.parse import quote_plus

from bs4 import BeautifulSoup
from curl_cffi import requests as creq

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

IMPERSONATE = "chrome"          # curl_cffi TLS fingerprint to use
REQUEST_DELAY = 2.0             # seconds between requests to the same site
EBAY_FEE_RATE = 0.1325          # eBay final value fee (most categories)
EBAY_PER_ORDER_FEE = 0.30       # eBay per-order fee
DEFAULT_SHIPPING_COST = 5.00    # your cost to ship a sold item
DEFAULT_TAX_RATE = 0.0          # sales tax you pay GameStop (e.g. 0.07)

PRICE_RE = re.compile(r"\$?([\d,]+\.\d{2}|[\d,]+)")


def parse_price(text: str) -> float | None:
    """Pull the first dollar amount out of a string like '$59.99'."""
    if not text:
        return None
    m = PRICE_RE.search(text.replace(",", ""))
    return float(m.group(1)) if m else None


class Session:
    """Shared HTTP session with browser impersonation and rate limiting."""

    def __init__(self):
        self._session = creq.Session(impersonate=IMPERSONATE)
        self._last_request: dict[str, float] = {}

    def get(self, url: str, **kwargs) -> creq.Response | None:
        host = url.split("/")[2]
        elapsed = time.time() - self._last_request.get(host, 0)
        if elapsed < REQUEST_DELAY:
            time.sleep(REQUEST_DELAY - elapsed)
        self._last_request[host] = time.time()
        try:
            resp = self._session.get(url, timeout=30, **kwargs)
            if resp.status_code != 200:
                print(f"    [warn] {host} returned HTTP {resp.status_code}", file=sys.stderr)
                return None
            return resp
        except Exception as exc:
            print(f"    [warn] request to {host} failed: {exc}", file=sys.stderr)
            return None


# ---------------------------------------------------------------------------
# GameStop
#
# GameStop's product search is powered by Constructor.io: the public client
# key is embedded in their search page, and the API returns clean JSON.
# Constructor prices can be stale, so the product page (whose JSON-LD has
# per-condition price, stock status, and shipping rate) is the source of
# truth once we fetch it.
# ---------------------------------------------------------------------------

@dataclass
class GameStopItem:
    name: str
    price: float
    url: str
    condition: str = ""        # New / Pre-Owned if detectable
    ships: str = "unknown"     # yes / no / unknown
    pid: str = ""
    gs_shipping_rate: float | None = None  # what GameStop charges to ship to you


GS_CNSTRC_KEY_FALLBACK = "key_FIW9YAimY77z5QEf"
GS_CNSTRC_URL = "https://ac.cnstrc.com/search/{query}?key={key}&num_results_per_page={count}"

_cnstrc_key: str | None = None


def _get_cnstrc_key(session: Session) -> str:
    """Scrape the current Constructor.io API key from GameStop's search page."""
    global _cnstrc_key
    if _cnstrc_key:
        return _cnstrc_key
    resp = session.get("https://www.gamestop.com/search/?q=game")
    if resp:
        m = re.search(r"key_[A-Za-z0-9]+", resp.text)
        if m:
            _cnstrc_key = m.group(0)
            return _cnstrc_key
    _cnstrc_key = GS_CNSTRC_KEY_FALLBACK
    return _cnstrc_key


def search_gamestop(session: Session, query: str, max_items: int) -> list[GameStopItem]:
    """Search GameStop via its Constructor.io API; one item per product variant."""
    key = _get_cnstrc_key(session)
    url = GS_CNSTRC_URL.format(query=quote_plus(query), key=key, count=max_items)
    resp = session.get(url)
    if not resp:
        return []
    try:
        results = resp.json()["response"]["results"]
    except (json.JSONDecodeError, KeyError):
        print("    [warn] unexpected Constructor.io response shape", file=sys.stderr)
        return []

    items: list[GameStopItem] = []
    for result in results:
        name = result.get("value", "")
        variants = result.get("variations") or [result]
        for var in variants:
            data = var.get("data", {})
            href = data.get("url", "")
            price = data.get("price")
            if not href or price is None:
                continue
            if href.startswith("/"):
                href = "https://www.gamestop.com" + href
            if any(i.url == href for i in items):
                continue
            items.append(GameStopItem(
                name=var.get("value") or name, price=float(price), url=href,
                pid=str(data.get("productId") or data.get("variation_id") or "")))
            if len(items) >= max_items:
                return items
    return items


def check_gamestop_product_page(session: Session, item: GameStopItem) -> None:
    """Fetch the product page: authoritative price, condition, ship status.

    The page's JSON-LD has one Offer per condition with availability
    (InStock = orderable online, i.e. it ships) and the shipping rate.
    """
    resp = session.get(item.url, headers={"Referer": "https://www.gamestop.com/"})
    if not resp:
        return
    offer = _find_jsonld_offer(resp.text, item.pid)
    if offer is None:
        # Fall back to text sniffing
        lower = resp.text.lower()
        if "not available to ship" in lower:
            item.ships = "no"
        elif "ship to home" in lower or "free shipping" in lower:
            item.ships = "yes"
        return

    avail = offer.get("availability", "")
    if "InStock" in avail or "LimitedAvailability" in avail or "OnlineOnly" in avail:
        item.ships = "yes"
    elif "OutOfStock" in avail or "SoldOut" in avail or "Discontinued" in avail:
        item.ships = "no"
    if offer.get("price"):
        item.price = float(offer["price"])
    if offer.get("name"):
        item.condition = offer["name"]          # e.g. "Pre-Owned", "New"
    elif offer.get("itemCondition"):
        item.condition = "Pre-Owned" if "Used" in offer["itemCondition"] else "New"
    rate = (offer.get("shippingDetails") or {}).get("shippingRate", {}).get("value")
    if rate is not None:
        item.gs_shipping_rate = float(rate)


def _find_jsonld_offer(page_html: str, sku: str) -> dict | None:
    """Locate the JSON-LD Offer matching the sku (or the first offer)."""
    for m in re.finditer(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", page_html, re.DOTALL):
        try:
            data = json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            continue
        for node in data if isinstance(data, list) else [data]:
            if not isinstance(node, dict):
                continue
            types = node.get("@type") or []
            types = types if isinstance(types, list) else [types]
            if "Product" not in types:
                continue
            offers = node.get("offers") or []
            offers = offers if isinstance(offers, list) else [offers]
            for offer in offers:
                if str(offer.get("sku", "")) == sku:
                    return offer
            if offers:
                return offers[0]
    return None


# ---------------------------------------------------------------------------
# eBay sold listings
# ---------------------------------------------------------------------------

EBAY_SOLD_URL = (
    "https://www.ebay.com/sch/i.html?_nkw={query}"
    "&LH_Sold=1&LH_Complete=1&_sop=13&_ipg=60"
)
BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

_ebay_warmed = False

# Listings that match a game search but aren't the game itself
EBAY_JUNK_WORDS = (
    "console", "joy-con", "joy con", "joycon", "controller", "oled model",
    "bundle", "double pack", "lot of", "case only", "box only", "no game",
    "empty case", "manual only", "skin", "decal", "plush", "amiibo", "guide",
    "tcg", "booster", "psa ", "graded", "dock",
    # virtual goods / in-game item services, not physical games
    "shiny", "6iv", "battle ready", "tera raid", "masuda", "online delivery",
    "pokemon home", "custom",
)


def ebay_sold_prices(session: Session, query: str, condition: str = "",
                     limit: int = 20) -> list[float]:
    """Return recent sold prices on eBay matching the item (newest first).

    Listings are kept only if their title shares most words with the item
    name, and (for games) doesn't look like an accessory/console/bundle.
    """
    # eBay 403s cold requests; visiting the homepage once sets the cookies
    # that let search pages through.
    global _ebay_warmed
    if not _ebay_warmed:
        session.get("https://www.ebay.com/", headers=BROWSER_HEADERS)
        _ebay_warmed = True
    url = EBAY_SOLD_URL.format(query=quote_plus(query))
    cond = condition.lower()
    if "pre-owned" in cond or "refurbished" in cond or "used" in cond:
        url += "&LH_ItemCondition=3000"   # used
    elif "new" in cond:
        url += "&LH_ItemCondition=1000"   # brand new
    resp = session.get(url,
                       headers={**BROWSER_HEADERS, "Referer": "https://www.ebay.com/"})
    if not resp:
        return []

    core_name = query.split(" - ")[0]
    tokens = [t.lower() for t in re.split(r"\W+", core_name) if len(t) > 1]
    item_is_console = "console" in query.lower()
    # A junk word that's part of the item's own name isn't junk for it
    junk_words = [w for w in EBAY_JUNK_WORDS if w not in query.lower()]

    soup = BeautifulSoup(resp.text, "html.parser")
    prices: list[float] = []
    for li in soup.select("li.s-item, .s-card"):
        title_el = li.select_one(".s-item__title, .s-card__title")
        price_el = li.select_one(".s-item__price, .s-card__price")
        if not title_el or not price_el:
            continue
        title = title_el.get_text(strip=True).lower()
        if "shop on ebay" in title:           # placeholder first result
            continue
        # Most of the item's name words must appear in the listing title
        if tokens and sum(t in title for t in tokens) / len(tokens) < 0.6:
            continue
        if item_is_console:
            if "console" not in title and "system" not in title:
                continue
        elif any(w in title for w in junk_words):
            continue
        price_text = price_el.get_text(strip=True)
        if " to " in price_text.lower():      # price ranges aren't single sales
            continue
        price = parse_price(price_text)
        if price:
            prices.append(price)
        if len(prices) >= limit:
            break
    return prices


# ---------------------------------------------------------------------------
# PriceCharting
# ---------------------------------------------------------------------------

PC_SEARCH_URL = "https://www.pricecharting.com/search-products?type=prices&q={query}"


def pricecharting_lookup(session: Session, query: str) -> dict[str, float]:
    """Return {'loose': x, 'cib': y, 'new': z} market values, best match."""
    resp = session.get(PC_SEARCH_URL.format(query=quote_plus(query)))
    if not resp:
        return {}
    soup = BeautifulSoup(resp.text, "html.parser")

    # Case 1: redirected straight to a product page
    used = soup.select_one("#used_price .price, #used_price span")
    if used:
        out = {}
        for key, sel in (("loose", "#used_price"), ("cib", "#complete_price"), ("new", "#new_price")):
            el = soup.select_one(f"{sel} .price, {sel} span")
            price = parse_price(el.get_text()) if el else None
            if price:
                out[key] = price
        return out

    # Case 2: search results table — pick the row that best matches the query
    rows = soup.select("#games_table tbody tr, table.hoverable-rows tbody tr")
    tokens = {t for t in re.split(r"\W+", query.lower()) if t}
    best_row, best_score = None, -1
    for row in rows:
        cells = row.select("td")
        if len(cells) < 4:
            continue
        title = cells[1].get_text(" ", strip=True).lower()
        score = sum(1 for t in tokens if t in title)
        if score > best_score:
            best_row, best_score = row, score
    if best_row:
        # Price columns are the cells with a dollar sign: loose, CIB, new
        prices = [parse_price(c.get_text()) for c in best_row.select("td")
                  if "$" in c.get_text()]
        return {k: v for k, v in zip(("loose", "cib", "new"), prices) if v is not None}
    return {}


# ---------------------------------------------------------------------------
# Profit analysis
# ---------------------------------------------------------------------------

@dataclass
class Opportunity:
    item: GameStopItem
    ebay_median: float | None = None
    ebay_count: int = 0
    pc_values: dict[str, float] = field(default_factory=dict)
    cost: float = 0.0
    ebay_payout: float | None = None
    profit: float | None = None
    margin_pct: float | None = None


def analyze(item: GameStopItem, ebay_prices: list[float],
            pc_values: dict[str, float], tax_rate: float,
            shipping_cost: float) -> Opportunity:
    opp = Opportunity(item=item, pc_values=pc_values)
    opp.cost = round(item.price * (1 + tax_rate), 2)
    # Sold searches still catch mispriced noise. Keep only prices near the
    # PriceCharting market value for this condition; without one, fall back
    # to a band around GameStop's own price.
    cond = (item.condition or "").lower()
    if "new" in cond and "pre" not in cond:
        anchor = pc_values.get("new") or pc_values.get("cib")
    else:
        anchor = pc_values.get("cib") or pc_values.get("loose")
    if anchor:
        # Tight upper bound: collector's editions of the same title sell far
        # above the standard edition and would inflate the median.
        ebay_prices = [p for p in ebay_prices if 0.4 * anchor <= p <= 1.8 * anchor]
    else:
        filtered = [p for p in ebay_prices if 0.25 * item.price <= p <= 4 * item.price]
        if len(filtered) >= 3:
            ebay_prices = filtered
    if ebay_prices:
        opp.ebay_median = round(statistics.median(ebay_prices), 2)
        opp.ebay_count = len(ebay_prices)
        gross = opp.ebay_median
        opp.ebay_payout = round(
            gross * (1 - EBAY_FEE_RATE) - EBAY_PER_ORDER_FEE - shipping_cost, 2)
        opp.profit = round(opp.ebay_payout - opp.cost, 2)
        opp.margin_pct = round(100 * opp.profit / opp.cost, 1) if opp.cost else None
    return opp


def shorten(name: str, width: int) -> str:
    return name if len(name) <= width else name[: width - 1] + "…"


def print_report(opps: list[Opportunity]) -> None:
    opps = sorted(opps, key=lambda o: (o.profit is None, -(o.profit or 0)))
    print()
    print(f"{'ITEM':<48} {'GS COST':>8} {'SHIPS':>7} {'EBAY MED':>9} "
          f"{'PAYOUT':>8} {'PROFIT':>8} {'MARGIN':>7}  PRICECHARTING")
    print("-" * 130)
    for o in opps:
        pc = ", ".join(f"{k}:${v:.2f}" for k, v in o.pc_values.items()) or "-"
        med = f"${o.ebay_median:.2f}" if o.ebay_median else "-"
        pay = f"${o.ebay_payout:.2f}" if o.ebay_payout is not None else "-"
        prof = f"${o.profit:+.2f}" if o.profit is not None else "-"
        marg = f"{o.margin_pct:+.1f}%" if o.margin_pct is not None else "-"
        flag = " <<< OPPORTUNITY" if (o.profit or 0) > 0 else ""
        label = f"{o.item.name} [{o.item.condition}]" if o.item.condition else o.item.name
        print(f"{shorten(label, 48):<48} ${o.cost:>7.2f} {o.item.ships:>7} "
              f"{med:>9} {pay:>8} {prof:>8} {marg:>7}  {pc}{flag}")
    print("-" * 130)
    winners = [o for o in opps if (o.profit or 0) > 0 and o.item.ships != "no"
               and "digital" not in (o.item.condition or "").lower()]
    if winners:
        print(f"\n{len(winners)} potential opportunity(ies) found "
              f"(positive profit after eBay fees + shipping):")
        for o in winners:
            print(f"  - {o.item.name}: buy ${o.cost:.2f} -> sell ~${o.ebay_median:.2f} "
                  f"on eBay -> ~${o.profit:.2f} profit ({o.margin_pct:+.1f}%)")
            print(f"    {o.item.url}")
    else:
        print("\nNo profitable flips found in this batch. (eBay median sold "
              "prices, after fees, don't beat GameStop's price.)")


def write_csv(opps: list[Opportunity], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "condition", "gamestop_price", "cost_with_tax",
                    "ships", "ebay_median_sold", "ebay_samples", "ebay_payout",
                    "profit", "margin_pct", "pc_loose", "pc_cib", "pc_new", "url"])
        for o in opps:
            w.writerow([o.item.name, o.item.condition, o.item.price, o.cost,
                        o.item.ships, o.ebay_median, o.ebay_count, o.ebay_payout,
                        o.profit, o.margin_pct,
                        o.pc_values.get("loose"), o.pc_values.get("cib"),
                        o.pc_values.get("new"), o.item.url])
    print(f"\nSaved CSV: {path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    # Windows consoles default to cp1252, which chokes on game-title glyphs
    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description="GameStop resale arbitrage finder")
    ap.add_argument("queries", nargs="+", help="search terms, e.g. 'mario kart 8'")
    ap.add_argument("--max-items", type=int, default=5,
                    help="GameStop results to analyze per query (default 5)")
    ap.add_argument("--tax", type=float, default=DEFAULT_TAX_RATE,
                    help="your sales tax rate, e.g. 0.07 (default 0)")
    ap.add_argument("--shipping", type=float, default=DEFAULT_SHIPPING_COST,
                    help=f"your cost to ship a sold item (default {DEFAULT_SHIPPING_COST})")
    ap.add_argument("--csv", default="opportunities.csv",
                    help="output CSV path (default opportunities.csv)")
    ap.add_argument("--no-ship-check", action="store_true",
                    help="skip per-product shipping check (faster, fewer requests)")
    args = ap.parse_args()

    session = Session()
    all_opps: list[Opportunity] = []

    for query in args.queries:
        print(f"\n=== Searching GameStop for: {query!r} ===")
        items = search_gamestop(session, query, args.max_items)
        print(f"  Found {len(items)} item(s)")
        for item in items:
            if not args.no_ship_check:
                check_gamestop_product_page(session, item)
            cond = f" [{item.condition}]" if item.condition else ""
            print(f"  - {shorten(item.name, 60)}{cond} | ${item.price:.2f} | ships: {item.ships}")
            print("    checking eBay sold + PriceCharting...")
            ebay = ebay_sold_prices(session, item.name, condition=item.condition)
            pc = pricecharting_lookup(session, item.name)
            all_opps.append(analyze(item, ebay, pc, args.tax, args.shipping))

    if not all_opps:
        print("\nNothing to analyze — GameStop returned no items. "
              "(Their bot protection may be blocking; try again later.)")
        sys.exit(1)

    print_report(all_opps)
    if args.csv:
        write_csv(all_opps, args.csv)


if __name__ == "__main__":
    main()
