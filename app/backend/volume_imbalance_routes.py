"""
volume_imbalance_routes.py
──────────────────────────
Dedicated Flask blueprint for Candle Volume Imbalance + Confluence Engine.
Completely decoupled from existing scanners and routes.

Endpoints:
  - GET /api/volume-imbalance/board: Summary metrics for all F&O stocks (cached/background updated)
  - GET /api/volume-imbalance/detail?symbol=<SYM>&interval=<day|15m|5m>&rows=<N>: Candle-by-candle breakdown + summary card
"""

import os
import sys
import time
import json
import threading
from datetime import datetime, date, timedelta
from flask import Blueprint, jsonify, request

# Ensure script directory and backend directory are in path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(SCRIPT_DIR)
ROOT_DIR = os.path.dirname(PARENT_DIR)
for p in (ROOT_DIR, PARENT_DIR, SCRIPT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import math
import sqlite3
import pandas as pd
import candle_volume_imbalance as cvi
from session_utils import NSE_HOLIDAYS


def _is_nse_working_day(d) -> bool:
    """Return True if d (date, datetime, or YYYY-MM-DD str) is a Mon-Fri non-holiday NSE trading day."""
    if d is None:
        return False
    if isinstance(d, str):
        try:
            d = datetime.strptime(d[:10], "%Y-%m-%d").date()
        except ValueError:
            return False
    elif isinstance(d, datetime):
        d = d.date()
    return d.weekday() < 5 and d not in NSE_HOLIDAYS


def _last_nse_working_day(d=None) -> date:
    """Roll back d (default today) to the most recent NSE working day."""
    cur = d.date() if isinstance(d, datetime) else (d or date.today())
    while not _is_nse_working_day(cur):
        cur -= timedelta(days=1)
    return cur


def _get_vi_db_path():
    return os.environ.get("DB_PATH") or os.path.join(SCRIPT_DIR, "tradesignal_cache.db")


def _ensure_vi_tables(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS vol_imbalance_history (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            bar_date_iso TEXT NOT NULL,
            session_date TEXT NOT NULL,
            tradingsymbol TEXT,
            time_label TEXT,
            open REAL DEFAULT 0.0,
            high REAL DEFAULT 0.0,
            low REAL DEFAULT 0.0,
            close REAL DEFAULT 0.0,
            price REAL DEFAULT 0.0,
            chg_pct REAL DEFAULT 0.0,
            vwap REAL DEFAULT 0.0,
            vwap_stance TEXT,
            vwap_chg REAL DEFAULT 0.0,
            ema9 REAL DEFAULT 0.0,
            ema21 REAL DEFAULT 0.0,
            candle_tag TEXT,
            candle_pattern TEXT,
            candle_type TEXT,
            gap_ema9_pct REAL DEFAULT 0.0,
            gap_vwap_pct REAL DEFAULT 0.0,
            volume REAL DEFAULT 0.0,
            vol_fmt TEXT,
            cum_vol REAL DEFAULT 0.0,
            cum_vol_fmt TEXT,
            delta REAL DEFAULT 0.0,
            delta_ratio REAL DEFAULT 0.0,
            vol_control TEXT,
            rvol REAL DEFAULT 0.0,
            vol_activity TEXT,
            rsi REAL DEFAULT 0.0,
            rsi_status TEXT,
            rsi_meaning TEXT,
            macd REAL DEFAULT 0.0,
            macd_signal REAL DEFAULT 0.0,
            macd_hist REAL DEFAULT 0.0,
            macd_status TEXT,
            macd_meaning TEXT,
            adx REAL DEFAULT 0.0,
            market_regime TEXT,
            divergence TEXT,
            actionable_verdict TEXT,
            oi_change_pct REAL,
            futures_buildup TEXT,
            futures_oi_chg_pct REAL,
            ce_oi_pct REAL,
            pe_oi_pct REAL,
            ce_pe_dominant TEXT,
            token INTEGER DEFAULT 0,
            exchange TEXT,
            is_commodity INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, interval, bar_date_iso)
        );
        CREATE INDEX IF NOT EXISTS idx_vih_iv_sess ON vol_imbalance_history(interval, session_date);
        CREATE INDEX IF NOT EXISTS idx_vih_sym_iv ON vol_imbalance_history(symbol, interval, bar_date_iso);
        CREATE TABLE IF NOT EXISTS vol_imbalance_summary (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            session_date TEXT NOT NULL,
            tradingsymbol TEXT,
            summary_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, interval, session_date)
        );
    """)
    for col_def in (
        "futures_buildup TEXT",
        "futures_oi_chg_pct REAL",
        "ce_oi_pct REAL",
        "pe_oi_pct REAL",
        "ce_pe_dominant TEXT",
    ):
        try:
            conn.execute(f"ALTER TABLE vol_imbalance_history ADD COLUMN {col_def}")
        except sqlite3.OperationalError:
            pass


def _load_fno_context_for_date(conn, session_date_str):
    """Load per-symbol F&O context (OI spurt, Futures Buildup, CE/PE dominance) for a date."""
    ctx = {}
    try:
        for r in conn.execute(
            "SELECT symbol, curr_oi_pct FROM oi_spurt_session_state WHERE date = ?",
            (session_date_str,)
        ).fetchall():
            ctx.setdefault(r[0], {})["oi_change_pct"] = _safe_float(r[1], 2, None) if r[1] is not None else None
    except Exception:
        pass

    try:
        row = conn.execute(
            "SELECT payload_json FROM fno_futures_buildup_snapshot WHERE date = ? ORDER BY id DESC LIMIT 1",
            (session_date_str,)
        ).fetchone()
        if row and row[0]:
            snap = json.loads(row[0])
            for st in snap.get("stocks", []):
                sym = st.get("symbol")
                if sym:
                    d = ctx.setdefault(sym, {})
                    d["futures_buildup"] = st.get("buildup")
                    oi_c = st.get("oi_chg_pct")
                    d["futures_oi_chg_pct"] = _safe_float(oi_c, 2, None) if oi_c is not None else None
    except Exception:
        pass

    try:
        for r in conn.execute("""
            SELECT t.symbol, t.ce_oi_pct, t.pe_oi_pct
            FROM nse_oi_spurt_timeline t
            INNER JOIN (
                SELECT symbol, MAX(id) AS max_id
                FROM nse_oi_spurt_timeline
                WHERE date = ?
                GROUP BY symbol
            ) latest ON t.id = latest.max_id
        """, (session_date_str,)).fetchall():
            sym, ce, pe = r[0], float(r[1] or 0.0), float(r[2] or 0.0)
            if ce != 0.0 or pe != 0.0:
                d = ctx.setdefault(sym, {})
                d["ce_oi_pct"] = _safe_float(ce, 2)
                d["pe_oi_pct"] = _safe_float(pe, 2)
                d["ce_pe_dominant"] = "PE" if pe > ce else ("CE" if ce > pe else None)
    except Exception:
        pass

    return ctx


def _save_board_to_db(results, session_date_str):
    if not results or not _is_nse_working_day(session_date_str):
        return
    try:
        results = _sanitize_json_obj(results)
        conn = sqlite3.connect(_get_vi_db_path(), timeout=10.0)
        _ensure_vi_tables(conn)
        fno_ctx = _load_fno_context_for_date(conn, session_date_str)

        rows = []
        for s in results:
            sym = s["symbol"]
            fc = fno_ctx.get(sym, {})
            rows.append((
                sym, "day", session_date_str, session_date_str,
                s.get("tradingsymbol"), session_date_str,
                s.get("open", s.get("close", 0.0)), s.get("high", s.get("close", 0.0)),
                s.get("low", s.get("close", 0.0)), s.get("close", 0.0), s.get("close", 0.0),
                s.get("chg_pct", 0.0), s.get("vwap", 0.0), s.get("vwap_stance"), s.get("vwap_chg", 0.0),
                s.get("ema9", 0.0), s.get("ema21", 0.0),
                s.get("candle_tag"), s.get("candle_pattern"), s.get("candle_type"),
                s.get("gap_ema9_pct", 0.0), s.get("gap_vwap_pct", 0.0),
                s.get("volume", 0.0), s.get("vol_fmt"), s.get("cum_vol", 0.0), s.get("cum_vol_fmt"),
                s.get("delta", 0.0), s.get("delta_ratio", 0.0), s.get("vol_control"),
                s.get("rvol", 0.0), s.get("vol_activity"),
                s.get("rsi", 0.0), s.get("rsi_status"), "",
                s.get("macd", 0.0), 0.0, s.get("macd_hist", 0.0), s.get("macd_status"), "",
                s.get("adx", 0.0), s.get("market_regime"), s.get("divergence"),
                s.get("actionable_verdict"), fc.get("oi_change_pct"),
                fc.get("futures_buildup"), fc.get("futures_oi_chg_pct"),
                fc.get("ce_oi_pct"), fc.get("pe_oi_pct"), fc.get("ce_pe_dominant"),
                s.get("token", 0), s.get("exchange", ""), 1 if s.get("is_commodity") else 0
            ))
        conn.executemany("""
            INSERT OR REPLACE INTO vol_imbalance_history (
                symbol, interval, bar_date_iso, session_date, tradingsymbol, time_label,
                open, high, low, close, price, chg_pct, vwap, vwap_stance, vwap_chg,
                ema9, ema21, candle_tag, candle_pattern, candle_type,
                gap_ema9_pct, gap_vwap_pct, volume, vol_fmt, cum_vol, cum_vol_fmt,
                delta, delta_ratio, vol_control, rvol, vol_activity,
                rsi, rsi_status, rsi_meaning, macd, macd_signal, macd_hist, macd_status, macd_meaning,
                adx, market_regime, divergence, actionable_verdict, oi_change_pct,
                futures_buildup, futures_oi_chg_pct, ce_oi_pct, pe_oi_pct, ce_pe_dominant,
                token, exchange, is_commodity
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, rows)
        conn.commit()
        conn.close()
    except Exception:
        pass


def _load_board_from_db(date_str=None):
    try:
        conn = sqlite3.connect(_get_vi_db_path(), timeout=10.0)
        conn.row_factory = sqlite3.Row
        _ensure_vi_tables(conn)
        if not date_str:
            row = conn.execute(
                "SELECT MAX(session_date) AS d FROM vol_imbalance_history WHERE interval = 'day'"
            ).fetchone()
            date_str = row["d"] if row and row["d"] else None
        if not date_str:
            conn.close()
            return None
        db_rows = conn.execute(
            "SELECT * FROM vol_imbalance_history WHERE interval = 'day' AND session_date = ? ORDER BY ABS(gap_ema9_pct) DESC",
            (date_str,)
        ).fetchall()
        conn.close()
        if not db_rows:
            return None
        stocks = []
        updated_at = date_str
        for r in db_rows:
            updated_at = str(r["updated_at"] or date_str)
            stocks.append({
                "symbol": r["symbol"],
                "tradingsymbol": r["tradingsymbol"],
                "token": int(r["token"] or 0),
                "exchange": r["exchange"] or "",
                "is_commodity": bool(r["is_commodity"]),
                "open": float(r["open"] or 0.0),
                "high": float(r["high"] or 0.0),
                "low": float(r["low"] or 0.0),
                "close": float(r["close"] or 0.0),
                "chg_pct": float(r["chg_pct"] or 0.0),
                "vwap": float(r["vwap"] or 0.0),
                "vwap_stance": r["vwap_stance"] or "—",
                "vwap_chg": float(r["vwap_chg"] or 0.0),
                "ema9": float(r["ema9"] or 0.0),
                "ema21": float(r["ema21"] or 0.0),
                "candle_tag": r["candle_tag"] or "—",
                "candle_pattern": r["candle_pattern"] or "—",
                "candle_type": r["candle_type"] or "—",
                "gap_ema9_pct": float(r["gap_ema9_pct"] or 0.0),
                "gap_vwap_pct": float(r["gap_vwap_pct"] or 0.0),
                "cum_vol": float(r["cum_vol"] or 0.0),
                "cum_vol_fmt": r["cum_vol_fmt"] or "0",
                "volume": float(r["volume"] or 0.0),
                "vol_fmt": r["vol_fmt"] or "0",
                "delta": float(r["delta"] or 0.0),
                "delta_ratio": float(r["delta_ratio"] or 0.0),
                "vol_control": r["vol_control"] or "—",
                "vol_activity": r["vol_activity"] or "—",
                "rvol": float(r["rvol"] or 0.0),
                "rsi": float(r["rsi"] or 0.0),
                "rsi_status": r["rsi_status"] or "—",
                "macd": float(r["macd"] or 0.0),
                "macd_hist": float(r["macd_hist"] or 0.0),
                "macd_status": r["macd_status"] or "—",
                "adx": float(r["adx"] or 0.0),
                "market_regime": r["market_regime"] or "—",
                "actionable_verdict": r["actionable_verdict"] or "—",
                "divergence": r["divergence"] or "—",
                "oi_change_pct": r["oi_change_pct"],
                "futures_buildup": r["futures_buildup"],
                "futures_oi_chg_pct": r["futures_oi_chg_pct"],
                "ce_oi_pct": r["ce_oi_pct"],
                "pe_oi_pct": r["pe_oi_pct"],
                "ce_pe_dominant": r["ce_pe_dominant"],
            })
        return _sanitize_json_obj({"stocks": stocks, "count": len(stocks), "updated_at": updated_at, "from_db": True})
    except Exception:
        return None


def _save_detail_to_db(sym, tradingsymbol, iv, session_date_str, candles, summary):
    if iv != "day":
        return
    try:
        conn = sqlite3.connect(_get_vi_db_path(), timeout=10.0)
        _ensure_vi_tables(conn)
        rows = []
        for c in candles:
            bar_key = (c.get("time") or c["date_iso"][:10]) if iv == "day" else c["date_iso"]
            if not _is_nse_working_day(bar_key[:10]):
                continue
            rows.append((
                sym, iv, bar_key, bar_key[:10], tradingsymbol, c["time"],
                c.get("open", 0.0), c.get("high", 0.0), c.get("low", 0.0), c.get("close", 0.0), c.get("price", 0.0),
                c.get("chg_pct", 0.0), c.get("vwap", 0.0), c.get("vwap_stance"), c.get("vwap_chg", 0.0),
                c.get("ema9", 0.0), c.get("ema21", 0.0),
                c.get("candle_tag"), c.get("candle_pattern"), c.get("candle_type"),
                c.get("gap_ema9_pct", 0.0), c.get("gap_vwap_pct", 0.0),
                c.get("volume", 0.0), c.get("vol_fmt"), c.get("cum_vol", 0.0), c.get("cum_vol_fmt"),
                c.get("delta", 0.0), c.get("delta_ratio", 0.0), c.get("vol_control"),
                c.get("rvol", 0.0), c.get("vol_activity"),
                c.get("rsi", 0.0), c.get("rsi_status"), c.get("rsi_meaning", ""),
                c.get("macd", 0.0), c.get("macd_signal", 0.0), c.get("macd_hist", 0.0), c.get("macd_status"), c.get("macd_meaning", ""),
                c.get("adx", 0.0), c.get("market_regime"), c.get("divergence"),
                c.get("actionable_verdict"), None, 0, "", 0
            ))
        if rows:
            conn.executemany("""
                INSERT OR REPLACE INTO vol_imbalance_history (
                    symbol, interval, bar_date_iso, session_date, tradingsymbol, time_label,
                    open, high, low, close, price, chg_pct, vwap, vwap_stance, vwap_chg,
                    ema9, ema21, candle_tag, candle_pattern, candle_type,
                    gap_ema9_pct, gap_vwap_pct, volume, vol_fmt, cum_vol, cum_vol_fmt,
                    delta, delta_ratio, vol_control, rvol, vol_activity,
                    rsi, rsi_status, rsi_meaning, macd, macd_signal, macd_hist, macd_status, macd_meaning,
                    adx, market_regime, divergence, actionable_verdict, oi_change_pct,
                    token, exchange, is_commodity
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, rows)
        if summary and _is_nse_working_day(session_date_str):
            conn.execute("""
                INSERT OR REPLACE INTO vol_imbalance_summary (symbol, interval, session_date, tradingsymbol, summary_json)
                VALUES (?, ?, ?, ?, ?)
            """, (sym, iv, session_date_str, tradingsymbol, json.dumps(summary)))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _load_detail_from_db(sym, iv, num_rows, date_str=None):
    if iv != "day":
        return None
    try:
        conn = sqlite3.connect(_get_vi_db_path(), timeout=10.0)
        conn.row_factory = sqlite3.Row
        _ensure_vi_tables(conn)
        if date_str:
            db_rows = conn.execute(
                "SELECT * FROM vol_imbalance_history WHERE symbol = ? AND interval = ? AND session_date <= ? ORDER BY bar_date_iso DESC LIMIT ?",
                (sym, iv, date_str, num_rows if num_rows > 0 else 200)
            ).fetchall()
            sum_row = conn.execute(
                "SELECT tradingsymbol, summary_json FROM vol_imbalance_summary WHERE symbol = ? AND interval = ? AND session_date <= ? ORDER BY session_date DESC LIMIT 1",
                (sym, iv, date_str)
            ).fetchone()
        else:
            db_rows = conn.execute(
                "SELECT * FROM vol_imbalance_history WHERE symbol = ? AND interval = ? ORDER BY bar_date_iso DESC LIMIT ?",
                (sym, iv, num_rows if num_rows > 0 else 200)
            ).fetchall()
            sum_row = conn.execute(
                "SELECT tradingsymbol, summary_json FROM vol_imbalance_summary WHERE symbol = ? AND interval = ? ORDER BY session_date DESC LIMIT 1",
                (sym, iv)
            ).fetchone()
        conn.close()
        if not db_rows or not sum_row:
            return None
        db_rows = list(reversed(db_rows))
        candles = []
        for r in db_rows:
            candles.append({
                "time": r["time_label"] or r["bar_date_iso"],
                "date_iso": r["bar_date_iso"],
                "price": float(r["price"] or 0.0),
                "open": float(r["open"] or 0.0),
                "high": float(r["high"] or 0.0),
                "low": float(r["low"] or 0.0),
                "close": float(r["close"] or 0.0),
                "chg_pct": float(r["chg_pct"] or 0.0),
                "volume": int(r["volume"] or 0),
                "vol_fmt": r["vol_fmt"] or "0",
                "cum_vol": int(r["cum_vol"] or 0),
                "cum_vol_fmt": r["cum_vol_fmt"] or "0",
                "vwap": float(r["vwap"] or 0.0),
                "vwap_stance": r["vwap_stance"] or "—",
                "vwap_chg": float(r["vwap_chg"] or 0.0),
                "ema9": float(r["ema9"] or 0.0),
                "ema21": float(r["ema21"] or 0.0),
                "candle_tag": r["candle_tag"] or "—",
                "candle_pattern": r["candle_pattern"] or "—",
                "candle_type": r["candle_type"] or "—",
                "gap_ema9_pct": float(r["gap_ema9_pct"] or 0.0),
                "gap_vwap_pct": float(r["gap_vwap_pct"] or 0.0),
                "delta": float(r["delta"] or 0.0),
                "delta_ratio": float(r["delta_ratio"] or 0.0),
                "vol_control": r["vol_control"] or "—",
                "vol_activity": r["vol_activity"] or "—",
                "rvol": float(r["rvol"] or 0.0),
                "rsi": float(r["rsi"] or 0.0),
                "rsi_status": r["rsi_status"] or "—",
                "rsi_meaning": r["rsi_meaning"] or "",
                "macd": float(r["macd"] or 0.0),
                "macd_signal": float(r["macd_signal"] or 0.0),
                "macd_hist": float(r["macd_hist"] or 0.0),
                "macd_status": r["macd_status"] or "—",
                "macd_meaning": r["macd_meaning"] or "",
                "adx": float(r["adx"] or 0.0),
                "market_regime": r["market_regime"] or "—",
                "actionable_verdict": r["actionable_verdict"] or "—",
                "divergence": r["divergence"] or "—",
                "oi_change_pct": r["oi_change_pct"],
                "futures_buildup": r["futures_buildup"],
                "futures_oi_chg_pct": r["futures_oi_chg_pct"],
                "ce_oi_pct": r["ce_oi_pct"],
                "pe_oi_pct": r["pe_oi_pct"],
                "ce_pe_dominant": r["ce_pe_dominant"],
            })
        summary = json.loads(sum_row["summary_json"])
        return {
            "symbol": sym,
            "tradingsymbol": sum_row["tradingsymbol"] or sym,
            "interval": iv,
            "candles": candles,
            "summary": summary,
            "from_db": True,
        }
    except Exception:
        return None


def _safe_float(val, precision=2, fallback=0.0):
    """Convert a value to float, replacing NaN/Inf with fallback. Prevents invalid JSON."""
    try:
        v = float(val)
        if math.isnan(v) or math.isinf(v):
            return fallback
        return round(v, precision)
    except (TypeError, ValueError):
        return fallback


def _sanitize_json_obj(obj):
    """Recursively replace NaN/Inf floats with 0.0 for valid RFC-8259 JSON."""
    if isinstance(obj, float):
        return 0.0 if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {k: _sanitize_json_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json_obj(v) for v in obj]
    return obj

vol_imbalance_bp = Blueprint("vol_imbalance", __name__, url_prefix="/api/volume-imbalance")

# In-memory cache for board data
_board_cache = {"data": None, "ts": 0.0, "is_scanning": False}
_board_lock = threading.Lock()
_BOARD_TTL_SEC = 180  # 3 minutes

# Instruments token map cache
_token_cache = {}
_token_cache_lock = threading.Lock()


def _get_kite():
    """Lazily load KiteConnect from server context or fallback to session file."""
    try:
        import server as srv
        k = srv.get_kite()
        if k:
            return k
    except Exception:
        pass
    try:
        return cvi.get_kite_client()
    except (SystemExit, Exception):
        return None


INDICES_SYMBOLS = ["NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"]
COMMODITY_SYMBOLS = ["CRUDEOILM", "CRUDEOIL", "NATURALGAS", "GOLD", "SILVER"]


def _get_scanner_symbols(kite):
    """Retrieve full scanning universe: Priority Indices, MCX Commodities, and all active F&O equities."""
    equities = []
    # 1. Try server's existing F&O cache
    try:
        import server as srv
        if hasattr(srv, "_fno_symbols_cache") and srv._fno_symbols_cache:
            equities = list(srv._fno_symbols_cache)
    except Exception:
        pass

    # 2. Try snapshot file if cache empty — use glob to find latest snapshot regardless of date suffix
    if not equities:
        import glob
        snap_files = glob.glob(os.path.join(SCRIPT_DIR, "gainers_eod_snapshot_*.json"))
        snap_path = max(snap_files, key=os.path.getmtime) if snap_files else None
        if snap_path:
            try:
                with open(snap_path, "r") as f:
                    snap = json.load(f)
                stocks = [s["symbol"] for s in snap.get("stocks", []) if s.get("symbol")]
                if stocks:
                    equities = sorted(list(set(stocks)))
            except Exception:
                pass

    # 3. Fallback to NFO instruments
    if not equities:
        try:
            insts = kite.instruments("NFO")
            today_d = date.today()
            fno_names = {i["name"] for i in insts if i.get("instrument_type") == "FUT" and i.get("expiry") and i["expiry"] >= today_d}
            # Filter out major indices
            equities = sorted([s for s in fno_names if s not in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")])
        except Exception:
            equities = []

    # Assemble complete universe: Indices -> Commodities -> Equities (preserving order, no duplicates)
    seen = set()
    universe = []
    for s in INDICES_SYMBOLS + COMMODITY_SYMBOLS + equities:
        if s and s not in seen:
            seen.add(s)
            universe.append(s)
    return universe


def _build_live_candle_from_quote(q_data: dict, today: date):
    """Build today's synthetic daily candle from a pre-fetched kite.quote() dict."""
    if not q_data:
        return None
    ohlc = q_data.get("ohlc", {})
    ltp = q_data.get("last_price") or ohlc.get("close")
    if not ltp:
        return None
    open_p = float(ohlc.get("open") or ltp)
    high_p = float(max(ohlc.get("high") or ltp, ltp))
    low_p = float(min(ohlc.get("low") or ltp, ltp))
    vol = int(q_data.get("volume_traded", q_data.get("volume", 0)))
    return {
        "date": pd.Timestamp(today),
        "Open": open_p,
        "High": high_p,
        "Low": low_p,
        "Close": float(ltp),
        "Volume": vol,
    }


def _batch_fetch_quotes(kite, symbols):
    """Resolve instruments once and batch-fetch kite.quote() in chunks of 400."""
    resolved_map = {}
    quote_keys = []
    for sym in symbols:
        try:
            token, tradingsymbol, exchange, is_commodity = cvi.resolve_instrument(kite, sym)
            resolved_map[sym] = (token, tradingsymbol, exchange, is_commodity)
            quote_keys.append(f"{exchange}:{tradingsymbol}")
        except Exception:
            continue

    quotes_map = {}
    if kite and quote_keys:
        for i in range(0, len(quote_keys), 400):
            chunk = quote_keys[i:i + 400]
            try:
                resp = kite.quote(chunk)
                if isinstance(resp, dict):
                    quotes_map.update(resp)
            except Exception:
                continue
    return resolved_map, quotes_map


def _compute_stock_summary(kite, symbol: str, target_date: date, cfg: dict, resolved=None, prefetched_quote=None):
    """Computes latest Volume Imbalance metrics for a single stock/commodity/index on Daily timeframe."""
    try:
        if resolved is not None:
            token, tradingsymbol, exchange, is_commodity = resolved
        else:
            token, tradingsymbol, exchange, is_commodity = cvi.resolve_instrument(kite, symbol)
        df = cvi.fetch_candles_with_warmup(kite, token, "day", target_date, is_commodity)
        if df.empty or len(df) < 5:
            return None

        quote_key = f"{exchange}:{tradingsymbol}"

        # Daily live window (15:00-15:30 IST): inject today's candle from kite.quote()
        # so all daily indicators reflect the current session for a next-day verdict.
        if target_date == date.today() and cvi.is_daily_live_window():
            live_row = (
                _build_live_candle_from_quote(prefetched_quote, target_date)
                if prefetched_quote is not None
                else cvi.build_live_daily_candle(kite, quote_key, target_date)
            )
            if live_row is not None and df.iloc[-1]["date"].date() < target_date:
                df = pd.concat([df, pd.DataFrame([live_row])], ignore_index=True)

        df = cvi.compute_indicators(df, is_commodity, target_date, is_intraday=False)
        df = cvi.detect_divergences(df)
        df = cvi.evaluate_signals(df, cfg)
        df = cvi.enrich_interpretations(df)

        # Persist last 10 Daily rows + Institutional Summary for this stock
        try:
            candles_10, summary_10 = _build_detail_payload(
                symbol, tradingsymbol, "day", df, target_date,
                num_rows=10, is_commodity=is_commodity, is_intraday=False, is_live_daily=False
            )
            _save_detail_to_db(symbol, tradingsymbol, "day", target_date.isoformat(), candles_10, summary_10)
        except Exception:
            pass

        last_r = df.iloc[-1]
        prev_r = df.iloc[-2] if len(df) >= 2 else last_r

        # Calculate daily change % from live Kite quote (authoritative).
        close = float(last_r["Close"])
        chg_pct = 0.0
        try:
            q_data = prefetched_quote if prefetched_quote is not None else kite.quote([quote_key]).get(quote_key, {})
            ltp = float(q_data.get("last_price", 0))
            ohlc_prev = float(q_data.get("ohlc", {}).get("close", 0))
            if ltp > 0:
                close = ltp
            if ohlc_prev > 0 and ltp > 0:
                chg_pct = round(((ltp - ohlc_prev) / ohlc_prev * 100.0), 2)
            elif float(prev_r["Close"]) > 0:
                chg_pct = round(((close - float(prev_r["Close"])) / float(prev_r["Close"]) * 100.0), 2)
        except Exception:
            prev_close = float(prev_r["Close"])
            chg_pct = round(((close - prev_close) / prev_close * 100.0), 2) if prev_close > 0 else 0.0

        return {
            "symbol": symbol,
            "tradingsymbol": tradingsymbol,
            "token": int(token),
            "exchange": str(exchange),
            "is_commodity": bool(is_commodity),
            "open": _safe_float(last_r["Open"]),
            "high": _safe_float(last_r["High"]),
            "low": _safe_float(last_r["Low"]),
            "close": _safe_float(close),
            "chg_pct": _safe_float(chg_pct),
            "vwap": _safe_float(last_r["VWAP"]),
            "vwap_stance": str(last_r["VWAP_Stance"]),
            "vwap_chg": _safe_float(last_r["VWAP_Chg"]),
            "ema9": _safe_float(last_r["EMA9"]),
            "ema21": _safe_float(last_r["EMA21"]),
            "candle_tag": str(last_r.get("Candle_Tag", "—")),
            "candle_pattern": str(last_r.get("Candle_Pattern", "—")),
            "candle_type": str(last_r.get("Candle_Type", "—")),
            "gap_ema9_pct": _safe_float(last_r["Gap_EMA9_Pct"]),
            "gap_vwap_pct": _safe_float(last_r["Gap_VWAP_Pct"]),
            "cum_vol": _safe_float(last_r["CumVol"], 0),
            "cum_vol_fmt": cvi.format_volume(_safe_float(last_r["CumVol"], 0)),
            "volume": _safe_float(last_r["Volume"], 0),
            "vol_fmt": cvi.format_volume(_safe_float(last_r["Volume"], 0)),
            "delta": _safe_float(last_r["Delta"], 0),
            "delta_ratio": _safe_float(last_r["DeltaRatio"], 3),
            "vol_control": str(last_r["Volume_Control"]),
            "vol_activity": str(last_r["Volume_Activity"]),
            "rvol": _safe_float(last_r["RVOL"]),
            "rsi": _safe_float(last_r["RSI"], 1),
            "rsi_status": str(last_r["RSI_Status"]),
            "macd": _safe_float(last_r["MACD"]),
            "macd_hist": _safe_float(last_r["MACD_Hist"]),
            "macd_status": str(last_r["MACD_Status"]),
            "adx": _safe_float(last_r["ADX"], 1),
            "market_regime": str(last_r["Market_Regime"]),
            "actionable_verdict": cvi.compute_summary_verdict(df.tail(5), n_sessions=5, is_intraday=False),
            "divergence": str(last_r["Divergence"]),
        }
    except Exception:
        return None


def _background_board_scan(kite, symbols, target_date, cfg):
    """Background worker to scan all F&O stocks with batched quotes and rate-limiting."""
    results = []
    # Save snapshot path
    snap_cache_file = os.path.join(SCRIPT_DIR, "vol_imbalance_cache.json")
    resolved_map, quotes_map = _batch_fetch_quotes(kite, symbols)

    for sym in symbols:
        try:
            res_info = resolved_map.get(sym)
            q_data = None
            if res_info is not None:
                q_data = quotes_map.get(f"{res_info[2]}:{res_info[1]}")
            res = _compute_stock_summary(
                kite, sym, target_date, cfg,
                resolved=res_info, prefetched_quote=q_data
            )
            if res:
                results.append(res)
            # Throttle to stay safely under Kite historical_data rate limit (2.5 req/sec < 3 req/sec)
            time.sleep(0.40)
        except Exception:
            continue

    if results:
        # Sort by best absolute gap or volume
        results = _sanitize_json_obj(results)
        results.sort(key=lambda x: abs(x.get("gap_ema9_pct", 0)), reverse=True)
        payload = _sanitize_json_obj({
            "stocks": results,
            "count": len(results),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        with _board_lock:
            _board_cache["data"] = payload
            _board_cache["ts"] = time.time()
            _board_cache["is_scanning"] = False

        try:
            with open(snap_cache_file, "w") as f:
                json.dump(payload, f)
        except Exception:
            pass
        _save_board_to_db(results, target_date.isoformat())
        try:
            from vi_ml_engine import run_ml_pipeline
            run_ml_pipeline(target_date.isoformat())
        except Exception:
            pass
    else:
        with _board_lock:
            _board_cache["is_scanning"] = False


_eod_scheduler_started = False
_eod_scheduler_lock = threading.Lock()
_DEFAULT_VI_CFG = {
    "rvol_high": 1.5, "rvol_climax": 2.0, "delta_ratio": 0.40, "clv_trigger": 0.60,
    "cross_min_sep": 0.10, "overext_bull": 3.5, "overext_bear": -3.5,
}


def should_trigger_vi_eod_scan(now_ist, last_run_date: str) -> bool:
    """Return True if NSE working day 15:11..15:29 IST and not yet scanned today."""
    if not _is_nse_working_day(now_ist):
        return False
    today_str = now_ist.strftime("%Y-%m-%d")
    if last_run_date == today_str:
        return False
    hm = (now_ist.hour, now_ist.minute)
    return (15, 11) <= hm < (15, 30)


def start_vi_eod_scheduler(get_kite_fn):
    """Start daemon thread that auto-populates Vol Imbalance DB before 3:15 PM IST."""
    global _eod_scheduler_started
    with _eod_scheduler_lock:
        if _eod_scheduler_started:
            return
        _eod_scheduler_started = True

    def _scheduler_loop():
        import pytz
        tz = pytz.timezone("Asia/Kolkata")
        last_run_date = None
        while True:
            try:
                now_ist = datetime.now(tz)
                if should_trigger_vi_eod_scan(now_ist, last_run_date):
                    kite = get_kite_fn() if callable(get_kite_fn) else None
                    if kite:
                        symbols = _get_scanner_symbols(kite)
                        if symbols:
                            with _board_lock:
                                already_scanning = _board_cache.get("is_scanning", False)
                                if not already_scanning:
                                    _board_cache["is_scanning"] = True
                            if not already_scanning:
                                last_run_date = now_ist.strftime("%Y-%m-%d")
                                _background_board_scan(kite, symbols, now_ist.date(), dict(_DEFAULT_VI_CFG))
            except Exception:
                pass
            time.sleep(30)

    threading.Thread(target=_scheduler_loop, daemon=True, name="VolImbalanceEODScheduler").start()


# ==============================================================================
# ROUTE 1: BOARD SUMMARY FOR ALL F&O STOCKS
# ==============================================================================

@vol_imbalance_bp.route("/board", methods=["GET"])
def get_vol_imbalance_board():
    """
    Returns latest Volume Imbalance analysis across all F&O stocks.
    DB-first on cold start / EOD / offline; triggers background Kite refresh if stale.
    """
    req_date = request.args.get("date", "").strip()
    if req_date:
        if not _is_nse_working_day(req_date):
            try:
                req_date = _last_nse_working_day(datetime.strptime(req_date[:10], "%Y-%m-%d").date()).isoformat()
            except ValueError:
                req_date = _last_nse_working_day(date.today()).isoformat()
        db_data = _load_board_from_db(req_date)
        if db_data:
            return jsonify({**db_data, "from_cache": True, "is_scanning": False})

    kite = _get_kite()
    target_date = _last_nse_working_day(date.today())
    cfg = {"rvol_high": 1.5, "rvol_climax": 2.0, "delta_ratio": 0.40, "clv_trigger": 0.60,
           "cross_min_sep": 0.10, "overext_bull": 3.5, "overext_bear": -3.5}

    with _board_lock:
        cached_data = _board_cache.get("data")
        cache_age = time.time() - _board_cache.get("ts", 0.0)
        is_fresh = cached_data is not None and cache_age < _BOARD_TTL_SEC
        is_scanning = _board_cache.get("is_scanning", False)

    # Cold start check: DB first, then persistent JSON file fallback
    if cached_data is None:
        db_data = _load_board_from_db()
        if db_data:
            with _board_lock:
                _board_cache["data"] = db_data
                _board_cache["ts"] = time.time() - (_BOARD_TTL_SEC - 30)
            cached_data = db_data
        else:
            snap_file = os.path.join(SCRIPT_DIR, "vol_imbalance_cache.json")
            if os.path.exists(snap_file):
                try:
                    with open(snap_file, "r") as f:
                        file_data = _sanitize_json_obj(json.load(f))
                    with _board_lock:
                        _board_cache["data"] = file_data
                        _board_cache["ts"] = time.time() - (_BOARD_TTL_SEC - 30)
                    cached_data = file_data
                except Exception:
                    pass

    if not kite:
        if cached_data is not None:
            stocks = _sanitize_json_obj(cached_data.get("stocks", []))
            return jsonify({
                "stocks": stocks,
                "count": len(stocks),
                "updated_at": cached_data.get("updated_at", "--"),
                "from_cache": True,
                "from_db": bool(cached_data.get("from_db")),
                "is_scanning": False,
            })
        return jsonify({"error": "Kite session unavailable and no DB data yet.", "stocks": []}), 503

    # If stale or empty and not currently scanning, spawn background worker
    if (not is_fresh or cached_data is None) and not is_scanning:
        symbols = _get_scanner_symbols(kite)
        if symbols:
            with _board_lock:
                _board_cache["is_scanning"] = True
            t = threading.Thread(
                target=_background_board_scan,
                args=(kite, symbols, target_date, cfg),
                daemon=True,
                name="VolImbalanceBoardWorker"
            )
            t.start()

    # Serve cached data immediately
    if cached_data is not None:
        stocks = _sanitize_json_obj(cached_data.get("stocks", []))
        return jsonify({
            "stocks": stocks,
            "count": len(stocks),
            "updated_at": cached_data.get("updated_at", "--"),
            "from_cache": True,
            "is_scanning": _board_cache.get("is_scanning", False),
        })

    # Initial warm-up response
    return jsonify({
        "stocks": [],
        "count": 0,
        "updated_at": "--",
        "from_cache": False,
        "is_scanning": True,
        "message": "Initial Volume Imbalance calculation running in background. Data will populate shortly."
    })


# ==============================================================================
# ROUTE 2: CANDLE-BY-CANDLE DETAIL & SUMMARY FOR EXPANDED MODAL
# ==============================================================================

def _build_detail_payload(sym, tradingsymbol, iv, df, target_date, num_rows=10, is_commodity=False, is_intraday=False, is_live_daily=False):
    """Build formatted candle rows and summary card from an indicator-enriched DataFrame."""
    iv_cfg = cvi.INTERVAL_CONFIG.get(iv, cvi.INTERVAL_CONFIG["5m"])
    df = df.copy()
    if "Chg_Pct" not in df.columns:
        df["Chg_Pct"] = ((df["Close"] - df["Close"].shift(1)) / df["Close"].shift(1) * 100.0).round(2).fillna(0.0)

    if is_intraday:
        slice_df = df[df["date_only"] == target_date].copy()
        if slice_df.empty:
            latest_sess = df["date_only"].max()
            slice_df = df[df["date_only"] == latest_sess].copy()
            target_date = latest_sess
    else:
        slice_df = df[df["date_only"] <= target_date].copy()

    if slice_df.empty:
        slice_df = df.tail(num_rows)

    display_df = slice_df.tail(num_rows) if num_rows > 0 else slice_df

    candles = []
    for _, r in display_df.iterrows():
        t_str = r["date"].strftime("%H:%M") if is_intraday else r["date"].strftime("%Y-%m-%d")
        candles.append({
            "time": t_str,
            "date_iso": r["date"].isoformat(),
            "price": _safe_float(r["Close"]),
            "open": _safe_float(r["Open"]),
            "high": _safe_float(r["High"]),
            "low": _safe_float(r["Low"]),
            "close": _safe_float(r["Close"]),
            "chg_pct": _safe_float(r.get("Chg_Pct", 0.0)),
            "volume": int(r["Volume"]),
            "vol_fmt": cvi.format_volume(float(r["Volume"])),
            "cum_vol": int(r["CumVol"]),
            "cum_vol_fmt": cvi.format_volume(float(r["CumVol"])),
            "vwap": _safe_float(r["VWAP"]),
            "vwap_stance": str(r["VWAP_Stance"]),
            "vwap_chg": _safe_float(r["VWAP_Chg"]),
            "ema9": _safe_float(r["EMA9"]),
            "ema21": _safe_float(r["EMA21"]),
            "candle_tag": str(r.get("Candle_Tag", "—")),
            "candle_pattern": str(r.get("Candle_Pattern", "—")),
            "candle_type": str(r.get("Candle_Type", "—")),
            "gap_ema9_pct": _safe_float(r["Gap_EMA9_Pct"]),
            "gap_vwap_pct": _safe_float(r["Gap_VWAP_Pct"]),
            "delta": _safe_float(r["Delta"], 0),
            "delta_ratio": _safe_float(r["DeltaRatio"], 3),
            "vol_control": str(r["Volume_Control"]),
            "vol_activity": str(r["Volume_Activity"]),
            "rvol": _safe_float(r["RVOL"]),
            "rsi": _safe_float(r["RSI"], 1),
            "rsi_status": str(r["RSI_Status"]),
            "rsi_meaning": str(r["RSI_Meaning"]),
            "macd": _safe_float(r["MACD"]),
            "macd_signal": _safe_float(r["MACD_Signal"]),
            "macd_hist": _safe_float(r["MACD_Hist"]),
            "macd_status": str(r["MACD_Status"]),
            "macd_meaning": str(r["MACD_Meaning"]),
            "adx": _safe_float(r["ADX"], 1),
            "market_regime": str(r["Market_Regime"]),
            "actionable_verdict": str(r["Actionable_Verdict"]),
            "divergence": str(r["Divergence"]),
        })

    tot_vol = float(slice_df["Volume"].sum())
    tot_bull = float(slice_df["BullVol"].sum())
    tot_bear = float(slice_df["BearVol"].sum())
    net_disp = tot_bull - tot_bear
    bull_pct = round((tot_bull / tot_vol * 100.0) if tot_vol > 0 else 50.0, 1)
    bear_pct = round((tot_bear / tot_vol * 100.0) if tot_vol > 0 else 50.0, 1)
    ratio = round((tot_bull / tot_bear) if tot_bear > 0 else 1.0, 2)

    last_r = slice_df.iloc[-1]
    prev_r = slice_df.iloc[-2] if len(slice_df) >= 2 else last_r

    rsi_status, rsi_interp, _ = cvi.interpret_rsi(float(last_r["RSI"]))
    rsi_dir = "Rising ▲" if float(last_r["RSI"]) >= float(prev_r["RSI"]) else "Falling ▼"
    macd_status, macd_interp, macd_terr = cvi.interpret_macd(
        float(last_r["MACD"]), float(last_r["MACD_Signal"]), float(last_r["MACD_Hist"]), float(prev_r["MACD_Hist"])
    )

    summary = {
        "symbol": sym,
        "tradingsymbol": tradingsymbol,
        "interval": iv_cfg["label"],
        "target_date": target_date.isoformat(),
        "close": _safe_float(last_r["Close"]),
        "chg_pct": _safe_float(last_r.get("Chg_Pct", 0.0)),
        "total_vol": _safe_float(tot_vol, 0),
        "total_vol_fmt": cvi.format_volume(tot_vol),
        "bull_pct": _safe_float(bull_pct, 1),
        "bear_pct": _safe_float(bear_pct, 1),
        "ratio": _safe_float(ratio),
        "net_disp": _safe_float(net_disp, 0),
        "cvd": _safe_float(last_r["SessionCVD"], 0),
        "vwap": _safe_float(last_r["VWAP"]),
        "vwap_stance": str(last_r["VWAP_Stance"]),
        "vwap_chg": _safe_float(last_r["VWAP_Chg"]),
        "ema9": _safe_float(last_r["EMA9"]),
        "ema21": _safe_float(last_r["EMA21"]),
        "candle_tag": str(last_r.get("Candle_Tag", "—")),
        "candle_pattern": str(last_r.get("Candle_Pattern", "—")),
        "candle_type": str(last_r.get("Candle_Type", "—")),
        "gap_ema9_pct": _safe_float(last_r["Gap_EMA9_Pct"]),
        "gap_vwap_pct": _safe_float(last_r["Gap_VWAP_Pct"]),
        "rsi": _safe_float(last_r["RSI"], 1),
        "rsi_status": rsi_status,
        "rsi_dir": rsi_dir,
        "rsi_interp": rsi_interp,
        "macd": _safe_float(last_r["MACD"]),
        "macd_hist": _safe_float(last_r["MACD_Hist"]),
        "macd_status": macd_status,
        "macd_interp": macd_interp,
        "macd_terr": macd_terr,
        "adx": _safe_float(last_r["ADX"], 1),
        "regime": "TRENDING" if _safe_float(last_r["ADX"], 1) >= 22.0 else "CHOP / RANGE",
        "actionable_verdict": cvi.compute_summary_verdict(
            slice_df,
            n_sessions=5 if not is_intraday else (20 if iv == "5m" else 12),
            is_intraday=is_intraday,
        ),
        "is_live_daily": is_live_daily,
        "verdict_context": "PRE_CLOSE" if is_live_daily else ("LIVE_SESSION" if is_intraday else "EOD"),
        "verdict_label": (
            "\u26a1 PRE-CLOSE VERDICT \u2014 Next Day Stance"
            if is_live_daily else
            ("\U0001f4c5 NEXT DAY BIAS" if not is_intraday else "\u26a1 LIVE SESSION SIGNAL \u2014 Current Direction")
        ),
        "is_market_open": is_live_daily or cvi.is_market_open(is_commodity, target_date),
        "is_intraday": is_intraday,
    }
    return candles, summary


@vol_imbalance_bp.route("/detail", methods=["GET"])
def get_vol_imbalance_detail():
    """
    Returns detailed candle breakdown + institutional disparity summary for a specific symbol.
    Parameters:
      - symbol: Stock/Commodity/Index symbol (e.g. BAJAJ-AUTO, PATANJALI, NIFTY)
      - interval: day, 15m, 5m (Default: day)
      - rows: number of recent candles (Default: 10)
    """
    sym = request.args.get("symbol", "").strip().upper()
    if not sym:
        return jsonify({"error": "Symbol is required"}), 400

    raw_iv = request.args.get("interval", "day").strip().lower()
    iv = cvi.normalize_interval(raw_iv)
    num_rows = int(request.args.get("rows", 10))

    target_date_str = request.args.get("date")
    raw_target = datetime.strptime(target_date_str, "%Y-%m-%d").date() if target_date_str else date.today()
    target_date = _last_nse_working_day(raw_target)
    effective_date_str = target_date.isoformat()

    if iv == "day":
        is_market_closed_now = not cvi.is_market_open(False, target_date) and not cvi.is_daily_live_window()
        if (target_date_str and target_date < date.today()) or is_market_closed_now:
            db_res = _load_detail_from_db(sym, iv, num_rows, effective_date_str)
            if db_res:
                return jsonify(db_res)

    kite = _get_kite()
    if not kite:
        db_res = _load_detail_from_db(sym, iv, num_rows, target_date_str)
        if db_res:
            return jsonify(db_res)
        return jsonify({"error": "Kite session unavailable. Please authenticate."}), 503

    try:
        token, tradingsymbol, exchange, is_commodity = cvi.resolve_instrument(kite, sym)
        cfg = {"rvol_high": 1.5, "rvol_climax": 2.0, "delta_ratio": 0.40, "clv_trigger": 0.60,
               "cross_min_sep": 0.10, "overext_bull": 3.5, "overext_bear": -3.5}
        iv_cfg = cvi.INTERVAL_CONFIG.get(iv, cvi.INTERVAL_CONFIG["5m"])
        is_intraday = iv_cfg["is_intraday"]

        df = cvi.fetch_candles_with_warmup(kite, token, iv, target_date, is_commodity)
        if df.empty:
            return jsonify({"error": f"No historical candle data available for {sym} ({iv})."}), 404

        # Daily live window (15:00-15:30 IST): inject today's exchange-native OHLCV candle
        # so daily indicators (EMA, CLV, wicks, RVOL, ADX) reflect the current session,
        # enabling a pre-close next-day actionable verdict.
        is_live_daily = False
        if iv == "day" and target_date == date.today() and cvi.is_daily_live_window():
            quote_key_lw = f"{exchange}:{tradingsymbol}"
            live_row = cvi.build_live_daily_candle(kite, quote_key_lw, target_date)
            if live_row is not None and not df.empty and df.iloc[-1]["date"].date() < target_date:
                df = pd.concat([df, pd.DataFrame([live_row])], ignore_index=True)
                is_live_daily = True

        df = cvi.compute_indicators(df, is_commodity, target_date, is_intraday=is_intraday)
        df = cvi.detect_divergences(df)
        df = cvi.evaluate_signals(df, cfg)
        df = cvi.enrich_interpretations(df)

        candles, summary = _build_detail_payload(
            sym, tradingsymbol, iv, df, target_date,
            num_rows=num_rows, is_commodity=is_commodity, is_intraday=is_intraday, is_live_daily=is_live_daily
        )
        _save_detail_to_db(sym, tradingsymbol, iv, target_date.isoformat(), candles, summary)

        return jsonify({
            "symbol": sym,
            "tradingsymbol": tradingsymbol,
            "interval": iv,
            "candles": candles,
            "summary": summary
        })

    except Exception as e:
        db_res = _load_detail_from_db(sym, iv, num_rows, target_date_str)
        if db_res:
            return jsonify(db_res)
        return jsonify({"error": str(e)}), 500


@vol_imbalance_bp.route("/sectors", methods=["GET"])
def get_vol_imbalance_sectors():
    """
    Returns compact 10-day daily metrics across all F&O stocks from vol_imbalance_history
    for frontend Sectoral Summary, 10-Day Rotation Matrix, and Inline Sector Charting.
    """
    days = min(max(int(request.args.get("days", 10) or 10), 1), 30)
    try:
        conn = sqlite3.connect(_get_vi_db_path(), timeout=10.0)
        conn.row_factory = sqlite3.Row
        _ensure_vi_tables(conn)
        date_rows = conn.execute(
            """
            SELECT session_date
            FROM vol_imbalance_history
            WHERE interval = 'day'
            GROUP BY session_date
            HAVING COUNT(DISTINCT symbol) >= 20
            ORDER BY session_date DESC
            """
        ).fetchall()
        dates = sorted([
            r["session_date"]
            for r in date_rows
            if r["session_date"] and _is_nse_working_day(r["session_date"])
        ][:days])
        if not dates:
            conn.close()
            return jsonify({"dates": [], "rows": []})

        placeholders = ",".join("?" for _ in dates)
        db_rows = conn.execute(
            f"""
            SELECT symbol, session_date, chg_pct, gap_ema9_pct, rvol, actionable_verdict
            FROM vol_imbalance_history
            WHERE interval = 'day' AND session_date IN ({placeholders})
            """,
            dates,
        ).fetchall()
        conn.close()

        rows = _sanitize_json_obj([
            {
                "symbol": r["symbol"],
                "date": r["session_date"],
                "chg_pct": float(r["chg_pct"] or 0.0),
                "gap_ema9_pct": float(r["gap_ema9_pct"] or 0.0),
                "rvol": float(r["rvol"] or 0.0),
                "verdict": r["actionable_verdict"] or "—",
            }
            for r in db_rows
        ])
        return jsonify({"dates": dates, "rows": rows})
    except Exception as e:
        return jsonify({"dates": [], "rows": [], "error": str(e)}), 500
        return jsonify({"error": f"Failed to compute volume imbalance for {sym}: {e}"}), 500
