"""
futures_spike_alerts.py — Intraday Futures Velocity / Spike Alert Engine
=========================================================================
Monitors near-month futures price velocity and OI burst for all F&O symbols
tracked by the existing futures_buildup_board() endpoint.

Architecture:
  - Reads in-process _fut_buildup_cache (populated by /api/futures-buildup).
    ZERO additional Kite API calls.
  - Maintains a rolling 3-minute (WINDOW_SECS=180) deque per symbol tracking
    (timestamp, fut_ltp, fut_oi_chg_pct).
  - Fires when price moves >= PRICE_SPIKE_PCT or OI delta >= OI_BURST_DELTA
    within the window.
  - Persists to isolated SQLite table (futures_spike_alerts).
  - Zero impact on existing modules — no imports from/to premium scanner.
"""

import glob
import json
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from datetime import date as _date, datetime, time as dt_time
from typing import List, Dict, Optional

from session_utils import is_market_hours, is_premarket, now_ist

logger = logging.getLogger("futures_spike_alerts")

# ── Tunable thresholds ───────────────────────────────────────────────────────
POLL_INTERVAL_SECS = 15
WINDOW_SECS        = 180
PRICE_SPIKE_PCT    = 0.15
OI_SHIFT_DELTA     = 0.30   # % delta OI in 3-min window required to shift OI buildup direction
OI_BURST_DELTA     = 2.0    # retained for context/metrics only
COOLDOWN_SECS      = 180
MAX_ALERTS         = 500
MAX_HIST           = 24
_EOD_CACHE_TTL     = 3600   # re-serve in-memory EOD result for 1 hour

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except ImportError:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

# ── Module-level state ────────────────────────────────────────────────────────
_thread         = None
_lock           = threading.Lock()
_alerts         = deque(maxlen=MAX_ALERTS)
_history        = {}
_cooldowns      = {}
_last_buildup   = {}       # sym -> last established buildup string (strict shift gating)
_seq            = 0
_last_scan      = None
_last_error     = None
_tracked        = 0
_last_reset_date = None   # day-start flush guard

_eod_snapshot_cache = {"result": None, "ts": 0.0, "running": False}


# ── SQLite helpers ────────────────────────────────────────────────────────────
def _db_conn():
    db_path = os.path.join(os.path.dirname(__file__), "tradesignal_cache.db")
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _init_db():
    """Create futures_spike_alerts table if absent. Isolated from premium_spike_alerts."""
    try:
        conn = _db_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS futures_spike_alerts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_date      TEXT NOT NULL,
                alert_time      TEXT NOT NULL,
                timestamp       REAL NOT NULL,
                symbol          TEXT NOT NULL,
                buildup         TEXT,
                old_ltp         REAL,
                ltp             REAL,
                price_move_pct  REAL,
                oi_chg_pct      REAL,
                old_oi_chg_pct  REAL,
                oi_delta        REAL,
                trigger         TEXT,
                cap             TEXT,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(alert_date, symbol, alert_time) ON CONFLICT IGNORE
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fsa_date   ON futures_spike_alerts(alert_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fsa_symbol ON futures_spike_alerts(symbol)")
        conn.execute("DELETE FROM futures_spike_alerts WHERE alert_date < date('now', '-30 days')")
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"[FutSpike DB] Init failed: {e}")


_init_db()


def _save_alert_to_db(alert):
    try:
        conn = _db_conn()
        conn.execute("""
            INSERT OR IGNORE INTO futures_spike_alerts
            (alert_date, alert_time, timestamp, symbol, buildup,
             old_ltp, ltp, price_move_pct, oi_chg_pct, old_oi_chg_pct,
             oi_delta, trigger, cap)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            alert.get("date", ""),
            alert.get("time", ""),
            alert.get("ts", time.time()),
            alert.get("symbol", ""),
            alert.get("buildup", ""),
            alert.get("old_ltp", 0.0),
            alert.get("ltp", 0.0),
            alert.get("price_move_pct", 0.0),
            alert.get("oi_chg_pct", 0.0),
            alert.get("old_oi_chg_pct", 0.0),
            alert.get("oi_delta", 0.0),
            alert.get("trigger", ""),
            alert.get("cap", ""),
        ))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"[FutSpike DB] Save failed: {e}")


def get_alerts_from_db_by_date(date_str):
    """Off-market only: returns persisted futures spike alerts for a given date."""
    if is_market_hours():
        return []
    try:
        _init_db()
        conn = _db_conn()
        cur = conn.execute("""
            SELECT alert_date, alert_time, timestamp, symbol, buildup,
                   old_ltp, ltp, price_move_pct, oi_chg_pct, old_oi_chg_pct,
                   oi_delta, trigger, cap
            FROM futures_spike_alerts
            WHERE alert_date = ?
            ORDER BY timestamp DESC
        """, (date_str,))
        rows = cur.fetchall()
        conn.close()
        return [
            {
                "date": r[0], "time": r[1], "ts": r[2], "symbol": r[3],
                "buildup": r[4], "old_ltp": r[5], "ltp": r[6],
                "price_move_pct": r[7], "oi_chg_pct": r[8],
                "old_oi_chg_pct": r[9], "oi_delta": r[10],
                "trigger": r[11], "cap": r[12],
            }
            for r in rows
        ]
    except Exception as e:
        logger.warning(f"[FutSpike DB] Fetch failed: {e}")
        return []


# ── Public API ─────────────────────────────────────────────────────────────────
def get_alerts(after=None):
    """Return in-memory alerts newest-first. `after` = incremental cursor (seq)."""
    with _lock:
        if after is not None:
            return [a for a in reversed(_alerts) if a.get("seq", 0) > after]
        return list(reversed(_alerts))


def get_status():
    with _lock:
        return {
            "status":       "live" if is_market_hours() else "idle",
            "last_scan":    _last_scan,
            "last_error":   _last_error,
            "tracked":      _tracked,
            "total_alerts": len(_alerts),
        }


def clear_alerts():
    global _seq
    with _lock:
        _alerts.clear()
        _cooldowns.clear()
        _history.clear()
        _last_buildup.clear()
        _seq = 0
        _eod_snapshot_cache["result"] = None
        _eod_snapshot_cache["ts"] = 0
    return True


# ── Velocity scanner: Autonomous Live Futures Quoting ─────────────────────────
_near_month_fut_cache = {"date": None, "map": {}, "keys": []}
_fut_prev_oi_cache = {}  # sym -> baseline OI for daily OI % calculation


def _get_near_month_futs(kite):
    """Resolve and cache near-month futures map once per day."""
    today = now_ist().date()
    if _near_month_fut_cache["date"] == today and _near_month_fut_cache["keys"]:
        return _near_month_fut_cache["map"], _near_month_fut_cache["keys"]

    try:
        from db_instruments import get_cached_instruments
        instruments = get_cached_instruments("NFO")
    except Exception as e:
        logger.warning(f"[FutSpike] Failed to load NFO instruments: {e}")
        return {}, []

    fut_map = {}
    for inst in instruments:
        if inst.get("instrument_type") != "FUT":
            continue
        name = inst.get("name", "")
        expiry = inst.get("expiry")
        if not name or not expiry:
            continue
        exp_date = expiry if isinstance(expiry, _date) else _date.fromisoformat(str(expiry).split("T")[0])
        if exp_date < today:
            continue
        existing = fut_map.get(name)
        if existing is None or exp_date < existing[0]:
            fut_map[name] = (exp_date, inst)

    result_map = {name: item[1] for name, item in fut_map.items()}
    keys = [f"NFO:{inst['tradingsymbol']}" for inst in result_map.values()]
    _near_month_fut_cache["date"] = today
    _near_month_fut_cache["map"] = result_map
    _near_month_fut_cache["keys"] = keys
    logger.info(f"[FutSpike] Cached {len(keys)} near-month futures for {today}")
    return result_map, keys


def _fetch_live_stocks(kite) -> List[dict]:
    fut_map, keys = _get_near_month_futs(kite)
    if not keys:
        return []

    try:
        raw_quotes = kite.quote(keys)
    except Exception as e:
        logger.warning(f"[FutSpike] kite.quote failed: {e}")
        return []

    stocks = []
    for sym, inst in fut_map.items():
        q_key = f"NFO:{inst['tradingsymbol']}"
        q = raw_quotes.get(q_key)
        if not q:
            continue
        fut_ltp = float(q.get("last_price") or 0.0)
        curr_oi = int(q.get("oi") or 0)

        # Baseline OI: open OI or day low OI for daily OI %
        if sym not in _fut_prev_oi_cache and curr_oi > 0:
            _fut_prev_oi_cache[sym] = int(q.get("oi_day_low") or curr_oi)
        day_open_oi = _fut_prev_oi_cache.get(sym, curr_oi)
        oi_chg_pct = (
            ((curr_oi - day_open_oi) / day_open_oi * 100.0)
            if day_open_oi > 0 else 0.0
        )

        stocks.append({
            "symbol": sym,
            "fut_ltp": fut_ltp,
            "ltp": fut_ltp,
            "oi_chg_pct": round(oi_chg_pct, 2),
            "cap": "",
        })

    return stocks


def _read_cache():
    """
    Primary: Active Kite live quote on near-month futures (autonomous, fresh every 15s).
    Fallback: In-memory cache from server / DB snapshot if Kite is unavailable.
    """
    kite = _get_kite()
    if kite:
        stocks = _fetch_live_stocks(kite)
        if stocks:
            return stocks

    # Fallback to DB snapshot if Kite is unavailable
    try:
        import sys
        _srv = sys.modules.get("server") or sys.modules.get("__main__")
        if _srv:
            cached = getattr(_srv, "_fut_buildup_cache", {})
            _data = cached.get("data")
            if _data and _data.get("stocks"):
                return _data.get("stocks")
            snapshot = getattr(_srv, "_get_fut_buildup_db_snapshot", lambda: None)()
            if snapshot and snapshot.get("stocks"):
                return snapshot.get("stocks")
    except Exception as _db_err:
        logger.debug(f"[FutSpike] Fallback cache failed: {_db_err}")

    return []



def _scan_once():
    global _last_scan, _last_error, _tracked, _seq

    stocks = _read_cache()
    if not stocks:
        return

    now_ts   = time.time()
    now_ist_ = now_ist()
    today    = now_ist_.strftime("%Y-%m-%d")
    now_hms  = now_ist_.strftime("%H:%M:%S")
    _tracked = len(stocks)
    new_alerts = []

    with _lock:
        for s in stocks:
            sym        = s.get("symbol", "")
            fut_ltp    = s.get("fut_ltp") or s.get("ltp") or 0.0
            oi_chg_pct = s.get("oi_chg_pct") or 0.0
            buildup    = s.get("buildup", "")
            cap        = s.get("cap", "")

            if not sym or not fut_ltp:
                continue

            # Maintain per-symbol rolling history
            if sym not in _history:
                _history[sym] = deque(maxlen=MAX_HIST)
            hist = _history[sym]
            hist.append((now_ts, fut_ltp, oi_chg_pct))

            if len(hist) < 2:
                continue

            # Find oldest point within WINDOW_SECS
            cutoff    = now_ts - WINDOW_SECS
            old_point = None
            for pt in hist:
                if pt[0] >= cutoff:
                    old_point = pt
                    break
            if old_point is None:
                old_point = hist[0]

            old_ts, old_ltp, old_oi_pct = old_point
            elapsed = now_ts - old_ts
            if elapsed < 1:
                continue

            # Cooldown guard
            if now_ts - _cooldowns.get(sym, 0) < COOLDOWN_SECS:
                continue

            # Velocity metrics
            price_move_pct = ((fut_ltp - old_ltp) / old_ltp * 100) if old_ltp > 0 else 0.0
            oi_delta       = oi_chg_pct - old_oi_pct

            # Trigger check: price velocity >= 0.15%
            if abs(price_move_pct) < PRICE_SPIKE_PCT:
                continue
            triggered_by = "PRICE_VELOCITY"

            direction = "UP" if price_move_pct > 0 else ("DOWN" if price_move_pct < 0 else "FLAT")

            # Candidate buildup based on instantaneous 3-min price move and OI delta
            price_up = price_move_pct > 0
            if price_up and oi_delta >= 0:
                candidate_buildup = "Long Buildup"
            elif price_up and oi_delta < 0:
                candidate_buildup = "Short Covering"
            elif not price_up and oi_delta >= 0:
                candidate_buildup = "Short Buildup"
            else:
                candidate_buildup = "Long Unwinding"

            # Strict Buildup Shift Gating: from one build to another there must be >= 0.30% OI delta
            prev_buildup = _last_buildup.get(sym)
            if prev_buildup is None:
                buildup = candidate_buildup
                _last_buildup[sym] = buildup
            elif candidate_buildup == prev_buildup:
                buildup = candidate_buildup
            else:
                if abs(oi_delta) >= OI_SHIFT_DELTA:
                    buildup = candidate_buildup
                    _last_buildup[sym] = buildup
                else:
                    buildup = prev_buildup

            _seq += 1
            alert = {
                "seq":            _seq,
                "date":           today,
                "time":           now_hms,
                "ts":             now_ts,
                "symbol":         sym,
                "buildup":        buildup,
                "old_ltp":        round(old_ltp, 2),
                "ltp":            round(fut_ltp, 2),
                "price_move_pct": round(price_move_pct, 2),
                "oi_chg_pct":     round(oi_chg_pct, 2),
                "old_oi_chg_pct": round(old_oi_pct, 2),
                "oi_delta":       round(oi_delta, 2),
                "trigger":        triggered_by,
                "direction":      direction,
                "cap":            cap,
                "elapsed_secs":   int(elapsed),
            }
            _alerts.append(alert)
            new_alerts.append(alert)
            _cooldowns[sym] = now_ts

    # Persist outside the lock
    for alert in new_alerts:
        _save_alert_to_db(alert)

    _last_scan  = now_hms
    _last_error = None
    if new_alerts:
        logger.info(f"[FutSpike] {len(new_alerts)} alert(s): {[a['symbol'] for a in new_alerts]}")


def _scanner_loop():
    """Daemon thread — polls every POLL_INTERVAL_SECS during market hours only.
    During off-hours sleeps 5 minutes per cycle to avoid busy-looping overnight.
    """
    global _last_reset_date, _last_error
    logger.info("[FutSpike] Scanner thread started.")
    while True:
        try:
            if not is_market_hours():
                time.sleep(300)   # 5-min sleep off-hours — no-op cycles waste CPU
                continue

            # Day-start flush: clear in-memory state when trading date rolls over
            today_str = now_ist().strftime("%Y-%m-%d")
            if _last_reset_date != today_str:
                with _lock:
                    _alerts.clear()
                    _cooldowns.clear()
                    _history.clear()
                    _last_buildup.clear()
                    global _seq
                    _seq = 0
                _last_reset_date = today_str
                logger.info(f"[FutSpike] Day-start flush for {today_str}")

            _scan_once()
            time.sleep(POLL_INTERVAL_SECS)   # 15s poll — market hours only
        except Exception as e:
            _last_error = str(e)
            logger.warning(f"[FutSpike] Scan error: {e}")
            time.sleep(POLL_INTERVAL_SECS)



def start_futures_spike_scanner():
    """Starts the futures spike scanner once per process. Safe to call multiple times."""
    global _thread
    if _thread is None or not _thread.is_alive():
        logger.info("[FutSpike] Starting scanner.")
        _thread = threading.Thread(
            target=_scanner_loop,
            daemon=True,
            name="FuturesSpikeScanner",
        )
        _thread.start()


# ── EOD Snapshot (parity with option_gainers_alerts) ─────────────────────────
# Strategy: futures EOD snapshot reads directly from the SQLite table —
# no Kite historical API calls needed because every live alert is already
# persisted during the trading day.

def get_eod_snapshot():
    """
    Returns cached EOD snapshot off-market. On cache miss, triggers background
    reconstruction from SQLite. Returns None while building (caller shows loading).
    """
    if is_market_hours() or is_premarket():
        return None

    now_val   = now_ist()
    now_ts    = time.time()
    trade_date = _expected_trading_date()
    trade_date_str = trade_date.strftime("%Y-%m-%d")
    snap_path  = _snapshot_path(trade_date)

    # Return in-memory cache if still fresh and same date
    if (
        _eod_snapshot_cache["result"]
        and (now_ts - _eod_snapshot_cache["ts"]) < _EOD_CACHE_TTL
        and _eod_snapshot_cache["result"].get("trade_date") == trade_date_str
    ):
        return _eod_snapshot_cache["result"]

    # Try disk cache
    if os.path.exists(snap_path):
        try:
            with open(snap_path, "r") as f:
                saved = json.load(f)
            if saved.get("trade_date") == trade_date_str:
                _eod_snapshot_cache["result"] = saved
                _eod_snapshot_cache["ts"]     = now_ts
                return saved
        except Exception as exc:
            logger.warning(f"[FutSpike EOD] Disk load failed: {exc}")

    # Trigger background rebuild if market is closed and not already running
    is_past_close = now_val.hour > 15 or (now_val.hour == 15 and now_val.minute >= 40)
    market_closed = (trade_date < now_val.date()) or (trade_date == now_val.date() and is_past_close)
    if market_closed and not _eod_snapshot_cache["running"]:
        threading.Thread(
            target=_run_eod_snapshot_bg,
            daemon=True,
            name="FutSpikeEODSnapshot",
        ).start()
    return None


def is_eod_snapshot_running():
    return _eod_snapshot_cache["running"]


def _get_kite():
    try:
        import sys
        _srv = sys.modules.get("server") or sys.modules.get("__main__")
        if _srv and hasattr(_srv, "get_kite"):
            k = _srv.get_kite()
            if k:
                return k
        from server import get_kite
        return get_kite()
    except Exception:
        return None


def _rebuild_from_kite(trade_date):
    """Replays near-month futures historical 1-minute candles with OI for trade_date."""
    kite = _get_kite()
    if not kite:
        return []

    try:
        from db_instruments import get_cached_instruments
        instruments = get_cached_instruments("NFO")
    except Exception as e:
        logger.warning(f"[FutSpike Replay] Failed to load instruments: {e}")
        return []

    if not instruments:
        return []

    start_dt = datetime.combine(trade_date, dt_time(9, 15), tzinfo=IST)
    end_dt = datetime.combine(trade_date, dt_time(15, 30), tzinfo=IST)
    trade_date_str = trade_date.strftime("%Y-%m-%d")

    # Map near-month future per symbol
    fut_map = {}
    for inst in instruments:
        if inst.get("instrument_type") != "FUT":
            continue
        name = inst.get("name", "")
        expiry = inst.get("expiry")
        if not name or not expiry or expiry < trade_date:
            continue
        existing = fut_map.get(name)
        if existing is None or expiry < existing["expiry"]:
            fut_map[name] = inst

    if not fut_map:
        return []

    alerts = []
    last_alert_time = {}
    last_buildup = {}

    symbols = sorted(fut_map.keys())
    for idx, sym in enumerate(symbols):
        inst = fut_map[sym]
        token = inst.get("instrument_token")
        if not token:
            continue
        try:
            candles = kite.historical_data(int(token), start_dt, end_dt, "minute", oi=True)
        except Exception as exc:
            continue
        if not candles or len(candles) < 4:
            continue

        day_open_oi = next((c.get("oi") for c in candles if (c.get("oi") or 0) > 0), 0)
        day_open_price = candles[0].get("open") or candles[0].get("close") or 1

        for i in range(3, len(candles)):
            c_curr = candles[i]
            c_prev = candles[i - 3]

            c_dt = c_curr["date"]
            if c_dt.tzinfo is not None:
                c_dt = c_dt.astimezone(IST)
            t_epoch = c_dt.timestamp()

            if t_epoch - last_alert_time.get(sym, 0) < COOLDOWN_SECS:
                continue

            p_old = c_prev.get("close") or 0.0
            p_new = c_curr.get("close") or 0.0
            if p_old <= 0:
                continue
            price_spike_pct = ((p_new - p_old) / p_old) * 100.0

            oi_old = c_prev.get("oi") or 0
            oi_curr = c_curr.get("oi") or 0
            oi_delta = ((oi_curr - oi_old) / day_open_oi) * 100.0 if (day_open_oi > 0 and oi_old > 0) else 0.0
            day_oi_chg_pct = ((oi_curr - day_open_oi) / day_open_oi) * 100.0 if day_open_oi > 0 else 0.0

            if abs(price_spike_pct) < PRICE_SPIKE_PCT:
                continue

            tt = "PRICE_VELOCITY"

            direction = "UP" if price_spike_pct > 0 else ("DOWN" if price_spike_pct < 0 else "FLAT")

            # Candidate buildup based on instantaneous 3-min price spike and OI delta
            price_up = price_spike_pct > 0
            if price_up and oi_delta >= 0:
                candidate_buildup = "Long Buildup"
            elif price_up and oi_delta < 0:
                candidate_buildup = "Short Covering"
            elif not price_up and oi_delta >= 0:
                candidate_buildup = "Short Buildup"
            else:
                candidate_buildup = "Long Unwinding"

            # Strict Buildup Shift Gating: from one build to another there must be >= 0.30% OI delta
            prev_buildup = last_buildup.get(sym)
            if prev_buildup is None:
                buildup = candidate_buildup
                last_buildup[sym] = buildup
            elif candidate_buildup == prev_buildup:
                buildup = candidate_buildup
            else:
                if abs(oi_delta) >= OI_SHIFT_DELTA:
                    buildup = candidate_buildup
                    last_buildup[sym] = buildup
                else:
                    buildup = prev_buildup

            try:
                import server as _srv
                cap = getattr(_srv, "_CAP_CATEGORY", {}).get(sym, "")
            except Exception:
                cap = ""

            alert = {
                "time": c_dt.strftime("%H:%M:%S"),
                "date": trade_date_str,
                "ts": t_epoch,
                "timestamp": t_epoch,
                "symbol": sym,
                "buildup": buildup,
                "old_ltp": round(p_old, 2),
                "ltp": round(p_new, 2),
                "fut_ltp": round(p_new, 2),
                "price_move_pct": round(price_spike_pct, 2),
                "oi_chg_pct": round(day_oi_chg_pct, 2),
                "fut_oi_chg_pct": round(day_oi_chg_pct, 2),
                "old_oi_chg_pct": round(day_oi_chg_pct - oi_delta, 2),
                "oi_delta": round(oi_delta, 2),
                "trigger": tt,
                "trigger_type": tt,
                "window_secs": WINDOW_SECS,
                "elapsed_secs": WINDOW_SECS,
                "direction": direction,
                "cap": cap,
                "reason": f"EOD replay: {tt} ({price_spike_pct:+.2f}% / OI {oi_delta:+.2f}%)",
                "is_eod_snapshot": True,
            }
            alerts.append(alert)
            _save_alert_to_db(alert)
            last_alert_time[sym] = t_epoch

        if idx % 3 == 0:
            time.sleep(0.35)

    alerts.sort(key=lambda a: (a.get("date", ""), a.get("time", ""), a.get("symbol", "")), reverse=True)
    return alerts


def _run_eod_snapshot_bg():
    """Builds EOD snapshot from SQLite, or falls back to Kite historical replay if DB is empty."""
    _eod_snapshot_cache["running"] = True
    try:
        trade_date     = _expected_trading_date()
        trade_date_str = trade_date.strftime("%Y-%m-%d")
        alerts         = get_alerts_from_db_by_date(trade_date_str)
        # Check if DB only contains stale/broken rows with ltp == 0
        if alerts and all(a.get("ltp", 0) == 0 for a in alerts):
            logger.info(f"[FutSpike EOD] DB has {len(alerts)} alerts with ltp=0, clearing and rebuilding from Kite...")
            try:
                conn = _db_conn()
                conn.execute("DELETE FROM futures_spike_alerts WHERE alert_date = ? AND ltp = 0", (trade_date_str,))
                conn.commit()
                conn.close()
            except Exception as e:
                logger.warning(f"[FutSpike DB] Failed to delete 0-ltp rows: {e}")
            alerts = []

        if not alerts:
            logger.info(f"[FutSpike EOD] DB empty for {trade_date_str}, triggering Kite historical replay...")
            alerts = _rebuild_from_kite(trade_date)

        # Re-assign sequential seqs (newest-first order already from DB query)
        for seq_i, alert in enumerate(alerts, 1):
            alert["seq"]             = seq_i
            alert["is_eod_snapshot"] = True
        _save_eod_snapshot(trade_date, alerts)
        logger.info(f"[FutSpike EOD] Snapshot built: {len(alerts)} alerts for {trade_date_str}")
    except Exception as exc:
        logger.warning(f"[FutSpike EOD] Snapshot failed: {exc}", exc_info=True)
    finally:
        _eod_snapshot_cache["running"] = False


def _save_eod_snapshot(trade_date, alerts):
    result = {
        "alerts":           alerts,
        "total_alerts":     len(alerts),
        "trade_date":       trade_date.strftime("%Y-%m-%d"),
        "reconstructed_at": now_ist().strftime("%Y-%m-%dT%H:%M:%S"),
        "is_eod_snapshot":  True,
        "window_secs":      WINDOW_SECS,
        "price_spike_pct":  PRICE_SPIKE_PCT,
        "oi_burst_delta":   OI_BURST_DELTA,
    }
    _eod_snapshot_cache["result"] = result
    _eod_snapshot_cache["ts"]     = time.time()

    try:
        now_val       = now_ist()
        is_past_close = now_val.hour > 15 or (now_val.hour == 15 and now_val.minute >= 40)
        if trade_date == now_val.date() and not is_past_close:
            logger.info("[FutSpike EOD] Skipping disk write: market still open.")
            return
        _cleanup_old_snapshots(trade_date)
        with open(_snapshot_path(trade_date), "w") as f:
            json.dump(result, f)
    except Exception as exc:
        logger.warning(f"[FutSpike EOD] Disk write failed: {exc}")


def _expected_trading_date():
    """Returns the most recent trading date (Mon-Fri) as a date object."""
    try:
        from option_gainers_scanner import _get_expected_trading_date
        return _get_expected_trading_date(now_ist())
    except Exception:
        # Fallback: walk backwards from today skipping weekends
        d = now_ist().date()
        while d.weekday() >= 5:  # 5=Sat, 6=Sun
            d = _date.fromordinal(d.toordinal() - 1)
        return d


def _snapshot_path(trade_date):
    suffix   = trade_date.strftime("%d%m%Y")
    filename = f"futures_spike_eod_snapshot_{suffix}.json"
    return os.path.join(os.path.dirname(__file__), filename)


def _cleanup_old_snapshots(keep_date):
    keep_path = _snapshot_path(keep_date)
    pattern   = os.path.join(os.path.dirname(__file__), "futures_spike_eod_snapshot_*.json")
    for path in glob.glob(pattern):
        if path != keep_path:
            try:
                os.remove(path)
            except Exception:
                pass
