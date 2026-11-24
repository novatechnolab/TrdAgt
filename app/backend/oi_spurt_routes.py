"""
oi_spurt_routes.py  –  Flask Blueprint: OI Spurt Scanner
=========================================================
Routes (mounted at /api/oi):
    GET  /api/oi/spurt?min_pct=5   →  NSE OI spurt list
    GET  /api/oi/symbol/<symbol>   →  Full detail: pivots, PCR, max pain, strikes

Kite connectivity reuses the existing get_kite() from server.py —
same session, same API key, no separate login needed.

FIXES APPLIED (2026-05-08):
  - Session-start OI baseline cache (replaces oi_day_high proxy)
  - net_change used for price direction in buildup classification
  - timedelta.total_seconds() fix (was .seconds — never refreshed NSE session)
  - Previous-day OHLC for correct pivot levels (was using today's intraday)
  - price_change populated from NSE pChange field
  - ATM-proximal CE/PE walls (highest OI at/above LTP for CE, at/below for PE)
  - NIFTYIT + BANKEX added to EXCHANGE_MAP
  - is_index flag in response for frontend PCR threshold selection
  - Trap labels: 'CE Writer Squeeze' / 'PE Writer Squeeze' (industry standard)
  - ce_wall / pe_wall returned separately from top_ce/top_pe
"""

import requests
import datetime
import threading
import time
import queue
import pytz

from collections import defaultdict
from session_utils import is_market_hours
from flask import Blueprint, jsonify, request
from oi_scanner_routes import implied_vol, trading_time_to_expiry, RISK_FREE_RATE

oi_spurt_bp = Blueprint("oi_spurt", __name__, url_prefix="/api/oi")

# Persistent tick history cache for Spurt Scanner (symbol -> list of last 4 ticks)
_spurt_history = {}
_spurt_lock = threading.Lock()

# EOD Spurt List Cache for off-market hours: {(date_str, min_pct): {"data": [...], "source": str, "fetched_at": iso_str}}
_spurt_eod_cache = {}
_spurt_eod_lock = threading.Lock()

# Live / In-memory TTL Cache for /symbol/<symbol> detail: {sym: {"data": dict, "cached_at": float}}
_oi_symbol_cache = {}
_oi_symbol_cache_lock = threading.Lock()

_housekeeping_done = False
_housekeeping_lock = threading.Lock()

# ── Kite helper ────────────────────────────────────────────────────────────────
def _get_kite():
    from server import get_kite
    kite = get_kite()
    if kite is None:
        raise RuntimeError("Kite session not connected. Configure via Settings → Kite API.")
    return kite

def get_premium_threshold(prv_ltp, sym):
    if prv_ltp <= 0:
        return 0.025
    sym_upper = sym.upper() if sym else ""
    # Indices: NIFTY, BANKNIFTY, etc.
    if sym_upper in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX", "NIFTYIT", "NIFTYNXT50"):
        base = 0.0250  # 2.50%
    # Large Caps
    elif sym_upper in ("RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "ITC", "SBIN", "LT", "AXISBANK", "MARUTI", "HINDUNILVR", "KOTAKBANK", "TATASTEEL", "M&M", "TRENT"):
        base = 0.0200  # 2.00%
    # Mid/Small Caps
    else:
        base = 0.0300  # 3.00%
        
    # Minimum 2-tick change barrier (0.10 rupees) to filter spread noise
    tick_barrier = 0.10 / prv_ltp
    return max(base, tick_barrier)


def classify_dual_side_addition(ce_oi_chg, pe_oi_chg, ce_prem_chg, pe_prem_chg, 
                                  spot_pct_chg, spot_threshold, oi_add_threshold):


    spot_flat = abs(spot_pct_chg) <= spot_threshold
    both_oi_up = ce_oi_chg > oi_add_threshold and pe_oi_chg > oi_add_threshold
    
    if not spot_flat:
        return {
            "state": "TRENDING",
            "signal": f"Spot is trending ({spot_pct_chg:+.2f}%). Focus on standard directional buildup signals.",
            "bias": "DIRECTIONAL"
        }
        
    if not both_oi_up:
        return {
            "state": "CONSOLIDATION",
            "signal": "Spot is flat. Low range writing activity. Option premiums stable.",
            "bias": "NEUTRAL"
        }

    both_premium_down = ce_prem_chg < 0 and pe_prem_chg < 0
    both_premium_up = ce_prem_chg > 0 and pe_prem_chg > 0

    if both_premium_down:
        return {
            "state": "RANGE_PINNING",
            "signal": "Writers adding both legs, premium eroding — range expected, IV likely to decay",
            "bias": "NEUTRAL_THETA_FAVORABLE"
        }
    elif both_premium_up:
        return {
            "state": "VOL_COILING",
            "signal": "Both legs bought despite flat spot — IV expansion ahead of possible breakout",
            "bias": "NEUTRAL_BREAKOUT_WATCH"
        }
    else:
        return {
            "state": "MIXED_DUAL_ADD",
            "signal": "OI adding both sides but premium legs diverging — check individually",
            "bias": "UNCLEAR"
        }


# ── NSE scrape ─────────────────────────────────────────────────────────────────
NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/market-data/oi-spurts",
}

_nse_sess      = None
_nse_sess_time = None
_nse_sess_lock = threading.Lock()


def nse_session():
    """Reuse NSE session; refresh every 25 min. FIXED: use total_seconds()."""
    global _nse_sess, _nse_sess_time
    now = datetime.datetime.now()
    # FIX: .total_seconds() not .seconds (was never refreshing — .seconds returns
    # only the seconds component of the timedelta, max 59)
    if _nse_sess is not None and (now - _nse_sess_time).total_seconds() <= 1500:
        return _nse_sess
    with _nse_sess_lock:
        if _nse_sess is None or (now - _nse_sess_time).total_seconds() > 1500:
            s = requests.Session()
            s.headers.update(NSE_HEADERS)
            try:
                s.get("https://www.nseindia.com", timeout=10)
                s.get("https://www.nseindia.com/market-data/oi-spurts", timeout=10)
            except Exception:
                pass
            _nse_sess      = s
            _nse_sess_time = now
    return _nse_sess


def fetch_oi_spurt(min_pct: float = 5.0):
    """Fetch NSE OI spurt list from NSE scraping (primary).
    If that fails or gets blocked (e.g. 403), fall back to calculation via Zerodha Kite API."""
    import logging
    log = logging.getLogger(__name__)

    # ── Step 1: Try scraping NSE website using curl_cffi ───────────────────
    url = "https://www.nseindia.com/api/live-analysis-oi-spurts-underlyings"
    scrape_error = None
    try:
        resp = nse_session().get(url, timeout=10)
        resp.raise_for_status()
        raw = resp.json().get("data", [])
        
        result = []
        for row in raw:
            try:
                oi_chg = float(row.get("avgInOI", row.get("perChange", row.get("oiChange", 0))))
            except (TypeError, ValueError):
                oi_chg = 0.0
            if oi_chg < min_pct:
                continue

            curr_oi = int(row.get("latestOI",  row.get("currentOI", row.get("openInterest", 0))))
            prev_oi = int(row.get("prevOI", 0))
            ltp     = float(row.get("underlyingValue", row.get("lastPrice", 0)))
            volume  = int(row.get("volume", row.get("tradedVolume", 0)))

            try:
                price_change = float(row.get("pChange", row.get("change", 0)))
            except (TypeError, ValueError):
                price_change = 0.0

            result.append({
                "symbol":        row.get("symbol", ""),
                "series":        row.get("series", "FUT"),
                "ltp":           ltp,
                "prev_oi":       prev_oi,
                "curr_oi":       curr_oi,
                "oi_change_pct": round(oi_chg, 2),
                "volume":        volume,
                "price_change":  round(price_change, 2),
            })

        result.sort(key=lambda x: x["oi_change_pct"], reverse=True)
        log.info(f"[OISpurt] Successfully scraped NSE website ({len(result)} items)")
        return result, "nse", None

    except Exception as e:
        scrape_error = str(e)
        log.warning(f"[OISpurt] NSE scrape failed: {scrape_error}. Falling back to Kite API...")

    # ── Step 2: Fall back to calculation via Zerodha Kite API ──────────────
    try:
        kite = _get_kite()
    except Exception as e:
        return [], "kite", f"Scrape failed ({scrape_error}) and Kite fallback not connected: {e}"

    today = datetime.date.today()
    try:
        instruments = get_instruments(kite, "NFO")
        try:
            bfo_instruments = get_instruments(kite, "BFO")
            all_instruments = instruments + bfo_instruments
        except Exception:
            all_instruments = instruments
    except Exception as e:
        return [], "kite", f"Scrape failed ({scrape_error}) and Kite instruments load failed: {e}"

    # Find the near-month futures contract for each F&O symbol
    fut_candidates = defaultdict(list)
    for inst in all_instruments:
        itype = inst.get("instrument_type")
        name = inst.get("name")
        expiry = inst.get("expiry")
        if itype == "FUT" and name and expiry and expiry >= today:
            fut_candidates[name].append(inst)

    symbol_to_fut_key = {}
    for name, insts in fut_candidates.items():
        nearest_inst = min(insts, key=lambda i: i["expiry"])
        exchange = "BFO" if name.upper() in BFO_SYMBOLS else "NFO"
        symbol_to_fut_key[name] = f"{exchange}:{nearest_inst['tradingsymbol']}"

    if not symbol_to_fut_key:
        return [], "kite", f"Scrape failed ({scrape_error}) and no F&O futures discovered for Kite fallback"

    fut_keys = list(symbol_to_fut_key.values())
    quotes = {}
    try:
        for batch in _chunks(fut_keys, 250):
            quotes.update(kite.quote(batch))
    except Exception as e:
        return [], "kite", f"Scrape failed ({scrape_error}) and Kite quote fetch failed: {e}"

    result = []
    today_str = datetime.date.today().isoformat()
    for symbol, fut_key in symbol_to_fut_key.items():
        q = quotes.get(fut_key)
        if not q:
            continue
        curr_oi = int(q.get("oi") or 0)
        # BUG 1 FIX: Use SQLite EOD baseline for prev_oi instead of oi_day_low.
        # oi_day_low is the intraday tick low (near 0 early session) → wildly inflated oi_chg%.
        # Falls back to oi_day_low only if no baseline exists yet (first run / cold start).
        tradingsymbol = fut_key.split(":", 1)[1] if ":" in fut_key else fut_key
        cached_eod = get_cached_baseline(today_str, tradingsymbol)
        if cached_eod is not None and cached_eod > 0:
            prev_oi = cached_eod
        else:
            prev_oi = int(q.get("oi_day_low") or 0)
        oi_chg = ((curr_oi - prev_oi) / prev_oi * 100) if prev_oi > 0 else 0.0

        if abs(oi_chg) < min_pct:
            continue

        ltp = float(q.get("last_price") or 0)
        ohlc = q.get("ohlc") or {}
        close = float(ohlc.get("close") or ltp or 1)
        price_change = ((ltp - close) / close * 100) if close else 0.0
        volume = int(q.get("volume") or 0)

        result.append({
            "symbol":        symbol,
            "series":        "FUT",
            "ltp":           ltp,
            "prev_oi":       prev_oi,
            "curr_oi":       curr_oi,
            "oi_change_pct": round(oi_chg, 2),
            "volume":        volume,
            "price_change":  round(price_change, 2),
        })

    result.sort(key=lambda x: x["oi_change_pct"], reverse=True)
    log.info(f"[OISpurt] Loaded via Kite fallback calculation ({len(result)} items)")
    return result, "kite", None

# ── Option chain ───────────────────────────────────────────────────────────────
def _chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i+n]


# ── Pivot cache (prev-day OHLC → pivots don't change intraday) ────────────────
_pivot_cache      = {}  # {(symbol_upper, date_str): {pivots, pivot_source, prev_close, open_gap_pct}}
_pivot_cache_lock = threading.Lock()

# ── Max Pain cache (3-min TTL — max pain changes slowly) ──────────────────────
_max_pain_cache = {}  # {(symbol, expiry_str): (value, expires_at)}

def compute_max_pain_cached(symbol, expiry, chain):
    """Cached wrapper for compute_max_pain(). Avoids O(n²) on every 15s refresh."""
    key = (symbol, str(expiry))
    cached = _max_pain_cache.get(key)
    if cached and time.time() < cached[1]:
        return cached[0]
    val = compute_max_pain(chain)
    _max_pain_cache[key] = (val, time.time() + 180)  # 3-min TTL
    return val


# ── Session-start OI baseline cache ───────────────────────────────────────────
# FIX: Replaces oi_day_high proxy. On first fetch per session, stores OI as
# baseline. OI change = current_oi - session_baseline (true intraday delta).
_session_oi      = {}   # {(symbol, strike, side): int}
_session_date    = None
_session_oi_lock = threading.Lock()


def _get_session_oi_baseline(symbol, strike, side, current_oi):
    """Return session-start OI for this strike/side. First call sets the baseline."""
    global _session_oi, _session_date
    today = datetime.date.today()
    with _session_oi_lock:
        if _session_date != today:
            _session_oi  = {}
            _session_date = today
        key = (symbol, strike, side)
        if key not in _session_oi:
            _session_oi[key] = current_oi  # set baseline on first read
        return _session_oi[key]


# Symbols that trade on BFO (BSE F&O) instead of NFO (NSE F&O)
BFO_SYMBOLS = {"SENSEX", "BANKEX"}

# ── Commodity exchange routing ─────────────────────────────────────────────────
# NCO = NSE Commodity exchange (CRUDEOIL full-size options)
NCO_SYMBOLS = {"CRUDEOIL"}
# MCX = Multi Commodity Exchange (Crude Mini, NatGas, Gold, Silver)
MCX_SYMBOLS = {"CRUDEOILM", "NATURALGAS", "GOLD", "SILVER"}
COMMODITY_DISPLAY_NAMES = {
    "CRUDEOILM":  "Crude Oil Mini (MCX)",
    "CRUDEOIL":   "Crude Oil (NSE)",
    "NATURALGAS": "Natural Gas (MCX)",
    "GOLD":       "Gold (MCX)",
    "SILVER":     "Silver (MCX)",
}
COMMODITY_EXCHANGE = {
    "CRUDEOILM": "MCX", "NATURALGAS": "MCX", "GOLD": "MCX", "SILVER": "MCX",
    "CRUDEOIL":  "NCO",
}
# Ordered list for /commodity-list endpoint (drives search box)
COMMODITY_SYMBOLS = ["CRUDEOILM", "CRUDEOIL", "NATURALGAS", "GOLD", "SILVER"]


def is_commodity_session_open() -> bool:
    """MCX / NCO commodity session: 09:00 – 23:30 IST, Monday – Friday.
    Returns True when the commodity exchange is live.
    Completely isolated from is_market_hours() (equity 09:15 – 15:40 IST).
    """
    ist  = datetime.datetime.now(pytz.timezone("Asia/Kolkata"))
    day  = ist.weekday()          # 0=Mon … 4=Fri, 5=Sat, 6=Sun
    if day >= 5:                  # Saturday / Sunday — closed
        return False
    mins = ist.hour * 60 + ist.minute
    return 9 * 60 <= mins <= 23 * 60 + 30   # 09:00 – 23:30 IST

# ── Instruments cache (NFO + BFO) ─────────────────────────────────────────────
_instr_cache      = {}    # {exchange: list}
_instr_cache_time = {}    # {exchange: float}
_instr_lock       = threading.Lock()
INSTR_TTL         = 600   # 10 minutes


def get_instruments(kite, exchange="NFO"):
    """Return instruments list for given exchange.
    Primary: SQLite DB cache (NFO/BFO/BSE/NSE — always populated).
    Fallback: kite.instruments(exchange) with in-memory 10-min TTL cache.
              Triggered only when DB returns empty — i.e. MCX, NCO (not in DB).
    Equity/index path is unchanged: DB always has rows for NFO/BFO.
    """
    from db_instruments import get_cached_instruments
    rows = get_cached_instruments(exchange)
    if rows:
        return rows  # DB hit — NFO/BFO equity path, zero change in behaviour

    # DB miss (MCX, NCO or any exchange not in local DB) — live Kite API with TTL
    now = time.time()
    with _instr_lock:
        if exchange in _instr_cache and (now - _instr_cache_time.get(exchange, 0)) < INSTR_TTL:
            return _instr_cache[exchange]

    try:
        insts = kite.instruments(exchange)
        with _instr_lock:
            _instr_cache[exchange]      = insts
            _instr_cache_time[exchange] = time.time()
        return insts
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(
            f"[get_instruments] Kite live fetch failed for {exchange}: {e}"
        )
        return []


import os
import sqlite3

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tradesignal_cache.db')

_pending_baselines = set()
_baseline_lock = threading.Lock()
_baseline_queue = queue.PriorityQueue()  # Priority 0 = user-triggered (highest), higher = background
_baseline_seq = __import__('itertools').count()  # Monotonic tie-breaker — avoids comparing KiteConnect objects
_worker_thread = None

def _fetch_and_cache_baseline_sync(kite, date_str: str, instrument_token: int, tradingsymbol: str, current_oi: int):
    """Fetch historical EOD baseline synchronously (called inside worker thread)."""
    try:
        today = datetime.date.today()
        from_dt = today - datetime.timedelta(days=7)
        to_dt = today - datetime.timedelta(days=1)
        
        val = None
        # 1. Try daily historical data with oi=True
        try:
            hist = kite.historical_data(instrument_token, from_dt, to_dt, "day", oi=True)
            if hist:
                last_oi = hist[-1].get("oi")
                if last_oi and int(last_oi) > 0:
                    val = int(last_oi)
        except Exception:
            pass

        # 2. If daily candle has no oi (e.g. MCX contracts), fetch 15minute candles with oi=True
        if not val:
            try:
                hist_intraday = kite.historical_data(instrument_token, from_dt, to_dt, "15minute", oi=True)
                if hist_intraday:
                    for candle in reversed(hist_intraday):
                        c_oi = candle.get("oi")
                        if c_oi and int(c_oi) > 0:
                            val = int(c_oi)
                            break
            except Exception:
                pass

        # 3. Check SQLite database for most recent prior day's baseline
        if not val:
            try:
                conn_prev = sqlite3.connect(DB_PATH)
                c_prev = conn_prev.cursor()
                c_prev.execute(
                    "SELECT eod_oi FROM options_eod_baseline WHERE tradingsymbol = ? AND date < ? AND eod_oi > 0 ORDER BY date DESC LIMIT 1",
                    (tradingsymbol, date_str)
                )
                r_prev = c_prev.fetchone()
                conn_prev.close()
                if r_prev:
                    val = int(r_prev[0])
            except Exception:
                pass

        # 4. Fallback to current_oi only if no historical baseline could be found anywhere
        if not val:
            val = current_oi
            
        conn = sqlite3.connect(DB_PATH)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS options_eod_baseline (
                date TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                eod_oi INTEGER NOT NULL,
                PRIMARY KEY (date, tradingsymbol)
            )
        """)
        conn.execute(
            "INSERT OR REPLACE INTO options_eod_baseline (date, tradingsymbol, eod_oi) VALUES (?, ?, ?)",
            (date_str, tradingsymbol, val)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"BG baseline fetch failed for {tradingsymbol}: {e}")
    finally:
        with _baseline_lock:
            _pending_baselines.discard((date_str, tradingsymbol))

def _baseline_worker():
    """Background worker processing baseline fetch requests sequentially with pacing."""
    while True:
        got_item = False
        try:
            priority, _seq, kite, date_str, token, symbol, current_oi = _baseline_queue.get()
            got_item = True
            if kite is None:  # Sentinel: None kite signals shutdown
                break
            _fetch_and_cache_baseline_sync(kite, date_str, token, symbol, current_oi)
            # Pacing delay: Sleep 0.35s to respect Zerodha's 3 requests/sec historical limit
            time.sleep(0.35)
        except Exception as ex:
            import logging
            logging.getLogger(__name__).error(f"Error in baseline worker loop: {ex}")
        finally:
            if got_item:
                _baseline_queue.task_done()


def get_cached_baseline(date_str: str, tradingsymbol: str) -> int | None:
    """Retrieve EOD OI from local cache if it exists."""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS options_eod_baseline (
                date TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                eod_oi INTEGER NOT NULL,
                PRIMARY KEY (date, tradingsymbol)
            )
        """)
        conn.commit()
        
        cursor = conn.cursor()
        cursor.execute(
            "SELECT eod_oi FROM options_eod_baseline WHERE date = ? AND tradingsymbol = ?",
            (date_str, tradingsymbol)
        )
        row = cursor.fetchone()
        conn.close()
        if row:
            return row[0]
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Error checking option baseline cache: {e}")
    return None


# ── Persistent Spurt Timestamp Tracker ─────────────────────────────────────────
_spurt_time_memory = {}  # {(date_str, symbol): (spurt_time_str, oi_change_pct)}
_spurt_time_lock = threading.Lock()

def sync_spurt_timestamps(spurt_list):
    """Assigns persistent discovery/update timestamps to each stock in spurt_list.
    Persists to SQLite (tradesignal_cache.db) and RAM.
    Updates spurt_time ONLY when OI% changes; retains existing timestamp if unchanged.

    OI% Milestone Timeline is computed on-demand from Kite 1-min historical candles
    in /api/oi/oi-timeline — milestone inserts are no longer written here.
    """
    if not spurt_list:
        return spurt_list

    today_str = datetime.date.today().isoformat()
    now_time_str = datetime.datetime.now().strftime("%I:%M:%S %p").lower()
    now_ts = time.time()

    with _spurt_time_lock:
        # Purge stale dates from RAM memory
        stale = [k for k in _spurt_time_memory.keys() if k[0] != today_str]
        for k in stale:
            del _spurt_time_memory[k]

        try:
            conn = sqlite3.connect(DB_PATH)

            # Existing latest-snapshot table (1 row per symbol per day)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS oi_spurt_log (
                    date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    spurt_time TEXT NOT NULL,
                    oi_change_pct REAL NOT NULL,
                    PRIMARY KEY (date, symbol)
                )
            """)

            # Persistent Session State Table: tracks opening baseline%, latest refresh delta%, and total%
            conn.execute("""
                CREATE TABLE IF NOT EXISTS oi_spurt_session_state (
                    date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    base_oi_pct REAL NOT NULL,
                    last_oi_pct REAL NOT NULL,
                    curr_oi_pct REAL NOT NULL,
                    delta_oi_pct REAL NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (date, symbol)
                )
            """)

            # Pure NSE OI Spurt Timeline Table: stores chronological snapshot timeline for NSE engine
            conn.execute("""
                CREATE TABLE IF NOT EXISTS nse_oi_spurt_timeline (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    snapshot_time TEXT NOT NULL,
                    snapshot_ts REAL NOT NULL,
                    curr_oi_pct REAL NOT NULL,
                    delta_pct REAL NOT NULL,
                    ce_oi_pct REAL DEFAULT 0.0,
                    pe_oi_pct REAL DEFAULT 0.0,
                    spot_ltp REAL DEFAULT 0.0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_nse_tl_date_sym ON nse_oi_spurt_timeline(date, symbol)")

            conn.commit()

            cursor = conn.cursor()
            cursor.execute("SELECT symbol, spurt_time, oi_change_pct FROM oi_spurt_log WHERE date = ?", (today_str,))
            db_rows = {r[0]: (r[1], r[2]) for r in cursor.fetchall()}

            cursor.execute("SELECT symbol, base_oi_pct, last_oi_pct, curr_oi_pct, delta_oi_pct FROM oi_spurt_session_state WHERE date = ?", (today_str,))
            state_rows = {r[0]: {"base": r[1], "last": r[2], "curr": r[3], "delta": r[4]} for r in cursor.fetchall()}

            db_updates = []
            state_updates = []
            timeline_inserts = []

            for item in spurt_list:
                sym = item.get("symbol")
                if not sym:
                    continue
                pct = item.get("oi_change_pct", 0.0)
                mem_key = (today_str, sym)

                # ── Timestamp tracking ──────────────────────────────────────────
                if mem_key in _spurt_time_memory:
                    existing_time, existing_pct = _spurt_time_memory[mem_key]
                    if abs(pct - existing_pct) > 0.01:
                        _spurt_time_memory[mem_key] = (now_time_str, pct)
                        db_updates.append((today_str, sym, now_time_str, pct))
                        item["spurt_time"] = now_time_str
                    else:
                        item["spurt_time"] = existing_time
                elif sym in db_rows:
                    existing_time, existing_pct = db_rows[sym]
                    if abs(pct - existing_pct) > 0.01:
                        _spurt_time_memory[mem_key] = (now_time_str, pct)
                        db_updates.append((today_str, sym, now_time_str, pct))
                        item["spurt_time"] = now_time_str
                    else:
                        _spurt_time_memory[mem_key] = (existing_time, existing_pct)
                        item["spurt_time"] = existing_time
                else:
                    _spurt_time_memory[mem_key] = (now_time_str, pct)
                    db_updates.append((today_str, sym, now_time_str, pct))
                    item["spurt_time"] = now_time_str

                # Retrieve cached option breakdown if available for this symbol
                cached_opt = _option_totals_cache.get(sym, {}).get("data", {}) if "_option_totals_cache" in globals() else {}
                ce_val_snap = float(cached_opt.get("ce_oi_pct", 0.0))
                pe_val_snap = float(cached_opt.get("pe_oi_pct", 0.0))
                spot_ltp_snap = float(item.get("ltp") or cached_opt.get("fut_ltp") or 0.0)

                # ── DB-backed Baseline & Delta tracking ────────────────────────
                if sym in state_rows:
                    s_info = state_rows[sym]
                    base_val = s_info["base"]
                    last_val = s_info["last"]
                    # If current refresh differs from last seen, compute new delta and record timeline snapshot
                    if abs(pct - last_val) >= 0.05:
                        delta_val = round(pct - last_val, 2)
                        state_updates.append((today_str, sym, base_val, pct, pct, delta_val))
                        timeline_inserts.append((today_str, sym, now_time_str, now_ts, pct, delta_val, ce_val_snap, pe_val_snap, spot_ltp_snap))
                        state_rows[sym] = {"base": base_val, "last": pct, "curr": pct, "delta": delta_val}
                    else:
                        delta_val = s_info["delta"]
                else:
                    # First time seeing this symbol today: baseline is established
                    base_val = pct
                    delta_val = 0.0
                    state_updates.append((today_str, sym, base_val, pct, pct, delta_val))
                    timeline_inserts.append((today_str, sym, now_time_str, now_ts, pct, delta_val, ce_val_snap, pe_val_snap, spot_ltp_snap))
                    state_rows[sym] = {"base": base_val, "last": pct, "curr": pct, "delta": delta_val}

                item["base_oi_pct"] = base_val
                item["curr_oi_pct"] = pct
                item["delta_oi_pct"] = delta_val

            if db_updates:
                cursor.executemany(
                    "INSERT OR REPLACE INTO oi_spurt_log (date, symbol, spurt_time, oi_change_pct) VALUES (?, ?, ?, ?)",
                    db_updates
                )
            if state_updates:
                cursor.executemany(
                    "INSERT OR REPLACE INTO oi_spurt_session_state (date, symbol, base_oi_pct, last_oi_pct, curr_oi_pct, delta_oi_pct) VALUES (?, ?, ?, ?, ?, ?)",
                    state_updates
                )
            if timeline_inserts:
                cursor.executemany(
                    "INSERT INTO nse_oi_spurt_timeline (date, symbol, snapshot_time, snapshot_ts, curr_oi_pct, delta_pct, ce_oi_pct, pe_oi_pct, spot_ltp) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    timeline_inserts
                )
            if db_updates or state_updates or timeline_inserts:
                conn.commit()
            conn.close()
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Error syncing spurt timestamps: {e}")
            for item in spurt_list:
                if "spurt_time" not in item:
                    item["spurt_time"] = now_time_str

    return spurt_list


# ── Layer 1 Futures Buildup State Tracker ─────────────────────────────────────
_buildup_tracker_memory = {}  # {symbol: {"date": str, "status": str, "since_ts": float, "since_time": str, "last_seen_ts": float, "gap_info": str}}
_buildup_tracker_lock = threading.Lock()

def _track_layer1_buildup(symbol: str, current_buildup: str):
    """
    Tracks state transitions of Layer 1 Futures Buildup and returns elapsed metadata.
    Follows 'Continuous with Gap Annotation' policy:
    - If status flips: resets timer to current time.
    - If status stays same after downtime (>15m gap): keeps morning since_ts, records gap_info.
    - Day rollover: automatically resets when date != today_str.
    Returns: (since_ts, since_time, elapsed_sec, elapsed_str, gap_info)
    """
    if not symbol or current_buildup in ("–", ""):
        return 0, "", 0, "", ""

    now_ts = time.time()
    today_str = datetime.date.today().isoformat()
    now_dt = datetime.datetime.now()
    now_time_str = now_dt.strftime("%H:%M:%S")

    with _buildup_tracker_lock:
        rec = _buildup_tracker_memory.get(symbol)

        # Try loading from SQLite if not in RAM
        if rec is None:
            try:
                conn = sqlite3.connect(DB_PATH)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fno_layer1_buildup_tracker (
                        symbol TEXT PRIMARY KEY,
                        date TEXT NOT NULL,
                        status TEXT NOT NULL,
                        since_ts REAL NOT NULL,
                        since_time TEXT NOT NULL,
                        last_seen_ts REAL NOT NULL,
                        gap_info TEXT,
                        updated_at REAL NOT NULL
                    )
                """)
                conn.commit()
                cur = conn.cursor()
                cur.execute(
                    "SELECT date, status, since_ts, since_time, last_seen_ts, gap_info FROM fno_layer1_buildup_tracker WHERE symbol = ?",
                    (symbol,)
                )
                row = cur.fetchone()
                conn.close()
                if row:
                    rec = {
                        "date": row[0],
                        "status": row[1],
                        "since_ts": float(row[2]),
                        "since_time": row[3],
                        "last_seen_ts": float(row[4]),
                        "gap_info": row[5] or ""
                    }
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"[Layer 1 Tracker] SQLite read failed for {symbol}: {e}")

        # Day rollover check (new calendar date starts fresh)
        if rec and rec.get("date") != today_str:
            rec = None

        db_needs_update = False

        if rec is None:
            # First observation of today
            rec = {
                "date": today_str,
                "status": current_buildup,
                "since_ts": now_ts,
                "since_time": now_time_str,
                "last_seen_ts": now_ts,
                "gap_info": ""
            }
            db_needs_update = True
        elif rec["status"] != current_buildup:
            # State Changed! Transition detected
            rec["status"] = current_buildup
            rec["since_ts"] = now_ts
            rec["since_time"] = now_time_str
            rec["last_seen_ts"] = now_ts
            rec["gap_info"] = ""
            db_needs_update = True
        else:
            # State remained the SAME
            gap_seconds = now_ts - rec["last_seen_ts"]
            if gap_seconds > 900:  # > 15 mins gap
                gap_start_str = datetime.datetime.fromtimestamp(rec["last_seen_ts"]).strftime("%H:%M")
                gap_end_str = now_dt.strftime("%H:%M")
                rec["gap_info"] = f"offline {gap_start_str}–{gap_end_str}"
                db_needs_update = True
            elif gap_seconds > 60:
                db_needs_update = True
            rec["last_seen_ts"] = now_ts

        _buildup_tracker_memory[symbol] = rec

        if db_needs_update:
            try:
                conn = sqlite3.connect(DB_PATH)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fno_layer1_buildup_tracker (
                        symbol TEXT PRIMARY KEY,
                        date TEXT NOT NULL,
                        status TEXT NOT NULL,
                        since_ts REAL NOT NULL,
                        since_time TEXT NOT NULL,
                        last_seen_ts REAL NOT NULL,
                        gap_info TEXT,
                        updated_at REAL NOT NULL
                    )
                """)
                conn.execute("""
                    INSERT OR REPLACE INTO fno_layer1_buildup_tracker 
                    (symbol, date, status, since_ts, since_time, last_seen_ts, gap_info, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    symbol,
                    rec["date"],
                    rec["status"],
                    rec["since_ts"],
                    rec["since_time"],
                    rec["last_seen_ts"],
                    rec.get("gap_info", ""),
                    now_ts
                ))
                conn.commit()
                conn.close()
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"[Layer 1 Tracker] SQLite save failed for {symbol}: {e}")

    # Calculate elapsed
    elapsed_sec = max(0, int(now_ts - rec["since_ts"]))
    if elapsed_sec < 60:
        elapsed_str = f"{elapsed_sec}s"
    elif elapsed_sec < 3600:
        mins = elapsed_sec // 60
        elapsed_str = f"{mins}m"
    else:
        hrs = elapsed_sec // 3600
        mins = (elapsed_sec % 3600) // 60
        elapsed_str = f"{hrs}h {mins:02d}m" if mins > 0 else f"{hrs}h"

    return rec["since_ts"], rec["since_time"], elapsed_sec, elapsed_str, rec.get("gap_info", "")


def get_option_chain(kite, symbol: str):
    """Nearest-expiry option chain from Kite.
    Automatically routes SENSEX/BANKEX to BFO exchange, all others to NFO.
    FIXES:
      - Uses session-start OI baseline (not oi_day_high) for oi_chg
      - Stores net_change per strike/side for correct buildup direction
    Returns (rows, expiry_str, futures_oi, futures_oi_prev, futures_ltp, futures_prev_close, error)."""
    global _worker_thread
    # FIX: BSE F&O instruments (SENSEX, BANKEX) live on BFO exchange, not NFO
    # ── Exchange routing: BFO (BSE F&O) | NCO (NSE Commodity) | MCX | NFO (default) ──
    sym_upper = symbol.upper()
    if sym_upper in BFO_SYMBOLS:
        exchange = fut_exchange = "BFO"        # SENSEX, BANKEX — unchanged
    elif sym_upper in NCO_SYMBOLS:
        exchange = fut_exchange = "NCO"        # CRUDEOIL full-size — NEW
    elif sym_upper in MCX_SYMBOLS:
        exchange = fut_exchange = "MCX"        # CRUDEOILM, NATURALGAS, GOLD, SILVER — NEW
    else:
        exchange = fut_exchange = "NFO"        # All equity F&O — unchanged
    try:
        instruments = get_instruments(kite, exchange)
    except Exception as e:
        return [], None, 0, 0, 0, 0, str(e)

    opts = [i for i in instruments
            if i["name"] == symbol and i["instrument_type"] in ("CE", "PE")]
    if not opts:
        return [], None, 0, 0, 0, 0, f"No NFO instruments found for {symbol}"

    # Always skip expired expiries — on weekly rollover days (e.g. Thursday post-expiry)
    # the DB still contains the just-expired contract; sorted()[0] would pick it and
    # return all-zero quotes from Kite. This guard works for:
    #   • NIFTY / FINNIFTY  — weekly Thursday expiry
    #   • SENSEX / BANKEX   — weekly Friday expiry (BFO)
    #   • Stock F&O         — monthly last-Thursday expiry
    today_d = datetime.date.today()
    valid_expiries = sorted(
        e for e in set(i["expiry"] for i in opts) if e >= today_d
    )
    if not valid_expiries:
        return [], None, 0, 0, 0, 0, f"No active expiry found for {symbol} (all contracts expired)"
    nearest     = valid_expiries[0]
    chain_instr = [i for i in opts if i["expiry"] == nearest]
    
    # Futures: always select NEAREST valid expiry.
    # instruments list is unordered (no SQLite ORDER BY), so a simple for…break
    # randomly picks July/Aug futures instead of the June near-month contract,
    # producing wrong LTP, wrong prev_close, and wrong buildup label.
    today = datetime.date.today()
    fut_candidates = [
        i for i in instruments
        if i["name"] == symbol
        and i["instrument_type"] == "FUT"
        and i.get("expiry") and i["expiry"] >= today
    ]
    fut_symbol = None
    if fut_candidates:
        nearest_fut = min(fut_candidates, key=lambda i: i["expiry"])
        # Use fut_exchange (MCX/NCO/BFO/NFO) — for equity fut_exchange==exchange (unchanged)
        fut_symbol = f"{fut_exchange}:{nearest_fut['tradingsymbol']}"

    # FIX: use correct exchange prefix for quote (BFO: for SENSEX/BANKEX, NFO: for others)
    ts_list     = [f"{exchange}:{i['tradingsymbol']}" for i in chain_instr]
    if fut_symbol:
        ts_list.append(fut_symbol)

    quotes = {}
    try:
        for batch in _chunks(ts_list, 250):
            quotes.update(kite.quote(batch))
    except Exception:
        try:
            time.sleep(1)
            for batch in _chunks(ts_list, 250):
                quotes.update(kite.quote(batch))
        except Exception as e2:
            return [], str(nearest), 0, 0, 0, 0, str(e2)

    # Extract Futures details
    futures_oi = 0
    futures_oi_prev = 0
    futures_ltp = 0
    futures_prev_close = 0
    today_str = datetime.date.today().isoformat()
    if fut_symbol and fut_symbol in quotes:
        fq = quotes[fut_symbol]
        futures_oi   = int(fq.get("oi", 0) or 0)
        futures_ltp  = float(fq.get("last_price", 0) or 0)
        futures_prev_close = float(fq.get("ohlc", {}).get("close", futures_ltp) or futures_ltp)

        # B1 FIX: Retrieve EOD baseline non-blocking.
        # Check SQLite cache first; queue background fetch if missing (no blocking).
        # NOTE: No fallback to oi_day_low — it is an intraday tick low that shifts
        # throughout the session, making OI direction unstable. Keep futures_oi_prev=0
        # until the SQLite baseline is ready; the L1419 guard shows "–" (loading).
        futures_oi_prev = 0  # stays 0 until SQLite baseline warms (~30s) → shows "–"
        if fut_candidates and nearest_fut.get("instrument_token"):
            fut_ts = nearest_fut["tradingsymbol"]
            cached_fut_eod = get_cached_baseline(today_str, fut_ts)
            if cached_fut_eod is not None and cached_fut_eod > 0:
                futures_oi_prev = cached_fut_eod
            else:
                # SQLite cache miss — queue background fetch; keep futures_oi_prev=0
                key = (today_str, fut_ts)
                with _baseline_lock:
                    if key not in _pending_baselines:
                        _pending_baselines.add(key)
                        if _worker_thread is None or not _worker_thread.is_alive():
                            _worker_thread = threading.Thread(target=_baseline_worker, daemon=True)
                            _worker_thread.start()
                        _baseline_queue.put((0, next(_baseline_seq), kite, today_str,
                                             nearest_fut["instrument_token"], fut_ts, futures_oi))
        # else: no instrument token → background fetch impossible → futures_oi_prev stays 0
    by_strike = defaultdict(dict)
    for instr in chain_instr:
        ts      = f"{exchange}:{instr['tradingsymbol']}"
        q       = quotes.get(ts, {})
        oi      = int(q.get("oi", 0) or 0)
        # Per-strike OI baseline — 3-tier priority:
        # 1. SQLite EOD cache: yesterday's closing OI (most accurate, ~30s warm-up)
        # 2. Kite oi_day_change reconstruction: prev_oi = oi - oi_day_change
        #    Available immediately from first poll, same accuracy as Kite's own daily OI change.
        # 3. 0 → oi_chg=0 → shows "–" (safe; never self-compares)
        # REMOVED: oi_day_low fallback — it is the intraday TICK LOW of OI (not session
        #          start OI), shifts dynamically, causes unstable direction signals on
        #          normally-traded strikes.
        oi_day_chg_kite = int(q.get("oi_day_change", 0) or 0)
        # If oi_day_change=0 (data not yet available or genuinely no change) → keep 0
        # so oi_chg=0 → "–". SQLite override below will correct if cache is ready.
        kite_prev_oi    = (oi - oi_day_chg_kite) if oi_day_chg_kite != 0 else 0

        # EOD OI baseline for ALL strikes (near-ATM and OTM alike).
        # Near-ATM (≤5% from futures LTP): queued at priority 0 — served first.
        # OTM (>5%): queued at priority 2 — background, yields to near-ATM fetches.
        # SQLite overrides kite_prev_oi when available (higher accuracy for EOD baseline).
        is_near_atm = (futures_ltp <= 0) or (abs(instr["strike"] - futures_ltp) / futures_ltp <= 0.05)
        bl_priority  = 0 if is_near_atm else 2

        prev_day_eod_oi = kite_prev_oi   # default: Kite oi_day_change reconstruction

        if instr.get("instrument_token"):
            cached_val = get_cached_baseline(today_str, instr["tradingsymbol"])
            if cached_val is not None:
                prev_day_eod_oi = cached_val
            else:
                # Trigger background fetch if not already in flight
                key = (today_str, instr["tradingsymbol"])
                with _baseline_lock:
                    if key not in _pending_baselines:
                        _pending_baselines.add(key)

                        # Initialize worker thread if not running
                        if _worker_thread is None or not _worker_thread.is_alive():
                            _worker_thread = threading.Thread(target=_baseline_worker, daemon=True)
                            _worker_thread.start()

                        # Queue baseline fetch (priority 0 = near-ATM, 2 = OTM)
                        _baseline_queue.put((bl_priority, next(_baseline_seq), kite, today_str, instr["instrument_token"], instr["tradingsymbol"], oi))
            
        # Calculate % Change vs EOD Snapshot
        oi_eod_chg_pct = 0.0
        if prev_day_eod_oi > 0:
            oi_eod_chg_pct = round(((oi - prev_day_eod_oi) / prev_day_eod_oi) * 100, 2)
            
        oi_chg  = oi - prev_day_eod_oi
        ltp     = float(q.get("last_price", 0) or 0)
        # FIX: Do not fall back to ltp as prev_ltp — that causes self-comparison
        # (price_up always False), making Long Buildup and Short Covering impossible
        # for any strike where ohlc.close and close_price are both missing.
        # Use 0.0 instead → classify() sees _prev_ltp=0 → price_up=False (safe unknown)
        # rather than silently labelling everything as Short Buildup / Long Unwinding.
        prev_ltp = float(q.get("ohlc", {}).get("close") or q.get("close_price") or 0.0)

        by_strike[instr["strike"]][instr["instrument_type"]] = {
            "ltp":      ltp,
            "prev_ltp": prev_ltp,   # prev close for signal engine
            "oi":       oi,
            "prev_oi":  prev_day_eod_oi,
            "oi_chg":   oi_chg,
            "oi_eod_chg_pct": oi_eod_chg_pct,
            "vol":      int(q.get("volume", 0) or 0),
            "iv":       round(float(q.get("implied_volatility", 0) or 0), 1),
        }

    rows = []
    for strike in sorted(by_strike.keys()):
        ce = by_strike[strike].get("CE", {})
        pe = by_strike[strike].get("PE", {})
        rows.append({
            "strike":        strike,
            "ce_ltp":        ce.get("ltp",      0), "ce_oi":      ce.get("oi",      0),
            "ce_oi_chg":     ce.get("oi_chg",   0), "ce_vol":     ce.get("vol",     0),
            "ce_prev_ltp":   ce.get("prev_ltp", 0), "ce_prev_oi": ce.get("prev_oi", 0),
            "ce_oi_eod_chg_pct": ce.get("oi_eod_chg_pct", 0.0),
            "ce_iv":         ce.get("iv", 0.0),
            "pe_ltp":        pe.get("ltp",      0), "pe_oi":      pe.get("oi",      0),
            "pe_oi_chg":     pe.get("oi_chg",   0), "pe_vol":     pe.get("vol",     0),
            "pe_prev_ltp":   pe.get("prev_ltp", 0), "pe_prev_oi": pe.get("prev_oi", 0),
            "pe_oi_eod_chg_pct": pe.get("oi_eod_chg_pct", 0.0),
            "pe_iv":         pe.get("iv", 0.0),
        })
    return rows, str(nearest), futures_oi, futures_oi_prev, futures_ltp, futures_prev_close, None

# ── Analytics ──────────────────────────────────────────────────────────────────

def compute_max_pain(chain):
    if not chain:
        return None
    min_loss, mp = float("inf"), chain[0]["strike"]
    for test in [r["strike"] for r in chain]:
        loss = sum(
            max(0, test - r["strike"]) * r["ce_oi"] +
            max(0, r["strike"] - test) * r["pe_oi"]
            for r in chain
        )
        if loss < min_loss:
            min_loss, mp = loss, test
    return mp


def compute_pcr(chain):
    ce = sum(r["ce_oi"] for r in chain)
    pe = sum(r["pe_oi"] for r in chain)
    return round(pe / ce, 3) if ce else None


def top_strikes(chain, ltp, n=5):
    """Classify top CE/PE strikes with corrected buildup & trap logic.
    FIXES:
      - Buildup uses net_change direction (not option price > 0)
      - Trap labels renamed to industry-standard terms
      - ce_wall/pe_wall = highest OI strike nearest to LTP (not global max OI)
      - strike_pcr from full chain lookup
    """
    if not chain:
        return {"top_ce": [], "top_pe": [], "ce_wall": None, "pe_wall": None}

    strikes_sorted = sorted(set(r["strike"] for r in chain))
    gap = (strikes_sorted[1] - strikes_sorted[0]) if len(strikes_sorted) >= 2 else (ltp * 0.01)

    # Full chain PCR lookup
    chain_pcr = {}
    for r in chain:
        ce_oi = r.get("ce_oi", 0) or 0
        pe_oi = r.get("pe_oi", 0) or 0
        chain_pcr[r["strike"]] = round(pe_oi / ce_oi, 2) if ce_oi > 0 else None

    # FIX: ATM-proximal walls — restrict to ±10 strike window (same as heatmap display)
    # Prevents deep OTM strikes from being flagged as "wall" due to rollover/hedging OI
    atm_idx_ts = min(range(len(strikes_sorted)), key=lambda i: abs(strikes_sorted[i] - ltp))
    window_set = set(strikes_sorted[max(0, atm_idx_ts - 9) : min(len(strikes_sorted), atm_idx_ts + 10)])
    ce_candidates = [r for r in chain if r["strike"] >= ltp and r["strike"] in window_set]
    pe_candidates = [r for r in chain if r["strike"] <= ltp and r["strike"] in window_set]
    # Fallback to full half-chain if window has no candidates on one side (edge case)
    if not ce_candidates: ce_candidates = [r for r in chain if r["strike"] >= ltp]
    if not pe_candidates: pe_candidates = [r for r in chain if r["strike"] <= ltp]
    ce_wall = max(ce_candidates, key=lambda r: r["ce_oi"])["strike"] if ce_candidates else None
    pe_wall = max(pe_candidates, key=lambda r: r["pe_oi"])["strike"] if pe_candidates else None

    def classify(r, side):
        oi_chg    = r[f"{side}_oi_chg"]
        _ltp      = r.get(f"{side}_ltp", 0) or 0
        # FIX: Remove fallback to _ltp. If prev_ltp is 0 (unavailable), do not
        # self-compare — keep 0 so price_up=False (safe/unknown) rather than
        # accidentally producing False via ltp > ltp*1.005 = False.
        _prev_ltp = r.get(f"{side}_prev_ltp") or 0.0
        price_up  = _ltp > (_prev_ltp * 1.005) if _prev_ltp > 0 else False

        strike    = r["strike"]
        oi        = r[f"{side}_oi"]

        # Buildup: only label when intraday OI change data is present
        # FIX: oi_chg=0 means market closed or session-start baseline → show "–"
        # rather than the misleading "Long Unwinding"
        if oi_chg > 0 and price_up:
            buildup = "Long Buildup"
        elif oi_chg > 0 and not price_up:
            buildup = "Short Buildup"
        elif oi_chg < 0 and price_up:
            buildup = "Short Covering"
        elif oi_chg < 0:
            buildup = "Long Unwinding"
        else:
            buildup = "–"   # no intraday change data (market closed / first fetch)

        # Trap detection — retail buyer perspective:
        # CALL TRAP: Heavy CE writing at/just above LTP creates a ceiling.
        #   Retail buys calls expecting breakout → price can't break writers' wall → trapped.
        # PUT TRAP:  Heavy PE writing at/just below LTP creates a floor.
        #   Retail buys puts expecting breakdown → price bounces off writers' support → trapped.
        # Window = 2x gap so that the nearest strike on each side is reliably captured.
        trap = None
        if ltp:
            if side == "ce":
                if ltp <= strike <= ltp + 2 * gap:
                    trap = "Call Trap"   # CE wall near spot — call buyers exposed
            else:  # pe
                if ltp - 2 * gap <= strike <= ltp:
                    trap = "Put Trap"    # PE wall near spot — put buyers exposed

        return {"strike": strike, "oi": oi, "oi_chg": oi_chg,
                "buildup": buildup, "trap": trap,
                "strike_pcr": chain_pcr.get(strike)}

    top_ce = sorted(chain, key=lambda r: r["ce_oi"], reverse=True)[:n]
    top_pe = sorted(chain, key=lambda r: r["pe_oi"], reverse=True)[:n]
    return {
        "top_ce":  [classify(r, "ce") for r in top_ce],
        "top_pe":  [classify(r, "pe") for r in top_pe],
        "ce_wall": ce_wall,
        "pe_wall": pe_wall,
    }


def compute_atm_5_analysis(chain_sorted, atm_idx, ltp):
    """Computes dynamic ATM +- 5 immediate support/resistance levels, level strength,
    multi-strike cluster buildup velocity, and dynamic risk flags.
    Handles irregular strike steps (e.g. TVSMOTOR 10/20/40 steps) safely.
    """
    if not chain_sorted or atm_idx is None or ltp <= 0:
        return None

    # Array-index window for 11 strikes around ATM (5 below, ATM, 5 above)
    start_idx = max(0, atm_idx - 5)
    end_idx = min(len(chain_sorted), atm_idx + 6)
    atm_5_slice = chain_sorted[start_idx:end_idx]

    if not atm_5_slice:
        return None

    # Candidate strikes: CE > LTP (first immediate resistance above spot), PE <= LTP (first immediate support at/below spot)
    ce_candidates = [r for r in atm_5_slice if r["strike"] >= ltp] or [chain_sorted[atm_idx]]
    pe_candidates = [r for r in atm_5_slice if r["strike"] <= ltp] or [chain_sorted[atm_idx]]

    ce_above_with_oi = [r for r in chain_sorted if r["strike"] > ltp and (r.get("ce_oi", 0) or 0) > 0]
    pe_below_with_oi = [r for r in chain_sorted if r["strike"] <= ltp and (r.get("pe_oi", 0) or 0) > 0]

    # Immediate Resistance = first strike directly above LTP with valid CE OI (> 0)
    if ce_above_with_oi:
        imm_res_row = min(ce_above_with_oi, key=lambda r: r["strike"])
    else:
        ce_above_all = [r for r in atm_5_slice if r["strike"] > ltp]
        imm_res_row = min(ce_above_all, key=lambda r: r["strike"]) if ce_above_all else (ce_candidates[0] if ce_candidates else chain_sorted[atm_idx])
    imm_res_strike = imm_res_row["strike"]
    imm_res_oi = imm_res_row.get("ce_oi", 0) or 0

    # Immediate Support = first strike directly at or below LTP with valid PE OI (> 0)
    if pe_below_with_oi:
        imm_sup_row = max(pe_below_with_oi, key=lambda r: r["strike"])
    else:
        pe_below_all = [r for r in atm_5_slice if r["strike"] <= ltp]
        imm_sup_row = max(pe_below_all, key=lambda r: r["strike"]) if pe_below_all else (pe_candidates[0] if pe_candidates else chain_sorted[atm_idx])
    imm_sup_strike = imm_sup_row["strike"]
    imm_sup_oi = imm_sup_row.get("pe_oi", 0) or 0

    # Strike PCR Calculations & PCR-Based Static Strength Scoring
    res_pe_oi = imm_res_row.get("pe_oi", 0) or 0
    res_pcr = round(res_pe_oi / imm_res_oi, 2) if imm_res_oi > 0 else 0.0

    sup_ce_oi = imm_sup_row.get("ce_oi", 0) or 0
    sup_pcr = round(imm_sup_oi / sup_ce_oi, 2) if sup_ce_oi > 0 else 99.0

    # 1. Resistance PCR Rules (Strike Above Spot):
    #    PCR < 0.4   → Strong Resistance (Heavy Call writing capping upside)
    #    PCR 0.4–0.8 → Moderate Resistance
    #    PCR > 0.8   → Weak / Unusual Resistance (Put activity dilutes wall)
    if res_pcr < 0.4:
        static_res_score = 90
    elif 0.4 <= res_pcr <= 0.8:
        static_res_score = 65
    else:
        static_res_score = 30

    # 2. Support PCR Rules (Strike Below Spot):
    #    PCR >= 1.5  → Strong Support (Heavy Put writing relative to Calls)
    #    PCR 1.0–1.5 → Moderate Support
    #    PCR < 1.0   → Weak / Unreliable Support (Lack of Put conviction)
    if sup_pcr >= 1.5:
        static_sup_score = 90
    elif 1.0 <= sup_pcr < 1.5:
        static_sup_score = 65
    else:
        static_sup_score = 30

    # Helper to calculate 4-way buildup vector
    def _bld_vec(oi_chg, cur_ltp, prv_ltp):
        if prv_ltp <= 0 or cur_ltp <= 0 or oi_chg == 0:
            return 0.0, "–"
        pct_chg = (cur_ltp - prv_ltp) / prv_ltp
        if abs(pct_chg) <= 0.0025:
            return 0.0, "Flat"
        price_up = pct_chg > 0.0025
        oi_up = oi_chg > 0
        if oi_up and price_up:
            return +0.5, "Long Buildup"
        if oi_up and not price_up:
            return +1.0, "Short Buildup"
        if not oi_up and price_up:
            return -1.0, "Short Covering"
        return -0.5, "Long Unwinding"

    # Multi-strike cluster buildup velocity calculation
    # For CE cluster (resistance side)
    ce_abs_oi_chg_sum = sum(abs(r.get("ce_oi_chg", 0) or 0) for r in ce_candidates)
    if ce_abs_oi_chg_sum > 0:
        v_ce_cluster = 0.0
        for r in ce_candidates:
            val, _ = _bld_vec(r.get("ce_oi_chg", 0), r.get("ce_ltp", 0), r.get("ce_prev_ltp", 0))
            weight = abs(r.get("ce_oi_chg", 0)) / ce_abs_oi_chg_sum
            v_ce_cluster += weight * val
    else:
        v_ce_cluster = 0.0

    # For PE cluster (support side)
    pe_abs_oi_chg_sum = sum(abs(r.get("pe_oi_chg", 0) or 0) for r in pe_candidates)
    if pe_abs_oi_chg_sum > 0:
        v_pe_cluster = 0.0
        for r in pe_candidates:
            val, _ = _bld_vec(r.get("pe_oi_chg", 0), r.get("pe_ltp", 0), r.get("pe_prev_ltp", 0))
            weight = abs(r.get("pe_oi_chg", 0)) / pe_abs_oi_chg_sum
            v_pe_cluster += weight * val
    else:
        v_pe_cluster = 0.0

    # Combine static PCR score (50%) with intraday cluster velocity (50%)
    if ce_abs_oi_chg_sum == 0:
        res_strength = static_res_score
    else:
        res_strength = round((static_res_score * 0.50) + (((v_ce_cluster + 1.0) / 2.0) * 50))

    if pe_abs_oi_chg_sum == 0:
        sup_strength = static_sup_score
    else:
        sup_strength = round((static_sup_score * 0.50) + (((v_pe_cluster + 1.0) / 2.0) * 50))

    res_strength = max(0, min(100, res_strength))
    sup_strength = max(0, min(100, sup_strength))

    # Helper ratings
    def _rating(score):
        if score >= 80:
            return "STRONG", "var(--green)"
        if score >= 50:
            return "MODERATE", "var(--yellow)"
        return "WEAK", "var(--red)"

    res_rating, res_color = _rating(res_strength)
    sup_rating, sup_color = _rating(sup_strength)

    imm_res_vec, imm_res_buildup = _bld_vec(imm_res_row.get("ce_oi_chg", 0), imm_res_row.get("ce_ltp", 0), imm_res_row.get("ce_prev_ltp", 0))
    imm_sup_vec, imm_sup_buildup = _bld_vec(imm_sup_row.get("pe_oi_chg", 0), imm_sup_row.get("pe_ltp", 0), imm_sup_row.get("pe_prev_ltp", 0))

    # ── Symmetrical Air Pocket & Resistance Vacuum Detection ──
    # Downside Air Pocket: Nearest 2-3 PE strikes below immediate support
    pe_below_imm = [r for r in atm_5_slice if r["strike"] < imm_sup_strike]
    pe_air_pocket_rows = sorted(pe_below_imm, key=lambda r: r["strike"], reverse=True)[:3]
    pe_air_pocket_oi_sum = sum(r.get("pe_oi", 0) or 0 for r in pe_air_pocket_rows)
    total_pe_oi_window = sum(r.get("pe_oi", 0) or 0 for r in atm_5_slice) or 1
    pe_density_ratio = pe_air_pocket_oi_sum / total_pe_oi_window

    # Upside Resistance Vacuum: Nearest 2-3 CE strikes above immediate resistance
    ce_above_imm = [r for r in atm_5_slice if r["strike"] > imm_res_strike]
    ce_vacuum_rows = sorted(ce_above_imm, key=lambda r: r["strike"])[:3]
    ce_vacuum_oi_sum = sum(r.get("ce_oi", 0) or 0 for r in ce_vacuum_rows)
    total_ce_oi_window = sum(r.get("ce_oi", 0) or 0 for r in atm_5_slice) or 1
    ce_density_ratio = ce_vacuum_oi_sum / total_ce_oi_window

    has_pe_air_pocket = len(pe_air_pocket_rows) > 0 and (pe_density_ratio < 0.18 or pe_air_pocket_oi_sum < (imm_sup_oi * 0.30))
    has_ce_vacuum = len(ce_vacuum_rows) > 0 and (ce_density_ratio < 0.18 or ce_vacuum_oi_sum < (imm_res_oi * 0.30))

    # Determine Combination Risk Flag
    if sup_strength < 50 and has_pe_air_pocket:
        flag_code = "AIR_POCKET_DOWNSIDE"
        alert_title = "💀 DOWNSIDE AIR POCKET RISK"
        short_desc = f"Weak support at {imm_sup_strike} ({sup_strength}/100) with thin PE backing for 2-3 strikes below. High flush risk."
        flag_cls = "tag-red"
    elif res_strength < 50 and has_ce_vacuum:
        flag_code = "RESISTANCE_VACUUM_UPSIDE"
        alert_title = "⚡ RESISTANCE VACUUM SQUEEZE"
        short_desc = f"Weak resistance at {imm_res_strike} ({res_strength}/100) with thin CE writing for 2-3 strikes above. Squeeze risk."
        flag_cls = "tag-green"
    elif v_ce_cluster < -0.20 and v_pe_cluster > +0.10:
        flag_code = "RISK_UPSIDE_SQUEEZE"
        alert_title = "⚡ UPSIDE SQUEEZE RISK"
        short_desc = f"Call Writers unwinding at {imm_res_strike} ({res_strength}/100) while Put Writers add support at {imm_sup_strike} ({sup_strength}/100)."
        flag_cls = "tag-green"
    elif v_pe_cluster < -0.20 and v_ce_cluster > +0.10:
        flag_code = "RISK_DOWNSIDE_FLUSH"
        alert_title = "💀 DOWNSIDE FLUSH RISK"
        short_desc = f"Put Floor crumbling at {imm_sup_strike} ({sup_strength}/100) while Call Writers press resistance at {imm_res_strike} ({res_strength}/100)."
        flag_cls = "tag-red"
    elif v_ce_cluster > +0.20 and v_pe_cluster > +0.20:
        flag_code = "RANGE_LOCK_STABLE"
        alert_title = "🛡️ INSTITUTIONAL RANGE LOCK"
        short_desc = f"Writers actively defending both sides between {imm_sup_strike} – {imm_res_strike}."
        flag_cls = "tag-blue"
    elif v_ce_cluster < -0.20 and v_pe_cluster < -0.20:
        flag_code = "DUAL_UNWIND_VOLATILITY"
        alert_title = "⚠️ DUAL UNWINDING VOLATILITY"
        short_desc = "Writers abandoning both sides. Rapid price expansion expected."
        flag_cls = "tag-yellow"
    else:
        flag_code = "NEUTRAL_BALANCED"
        alert_title = "⚖️ BALANCED ATM BOUNDS"
        short_desc = f"Immediate bounds: Support at {imm_sup_strike} ({sup_rating}) | Resistance at {imm_res_strike} ({res_rating})."
        flag_cls = "tag-blue"

    return {
        "atm_strike": chain_sorted[atm_idx]["strike"],
        "immediate_resistance": {
            "strike": imm_res_strike,
            "oi": imm_res_oi,
            "pcr": res_pcr,
            "buildup": imm_res_buildup,
            "strength_score": res_strength,
            "strength_rating": res_rating,
            "color": res_color,
        },
        "immediate_support": {
            "strike": imm_sup_strike,
            "oi": imm_sup_oi,
            "pcr": sup_pcr,
            "buildup": imm_sup_buildup,
            "strength_score": sup_strength,
            "strength_rating": sup_rating,
            "color": sup_color,
        },
        "cluster_velocity": {
            "v_ce": round(v_ce_cluster, 2),
            "v_pe": round(v_pe_cluster, 2),
        },
        "risk_analysis": {
            "flag_code": flag_code,
            "alert_title": alert_title,
            "short_desc": short_desc,
            "flag_cls": flag_cls,
        }
    }



def compute_pivots(high, low, close):
    p = (high + low + close) / 3
    return {
        "P":  round(p, 2),
        "R1": round(2*p - low, 2),   "R2": round(p + high - low, 2),
        "R3": round(high + 2*(p - low), 2),
        "S1": round(2*p - high, 2),  "S2": round(p - (high - low), 2),
        "S3": round(low - 2*(high - p), 2),
    }


# FIX: Extended exchange map (NIFTYIT + BANKEX were missing → silently returned 0 LTP)
EXCHANGE_MAP = {
    "NIFTY":      "NSE:NIFTY 50",
    "NIFTY50":    "NSE:NIFTY 50",
    "BANKNIFTY":  "NSE:NIFTY BANK",
    "FINNIFTY":   "NSE:NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
    "SENSEX":     "BSE:SENSEX",
    "BANKEX":     "BSE:BANKEX",
    "NIFTYIT":    "NSE:NIFTY IT",
    "NIFTYNXT50": "NSE:NIFTY NEXT 50",
}

# For frontend to apply correct PCR thresholds (stocks ≠ indices)
INDEX_SYMBOLS = set(EXCHANGE_MAP.keys())


def get_layer1_noise_threshold(symbol: str) -> float:
    """Return Layer 1 Futures price noise threshold (%) based on asset class / market cap.
    Prevents random 1-paisa tick fluctuations from triggering false Long/Short Buildup signals.
    - Indices (NIFTY, BANKNIFTY, SENSEX, etc.): 0.05%
    - Large Cap Stocks (Nifty 50 constituents): 0.08%
    - Mid Cap Stocks (Nifty Midcap F&O universe): 0.10%
    - Small Cap F&O Stocks (all remaining F&O stocks): 0.12%
    Re-uses master _CAP_CATEGORY mapping from server.py for 100% unified categorization.
    """
    sym = symbol.upper()
    if sym in INDEX_SYMBOLS:
        return 0.05
    # Commodity futures (MCX / NCO) — higher volatility needs wider deadband.
    # Without this, the 0.12% Small Cap fallback barely filters 2-tick noise on crude,
    # causing the buildup label to flip every few seconds on normal intraday moves.
    if sym in MCX_SYMBOLS or sym in NCO_SYMBOLS:
        if sym in {"NATURALGAS"}:
            return 0.30   # NatGas: extreme intraday volatility (2–5% daily range)
        if sym in {"GOLD", "SILVER"}:
            return 0.15   # Precious metals: moderate volatility (0.5–1.5% daily range)
        return 0.20       # CRUDEOILM, CRUDEOIL: high volatility (1–3% daily range)
    try:
        from server import _CAP_CATEGORY
        cap = _CAP_CATEGORY.get(sym, "Small Cap")
    except Exception:
        cap = "Small Cap"

    if cap == "Large Cap":
        return 0.08
    elif cap == "Mid Cap":
        return 0.10
    return 0.12


def get_ltp_and_pivots(kite, symbol):
    """Get LTP, price_change_pct, and PREVIOUS DAY pivots.
    P1 FIX: Previous-day OHLC and derived pivots are cached per (symbol, date) —
    historical_data() is called only ONCE per symbol per trading day.
    LTP and price_change_pct are always fetched fresh from kite.quote()."""
    # ── Exchange routing for kite.quote() ──────────────────────────────────
    # MCX/NCO: "MCX:CRUDEOILM" is NOT a valid Kite quote key.
    # Must resolve to nearest futures tradingsymbol e.g. "MCX:CRUDEOILM26SEPFUT".
    # get_instruments() is already cached so no extra API call.
    sym_upper = symbol.upper()
    if sym_upper in MCX_SYMBOLS or sym_upper in NCO_SYMBOLS:
        _cmd_exch = "NCO" if sym_upper in NCO_SYMBOLS else "MCX"
        try:
            _cmd_insts = get_instruments(kite, _cmd_exch)
            _today_d   = datetime.date.today()
            _fut_cands = [
                i for i in _cmd_insts
                if i["name"] == sym_upper
                and i["instrument_type"] == "FUT"
                and i.get("expiry") and i["expiry"] >= _today_d
            ]
            if _fut_cands:
                _near_fut = min(_fut_cands, key=lambda i: i["expiry"])
                exch_sym = f"{_cmd_exch}:{_near_fut['tradingsymbol']}"
            else:
                exch_sym = f"{_cmd_exch}:{sym_upper}"   # fallback; likely returns empty quote
        except Exception:
            exch_sym = f"{_cmd_exch}:{sym_upper}"
    else:
        # Equity / index path — unchanged from original
        exch_sym = EXCHANGE_MAP.get(sym_upper, f"NSE:{symbol}")
    today_str = datetime.date.today().isoformat()
    cache_key = (symbol.upper(), today_str)

    try:
        q_data = kite.quote([exch_sym])
        d      = q_data.get(exch_sym, {})
        ltp    = d.get("last_price", 0)
        token  = d.get("instrument_token")
        ohlc   = d.get("ohlc", {})
        open_px = ohlc.get("open", 0) or 0

        # ── Pivot cache hit: reuse historical data, only recompute LTP-derived fields ──
        with _pivot_cache_lock:
            cached = _pivot_cache.get(cache_key)
        if cached:
            prev_close = cached["prev_close"]
            price_change_pct = round((ltp - prev_close) / prev_close * 100, 2) if prev_close > 0 else 0.0
            return ltp, price_change_pct, cached["pivots"], cached["pivot_source"], prev_close, cached["open_gap_pct"], None

        # ── Cache miss: full fetch including historical_data() ──
        pivot_source = "prev_day"
        prev_close   = ohlc.get("close", 0) or 0
        if prev_close > 0:
            price_change_pct = round((ltp - prev_close) / prev_close * 100, 2)
            open_gap_pct     = round((open_px - prev_close) / prev_close * 100, 2) if open_px > 0 else 0.0
        else:
            price_change_pct = 0.0
            open_gap_pct     = 0.0

        # Previous session OHLC for correct pivot calculation
        high, low, close = 0, 0, 0
        if token:
            today   = datetime.date.today()
            from_dt = today - datetime.timedelta(days=7)
            to_dt   = today - datetime.timedelta(days=1)
            hist    = kite.historical_data(token, from_dt, to_dt, "day")
            if hist:
                last  = hist[-1]
                high  = last["high"]
                low   = last["low"]
                close = last["close"]
                # BUG 7 FIX: BSE quotes return ohlc.close=0 before auction settles (SENSEX/BANKEX).
                # Recompute price_change_pct and open_gap_pct using historical prev close.
                if prev_close == 0 and close > 0:
                    prev_close = close
                    price_change_pct = round((ltp - prev_close) / prev_close * 100, 2)
                    open_gap_pct = round((open_px - prev_close) / prev_close * 100, 2) if open_px > 0 else 0.0

        if not (high and low and close):
            high         = ohlc.get("high", 0)
            low          = ohlc.get("low", 0)
            close        = ohlc.get("close", 0)
            pivot_source = "today_ohlc"

        pivots = compute_pivots(high, low, close) if (high and low and close) else None

        # Store pivot data in cache (LTP not cached — always refreshed from quote)
        with _pivot_cache_lock:
            _pivot_cache[cache_key] = {
                "pivots":       pivots,
                "pivot_source": pivot_source,
                "prev_close":   prev_close,
                "open_gap_pct": open_gap_pct,
            }

        return ltp, price_change_pct, pivots, pivot_source, prev_close, open_gap_pct, None

    except Exception as e:

        return 0, 0.0, None, None, 0, 0.0, str(e)


# ── Routes ─────────────────────────────────────────────────────────────────────

@oi_spurt_bp.route("/spurt")
def api_spurt():
    """GET /api/oi/spurt?min_pct=5  →  NSE OI spurt list."""
    min_pct = float(request.args.get("min_pct", 5.0))
    market_open = is_market_hours()
    today_str = datetime.date.today().isoformat()
    cache_key = (today_str, min_pct)

    # Off-hours caching logic
    if not market_open:
        with _spurt_eod_lock:
            # Clean up old date entries
            stale_keys = [k for k in _spurt_eod_cache.keys() if k[0] != today_str]
            for sk in stale_keys:
                del _spurt_eod_cache[sk]

            if cache_key in _spurt_eod_cache:
                cached = _spurt_eod_cache[cache_key]
                return jsonify({
                    "data":         cached["data"],
                    "source":       cached["source"],
                    "count":        len(cached["data"]),
                    "market_open":  False,
                    "cache_source": "eod_cache",
                    "data_as_of":   cached["fetched_at"],
                    "timestamp":    cached["fetched_at"],
                })

    spurt_list, source, err = fetch_oi_spurt(min_pct)
    if err:
        return jsonify({"error": err}), 502

    spurt_list = sync_spurt_timestamps(spurt_list)
    now_iso = datetime.datetime.now().isoformat()
    if not market_open:
        with _spurt_eod_lock:
            _spurt_eod_cache[cache_key] = {
                "data": spurt_list,
                "source": source,
                "fetched_at": now_iso
            }

    return jsonify({
        "data":         spurt_list,
        "source":       source,
        "count":        len(spurt_list),
        "market_open":  market_open,
        "cache_source": "live" if market_open else "eod_cache",
        "data_as_of":   now_iso,
        "timestamp":    now_iso,
    })


@oi_spurt_bp.route("/commodity-list")
def api_commodity_list():
    """GET /api/oi/commodity-list
    Returns searchable MCX/NCO commodity contracts for the frontend search box.
    Isolated from equity path — zero impact on existing /spurt or /symbol routes.
    """
    try:
        kite = _get_kite()
    except RuntimeError as e:
        return jsonify({"commodities": [], "error": str(e)}), 401

    today = datetime.date.today()
    result = []
    # Load each exchange once — group by exchange to minimise API calls
    loaded = {}
    for sym in COMMODITY_SYMBOLS:
        exch = COMMODITY_EXCHANGE.get(sym)
        if not exch:
            continue
        if exch not in loaded:
            try:
                loaded[exch] = get_instruments(kite, exch)
            except Exception:
                loaded[exch] = []
        insts = loaded[exch]
        opts = [
            i for i in insts
            if i["name"] == sym
            and i["instrument_type"] in ("CE", "PE")
            and i.get("expiry", today) >= today
        ]
        expiries = sorted(set(i["expiry"] for i in opts))
        futs = [
            i for i in insts
            if i["name"] == sym
            and i["instrument_type"] == "FUT"
            and i.get("expiry", today) >= today
        ]
        near_fut = min(futs, key=lambda x: x["expiry"]) if futs else None
        token = near_fut.get("instrument_token", 0) if near_fut else (opts[0].get("instrument_token", 0) if opts else 0)
        expiry_val = str(expiries[0]) if expiries else (str(near_fut["expiry"]) if near_fut and near_fut.get("expiry") else "")
        if expiries or futs:
            result.append({
                "tradingsymbol": sym,
                "name":         COMMODITY_DISPLAY_NAMES.get(sym, sym),
                "expiry":       expiry_val,
                "exchange":     exch,
                "instrument_token": token,
            })
    return jsonify({"commodities": result})


@oi_spurt_bp.route("/symbol/<symbol>")
def api_symbol(symbol):
    """GET /api/oi/symbol/RELIANCE  →  full detail."""
    try:
        kite = _get_kite()
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 401

    sym = symbol.upper()
    force_refresh = request.args.get("force", "").lower() in ("1", "true", "yes")
    now_ts = time.time()
    # ── Commodity-aware session check ──────────────────────────────────────────
    # MCX/NCO session: 09:00–23:30 IST | Equity session: 09:15–15:40 IST
    mkt_open = (is_commodity_session_open()
                if sym in MCX_SYMBOLS or sym in NCO_SYMBOLS
                else is_market_hours())
    cache_ttl = 6.0 if mkt_open else 60.0

    if not force_refresh:
        with _oi_symbol_cache_lock:
            cached = _oi_symbol_cache.get(sym)
            if cached and (now_ts - cached.get("cached_at", 0)) < cache_ttl:
                return jsonify(cached["data"])

    ltp, price_change_pct, pivots, pivot_source, prev_close, open_gap_pct, perr = get_ltp_and_pivots(kite, sym)
    chain, expiry, futures_oi, futures_oi_prev, futures_ltp, futures_prev_close, cerr = get_option_chain(kite, sym)

    # Calculate Futures stats and Buildup (Layer 1)
    futures_price_chg_pct = 0.0
    futures_oi_chg_pct = 0.0
    futures_buildup = "–"
    futures_buildup_intraday = "–"
    open_price_chg_pct = 0.0

    if futures_oi > 0:
        if futures_prev_close > 0:
            futures_price_chg_pct = round(((futures_ltp - futures_prev_close) / futures_prev_close * 100), 2)
        if futures_oi_prev > 0:
            futures_oi_chg_pct = round(((futures_oi - futures_oi_prev) / futures_oi_prev * 100), 2)

        # BUG FIX: Do NOT use futures_ltp > futures_prev_close for price direction.
        # futures_prev_close falls back to futures_ltp when ohlc.close is missing,
        # making price direction always False — breaking Long Buildup and Short Covering.
        # Use price_change_pct from get_ltp_and_pivots() instead:
        #   - industry standard: spot LTP vs previous day's close (prev_close based)
        #   - computed with historical data fallback — never self-compares
        #   - already available at L1399, zero extra API calls
        spot_price_up = price_change_pct > 0
        futures_oi_up = futures_oi > futures_oi_prev

        # Matrix classification — applies asset-class noise filter before matrix
        # (0.05% Index, 0.08% Large Cap, 0.10% Mid Cap, 0.12% Small Cap)
        # Prevents low-volatility 1-paisa tick noise from flickering buildup direction.
        # BUG FIX: use price_change_pct (not futures_price_chg_pct which was 0.0
        # whenever futures_prev_close fell back to futures_ltp, masking all labels as Flat)
        if futures_oi_prev == 0 or futures_prev_close == 0:
            futures_buildup = "–"
        elif futures_oi == futures_oi_prev or abs(price_change_pct) <= get_layer1_noise_threshold(sym):
            futures_buildup = "Flat"
        elif futures_oi_up and spot_price_up:
            futures_buildup = "Long Buildup"
        elif futures_oi_up and not spot_price_up:
            futures_buildup = "Short Buildup"
        elif not futures_oi_up and not spot_price_up:
            futures_buildup = "Long Unwinding"
        elif not futures_oi_up and spot_price_up:
            futures_buildup = "Short Covering"

        # INTRADAY BUILDUP: vs Day Open (default display mode in Layer 1)
        # Derived from open_gap_pct already in scope — no extra API call needed.
        # open_gap_pct = (open_px - prev_close) / prev_close * 100
        # => implied_open = prev_close * (1 + open_gap_pct / 100)
        implied_open = prev_close * (1 + open_gap_pct / 100) if prev_close > 0 else 0.0
        open_price_chg_pct = round(((ltp - implied_open) / implied_open * 100), 2) if implied_open > 0 else 0.0
        spot_price_up_intraday = open_price_chg_pct > 0

        if futures_oi_prev == 0 or implied_open == 0:
            futures_buildup_intraday = "–"
        elif futures_oi == futures_oi_prev or abs(open_price_chg_pct) <= get_layer1_noise_threshold(sym):
            futures_buildup_intraday = "Flat"
        elif futures_oi_up and spot_price_up_intraday:
            futures_buildup_intraday = "Long Buildup"
        elif futures_oi_up and not spot_price_up_intraday:
            futures_buildup_intraday = "Short Buildup"
        elif not futures_oi_up and not spot_price_up_intraday:
            futures_buildup_intraday = "Long Unwinding"
        elif not futures_oi_up and spot_price_up_intraday:
            futures_buildup_intraday = "Short Covering"

    # Layer 1 Futures Buildup Elapsed Time Tracking
    b_since_ts, b_since_time, b_elapsed_sec, b_elapsed_str, b_gap_info = _track_layer1_buildup(sym, futures_buildup)

    # ── History & Checklist updates ──
    is_flat_futures = False
    futures_oi_change = 0
    basis_trend = "Flat"
    history = []
    
    if chain and ltp:
        with _spurt_lock:
            if sym not in _spurt_history:
                # Issue 10 FIX: cap dict at 100 symbols to prevent unbounded growth
                # on long-running servers where many F&O symbols get clicked over a session.
                if len(_spurt_history) >= 100:
                    _spurt_history.pop(next(iter(_spurt_history)))
                _spurt_history[sym] = []
            
            # ATM strike CE/PE detail for checklist steps
            atm_ce_oi = 0
            atm_pe_oi = 0
            atm_ce_ltp = 0
            atm_pe_ltp = 0
            chain_sorted = sorted(chain, key=lambda r: r["strike"])
            atm_idx      = min(range(len(chain_sorted)), key=lambda i: abs(chain_sorted[i]["strike"] - ltp))
            atm_row      = chain_sorted[atm_idx]
            atm_ce_oi    = atm_row["ce_oi"]
            atm_pe_oi    = atm_row["pe_oi"]
            atm_ce_ltp   = atm_row["ce_ltp"]
            atm_pe_ltp   = atm_row["pe_ltp"]

            tick = {
                "timestamp": time.time(),
                "futures_oi": futures_oi,
                "futures_ltp": futures_ltp,
                "spot_ltp": ltp,
                "atm_ce_oi": atm_ce_oi,
                "atm_pe_oi": atm_pe_oi,
                "atm_ce_ltp": atm_ce_ltp,
                "atm_pe_ltp": atm_pe_ltp,
                "strikes": {
                    r["strike"]: {
                        "ce_oi": r["ce_oi"], "ce_ltp": r["ce_ltp"],
                        "pe_oi": r["pe_oi"], "pe_ltp": r["pe_ltp"]
                    } for r in chain
                }
            }
            
            _spurt_history[sym].append(tick)
            if len(_spurt_history[sym]) > 4:
                _spurt_history[sym] = _spurt_history[sym][-4:]
            history = list(_spurt_history[sym])

        # Step 1: Flat Futures OI Gate
        if len(history) >= 3:
            fut_oi_ticks = [t["futures_oi"] for t in history[-3:]]
            # BUG 6 FIX: Time-gate flat-futures suppression to avoid session-open false positives.
            # First 3 ticks (≈45s) are identical simply because Kite OI hasn't moved yet.
            # Only suppress signals after 10 minutes have elapsed since the first history tick.
            elapsed_since_first = time.time() - history[0]["timestamp"]
            if len(set(fut_oi_ticks)) == 1 and elapsed_since_first >= 600:
                is_flat_futures = True
            futures_oi_change = history[-1]["futures_oi"] - history[-2]["futures_oi"]
        else:
            futures_oi_change = futures_oi - (futures_oi_prev or futures_oi)
            if futures_oi_prev and futures_oi == futures_oi_prev:
                is_flat_futures = True

        # Step 2: Basis Expansion/Contraction
        basis = futures_ltp - ltp
        prev_basis = history[-2]["futures_ltp"] - history[-2]["spot_ltp"] if len(history) >= 2 else basis
        if basis > prev_basis:
            basis_trend = "Expanding"
        elif basis < prev_basis:
            basis_trend = "Contracting"

        # Step 3: ATM Delta Bias & Step 4: ATM LTP Divergence Checklist Gates
        is_atm_consolidation = False
        is_atm_ce_writers_dominating = False
        is_atm_pe_writers_dominating = False
        if len(history) >= 2:
            prev_tick = history[-2]
            curr_tick = history[-1]
            atm_ce_oi_change = curr_tick["atm_ce_oi"] - prev_tick["atm_ce_oi"]
            atm_pe_oi_change = curr_tick["atm_pe_oi"] - prev_tick["atm_pe_oi"]
            atm_ce_ltp_change = curr_tick["atm_ce_ltp"] - prev_tick["atm_ce_ltp"]
            atm_pe_ltp_change = curr_tick["atm_pe_ltp"] - prev_tick["atm_pe_ltp"]

            # Step 3: Consolidation check (Threshold: difference less than noise floor)
            noise_limit = 25000 if (sym in INDEX_SYMBOLS) else 2000
            if abs(atm_ce_oi_change - atm_pe_oi_change) < (noise_limit * 0.5):
                is_atm_consolidation = True

            # Step 4: ATM LTP Divergence (Writers dominating CE or PE)
            if atm_ce_oi_change > 0 and atm_ce_ltp_change < 0:
                is_atm_ce_writers_dominating = True
            if atm_pe_oi_change > 0 and atm_pe_ltp_change < 0:
                is_atm_pe_writers_dominating = True

    max_pain = compute_max_pain_cached(sym, expiry, chain) if chain else None
    strikes  = top_strikes(chain, ltp) if chain else {"top_ce": [], "top_pe": [], "ce_wall": None, "pe_wall": None}

    # Build chain_data: ±10 strikes around ATM for the heatmap
    chain_data, straddle, atm_strike = [], None, None
    raw_slice = []
    pcr = None
    if chain and ltp:
        chain_sorted = sorted(chain, key=lambda r: r["strike"])
        atm_idx      = min(range(len(chain_sorted)), key=lambda i: abs(chain_sorted[i]["strike"] - ltp))
        atm_strike   = chain_sorted[atm_idx]["strike"]
        start        = max(0, atm_idx - 9)
        end          = min(len(chain_sorted), atm_idx + 10)
        raw_slice    = chain_sorted[start:end]
        pcr          = compute_pcr(raw_slice) if raw_slice else None

        def _bld(oi_chg, cur_ltp, prv_ltp):
            """4-way buildup classifier for per-strike chain_data rows."""
            if prv_ltp <= 0 or cur_ltp <= 0: return "–"
            if oi_chg == 0: return "Flat"

            pct_chg = (cur_ltp - prv_ltp) / prv_ltp
            THRESHOLD = 0.0025  # 0.25%, applied symmetrically

            if abs(pct_chg) <= THRESHOLD:
                return "Flat"  # price move too small to classify direction

            price_up = pct_chg > THRESHOLD
            oi_up    = oi_chg > 0

            if oi_up and price_up:      return "Long Buildup"
            if oi_up and not price_up:  return "Short Buildup"
            if not oi_up and price_up:  return "Short Covering"
            return "Long Unwinding"

        chain_data = []
        for row in raw_slice:
            chain_data.append({
                **row,
                "ce_buildup": _bld(row.get("ce_oi_chg", 0), row.get("ce_ltp", 0), row.get("ce_prev_ltp", 0)),
                "pe_buildup": _bld(row.get("pe_oi_chg", 0), row.get("pe_ltp", 0), row.get("pe_prev_ltp", 0)),
            })

        atm_row  = chain_sorted[atm_idx]
        straddle = round(atm_row["ce_ltp"] + atm_row["pe_ltp"], 2)
        if strikes is not None:
            strikes["atm_window_5"] = compute_atm_5_analysis(chain_sorted, atm_idx, ltp)

    # ── Retail Action & HAction Logic ──
    final_retail_action = ""
    final_h_action      = ""
    highest_conviction  = 0
    signal_source       = None
    h_action_source     = None
    _strike_actions     = {}  # {strike: {"CE": action, "PE": action}} — per-strike retail actions for heatmap

    errors = [e for e in [perr, cerr] if e]

    # FIX 2: Gap guard — significant overnight gaps re-price ALL options at open.
    # Comparing today's LTP to yesterday's ohlc.close is meaningless on gap days:
    # every CE above new LTP looks "Rising" and every PE below looks "Falling"
    # purely from the gap move, not intraday institutional action.
    # Threshold: 0.5% for indices (noisier, tighter), 0.75% for stocks.
    is_index_sym  = sym in INDEX_SYMBOLS
    gap_threshold = 0.5 if is_index_sym else 0.75
    gap_detected  = abs(open_gap_pct) >= gap_threshold
    if gap_detected:
        gap_dir = "up" if open_gap_pct > 0 else "down"
        errors.append(
            f"⚠ Gap-{gap_dir} day ({open_gap_pct:+.2f}%): "
            f"price/IV trends suppressed — signals based on OI momentum only"
        )

    # Minimum OI to treat a strike as institutional-scale (filters retail noise)
    min_sig_oi = 25_000 if is_index_sym else 2_000

    if chain and ltp and prev_close and expiry:
        # Parse expiry date
        try:
            exp_date = datetime.datetime.strptime(expiry, "%Y-%m-%d").date()
            T = trading_time_to_expiry(exp_date)
            r_rate = RISK_FREE_RATE
            
            # Calculate dynamic strike step size from option chain strikes
            strike_step = 50.0
            if chain and len(chain) >= 2:
                chain_sorted_all = sorted(chain, key=lambda r: r["strike"])
                strike_step = chain_sorted_all[1]["strike"] - chain_sorted_all[0]["strike"]
            elif ltp:
                strike_step = ltp * 0.01

            sorted_chain = sorted(chain, key=lambda x: abs(x['strike'] - ltp))
            for i, r_data in enumerate(sorted_chain):
                loc_str = "Close" if i <= 8 else "Far"
                is_above = r_data['strike'] >= ltp
                is_below = r_data['strike'] < ltp
                
                for opt_type in ('CE', 'PE'):
                    prefix = opt_type.lower()
                    opt_ltp      = r_data.get(f"{prefix}_ltp",      0)
                    opt_oi_chg   = r_data.get(f"{prefix}_oi_chg",   0)
                    opt_prev_ltp = r_data.get(f"{prefix}_prev_ltp", opt_ltp)  # ohlc.close from Kite
                    opt_prev_oi  = r_data.get(f"{prefix}_prev_oi",  0)
                    opt_oi       = r_data.get(f"{prefix}_oi",        0)  # absolute OI for size filter

                    if not opt_ltp: continue
                    # FIX 3 (part): skip strikes with insufficient OI (retail noise)
                    if opt_oi < min_sig_oi: continue

                    # IV — compare current vs prev-close (same as FNO Trap)
                    iv_curr = implied_vol(opt_ltp,      ltp,        r_data['strike'], T, r_rate, opt_type) if opt_ltp      > 0 else 0
                    iv_prev = implied_vol(opt_prev_ltp, prev_close, r_data['strike'], T, r_rate, opt_type) if opt_prev_ltp > 0 else 0
                    
                    # OI trend: ±2% dead-zone
                    # FIX 4: prev_oi==0 means a new/fresh strike. A large intraday OI buildup
                    # on a 0-baseline IS "Increasing" — previously silenced as "Flat".
                    if opt_prev_oi == 0:
                        oi_trend = "Increasing" if opt_oi_chg > 0 else "Flat"
                    else:
                        oi_trend = "Increasing" if opt_oi_chg > (opt_prev_oi * 0.02) else "Reducing" if opt_oi_chg < -(opt_prev_oi * 0.02) else "Flat"
                    
                    # Price trend: ±1% dead-zone (same as FNO Trap)
                    px_trend = "Rising" if opt_ltp > (opt_prev_ltp * 1.01) else "Falling" if opt_ltp < (opt_prev_ltp * 0.99) else "Flat"
                    if opt_prev_ltp == 0: px_trend = "Flat"

                    # IV trend: ±1% dead-zone
                    iv_trend = "Rising" if iv_curr > (iv_prev * 1.01) else "Falling" if iv_curr < (iv_prev * 0.99) else "Flat"
                    if iv_prev == 0: iv_trend = "Flat"

                    # FIX 2 (apply): suppress px/iv trends on significant gap days
                    if gap_detected:
                        px_trend = "Flat"
                        iv_trend = "Flat"
                    
                    # Calculate OI Velocity from tick history
                    oi_velocity = "Flat"
                    strike = r_data["strike"]
                    if len(history) >= 3:
                        h_st = [h["strikes"].get(strike, {}).get(f"{prefix}_oi", opt_oi) for h in history[-3:]]
                        chg_t0 = h_st[2] - h_st[1]
                        chg_t1 = h_st[1] - h_st[0]
                        if chg_t0 > chg_t1 and chg_t0 > 0:
                            oi_velocity = "Accelerating"
                        elif chg_t0 < chg_t1 and chg_t0 > 0:
                            oi_velocity = "Decelerating"
                        elif chg_t1 > 0 and chg_t0 < 0:
                            oi_velocity = "Reversing"
                        elif chg_t0 < 0 and chg_t1 < 0:
                            oi_velocity = "Reducing"

                    # Calculate strike proximity dynamically based on dynamic strike step size
                    dist = abs(strike - ltp)
                    if dist <= 0.5 * strike_step:
                        loc_str = "At Wall Zone"
                    elif dist <= 2.5 * strike_step:
                        loc_str = "Testing"
                    else:
                        loc_str = "Approaching"

                    action = ""
                    h_action = ""

                    # ── Evaluate Checklist Gates & Scenario Matrix ──
                    if is_flat_futures:
                        action = "IGNORE"
                        h_action = "❌ IGNORE — No institutional flow"
                    elif loc_str == "At Wall Zone":
                        action = "IGNORE"
                        h_action = "❌ NO ENTRY — At Wall/Floor Zone"
                    else:
                        # High Conviction Institutional H-Action Logic
                        # 1. ★★★★★ CE BUY (Breakout)
                        if opt_type == 'CE' and oi_trend == "Reducing" and px_trend == "Rising" and futures_oi_change > 0 and ltp >= strike:
                            h_action = "★★★★★ CE BUY"
                        # 2. ★★★★★ PE BUY (Breakdown)
                        elif opt_type == 'PE' and oi_trend == "Reducing" and px_trend == "Rising" and futures_oi_change > 0 and ltp <= strike:
                            h_action = "★★★★★ PE BUY"
                        # 3. ★★★★★ CE BUY Preemptive
                        elif opt_type == 'CE' and oi_trend == "Reducing" and px_trend in ("Rising", "Flat") and loc_str == "Testing" and is_above and futures_oi_change > 0:
                            h_action = "★★★★★ CE BUY Preemptive"
                        # 4. ★★★★★ PE BUY Preemptive
                        elif opt_type == 'PE' and oi_trend == "Reducing" and px_trend in ("Rising", "Flat") and loc_str == "Testing" and is_below and futures_oi_change > 0:
                            h_action = "★★★★★ PE BUY Preemptive"
                        # 5. ★★★★ CE BUY
                        elif opt_type == 'CE' and oi_trend == "Increasing" and px_trend == "Rising" and futures_oi_change > 0 and loc_str == "Testing" and is_above:
                            h_action = "★★★★ CE BUY"
                        # 6. ★★★★ PE BUY
                        elif opt_type == 'PE' and oi_trend == "Increasing" and px_trend == "Rising" and futures_oi_change > 0 and loc_str == "Testing" and is_below:
                            h_action = "★★★★ PE BUY"
                        # 7. ⭐⭐⭐ PREPARE for CE BUY
                        elif opt_type == 'CE' and oi_trend == "Increasing" and px_trend == "Falling" and oi_velocity == "Decelerating" and loc_str == "Testing" and is_above:
                            h_action = "⭐⭐⭐ PREPARE for CE BUY"
                        # 8. ⭐⭐⭐ PREPARE for PE BUY
                        elif opt_type == 'PE' and oi_trend == "Increasing" and px_trend == "Falling" and oi_velocity == "Decelerating" and loc_str == "Testing" and is_below:
                            h_action = "⭐⭐⭐ PREPARE for PE BUY"
                        # 9. ⭐⭐⭐ WAIT — Floor/Wall forming
                        elif opt_type == 'CE' and oi_trend == "Increasing" and oi_velocity == "Accelerating" and px_trend == "Falling" and loc_str == "Approaching":
                            h_action = "⭐⭐⭐ WAIT — Floor/Wall forming"
                        elif opt_type == 'PE' and oi_trend == "Increasing" and oi_velocity == "Accelerating" and px_trend == "Falling" and loc_str == "Approaching":
                            h_action = "⭐⭐⭐ WAIT — Floor/Wall forming"

                        # ── Apply Advanced Checklist Step 3 & Step 4 Gates ──
                        if "BUY" in h_action:
                            # Step 3: ATM consolidation check
                            if is_atm_consolidation:
                                h_action = "⚠️ CONSOLIDATION — Strike OI Bias Neutral"
                            # Step 4: ATM LTP divergence check (Writers dominating)
                            elif opt_type == 'CE' and is_atm_ce_writers_dominating:
                                h_action = "⚠️ WAIT — Call Writers Dominating ATM"
                            elif opt_type == 'PE' and is_atm_pe_writers_dominating:
                                h_action = "⚠️ WAIT — Put Writers Dominating ATM"
                            else:
                                # Step 2 (Gap 3): Apply position sizing scaling based on basis expansion
                                size_tag = " (Full Size)"
                                if basis_trend == "Flat":
                                    size_tag = " (Half Size — Flat Basis)"
                                elif basis_trend == "Contracting":
                                    size_tag = " (Quarter Size — Contracting Basis)"
                                h_action += size_tag

                        # Retail Action Logic
                        if opt_type == 'CE':
                            if oi_trend == "Increasing" and px_trend == "Falling" and iv_trend == "Falling":
                                action = "WAIT (Building wall)" if is_above else "PE BUY"
                            elif oi_trend == "Increasing" and px_trend == "Rising" and iv_trend == "Rising":
                                action = "CE BUY"
                            elif oi_trend == "Reducing" and px_trend == "Rising" and iv_trend == "Rising":
                                action = "CE BUY" if is_above else "IGNORE"
                            elif oi_trend == "Flat" and px_trend == "Rising" and iv_trend == "Rising":
                                action = "WAIT"
                        elif opt_type == 'PE':
                            if oi_trend == "Increasing" and px_trend == "Falling" and iv_trend == "Falling":
                                action = "WAIT (Building floor)" if is_below else "CE BUY"
                            elif oi_trend == "Increasing" and px_trend == "Rising" and iv_trend == "Rising":
                                action = "PE BUY"
                            elif oi_trend == "Reducing" and px_trend == "Rising" and iv_trend == "Rising":
                                action = "PE BUY" if is_below else "IGNORE"
                            elif oi_trend == "Flat" and px_trend == "Rising" and iv_trend == "Rising":
                                action = "WAIT"

                    # Resolve Conviction Precedence
                    conviction_score = 0
                    if "★★★★★" in h_action: conviction_score = 5
                    elif "★★★★" in h_action: conviction_score = 4
                    elif "⭐⭐⭐" in h_action: conviction_score = 3
                    elif "WAIT — " in h_action or "CONSOLIDATION" in h_action: conviction_score = 2
                    elif "NO ENTRY" in h_action: conviction_score = 2
                    elif "IGNORE" in h_action: conviction_score = 1

                    if action and "IGNORE" not in action and not final_retail_action:
                        final_retail_action = action
                        signal_source = {"strike": strike, "oi": opt_oi, "side": opt_type}

                    # Store per-strike action for heatmap column
                    _strike_actions.setdefault(strike, {})[opt_type] = action if action and "IGNORE" not in action else ""

                    if h_action and conviction_score > highest_conviction:
                        highest_conviction = conviction_score
                        final_h_action = h_action
                        h_action_source = {"strike": strike, "oi": opt_oi, "side": opt_type}
        except Exception as e:
            errors.append(f"Action calc err: {e}")

    # BUG 2 FIX: Resolve wall buildup from the full chain, not just the top-5 list.
    def _wall_buildup(row, side):
        if not row:
            return "\u2013"
        oi_chg = row.get(f"{side}_oi_chg", 0)
        _ltp   = row.get(f"{side}_ltp",      0) or 0
        _prev  = row.get(f"{side}_prev_ltp", _ltp) or _ltp
        price_up = _ltp > (_prev * 1.005) if _prev > 0 else False
        if   oi_chg > 0 and price_up:  return "Long Buildup"
        elif oi_chg > 0:               return "Short Buildup"
        elif oi_chg < 0 and price_up:  return "Short Covering"
        elif oi_chg < 0:               return "Long Unwinding"
        return "\u2013"

    top_ce_list = strikes.get("top_ce", [])
    top_pe_list = strikes.get("top_pe", [])
    ce_wall_strike = strikes.get("ce_wall")   # highest OI CE at/above LTP (actual resistance wall)
    pe_wall_strike = strikes.get("pe_wall")   # highest OI PE at/below LTP (actual support wall)

    ce_wall_row     = next((r for r in chain if r["strike"] == ce_wall_strike), None)
    pe_wall_row     = next((r for r in chain if r["strike"] == pe_wall_strike), None)
    ce_wall_buildup = _wall_buildup(ce_wall_row, "ce")
    pe_wall_buildup = _wall_buildup(pe_wall_row, "pe")

    # Enrich chain_data with per-strike actions captured from retail action loop
    for row in chain_data:
        s = row["strike"]
        row["ce_action"] = _strike_actions.get(s, {}).get("CE", "")
        row["pe_action"] = _strike_actions.get(s, {}).get("PE", "")

    # ── F&O Synergy Profile (7-Profile Master Combination Matrix) ──
    synergy_profile = "Mixed Flow (No Setup)"
    synergy_action  = "WAIT"

    f_b = futures_buildup
    ce_b = ce_wall_buildup
    pe_b = pe_wall_buildup
    
    if f_b == "Long Buildup" and ce_b == "Short Covering" and pe_b == "Short Buildup":
        synergy_profile = "🟢 Bull-Lock (Full Bullish Harmony)"
        synergy_action = "CALL BUY (At Next Strike)"
    elif f_b == "Short Buildup" and ce_b == "Short Buildup" and pe_b == "Short Covering":
        synergy_profile = "🔴 Bear-Lock (Full Bearish Harmony)"
        synergy_action = "PUT BUY (At Next Strike)"
    elif f_b == "Short Covering" and ce_b == "Short Covering" and pe_b == "Short Buildup":
        synergy_profile = "⚡ V-Squeeze (Fast Intraday Rally)"
        synergy_action = "FAST CALL BUY (Scalp Only)"
    elif f_b == "Long Unwinding" and ce_b == "Short Buildup" and pe_b == "Short Covering":
        synergy_profile = "💀 Floor Collapse (Panic Flush)"
        synergy_action = "PUT BUY / EXIT LONGS IMMEDIATELY"
    elif f_b == "Long Buildup" and ce_b == "Short Buildup" and pe_b == "Long Unwinding":
        synergy_profile = "🟡 Institutional Trap (Ceiling Exhaustion)"
        synergy_action = "BOOK PROFIT ON CALLS / HOLD CASH"
    elif f_b == "Short Buildup" and ce_b == "Long Unwinding" and pe_b == "Short Buildup":
        synergy_profile = "🪤 Bear Trap (Floor Holding)"
        # Issue 11 FIX: Bear Trap = floor holding → bullish reversal expected.
        # "SELL PUTS" was wrong (contradicts the trap definition — floor is holding).
        synergy_action = "CE BUY / Avoid Selling Puts"
    elif (f_b in ("Flat", "–") or is_flat_futures) and ce_b == "Short Buildup" and pe_b == "Short Buildup":
        synergy_profile = "🔁 Range Lock (Institutional Pinning)"
        synergy_action = "SELL STRADDLE or STRANGLE"

    if pivot_source == "today_ohlc":
        errors.append("⚠ Pivot: using today's OHLC (prev-day data unavailable)")

    # Pattern engine removed — pattern_type/pattern_signal no longer served
    pattern_data = {}

    # Lazy-trigger expired contract housekeeping
    global _housekeeping_done
    if not _housekeeping_done:
        with _housekeeping_lock:
            if not _housekeeping_done:
                try:
                    from oi_transition_engine import run_housekeeping
                    threading.Thread(target=run_housekeeping, daemon=True).start()
                except Exception as ex:
                    errors.append(f"Housekeeping init error: {ex}")
                _housekeeping_done = True

    # Calculate State Transition Conviction
    transition_data = None
    if chain and expiry and ltp:
        try:
            from oi_transition_engine import process_symbol_transitions
            # Suppress/dampen during major volatility events if needed
            event_dates = [] 
            transition_data = process_symbol_transitions(sym, chain, expiry, ltp, iv_event_windows=event_dates)
        except Exception as ex:
            errors.append(f"Transition Conviction engine error: {ex}")

    # Calculate Straddle / Dual-Side Addition Analysis
    dual_side_analysis = None
    if chain and ltp and atm_strike:
        # Find ATM strike row
        atm_row = next((r for r in chain if r["strike"] == atm_strike), None)
        if atm_row:
            ce_oi_chg_pct = atm_row.get("ce_oi_eod_chg_pct", 0.0)
            pe_oi_chg_pct = atm_row.get("pe_oi_eod_chg_pct", 0.0)
            
            ce_ltp = atm_row.get("ce_ltp", 0.0)
            ce_prev = atm_row.get("ce_prev_ltp", ce_ltp)
            ce_prem_chg = ((ce_ltp - ce_prev) / ce_prev * 100) if ce_prev > 0 else 0.0
            
            pe_ltp = atm_row.get("pe_ltp", 0.0)
            pe_prev = atm_row.get("pe_prev_ltp", pe_ltp)
            pe_prem_chg = ((pe_ltp - pe_prev) / pe_prev * 100) if pe_prev > 0 else 0.0
            
            # Determine thresholds based on asset class
            # Issue 12 FIX: Widen index spot_threshold on expiry day.
            # Expiry opening gaps/auction volatility routinely exceed 0.20% and would
            # force TRENDING state all morning — suppressing the RANGE_PINNING /
            # VOL_COILING signals that are most actionable precisely on expiry day.
            # Uses the actual nearest-expiry date (already in scope) so each symbol
            # auto-detects its own correct expiry day (Tue/Wed/Thu/Mon as applicable).
            sym_upper = sym.upper()
            try:
                _today_str = str(datetime.date.today())
                is_expiry_day = bool(expiry and str(expiry)[:10] == _today_str)
            except Exception:
                is_expiry_day = False

            if sym_upper in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX", "NIFTYIT", "NIFTYNXT50"):
                spot_threshold = 0.35 if is_expiry_day else 0.20   # wider on expiry day to avoid false TRENDING
                oi_add_threshold = 3.0  # 3.0% daily OI increase
            elif sym_upper in ("RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "ITC", "SBIN", "LT", "AXISBANK", "MARUTI", "HINDUNILVR", "KOTAKBANK", "TATASTEEL", "M&M", "TRENT"):
                spot_threshold = 0.30   # 0.30% daily spot change
                oi_add_threshold = 5.0  # 5.0% daily OI increase
            else:
                spot_threshold = 0.40   # 0.40% daily spot change
                oi_add_threshold = 5.0  # 5.0% daily OI increase

            dual_side_analysis = classify_dual_side_addition(
                ce_oi_chg=ce_oi_chg_pct,
                pe_oi_chg=pe_oi_chg_pct,
                ce_prem_chg=ce_prem_chg,
                pe_prem_chg=pe_prem_chg,
                spot_pct_chg=price_change_pct,
                spot_threshold=spot_threshold,
                oi_add_threshold=oi_add_threshold
            )
            
    # Default to "Not live" if it couldn't be derived (e.g. out of market hours or chain is empty)
    if not dual_side_analysis:
        dual_side_analysis = {
            "state": "Not live",
            "signal": "Not live",
            "bias": "Not live"
        }

    now_iso = datetime.datetime.now().isoformat()
    mkt_open = (is_commodity_session_open()
                if sym in MCX_SYMBOLS or sym in NCO_SYMBOLS
                else is_market_hours())  # commodity-aware — MCX 09:00–23:30, equity 09:15–15:40

    res_data = {
        "symbol":             sym,
        "ltp":                ltp,
        "price_change_pct":   price_change_pct,  # accurate % from Kite net_change/prev_close
        "expiry":             expiry,
        "pivots":             pivots,
        "pivot_source":       pivot_source,
        "max_pain":           max_pain,
        "pcr":                pcr,
        "strikes":            strikes,
        "chain_data":         chain_data,
        "straddle":           straddle,
        "atm":                atm_strike,
        "dual_side_analysis": dual_side_analysis,
        "retail_action":    final_retail_action or "WAIT (No clear setup)",
        "h_action":         final_h_action,
        "signal_source":    signal_source,    # {strike, oi, side} — which strike fired retail action
        "h_action_source":  h_action_source,  # {strike, oi, side} — which strike fired h_action
        "synergy_profile":  synergy_profile,
        "synergy_action":   synergy_action,
        "gap_detected":     gap_detected,
        "is_index":         sym in INDEX_SYMBOLS,
        "errors":           errors,
        "market_open":      mkt_open,
        "cache_source":     "live" if mkt_open else "eod_cache",
        "data_as_of":       now_iso,
        "timestamp":        now_iso,
        "transition_conviction": transition_data,
        
        # LAYER 1 INTEGRATION: Live Futures Metadata
        "futures_data": {
            "ltp": futures_ltp,
            "prev_close": futures_prev_close,
            "price_change_pct": futures_price_chg_pct,
            "oi": futures_oi,
            "oi_prev": futures_oi_prev,
            "oi_change_pct": futures_oi_chg_pct,
            "buildup": futures_buildup,
            "buildup_intraday": futures_buildup_intraday,
            "open_price_chg_pct": open_price_chg_pct,
            "buildup_since_ts": b_since_ts,
            "buildup_since_time": b_since_time,
            "buildup_elapsed_sec": b_elapsed_sec,
            "buildup_elapsed_str": b_elapsed_str,
            "buildup_gap_info": b_gap_info
        }
    }

    with _oi_symbol_cache_lock:
        if len(_oi_symbol_cache) >= 150:
            # Pop oldest entry if dictionary grows
            _oi_symbol_cache.pop(next(iter(_oi_symbol_cache)))
        _oi_symbol_cache[sym] = {
            "cached_at": time.time(),
            "data": res_data
        }

    return jsonify(res_data)


# ── F&O Synergy Scan REST Endpoint ────────────────────────────────────────────
@oi_spurt_bp.route("/synergy-scan")
def synergy_scan():
    """
    Returns current in-memory synergy scan state from the WebSocket-driven scanner.
    Used for initial page load and as a fallback when Socket.IO is unavailable.

    Query params:
      ?alerts_only=true  — return only BUY-class profiles (default: false)
    """
    try:
        from server import lazy_start_synergy_scanner
        lazy_start_synergy_scanner()
    except Exception as e:
        logging.error(f"Failed to lazy start Synergy Scanner: {e}")

    try:
        from synergy_scanner import get_synergy_results, get_buy_alerts, get_cpr_cross_alerts
        alerts_only = request.args.get("alerts_only", "false").lower() == "true"
        data = get_buy_alerts() if alerts_only else get_synergy_results()

        # Sort: BUY signals first, then by symbol alphabetically
        sorted_rows = sorted(
            data.values(),
            key=lambda x: (0 if x.get("is_buy_signal") else 1, x.get("symbol", ""))
        )

        return jsonify({
            "ok":          True,
            "count":       len(sorted_rows),
            "alerts":      len([r for r in sorted_rows if r.get("is_buy_signal")]),
            "results":     sorted_rows,
            "cpr_alerts":  get_cpr_cross_alerts(),
            "timestamp":   datetime.datetime.now().isoformat(),
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "results": []}), 500


# ── Gemini AI OI Heatmap Analysis ──────────────────────────────────────────────
import os
import logging

@oi_spurt_bp.route("/symbol/<symbol>/ai-analyze", methods=["POST"])
def ai_analyze_heatmap(symbol):
    """
    Analyzes the OI Chain Heatmap for a given symbol using Gemini AI.

    Request body (JSON):
        chain_data  : list of strike rows (same shape as api_symbol response)
        pcr         : float  — overall put-call ratio
        spot        : float  — current spot price (LTP)
        max_pain    : float  — computed max pain strike
        straddle    : float  — ATM straddle premium
        expiry      : str    — nearest expiry date string
        atm         : float  — ATM strike

    Returns:
        { ok: true, analysis: "<markdown string>" }
    """
    import json as _json

    # ── Read API key from environment ──
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        return jsonify({
            "ok": False,
            "error": "GEMINI_API_KEY not set in .env — please add your key from https://aistudio.google.com/apikey"
        }), 400

    # ── Parse request ──
    body       = request.get_json(force=True) or {}
    chain_data = body.get("chain_data", [])
    pcr        = body.get("pcr")
    spot       = body.get("spot")
    max_pain   = body.get("max_pain")
    straddle   = body.get("straddle")
    expiry     = body.get("expiry", "–")
    atm        = body.get("atm")

    if not chain_data:
        return jsonify({"ok": False, "error": "chain_data is empty. Load the heatmap first."}), 400

    # ── Build prompt table ──
    # Sort descending by strike (same as heatmap display)
    sorted_chain = sorted(chain_data, key=lambda r: r.get("strike", 0), reverse=True)

    header = "| Strike | CE OI | CE ΔOI | CE Buildup | CE LTP | PE LTP | PE ΔOI | PE Buildup | PE OI | PCR |"
    divider = "|--------|-------|--------|------------|--------|--------|--------|------------|-------|-----|"
    rows = []
    for r in sorted_chain:
        strike   = r.get("strike", 0)
        atm_flag = " ◄ATM" if strike == atm else ""
        mp_flag  = " ◄MAXPAIN" if strike == max_pain else ""
        label    = f"{int(strike)}{atm_flag}{mp_flag}"
        ce_oi    = f"{r.get('ce_oi', 0):,}"
        ce_doi   = f"{r.get('ce_oi_chg', 0):+,}"
        ce_build = r.get("ce_buildup", "–")
        ce_ltp   = f"₹{r.get('ce_ltp', 0):.1f}"
        pe_ltp   = f"₹{r.get('pe_ltp', 0):.1f}"
        pe_doi   = f"{r.get('pe_oi_chg', 0):+,}"
        pe_build = r.get("pe_buildup", "–")
        pe_oi    = f"{r.get('pe_oi', 0):,}"
        strike_pcr = r.get("strike_pcr")
        pcr_str  = f"{strike_pcr:.2f}" if strike_pcr is not None else "–"
        rows.append(f"| {label} | {ce_oi} | {ce_doi} | {ce_build} | {ce_ltp} | {pe_ltp} | {pe_doi} | {pe_build} | {pe_oi} | {pcr_str} |")

    table = "\n".join([header, divider] + rows)

    system_prompt = (
        "You are an expert Indian derivatives market analyst specializing in NSE F&O options chain analysis. "
        "Provide concise, actionable insights. Use markdown formatting with clear section headers. "
        "Be specific about strike levels. Keep total response under 400 words."
    )

    user_prompt = f"""Analyze the following NSE F&O Options Chain Heatmap for **{symbol.upper()}** and provide a structured analysis:

**Key Metrics:**
- Spot Price: ₹{spot if spot else '–'}
- Overall PCR: {f"{pcr:.3f}" if pcr else '–'}
- Max Pain: ₹{int(max_pain) if max_pain else '–'}
- ATM Strike: ₹{int(atm) if atm else '–'}
- ATM Straddle Premium: ₹{f"{straddle:.1f}" if straddle else '–'}
- Expiry: {expiry}

**Options Chain Heatmap:**
{table}

**Provide analysis in exactly this structure:**

## 🎯 Overall Bias
[Bullish / Bearish / Neutral] — one sentence reasoning based on PCR and OI distribution.

## 📊 Key OI Observations
- [2–3 bullet points: where major CE/PE writing is concentrated, max OI strikes]

## 🛡️ Support & Resistance
- **Resistance:** [Strike] — [reason]
- **Support:** [Strike] — [reason]

## ⚠️ Max Pain vs Spot
[Implication: Is spot above/below max pain? What does it mean for expiry?]

## 🚨 Squeeze Risk Zones
[Any strikes with heavy short OI at risk of squeeze — or "None identified"]

## ✅ Session Bias
[1 actionable line: what a trader should lean towards this session]"""

    # ── Call Gemini ──
    try:
        from google import genai as gai
        from google.genai import types as gai_types

        client = gai.Client(api_key=api_key)
        
        # Try gemini-3.5-flash first (success on free quota), fallback to 3.1-flash-lite
        models_to_try = ["gemini-3.5-flash", "gemini-3.1-flash-lite"]
        resp = None
        last_err = None

        for model in models_to_try:
            try:
                logging.info(f"[AI-HEATMAP] Attempting Gemini call with model: {model}")
                resp = client.models.generate_content(
                    model=model,
                    contents=user_prompt,
                    config=gai_types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=0.2,
                        max_output_tokens=1024,
                    ),
                )
                if resp and resp.text:
                    logging.info(f"[AI-HEATMAP] Success using {model}. Response length: {len(resp.text)} chars")
                    return jsonify({"ok": True, "symbol": symbol.upper(), "analysis": resp.text.strip()})
            except Exception as e:
                logging.warning(f"[AI-HEATMAP] Model {model} failed: {str(e)}")
                last_err = e
                continue

        # If all models fail
        raise last_err if last_err else Exception("All models failed to respond")

    except ImportError:
        return jsonify({"ok": False, "error": "google-genai not installed. Run: pip install google-genai"}), 500
    except Exception as e:
        logging.error(f"[AI-HEATMAP] Gemini error: {str(e)}")
        return jsonify({"ok": False, "error": f"Gemini API error: {str(e)}"}), 500


# ── OI% Milestone Timeline — Kite 1-min Candle Based ──────────────────────────
# Cache: keyed by (symbol, date_str), TTL 120 seconds
_oi_timeline_cache = {}   # { (symbol, date_str): {"ts": float, "data": dict} }
_oi_timeline_cache_lock = threading.Lock()
_OI_TIMELINE_TTL = 120    # seconds

# In-memory cache for aggregate Option Chain totals (CE vs PE OI change & spot)
_option_totals_cache = {}  # { symbol: {"ts": float, "data": dict} }
_option_totals_lock = threading.Lock()

def _get_option_totals(kite, symbol):
    """Compute aggregate CE and PE OI change% for symbol across active strikes."""
    now = time.time()
    with _option_totals_lock:
        cached = _option_totals_cache.get(symbol)
        if cached and (now - cached["ts"]) < 60:
            return cached["data"]

    try:
        rows, expiry, fut_oi, fut_prev, fut_ltp, fut_close, err = get_option_chain(kite, symbol)
        if rows:
            total_ce_oi = sum(r.get("ce_oi", 0) for r in rows)
            total_pe_oi = sum(r.get("pe_oi", 0) for r in rows)
            total_ce_prev = sum(r.get("ce_prev_oi", 0) for r in rows)
            total_pe_prev = sum(r.get("pe_prev_oi", 0) for r in rows)

            ce_pct = round(((total_ce_oi - total_ce_prev) / total_ce_prev * 100.0), 2) if total_ce_prev > 0 else 0.0
            pe_pct = round(((total_pe_oi - total_pe_prev) / total_pe_prev * 100.0), 2) if total_pe_prev > 0 else 0.0
            pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0

            dominant = "PE" if pe_pct > ce_pct else ("CE" if ce_pct > pe_pct else "NEUTRAL")

            res = {
                "ce_oi_pct": ce_pct,
                "pe_oi_pct": pe_pct,
                "ce_oi": total_ce_oi,
                "pe_oi": total_pe_oi,
                "pcr": pcr,
                "dominant_side": dominant,
                "fut_ltp": fut_ltp
            }
            with _option_totals_lock:
                _option_totals_cache[symbol] = {"ts": now, "data": res}
            return res
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"[OptionTotals] Failed for {symbol}: {e}")

    return {"ce_oi_pct": 0.0, "pe_oi_pct": 0.0, "ce_oi": 0, "pe_oi": 0, "pcr": 1.0, "dominant_side": "NEUTRAL", "fut_ltp": 0.0}


def _elapsed_from_open(snap_time_str, market_open_dt):
    """Return minutes elapsed from market_open_dt to snap_time_str (HH:MM am/pm).
    Returns None if parsing fails."""
    if not snap_time_str:
        return None
    for fmt in ("%I:%M %p", "%I:%M:%S %p"):
        try:
            t = datetime.datetime.strptime(snap_time_str.upper(), fmt)
            combined = market_open_dt.replace(hour=t.hour, minute=t.minute, second=t.second)
            return max(0, int((combined - market_open_dt).total_seconds() / 60))
        except Exception:
            pass
    return None


def _find_futures_contracts(symbol):
    """Return (active_token, active_symbol, is_expiry_day, expiring_token, expiring_symbol)
    Queries instruments table in tradesignal_cache.db.
    If today is an expiry day for near contract:
      - active = next month contract (rollover where real new OI builds up, covering all milestones)
      - expiring = today's expiring contract (unwinding)
      - is_expiry_day = True
    Otherwise:
      - active = near contract
      - expiring = None
      - is_expiry_day = False
    """
    today_str = datetime.date.today().isoformat()
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        # Check if there is an expiring contract today
        expiring_row = conn.execute("""
            SELECT instrument_token, tradingsymbol, expiry
            FROM instruments
            WHERE exchange = 'NFO' AND instrument_type = 'FUT' AND name = ? AND expiry = ?
            LIMIT 1
        """, (symbol, today_str)).fetchone()

        # Get next active contract (expiry > today)
        next_row = conn.execute("""
            SELECT instrument_token, tradingsymbol, expiry
            FROM instruments
            WHERE exchange = 'NFO' AND instrument_type = 'FUT' AND name = ? AND expiry > ?
            ORDER BY expiry ASC
            LIMIT 1
        """, (symbol, today_str)).fetchone()

        conn.close()

        if expiring_row and next_row:
            return (int(next_row["instrument_token"]), next_row["tradingsymbol"],
                    True, int(expiring_row["instrument_token"]), expiring_row["tradingsymbol"])
        elif next_row:
            return (int(next_row["instrument_token"]), next_row["tradingsymbol"], False, None, None)
        elif expiring_row:
            return (int(expiring_row["instrument_token"]), expiring_row["tradingsymbol"], True, None, None)
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"[OITimeline] Instrument lookup failed for {symbol}: {e}")
    return None, None, False, None, None


def _find_nearest_futures_token(symbol):
    token, sym, _, _, _ = _find_futures_contracts(symbol)
    return token, sym


@oi_spurt_bp.route("/oi-timeline")
def oi_timeline():
    """
    Returns the OI% milestone timeline for a symbol using Kite 1-min historical candles.

    For each candle: oi_pct = (candle.oi - baseline_oi) / baseline_oi * 100
    baseline_oi = first candle of session (9:15 AM) = prev day close OI.
    Finds the FIRST candle where each integer 1% milestone was crossed.
    Result is cached per (symbol, date) for 120 seconds.

    Query params:
        symbol  : e.g. AXISBANK
        date    : YYYY-MM-DD  (defaults to today)

    Response:
        {
          success: true,
          symbol: "AXISBANK",
          date: "2026-11-23",
          baseline_oi: 36500000,
          baseline_pct: 0.0,
          current_pct: 6.1,
          milestones: [
            { milestone: 1, crossed_at: "09:31 am", elapsed_min: 16, oi_pct: 1.3 },
            { milestone: 2, crossed_at: "09:48 am", elapsed_min: 33, oi_pct: 2.1 },
            ...
          ]
        }
    """
    import logging
    log = logging.getLogger(__name__)

    symbol = (request.args.get("symbol") or "").strip().upper()
    date_str = (request.args.get("date") or "").strip()
    source = (request.args.get("source") or "kite").strip().lower()

    if not symbol:
        return jsonify({"success": False, "error": "symbol is required"}), 400
    if not date_str:
        date_str = datetime.date.today().isoformat()

    # Pre-fetch aggregate Option Chain breakdown (CE vs PE OI change, PCR, Spot/Fut LTP)
    kite_inst = _get_kite()
    opt_totals = _get_option_totals(kite_inst, symbol)

    # ── Tier 1: In-memory cache (0ms, 120s TTL) ───────────────────────────────
    cache_key = (symbol, date_str, source)
    with _oi_timeline_cache_lock:
        cached = _oi_timeline_cache.get(cache_key)
        if cached and (time.time() - cached["ts"]) < _OI_TIMELINE_TTL:
            return jsonify(cached["data"])

    # ── ENGINE BRANCH 1: Pure NSE OI Spurt Timeline (source=nse) ─────────────
    if source == "nse":
        try:
            target_date = datetime.date.fromisoformat(date_str)
            MARKET_OPEN_DT = datetime.datetime.combine(target_date, datetime.time(9, 15))
            conn = sqlite3.connect(DB_PATH)
            conn.row_factory = sqlite3.Row

            # Read session state (baseline, latest total, delta)
            state_row = conn.execute("""
                SELECT base_oi_pct, curr_oi_pct, delta_oi_pct
                FROM oi_spurt_session_state
                WHERE date = ? AND symbol = ?
            """, (date_str, symbol)).fetchone()

            # Read recorded chronological snapshots
            tl_rows = conn.execute("""
                SELECT snapshot_time, snapshot_ts, curr_oi_pct, delta_pct, ce_oi_pct, pe_oi_pct, spot_ltp
                FROM nse_oi_spurt_timeline
                WHERE date = ? AND symbol = ?
                ORDER BY snapshot_ts ASC
            """, (date_str, symbol)).fetchall()

            conn.close()

            milestones = []
            for r in tl_rows:
                elapsed = _elapsed_from_open(r["snapshot_time"], MARKET_OPEN_DT)
                r_keys = r.keys()
                ce_val = round(float(r["ce_oi_pct"]), 2) if ("ce_oi_pct" in r_keys and r["ce_oi_pct"] is not None and r["ce_oi_pct"] != 0.0) else opt_totals.get("ce_oi_pct")
                pe_val = round(float(r["pe_oi_pct"]), 2) if ("pe_oi_pct" in r_keys and r["pe_oi_pct"] is not None and r["pe_oi_pct"] != 0.0) else opt_totals.get("pe_oi_pct")
                spot_val = round(float(r["spot_ltp"]), 2) if ("spot_ltp" in r_keys and r["spot_ltp"] is not None and r["spot_ltp"] != 0.0) else opt_totals.get("fut_ltp")
                milestones.append({
                    "milestone": round(float(r["curr_oi_pct"]), 1),
                    "crossed_at": r["snapshot_time"],
                    "elapsed_min": elapsed,
                    "oi_pct": round(float(r["curr_oi_pct"]), 2),
                    "delta_pct": round(float(r["delta_pct"]), 2),
                    "ce_oi_pct": ce_val,
                    "pe_oi_pct": pe_val,
                    "spot_ltp": spot_val
                })

            base_pct = float(state_row["base_oi_pct"]) if state_row else 0.0
            curr_pct = float(state_row["curr_oi_pct"]) if state_row else (milestones[-1]["oi_pct"] if milestones else 0.0)

            # If no timeline rows recorded yet today, use latest from memory
            if not milestones and curr_pct != 0.0:
                with _spurt_time_lock:
                    mem_key = (date_str, symbol)
                    if mem_key in _spurt_time_memory:
                        sp_time, _ = _spurt_time_memory[mem_key]
                        milestones.append({
                            "milestone": round(curr_pct, 1),
                            "crossed_at": sp_time,
                            "elapsed_min": _elapsed_from_open(sp_time, MARKET_OPEN_DT),
                            "oi_pct": round(curr_pct, 2),
                            "delta_pct": 0.0,
                            "ce_oi_pct": opt_totals.get("ce_oi_pct"),
                            "pe_oi_pct": opt_totals.get("pe_oi_pct"),
                            "spot_ltp": opt_totals.get("fut_ltp")
                        })

            result = {
                "success": True,
                "source": "nse",
                "symbol": symbol,
                "date": date_str,
                "baseline_pct": round(base_pct, 2),
                "current_pct": round(curr_pct, 2),
                "milestones": milestones,
                "snapshot_count": len(milestones),
                "option_landscape": opt_totals,
                "total_ce_oi_pct": opt_totals.get("ce_oi_pct", 0.0),
                "total_pe_oi_pct": opt_totals.get("pe_oi_pct", 0.0),
                "pcr": opt_totals.get("pcr", 1.0),
                "dominant_side": opt_totals.get("dominant_side", "NEUTRAL")
            }

            with _oi_timeline_cache_lock:
                _oi_timeline_cache[cache_key] = {"ts": time.time(), "data": result}

            return jsonify(result)
        except Exception as nse_err:
            log.error(f"[OITimeline-NSE] Error for {symbol}: {nse_err}", exc_info=True)
            return jsonify({"success": False, "error": str(nse_err)}), 500

    # ── ENGINE BRANCH 2: Kite 1-Min Futures Candles Timeline (source=kite) ─────

    try:
        target_date_is_today = (date_str == datetime.date.today().isoformat())
        try:
            target_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            return jsonify({"success": False, "error": f"Invalid date: {date_str}"}), 400

        MARKET_OPEN_DT = datetime.datetime.combine(target_date, datetime.time(9, 15))

        # ── Contract resolution: Active & Expiring (if Expiry Day) ───────────
        active_token, active_sym, is_expiry_day, expiring_token, expiring_sym = _find_futures_contracts(symbol)
        expiring_oi_pct = None

        # ── Prev-day close OI: fetch last candle of prev trading day ──────────
        # Used to compute real baseline_pct (non-hardcoded).
        # For NSE futures, prev-day 3:29 PM OI == today's 9:15 AM OI (no overnight trading),
        # so baseline_pct is naturally ~0% on normal days, non-zero on expiry/rollover days.
        prev_close_oi = None
        try:
            _token_tmp = active_token
            if _token_tmp:
                _kite_tmp = _get_kite()
                if _kite_tmp:
                    # Walk back up to 7 calendar days to find a trading day with OI > 0
                    for _days_back in range(1, 8):
                        _prev_day = target_date - datetime.timedelta(days=_days_back)
                        # Skip weekends
                        if _prev_day.weekday() >= 5:
                            continue
                        _prev_from = datetime.datetime.combine(_prev_day, datetime.time(15, 25))
                        _prev_to   = datetime.datetime.combine(_prev_day, datetime.time(15, 31))
                        try:
                            _prev_candles = _kite_tmp.historical_data(
                                _token_tmp, _prev_from, _prev_to, "minute", oi=True
                            )
                            if _prev_candles:
                                for _c in reversed(_prev_candles):
                                    if _c.get("oi", 0) and _c["oi"] > 0:
                                        prev_close_oi = float(_c["oi"])
                                        break
                            if prev_close_oi:
                                break
                        except Exception:
                            break

                    # If today is expiry day, also calculate expiring contract's OI change (unwinding)
                    if is_expiry_day and expiring_token:
                        try:
                            _exp_from = MARKET_OPEN_DT
                            _exp_to = datetime.datetime.combine(target_date, datetime.time(15, 30))
                            _exp_candles = _kite_tmp.historical_data(
                                expiring_token, _exp_from, _exp_to, "minute", oi=True
                            )
                            if _exp_candles:
                                _exp_base = _exp_candles[0].get("oi")
                                _exp_last = _exp_candles[-1].get("oi")
                                if _exp_base and _exp_base > 0:
                                    expiring_oi_pct = round((_exp_last - _exp_base) / _exp_base * 100.0, 2)
                        except Exception as _e_exp:
                            log.warning(f"[OITimeline] expiring contract fetch failed: {_e_exp}")
        except Exception as _e:
            log.warning(f"[OITimeline] prev-close OI fetch failed for {symbol}: {_e}")

        # ── Tier 2: Read persisted milestones + state from DB ─────────────────
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row

        # Auto-create tables (safe if already exist)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS oi_pct_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                symbol TEXT NOT NULL,
                snapshot_time TEXT NOT NULL,
                snapshot_ts REAL NOT NULL,
                oi_change_pct REAL NOT NULL,
                milestone_pct INTEGER NOT NULL,
                ce_oi_pct REAL DEFAULT 0.0,
                pe_oi_pct REAL DEFAULT 0.0,
                spot_ltp REAL DEFAULT 0.0
            );
            CREATE INDEX IF NOT EXISTS idx_oih_date_sym ON oi_pct_history(date, symbol);
            CREATE TABLE IF NOT EXISTS oi_timeline_state (
                date TEXT NOT NULL,
                symbol TEXT NOT NULL,
                baseline_oi REAL NOT NULL,
                last_candle_ts REAL NOT NULL,
                PRIMARY KEY (date, symbol)
            );
        """)
        conn.commit()

        # Read stored milestones for today
        rows = conn.execute("""
            SELECT milestone_pct, snapshot_time, snapshot_ts, oi_change_pct, ce_oi_pct, pe_oi_pct, spot_ltp
            FROM oi_pct_history
            WHERE date = ? AND symbol = ?
            ORDER BY milestone_pct ASC
        """, (date_str, symbol)).fetchall()

        # Read state: baseline_oi + last candle timestamp already processed
        state_row = conn.execute("""
            SELECT baseline_oi, last_candle_ts
            FROM oi_timeline_state
            WHERE date = ? AND symbol = ?
        """, (date_str, symbol)).fetchone()
        conn.close()

        # Build milestones list from DB
        db_milestones = {}
        for r in rows:
            m_pct = int(r["milestone_pct"])
            if m_pct not in db_milestones:   # keep first (lowest ts) per milestone
                r_keys = r.keys()
                ce_val = round(float(r["ce_oi_pct"]), 2) if ("ce_oi_pct" in r_keys and r["ce_oi_pct"] is not None and r["ce_oi_pct"] != 0.0) else opt_totals.get("ce_oi_pct")
                pe_val = round(float(r["pe_oi_pct"]), 2) if ("pe_oi_pct" in r_keys and r["pe_oi_pct"] is not None and r["pe_oi_pct"] != 0.0) else opt_totals.get("pe_oi_pct")
                spot_val = round(float(r["spot_ltp"]), 2) if ("spot_ltp" in r_keys and r["spot_ltp"] is not None and r["spot_ltp"] != 0.0) else opt_totals.get("fut_ltp")
                db_milestones[m_pct] = {
                    "milestone": m_pct,
                    "crossed_at": r["snapshot_time"],
                    "elapsed_min": _elapsed_from_open(r["snapshot_time"], MARKET_OPEN_DT),
                    "oi_pct": round(float(r["oi_change_pct"]), 2),
                    "ce_oi_pct": ce_val,
                    "pe_oi_pct": pe_val,
                    "spot_ltp": spot_val
                }

        baseline_oi = float(state_row["baseline_oi"]) if state_row else None
        last_candle_ts = float(state_row["last_candle_ts"]) if state_row else None
        max_stored_milestone = max(db_milestones.keys()) if db_milestones else 0

        # ── Tier 3: Kite delta — only fetch candles NOT yet processed ─────────
        # For past dates (session over): only fetch if DB is completely empty.
        # For today: always fetch delta from last_candle_ts → now.
        need_kite = (not state_row) or (target_date_is_today)

        new_milestones = {}
        current_pct = 0.0
        last_processed_ts = last_candle_ts  # will update if we fetch

        if need_kite:
            token, fut_sym = active_token, active_sym
            if not token:
                # Return what we have from DB even if incomplete
                if not db_milestones and not state_row:
                    return jsonify({"success": False,
                                    "error": f"No active NFO futures found for {symbol}. "
                                             f"Instruments DB may need refresh."}), 404

            if token:
                kite = _get_kite()
                if kite:
                    # Delta: fetch only from last processed candle forward
                    if last_candle_ts:
                        # +1 min offset to avoid re-processing the last candle
                        from_dt = datetime.datetime.fromtimestamp(last_candle_ts) + datetime.timedelta(minutes=1)
                    else:
                        from_dt = MARKET_OPEN_DT   # Full fetch (first time)

                    to_dt = datetime.datetime.combine(target_date, datetime.time(15, 30))
                    if target_date_is_today:
                        to_dt = datetime.datetime.now()

                    # Only call Kite if there's a meaningful time window to fetch
                    if from_dt < to_dt:
                        try:
                            candles = kite.historical_data(token, from_dt, to_dt, "minute", oi=True)
                        except Exception as kite_err:
                            log.warning(f"[OITimeline] Kite fetch failed for {symbol}: {kite_err}")
                            candles = []

                        if candles:
                            # Establish baseline from first ever candle (9:15 AM, OI > 0)
                            if baseline_oi is None:
                                for c in candles:
                                    if c.get("oi", 0) and c["oi"] > 0:
                                        baseline_oi = float(c["oi"])
                                        break

                            if baseline_oi:
                                db_inserts = []
                                ce_now = opt_totals.get("ce_oi_pct", 0.0)
                                pe_now = opt_totals.get("pe_oi_pct", 0.0)
                                for c in candles:
                                    raw_oi = c.get("oi", 0)
                                    if not raw_oi or raw_oi <= 0:
                                        continue

                                    oi_pct = (raw_oi - baseline_oi) / baseline_oi * 100.0
                                    current_pct = oi_pct

                                    candle_dt = c["date"]
                                    if isinstance(candle_dt, str):
                                        try:
                                            candle_dt = datetime.datetime.fromisoformat(candle_dt)
                                        except Exception:
                                            candle_dt = None

                                    candle_ts = candle_dt.timestamp() if candle_dt else time.time()
                                    candle_close = float(c.get("close") or 0.0)
                                    spot_now = candle_close if candle_close > 0 else (opt_totals.get("fut_ltp") or 0.0)

                                    # Strip tzinfo for naive arithmetic (Kite returns IST-aware datetimes)
                                    if candle_dt and candle_dt.tzinfo:
                                        candle_dt = candle_dt.replace(tzinfo=None)
                                    if candle_ts > (last_processed_ts or 0):
                                        last_processed_ts = candle_ts

                                    milestone = int(oi_pct) if oi_pct >= 0 else 0
                                    if milestone < 1:
                                        continue

                                    # Fill ALL integer milestones between last recorded and current level.
                                    # If OI jumps e.g. 5→10% in one candle, records +6%,+7%,+8%,+9%,+10%
                                    # all at this candle's timestamp — ensuring no gaps up to current OI%.
                                    if milestone > max_stored_milestone:
                                        elapsed = None
                                        time_str = ""
                                        if candle_dt:
                                            elapsed = max(0, int((candle_dt - MARKET_OPEN_DT).total_seconds() / 60))
                                            time_str = candle_dt.strftime("%I:%M %p").lower().lstrip("0")
                                        for m in range(max_stored_milestone + 1, milestone + 1):
                                            if m not in db_milestones and m not in new_milestones:
                                                new_milestones[m] = {
                                                    "milestone": m,
                                                    "crossed_at": time_str,
                                                    "elapsed_min": elapsed,
                                                    "oi_pct": round(oi_pct, 2),
                                                    "ce_oi_pct": ce_now,
                                                    "pe_oi_pct": pe_now,
                                                    "spot_ltp": round(spot_now, 2)
                                                }
                                                db_inserts.append((
                                                    date_str, symbol, time_str,
                                                    candle_ts, round(oi_pct, 4), m,
                                                    ce_now, pe_now, round(spot_now, 2)
                                                ))
                                        max_stored_milestone = milestone

                                # Persist new milestones + update state
                                if db_inserts or last_processed_ts != last_candle_ts or baseline_oi is not None:
                                    try:
                                        wconn = sqlite3.connect(DB_PATH)
                                        if db_inserts:
                                            wconn.executemany(
                                                "INSERT INTO oi_pct_history "
                                                "(date, symbol, snapshot_time, snapshot_ts, oi_change_pct, milestone_pct, ce_oi_pct, pe_oi_pct, spot_ltp) "
                                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                                db_inserts
                                            )
                                        if baseline_oi and last_processed_ts:
                                            wconn.execute(
                                                "INSERT OR REPLACE INTO oi_timeline_state "
                                                "(date, symbol, baseline_oi, last_candle_ts) VALUES (?, ?, ?, ?)",
                                                (date_str, symbol, baseline_oi, last_processed_ts)
                                            )
                                        wconn.commit()
                                        wconn.close()
                                    except Exception as db_err:
                                        log.warning(f"[OITimeline] DB write failed: {db_err}")

        # Merge DB milestones + newly computed milestones
        all_milestones = {**db_milestones, **new_milestones}
        milestones = [all_milestones[m] for m in sorted(all_milestones.keys())]

        # current_pct: use latest from memory/DB if Kite not called this round
        if current_pct == 0.0:
            with _spurt_time_lock:
                mem_key = (date_str, symbol)
                if mem_key in _spurt_time_memory:
                    current_pct = float(_spurt_time_memory[mem_key][1])
            if current_pct == 0.0 and milestones:
                current_pct = milestones[-1]["oi_pct"]  # best estimate from last milestone

        # Compute real baseline_pct from prev-day close OI vs today's 9:15 AM OI
        # Non-zero when there's overnight OI change (expiry rollover, contract switch, etc.)
        if prev_close_oi and prev_close_oi > 0 and baseline_oi and baseline_oi > 0:
            computed_baseline_pct = round((baseline_oi - prev_close_oi) / prev_close_oi * 100.0, 2)
        else:
            computed_baseline_pct = 0.0

        result = {
            "success": True,
            "source": "kite",
            "symbol": symbol,
            "contract": active_sym,
            "date": date_str,
            "is_expiry_day": is_expiry_day,
            "expiring_contract": expiring_sym,
            "expiring_oi_pct": expiring_oi_pct,
            "baseline_oi": int(baseline_oi) if baseline_oi else 0,
            "prev_close_oi": int(prev_close_oi) if prev_close_oi else 0,
            "baseline_pct": computed_baseline_pct,
            "current_pct": round(current_pct, 2),
            "milestones": milestones,
            "snapshot_count": len(milestones),
            "option_landscape": opt_totals,
            "total_ce_oi_pct": opt_totals.get("ce_oi_pct", 0.0),
            "total_pe_oi_pct": opt_totals.get("pe_oi_pct", 0.0),
            "pcr": opt_totals.get("pcr", 1.0),
            "dominant_side": opt_totals.get("dominant_side", "NEUTRAL")
        }

        # Store in memory cache
        with _oi_timeline_cache_lock:
            _oi_timeline_cache[cache_key] = {"ts": time.time(), "data": result}

        return jsonify(result)

    except Exception as e:
        log.error(f"[OITimeline] Error for {symbol}: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500

