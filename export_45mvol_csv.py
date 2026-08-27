"""
export_45mvol_csv.py
--------------------
Exports all F&O stocks OHLCV + 45MVOL for last 30 trading days to CSV.
Data sourced entirely from SQLite — zero Kite API calls.

Output: fno_45mvol_30days.csv
"""

import sqlite3, csv, os
from datetime import date, timedelta

DB   = os.path.join(os.path.dirname(__file__), 'app/backend/tradesignal_cache.db')
OUT  = os.path.join(os.path.dirname(__file__), 'fno_45mvol_30days.csv')
DAYS = 30

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
c = conn.cursor()

from_date = (date.today() - timedelta(days=DAYS + 15)).isoformat()
to_date   = date.today().isoformat()

# One query: join ohlcv (day) + first_45m_ratios + instruments
# prev_close via LAG window function for % change
rows = c.execute("""
    WITH ranked AS (
        SELECT
            i.tradingsymbol                                  AS symbol,
            substr(o.date, 1, 10)                           AS trade_date,
            o.open, o.high, o.low, o.close, o.volume,
            LAG(o.close) OVER (
                PARTITION BY o.instrument_token
                ORDER BY o.date
            )                                               AS prev_close
        FROM ohlcv o
        JOIN instruments i
          ON i.instrument_token = o.instrument_token
         AND i.segment = 'NSE' AND i.instrument_type = 'EQ'
        WHERE o.interval = 'day'
          AND substr(o.date,1,10) BETWEEN ? AND ?
          AND EXISTS (
              SELECT 1 FROM instruments f
              WHERE f.segment = 'NFO-FUT' AND f.name = i.tradingsymbol
          )
    )
    SELECT
        r.symbol, r.trade_date,
        r.open, r.high, r.low, r.close, r.volume,
        r.prev_close,
        m.ratio AS ratio_45m
    FROM ranked r
    LEFT JOIN first_45m_ratios m
           ON m.instrument_token = (
               SELECT instrument_token FROM instruments
               WHERE tradingsymbol = r.symbol AND segment = 'NSE' LIMIT 1
           )
          AND m.trade_date = r.trade_date
    WHERE r.trade_date >= ?
    ORDER BY r.symbol ASC, r.trade_date DESC
""", (from_date, to_date, (date.today() - timedelta(days=DAYS)).isoformat())).fetchall()

conn.close()

written = 0
with open(OUT, 'w', newline='') as f:
    w = csv.writer(f)
    w.writerow(['Symbol','Date','%Change','Open','High','Low','Close','Volume','45MVOL'])
    for r in rows:
        if r['prev_close'] and r['prev_close'] > 0:
            chg = round((r['close'] - r['prev_close']) / r['prev_close'] * 100, 2)
            chg_str = f"+{chg}%" if chg >= 0 else f"{chg}%"
        else:
            chg_str = ''
        ratio = r['ratio_45m']
        w.writerow([
            r['symbol'],
            r['trade_date'],
            chg_str,
            round(r['open'], 2),
            round(r['high'], 2),
            round(r['low'], 2),
            round(r['close'], 2),
            int(r['volume']),
            ratio if ratio is not None else ''
        ])
        written += 1

print(f"Done. {written} rows written -> {OUT}")
