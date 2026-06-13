"""Re-verify live GameStop stock for every card in an existing results CSV.

Adds an `in_stock` column (yes / SOLD OUT / unknown) and refreshes prices.

Usage:
    py recheck_stock.py psa9_cards_all.csv psa9_cards_all_checked.csv
"""

import csv
import sys

from gamestop_arbitrage import EBAY_FEE_RATE, EBAY_PER_ORDER_FEE, GameStopItem, Session
from psa_cards import EBAY_SHIPPING_COST, gamestop_in_stock


def recompute(row: dict) -> None:
    """Refresh payout/profit/margin after a price change."""
    if not row.get("ebay_avg_sold"):
        return
    avg = float(row["ebay_avg_sold"])
    price = float(row["gamestop_price"])
    payout = round(avg * (1 - EBAY_FEE_RATE) - EBAY_PER_ORDER_FEE
                   - EBAY_SHIPPING_COST, 2)
    row["ebay_payout_after_fees"] = payout
    row["profit"] = round(payout - price, 2)
    row["margin_pct"] = round(100 * (payout - price) / price, 1)

def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")

    src, dst = sys.argv[1], sys.argv[2]
    with open(src, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    session = Session()
    fields = list(rows[0].keys())
    if "in_stock" not in fields:
        fields.insert(2, "in_stock")

    for i, row in enumerate(rows, 1):
        item = GameStopItem(name=row["card"], price=float(row["gamestop_price"]),
                            url=row["gamestop_url"])
        status = gamestop_in_stock(session, item)
        row["in_stock"] = {True: "yes", False: "SOLD OUT", None: "unknown"}[status]
        if status and abs(item.price - float(row["gamestop_price"])) > 0.005:
            row["gamestop_price"] = item.price   # price changed since the scan
            recompute(row)
        print(f"  [{i}/{len(rows)}] {row['in_stock']:>8} | {row['card'][:70]}")

        with open(dst, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)

    n_live = sum(1 for r in rows if r["in_stock"] == "yes")
    print(f"\n{n_live}/{len(rows)} still in stock. Saved {dst}")


if __name__ == "__main__":
    main()
