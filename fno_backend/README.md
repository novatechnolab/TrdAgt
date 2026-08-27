# F&O Traction Board — Backend

Flask + SQLite backend for the Delivery / Volume / Price Traction Board.

## Design decision worth knowing

NSE's `sec_bhavdata_full` bhavcopy CSV carries **close price, traded volume,
AND delivery qty/% in a single file**. So unlike the OI Trap Dashboard (which
needs Kite for live options data), this board's core historical data comes
entirely from one daily NSE file — no Kite calls required for the 30/60/90D
board itself.

Kite (`ingest/kite_ltp_ingest.py`) is **optional** — it only overlays today's
live LTP during market hours, before NSE publishes the day's bhavcopy in the
evening (usually 6:30-8:00pm IST). Delivery-based metrics always reflect the
last completed bhavcopy load, since delivery data is inherently EOD-only.

## Setup

```bash
cd fno_backend
pip install -r requirements.txt
python db.py 2>/dev/null || python -c "import db; db.init_db()"
```

Set env vars (only needed if using the optional Kite LTP overlay):
```bash
export KITE_API_KEY=your_key
export KITE_ACCESS_TOKEN=your_token
export TRACTION_INGEST_TOKEN=some-secret   # protects POST /api/ingest/run
```

## Backfill history (run once)

```bash
python ingest/nse_delivery_ingest.py backfill 90
```

Walks back ~90 calendar days, skipping weekends. Market holidays will fail
that day's fetch — logged, not fatal. Cross-check against NSE's holiday
calendar if you want an exact trading-day count instead of "best effort."

## Daily ingestion (cron)

Run after bhavcopy is published, e.g. 7:30pm IST on trading days:

```cron
30 19 * * 1-5 cd /path/to/fno_backend && /usr/bin/python3 ingest/nse_delivery_ingest.py
```

Optional live overlay every 5 min during market hours (9:15am-3:30pm IST):

```cron
*/5 9-15 * * 1-5 cd /path/to/fno_backend && /usr/bin/python3 ingest/kite_ltp_ingest.py
```

## Run the API

```bash
python app.py
# -> http://localhost:5050
```

## API

| Endpoint | Method | Notes |
|---|---|---|
| `/api/health` | GET | liveness check |
| `/api/board?period=30\|60\|90` | GET | full computed board for the frontend |
| `/api/symbols` | GET | tracked symbol universe |
| `/api/ingest/run` | POST | manual trigger, requires `X-Ingest-Token` header — prefer cron in production |
| `/api/ingest/log` | GET | last 20 ingestion attempts, for debugging |

`/api/board` response shape matches the fields the HTML prototype already
expects (`symbol`, `price`, `chg`, `priceTrend`, `volRatio`, `volTrend`,
`delPct`, `delTrend`, `delChangePts`, `delRank`, `score`, `quadrant`,
`sparkline`) — so wiring the frontend is a fetch() swap, not a rewrite.

## Extending the symbol universe

Edit `SYMBOLS` in `config.py`. Pull your full F&O underlying list from NSE's
derivatives master rather than hardcoding — same source you're likely already
using for the OI Trap Dashboard's instrument list.

## Tuning thresholds

`config.py` has the trend/quadrant thresholds (surge ratio, delivery
expansion points, etc.) as named constants — same instrument-tiered spirit
as your Wall Strength Registry. Worth revisiting these against a few weeks
of real data before trusting the alignment score.
