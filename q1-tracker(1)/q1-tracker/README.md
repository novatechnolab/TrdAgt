# F&O Quarterly Results Analyzer

Generic across any quarter — not Q1-specific. Paste a list of NSE F&O
symbols → fetches whatever the **latest reported quarter** is for each one
from screener.in (Q1, Q2, Q3, Q4/annual — whatever's newest at the time you
run it) → auto-classifies each as Strong Positive / Positive / Neutral /
Negative / Strong Negative based on YoY revenue growth, YoY profit growth,
and operating margin (OPM%) trend → shows it all in a sortable table.

Run it again next quarter (or the one after) with the same stock list and
it just picks up whatever's newest then — no code changes needed.

## Setup

```bash
cd q1-tracker
pip install -r requirements.txt
python app.py
```

Open **http://localhost:5050**

## How it works

1. You paste symbols (comma or newline separated) — e.g. `COALINDIA, BEL, TATAPOWER`
2. Click **Analyze**
3. Backend scrapes `screener.in/company/<SYMBOL>/consolidated/` (falls back to
   standalone if consolidated isn't available) and parses the "Quarterly
   Results" table
4. Applies rule-based scoring:
   - Revenue YoY ≥15% → +2, ≥5% → +1, 0-5% → 0, <0% → -2
   - Profit YoY ≥15% → +2, ≥5% → +1, 0-5% → 0, <0% → -2
   - OPM YoY change ≥+1pt → +1, ≤-1pt → -1
   - Score ≥3 → Strong Positive · ≥1 → Positive · 0 → Neutral · ≥-2 → Negative · else Strong Negative
5. Caches each symbol's result in `results_cache.db` (SQLite) for 6 hours so
   re-running the same list doesn't re-scrape everything. Use **Force Refresh**
   to bypass cache (e.g. right after a company's results are announced).

## IMPORTANT — accuracy checklist before you trust a verdict

- **Always check the "Quarter" column.** This is the actual period label
  screener.in returned (e.g. "Jun 2026"). If it's showing an older quarter
  than you expect, the company hasn't reported yet or screener hasn't
  updated — **do not treat the verdict as this quarter's result.**
- The tool does **not** know "today's date" vs "expected reporting date" —
  it just reports whatever screener.in's latest column shows. Cross-check
  against NSE/BSE announcements for anything you're trading on same-day.
- **F&O tag**: symbols are checked against a hardcoded `FNO_SYMBOLS` set in
  `app.py`. NSE revises the F&O list periodically (quarterly) — update that
  set from the official NSE F&O security list if a symbol shows as
  "NON-F&O" incorrectly, or vice versa.
- Rule-based verdicts are a heuristic, not investment advice — a name can
  show "Positive" on these 3 metrics while facing real fundamental issues
  (one-off gains, provisioning reversals, guidance cuts) that a scraped
  table won't capture. Always read management commentary for anything
  you're sizing meaningfully.

## Note on mixed-quarter runs

Companies don't all report on the same day. If you run a big mixed list
mid-results-season, some rows will show the newest quarter (e.g. "Jun 2026")
while companies that haven't reported yet still show the prior one (e.g.
"Mar 2026"). That's expected — always read the **Quarter** column per row
rather than assuming every row in one run is the same period.

## Known limitations / maintenance notes

- **Scraper depends on screener.in's HTML structure.** If they change page
  layout, `fetch_screener_quarterly()` in `app.py` will need updating —
  specifically the `<section id="quarters">` lookup and row-label matching
  (`Sales`, `Net Profit`, `OPM %`).
- **Small/thinly-covered stocks** may have incomplete quarterly history —
  the analyzer needs at least 5 quarters of data (to compute YoY) or it
  returns "Insufficient Data".
- **Rate limiting**: the backend sleeps 0.5s between uncached fetches to
  avoid hammering screener.in. For large lists (50+ symbols), expect the
  first run to take a few minutes. Cached re-runs are instant.
- Not tested from an environment with unrestricted internet access — please
  verify the scraper works against live screener.in pages on your machine
  and adjust selectors if the site layout differs from what's coded.

## Extending

- **Live NSE announcement check**: could add a secondary fetch against
  NSE's corporate-announcements API to confirm a result was actually filed
  today, rather than relying solely on screener.in's cache freshness.
- **Kite Connect integration**: since you already have Kite API wired up in
  your other dashboards, you could swap the hardcoded `FNO_SYMBOLS` set for
  a live pull from Kite's instruments dump (`kite.instruments("NFO")`)
  filtered to FUT/OPT underlyings — keeps the F&O list auto-updated instead
  of manually maintained.
