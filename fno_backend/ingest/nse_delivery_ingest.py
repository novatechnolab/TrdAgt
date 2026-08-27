"""
Pulls NSE's sec_bhavdata_full CSV for a given trading day and upserts
close price, traded volume, and delivery qty/% for every tracked symbol.

This one file covers price + volume + delivery — no separate Kite call
needed for the historical board. Kite is only used (optionally, see
kite_ltp_ingest.py) to overlay today's live LTP before the bhavcopy
for today is published (bhavcopy usually lands ~ 6:30-8:00pm IST).

Uses the two-step curl_cffi session pattern (home page first, for cookies,
then the data endpoint) to get past NSE's Akamai WAF — same approach
already proven out in the OI Trap Dashboard scraper.
"""
import io
import csv
import sys
import time
from datetime import date, timedelta

from curl_cffi import requests as cffi_requests

sys.path.append("..")
import config
import db


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _session():
    s = cffi_requests.Session(impersonate="chrome")
    return s


def _warm_up(session):
    """Hit the NSE home page first to pick up cookies before requesting data."""
    session.get(config.NSE_HOME_URL, headers=HEADERS, timeout=10)
    time.sleep(0.5)


def fetch_bhavcopy_csv(session, trade_date: date) -> str:
    ddmmyyyy = trade_date.strftime("%d%m%Y")
    url = config.NSE_BHAVDATA_URL_TMPL.format(ddmmyyyy=ddmmyyyy)
    resp = session.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    return resp.text


def parse_and_load(csv_text: str, trade_date: date, tracked_symbols: set):
    """
    sec_bhavdata_full columns (as published by NSE) include, among others:
    SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE,
    LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS,
    NO_OF_TRADES, DELIV_QTY, DELIV_PER
    """
    reader = csv.DictReader(io.StringIO(csv_text))
    reader.fieldnames = [f.strip() for f in reader.fieldnames]

    conn = db.get_conn()
    loaded = 0
    for row in reader:
        row = {k.strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
        symbol = row.get("SYMBOL", "")
        series = row.get("SERIES", "")
        if series != "EQ" or symbol not in tracked_symbols:
            continue

        try:
            close = float(row["CLOSE_PRICE"])
            traded_qty = int(float(row["TTL_TRD_QNTY"]))
            deliv_raw = row.get("DELIV_QTY", "").replace("-", "").strip()
            deliv_pct_raw = row.get("DELIV_PER", "").replace("-", "").strip()
            delivery_qty = int(float(deliv_raw)) if deliv_raw else None
            delivery_pct = float(deliv_pct_raw) if deliv_pct_raw else None
        except (ValueError, KeyError):
            continue  # skip malformed row rather than aborting the whole run

        db.upsert_daily_row(
            conn, symbol, trade_date.isoformat(), close, traded_qty,
            delivery_qty, delivery_pct,
        )
        loaded += 1

    conn.commit()
    conn.close()
    return loaded


def run_for_date(trade_date: date):
    tracked = {sym for sym, _ in config.SYMBOLS}
    session = _session()
    _warm_up(session)

    conn = db.get_conn()
    try:
        csv_text = fetch_bhavcopy_csv(session, trade_date)
        loaded = parse_and_load(csv_text, trade_date, tracked)
        db.log_ingest(conn, "nse_bhavcopy", "ok", f"{loaded} rows for {trade_date.isoformat()}")
        return loaded
    except Exception as e:
        db.log_ingest(conn, "nse_bhavcopy", "error", str(e))
        raise
    finally:
        conn.close()


def backfill(n_days: int = 90):
    """
    Walks backward from today, skipping weekends, attempting each day.
    NSE has no bhavcopy on market holidays — those requests will 404/fail
    and are logged, not fatal. Good enough to seed initial history;
    cross-check against the NSE holiday calendar if you want it exact.
    """
    d = date.today()
    attempted, loaded_days = 0, 0
    while attempted < n_days:
        if d.weekday() < 5:  # Mon-Fri
            try:
                n = run_for_date(d)
                if n:
                    loaded_days += 1
                    print(f"{d.isoformat()}: loaded {n} rows")
            except Exception as e:
                print(f"{d.isoformat()}: skipped ({e})")
            attempted += 1
        d -= timedelta(days=1)
        time.sleep(0.3)  # be polite to NSE
    print(f"Backfill done: {loaded_days}/{attempted} trading days loaded")


if __name__ == "__main__":
    db.init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "backfill":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 90
        backfill(n)
    else:
        run_for_date(date.today())
