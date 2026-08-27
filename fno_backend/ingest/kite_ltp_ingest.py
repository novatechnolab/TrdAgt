"""
Optional: overlay today's live LTP from Kite so the board shows a current
price during market hours, before NSE publishes today's bhavcopy in the
evening. Does NOT touch delivery % (Kite doesn't provide it) — only
patches the 'close' field for today's row so Price/Volume Trend look current
intraday. Delivery-based metrics still reflect the last EOD bhavcopy load.

Run this on a short interval (e.g. every 5 min during market hours) if you
want the board to feel live; it's entirely optional — the board works fine
on EOD-only bhavcopy data too.
"""
import sys
import time
from datetime import date

from kiteconnect import KiteConnect

sys.path.append("..")
import config
import db


def get_kite():
    kite = KiteConnect(api_key=config.KITE_API_KEY)
    kite.set_access_token(config.KITE_ACCESS_TOKEN)
    return kite


def overlay_today_ltp():
    kite = get_kite()
    today = date.today().isoformat()
    conn = db.get_conn()

    instruments = [f"NSE:{sym}" for sym, _ in config.SYMBOLS]
    # Kite rate limit ~3 req/sec — quote() batches up to 500 instruments per
    # call so this is a single call for the whole universe, well within limits.
    quotes = kite.quote(instruments)

    updated = 0
    for sym, _ in config.SYMBOLS:
        key = f"NSE:{sym}"
        q = quotes.get(key)
        if not q:
            continue
        ltp = q.get("last_price")
        volume = q.get("volume")
        if ltp is None:
            continue

        # keep existing delivery figures if a row for today already exists
        existing = conn.execute(
            "SELECT delivery_qty, delivery_pct FROM daily_data WHERE symbol=? AND date=?",
            (sym, today),
        ).fetchone()
        deliv_qty = existing["delivery_qty"] if existing else None
        deliv_pct = existing["delivery_pct"] if existing else None

        db.upsert_daily_row(conn, sym, today, ltp, volume, deliv_qty, deliv_pct)
        updated += 1

    conn.commit()
    db.log_ingest(conn, "kite_ltp", "ok", f"{updated} symbols overlaid for {today}")
    conn.close()
    return updated


if __name__ == "__main__":
    db.init_db()
    n = overlay_today_ltp()
    print(f"Overlaid live LTP for {n} symbols")
