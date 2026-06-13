"""
GameStop PSA 9 Pokemon card arbitrage scan.

Pulls PSA 9 graded Pokemon cards from GameStop's search API, verifies each
card's live price + ship availability on its product page, then averages
recent eBay sold prices for the same card (matched by card name, card
number, and 'PSA 9' in the listing title). Writes a CSV comparing the two.

Usage:
    py psa_cards.py --count 50 --csv psa9_cards.csv
"""

import argparse
import csv
import random
import re
import statistics
import sys
import time
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from gamestop_arbitrage import (
    BROWSER_HEADERS, EBAY_FEE_RATE, EBAY_PER_ORDER_FEE,
    GameStopItem, Session, parse_price, _get_cnstrc_key,
)

EBAY_SHIPPING_COST = 5.00   # cost to ship a graded slab (boxed, tracked)

GS_CNSTRC_URL = ("https://ac.cnstrc.com/search/{query}"
                 "?key={key}&num_results_per_page={count}&page={page}")

# "2021 Pokemon Sword & Shield Evolving Skies 194 Full Art/rayquaza V PSA 9"
#  -> year, set, card number, card name, grade
CARD_RE = re.compile(r"(?i)^(\d{4}) pokemon (.+?) (\S*\d+\S*) (.+?) psa (\d+)$")

# Premium variants of the same card sell for far more; only match them on
# eBay if GameStop's listing is that variant too.
VARIANT_WORDS = ("1st edition", "shadowless", "no rarity", "japanese",
                 "korean", "chinese", "german", "italian", "french", "spanish")


def fetch_psa9_cards(session: Session, count: int,
                     exclude_urls: set[str] = frozenset(),
                     exclude_names: set[str] = frozenset(),
                     grade: int = 9) -> list[GameStopItem]:
    """Search GameStop for PSA-graded Pokemon cards (skips other grades/sealed).

    Pages through results; skips any product URL in exclude_urls and any
    card name in exclude_names (so repeat runs return fresh, distinct cards
    rather than another slab of one already scanned).
    """
    key = _get_cnstrc_key(session)
    items: list[GameStopItem] = []
    seen_names: set[str] = set(exclude_names)
    for page in range(1, 21):
        url = GS_CNSTRC_URL.format(query=quote_plus(f"psa {grade} pokemon"),
                                   key=key, count=200, page=page)
        resp = session.get(url)
        if not resp:
            break
        results = resp.json().get("response", {}).get("results", [])
        if not results:
            break
        for res in results:
            name = res.get("value", "")
            data = res.get("data", {})
            price = data.get("price") or 0
            href = data.get("url", "")
            if not name.lower().endswith(f"psa {grade}") or price <= 0 or not href:
                continue
            if href.startswith("/"):
                href = "https://www.gamestop.com" + href
            if href in exclude_urls or name.lower() in seen_names:
                continue
            seen_names.add(name.lower())
            items.append(GameStopItem(
                name=name, price=float(price), url=href,
                pid=str(data.get("productId") or data.get("variation_id") or "")))
            if len(items) >= count:
                return items
    return items


def gamestop_in_stock(session: Session, item: GameStopItem) -> bool | None:
    """Live stock check from the product page's JSON-LD.

    GameStop's search API keeps listing graded slabs after they sell (they
    look fine until add-to-cart), so the product page is the only truthful
    source. Also refreshes the price while we're there. None = couldn't tell.
    """
    resp = session.get(item.url, headers={"Referer": "https://www.gamestop.com/"})
    if not resp:
        return None
    m = re.search(r'"availability"\s*:\s*"([^"]+)"', resp.text)
    if not m:
        return None
    pm = re.search(r'"price"\s*:\s*"?([\d.]+)"?', resp.text)
    if pm:
        item.price = float(pm.group(1))
    return "OutOfStock" not in m.group(1) and "SoldOut" not in m.group(1)


# eBay's bot-challenge interstitial; means "blocked", not "no results"
EBAY_CHALLENGE_MARKER = "pardon our interruption"


def ebay_sold_card_prices(session: Session, card_name: str,
                          limit: int = 25) -> list[float] | None:
    """Sold prices on eBay for one graded card, matched by name+number+grade.

    Returns None when eBay serves its bot challenge (caller should back off
    and retry); an empty list means a real "no matching sales" result.
    """
    m = CARD_RE.match(card_name)
    if m:
        _year, _set, number, card, grade = m.groups()
    else:
        number, card, grade = "", card_name, "9"
    card_clean = re.sub(r"[/\-]", " ", card).strip()
    query = f"pokemon {card_clean} {number} psa {grade}"

    resp = session.get(
        "https://www.ebay.com/sch/i.html?_nkw=" + quote_plus(query)
        + "&LH_Sold=1&LH_Complete=1&_sop=13&_ipg=60",
        headers={**BROWSER_HEADERS, "Referer": "https://www.ebay.com/"})
    if not resp:
        return None
    if EBAY_CHALLENGE_MARKER in resp.text[:5000].lower():
        return None

    # The card's main name token must appear in the title, along with the
    # card number and the exact grade.
    name_tokens = [t for t in re.split(r"\W+", card_clean.lower()) if len(t) > 2]
    main_token = max(name_tokens, key=len) if name_tokens else ""
    num_re = re.compile(r"(?<![\d/])" + re.escape(number.lower()) + r"(?![\d])") \
        if number else None
    grade_re = re.compile(r"psa[\s:-]*" + grade + r"(?!\d|\.5)")
    excluded_variants = [w for w in VARIANT_WORDS if w not in card_name.lower()]

    soup = BeautifulSoup(resp.text, "html.parser")
    prices: list[float] = []
    for li in soup.select("li.s-item, .s-card"):
        title_el = li.select_one(".s-item__title, .s-card__title")
        price_el = li.select_one(".s-item__price, .s-card__price")
        if not title_el or not price_el:
            continue
        title = title_el.get_text(strip=True).lower()
        if "shop on ebay" in title:
            continue
        if main_token and main_token not in title:
            continue
        if num_re and not num_re.search(title):
            continue
        if not grade_re.search(title):
            continue
        if any(w in title for w in excluded_variants):
            continue
        price_text = price_el.get_text(strip=True)
        if " to " in price_text.lower():
            continue
        price = parse_price(price_text)
        if price:
            prices.append(price)
        if len(prices) >= limit:
            break
    return prices


def trimmed(prices: list[float]) -> list[float]:
    """Drop sales wildly off from the median (mismatches, damaged slabs)."""
    if len(prices) < 3:
        return prices
    med = statistics.median(prices)
    return [p for p in prices if 0.3 * med <= p <= 3 * med]


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description="GameStop PSA 9 Pokemon card scan")
    ap.add_argument("--count", type=int, default=50)
    ap.add_argument("--grade", type=int, default=9,
                    help="PSA grade to scan (default 9)")
    ap.add_argument("--csv", default="psa9_cards.csv")
    ap.add_argument("--exclude", action="append", default=[],
                    help="CSV from a previous run whose cards should be skipped "
                         "(repeatable)")
    args = ap.parse_args()

    exclude_urls: set[str] = set()
    exclude_names: set[str] = set()
    for path in args.exclude:
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row.get("gamestop_url"):
                    exclude_urls.add(row["gamestop_url"])
                if row.get("card"):
                    exclude_names.add(row["card"].lower())
    if exclude_urls:
        print(f"Excluding {len(exclude_urls)} previously scanned listings "
              f"({len(exclude_names)} distinct cards).")

    session = Session()
    # Warm up eBay cookies once (cold requests get 403)
    session.get("https://www.ebay.com/", headers=BROWSER_HEADERS)

    print(f"Fetching PSA {args.grade} Pokemon card candidates from GameStop...")
    cards = fetch_psa9_cards(session, args.count * 3, exclude_urls,
                             exclude_names, grade=args.grade)
    print(f"Got {len(cards)} candidates; verifying live stock and eBay solds "
          f"until {args.count} in-stock cards are analyzed...\n")

    rows = []
    skipped_oos = 0
    for card in cards:
        if len(rows) >= args.count:
            break
        in_stock = gamestop_in_stock(session, card)
        if in_stock is False:
            skipped_oos += 1
            print(f"  [skip] already sold: {card.name[:70]}")
            continue
        i = len(rows) + 1
        # Extra jitter on top of the per-host delay; steady 2s cadence is
        # exactly what tripped eBay's bot detection on long runs.
        time.sleep(random.uniform(0.5, 2.5))
        sold = ebay_sold_card_prices(session, card.name)
        for _ in range(2):
            if sold is not None:
                break
            print("    eBay bot challenge hit -- cooling off 120s with a fresh session...")
            time.sleep(120)
            session = Session()
            session.get("https://www.ebay.com/", headers=BROWSER_HEADERS)
            sold = ebay_sold_card_prices(session, card.name)
        if sold is None:
            print(f"\n  Still blocked at card {i}; stopping early. "
                  f"{len(rows)} cards already saved to {args.csv}.")
            break
        sold = trimmed(sold)
        avg = round(statistics.mean(sold), 2) if sold else None
        med = round(statistics.median(sold), 2) if sold else None
        payout = profit = margin = None
        if avg is not None:
            payout = round(avg * (1 - EBAY_FEE_RATE) - EBAY_PER_ORDER_FEE
                           - EBAY_SHIPPING_COST, 2)
            profit = round(payout - card.price, 2)
            margin = round(100 * profit / card.price, 1)
        rows.append({
            "card": card.name,
            "gamestop_price": card.price,
            "ebay_avg_sold": avg,
            "ebay_median_sold": med,
            "ebay_samples": len(sold),
            "ebay_payout_after_fees": payout,
            "profit": profit,
            "margin_pct": margin,
            "gamestop_url": card.url,
        })
        tag = (f"avg ${avg:.2f} ({len(sold)} sales), profit "
               f"${profit:+.2f}" if avg is not None else "no eBay matches")
        print(f"  [{i}/{args.count}] ${card.price:>8.2f} | "
              f"{card.name[:70]} -> {tag}")

        # Rewrite the CSV every card so an interrupted run still keeps data
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    print(f"\nSaved {len(rows)} in-stock cards to {args.csv} "
          f"({skipped_oos} stale/sold listings skipped)")

    winners = [r for r in rows if (r["profit"] or 0) > 0]
    winners.sort(key=lambda r: -r["profit"])
    print(f"\n{len(winners)} card(s) with positive resale margin after "
          f"{EBAY_FEE_RATE:.2%} eBay fees + ${EBAY_SHIPPING_COST:.2f} shipping:")
    for r in winners:
        print(f"  ${r['profit']:>+8.2f} ({r['margin_pct']:+.1f}%)  {r['card'][:75]}")
        print(f"            buy ${r['gamestop_price']:.2f} -> eBay avg "
              f"${r['ebay_avg_sold']:.2f} ({r['ebay_samples']} sales)")


if __name__ == "__main__":
    main()
