# GameStop PSA Card Arbitrage Scanner

Scrapes GameStop's graded Pokemon card listings (live stock + live price
verified on each product page), compares against recent eBay sold prices,
and flags cards that can be resold at a profit after eBay fees.

## Scripts

- `psa_cards.py` — main scanner for PSA-graded Pokemon cards.
  ```
  python psa_cards.py --grade 10 --count 50 --csv psa10.csv
  python psa_cards.py --grade 9 --count 50 --csv psa9.csv --exclude psa10.csv
  ```
  Output CSV columns: card, gamestop_price, ebay_avg_sold, ebay_median_sold,
  ebay_samples, ebay_payout_after_fees, profit, margin_pct, gamestop_url.
  The CSV is rewritten after every card, so partial runs keep their data.

- `gamestop_arbitrage.py` — shared library (HTTP session, GameStop search
  via its Constructor.io API, eBay sold-listing scraper) plus a standalone
  video-game arbitrage scanner.

- `recheck_stock.py` — re-verifies live stock/price for an existing results
  CSV and recomputes profit columns.

## Install

```
pip install -r requirements.txt
```

## Operational notes

- Be polite: requests are rate-limited (~2s/host with jitter). Do not lower.
- eBay serves a "Pardon Our Interruption" bot challenge after sustained
  scraping; the scanner detects it, cools off 120s with a fresh session,
  retries twice, then stops early (partial CSV is preserved).
- GameStop's search index is extremely stale: most listed slabs are already
  sold, and prices change daily. The scanner verifies both on the live
  product page before including a card.
- Profit model: eBay 13.25% final value fee + $0.30 per order + $5 shipping.
