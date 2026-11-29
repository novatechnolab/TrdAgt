#!/usr/bin/env python3
"""
candle_volume_imbalance.py
Professional Volume Imbalance + RSI + MACD Signal Engine.

Features:
- Multi-Interval Support: 5m, 15m, Daily (and 1m, 3m, 30m, 60m).
- Multi-Timeframe Confluence Mode (--interval multi or -i 5m,15m,day).
- Dual Traffic Engine:
    * Historical Mode (back-analysis, EOD summary, CSV/JSON export)
    * Live Traffic Mode: Real-time KiteTicker WebSocket streaming + REST polling fallback.
- Close Location Value (CLV) estimated Bull / Bear Volume & Disparity (Delta).
- Session Cumulative Volume Delta (CVD) & Session VWAP (Intraday) vs Rolling 20-Day CVD/VWAP (Daily).
- Rolling RVOL, RSI(14), MACD(12,26,9), ADX(14), and Swing Pivot Divergences.
- Multi-Evidence Confluence Scoring & Retail Human-Readable Interpretations.
"""

import os
import sys
import json
import time
import math
import signal
import sqlite3
import threading
import argparse
from datetime import datetime, date, timedelta, time as dt_time, timezone
import pandas as pd
import numpy as np

# Ensure backend directory is importable
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.join(SCRIPT_DIR, "app", "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# SQLite Cache DB Path
DB_PATH = os.path.join(BACKEND_DIR, "tradesignal_cache.db")

# IST timezone for live session window detection
IST = timezone(timedelta(hours=5, minutes=30))

# ANSI Color Codes
CLR_RESET = "\033[0m"
CLR_BOLD = "\033[1m"
CLR_GREEN = "\033[92m"
CLR_RED = "\033[91m"
CLR_YELLOW = "\033[93m"
CLR_CYAN = "\033[96m"
CLR_MAGENTA = "\033[95m"
CLR_DIM = "\033[90m"
CLR_BG_DARK = "\033[40m"


# ==============================================================================
# 1. INTERVAL CONFIGURATION & CONSTANTS
# ==============================================================================

INTERVAL_CONFIG = {
    "1m": {"kite": "minute", "warmup_days": 3, "is_intraday": True, "label": "1m", "sec": 60},
    "3m": {"kite": "3minute", "warmup_days": 4, "is_intraday": True, "label": "3m", "sec": 180},
    "5m": {"kite": "5minute", "warmup_days": 6, "is_intraday": True, "label": "5m", "sec": 300},
    "15m": {"kite": "15minute", "warmup_days": 10, "is_intraday": True, "label": "15m", "sec": 900},
    "30m": {"kite": "30minute", "warmup_days": 20, "is_intraday": True, "label": "30m", "sec": 1800},
    "60m": {"kite": "60minute", "warmup_days": 40, "is_intraday": True, "label": "60m", "sec": 3600},
    "1h": {"kite": "60minute", "warmup_days": 40, "is_intraday": True, "label": "60m", "sec": 3600},
    "day": {"kite": "day", "warmup_days": 365, "is_intraday": False, "label": "Daily", "sec": 86400},
    "daily": {"kite": "day", "warmup_days": 365, "is_intraday": False, "label": "Daily", "sec": 86400},
    "1d": {"kite": "day", "warmup_days": 365, "is_intraday": False, "label": "Daily", "sec": 86400},
    "d": {"kite": "day", "warmup_days": 365, "is_intraday": False, "label": "Daily", "sec": 86400},
}


def normalize_interval(iv: str) -> str:
    """Normalize input interval string."""
    clean = iv.strip().lower()
    if clean in ("day", "daily", "1d", "d"):
        return "day"
    if clean in INTERVAL_CONFIG:
        return clean
    return "5m"


def parse_intervals(interval_arg: str) -> list:
    """Parse single or multiple intervals from CLI argument."""
    clean = interval_arg.strip().lower()
    if clean in ("multi", "all"):
        return ["5m", "15m", "day"]
    parts = [p.strip() for p in clean.split(",") if p.strip()]
    normalized = []
    for p in parts:
        norm = normalize_interval(p)
        if norm not in normalized:
            normalized.append(norm)
    return normalized if normalized else ["5m"]


# ==============================================================================
# 2. KITE CLIENT & SESSION INITIALIZATION
# ==============================================================================

def get_kite_session():
    """Load credentials from the active Flask backend session file."""
    session_file = os.path.join(BACKEND_DIR, ".kite_session.json")
    if not os.path.exists(session_file):
        print(f"{CLR_RED}[ERROR] Kite session file not found: {session_file}{CLR_RESET}")
        print("Please ensure the TradeSignal backend is running and authenticated.")
        sys.exit(1)

    try:
        with open(session_file, "r") as f:
            sess = json.load(f)
        api_key = os.environ.get("KITE_API_KEY", sess.get("api_key", "")).strip()
        access_token = sess.get("access_token", "").strip()
        if not api_key or not access_token:
            raise ValueError("Session file is missing api_key or access_token.")
        return api_key, access_token
    except Exception as e:
        print(f"{CLR_RED}[ERROR] Failed to load Kite session credentials: {e}{CLR_RESET}")
        sys.exit(1)


def get_kite_client():
    """Initialize authenticated KiteConnect client instance."""
    from kiteconnect import KiteConnect
    api_key, access_token = get_kite_session()
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    return kite


# ==============================================================================
# 3. INSTRUMENT RESOLVER
# ==============================================================================

INDEX_MAP = {
    "NIFTY": "NIFTY", "NIFTY 50": "NIFTY", "NIFTY50": "NIFTY",
    "BANKNIFTY": "BANKNIFTY", "NIFTY BANK": "BANKNIFTY",
    "FINNIFTY": "FINNIFTY", "NIFTY FIN SERVICE": "FINNIFTY",
    "MIDCPNIFTY": "MIDCPNIFTY", "NIFTY MIDCAP SELECT": "MIDCPNIFTY",
    "SENSEX": "SENSEX", "BSE:SENSEX": "SENSEX", "BSESENSEX": "SENSEX"
}

COMMODITIES = {"CRUDEOILM", "CRUDEOIL", "NATURALGAS", "GOLD", "GOLDM", "SILVER", "SILVERM", "COPPER"}


def resolve_instrument(kite, symbol: str, use_futures: bool = False):
    """
    Resolve symbol to (instrument_token, tradingsymbol, exchange, is_commodity).
    Automatically maps spot indices/commodities to front-month (latest active) futures.
    """
    clean = symbol.strip().upper()
    is_commodity = clean in COMMODITIES or clean.startswith("CRUDE") or clean.startswith("NATURAL")
    today_d = date.today()

    # 1. Commodities (MCX)
    if is_commodity:
        try:
            from oi_spurt_routes import get_instruments, COMMODITY_EXCHANGE
            exch = "MCX" if clean.startswith("CRUDE") else COMMODITY_EXCHANGE.get(clean, "MCX")
            insts = get_instruments(kite, exch)
            # Direct contract symbol match first
            direct = [i for i in insts if i.get("tradingsymbol") == clean]
            if direct:
                return direct[0]["instrument_token"], direct[0]["tradingsymbol"], exch, True

            futs = [
                i for i in insts
                if i.get("name") == clean and i.get("instrument_type") == "FUT"
                and i.get("expiry") and i["expiry"] >= today_d
            ]
            futs.sort(key=lambda x: x["expiry"])
            if futs:
                target = futs[0]
                return target["instrument_token"], target["tradingsymbol"], exch, True
        except Exception as e:
            print(f"{CLR_YELLOW}[WARN] Commodity resolution error: {e}{CLR_RESET}")

    # 2. SENSEX -> Front-month BFO Futures
    if clean in ("SENSEX", "BSE:SENSEX", "BSESENSEX"):
        try:
            from oi_spurt_routes import get_instruments
            insts = get_instruments(kite, "BFO")
            direct = [i for i in insts if i.get("tradingsymbol") == clean]
            if direct:
                return direct[0]["instrument_token"], direct[0]["tradingsymbol"], "BFO", False

            futs = [
                i for i in insts
                if i.get("name") == "SENSEX" and i.get("instrument_type") == "FUT"
                and i.get("expiry") and i["expiry"] >= today_d
            ]
            futs.sort(key=lambda x: x["expiry"])
            if futs:
                target = futs[0]
                return target["instrument_token"], target["tradingsymbol"], "BFO", False
        except Exception as e:
            print(f"{CLR_YELLOW}[WARN] SENSEX futures resolution error: {e}{CLR_RESET}")

    # 3. Indices -> Front-month NFO Futures
    if clean in INDEX_MAP:
        idx_key = INDEX_MAP[clean]
        try:
            from oi_spurt_routes import get_instruments
            insts = get_instruments(kite, "NFO")
            direct = [i for i in insts if i.get("tradingsymbol") == clean]
            if direct:
                return direct[0]["instrument_token"], direct[0]["tradingsymbol"], "NFO", False

            futs = [
                i for i in insts
                if i.get("name") == idx_key and i.get("instrument_type") == "FUT"
                and i.get("expiry") and i["expiry"] >= today_d
            ]
            futs.sort(key=lambda x: x["expiry"])
            if futs:
                target = futs[0]
                return target["instrument_token"], target["tradingsymbol"], "NFO", False
        except Exception as e:
            print(f"{CLR_YELLOW}[WARN] Index futures resolution error: {e}{CLR_RESET}")

    # 4. Equities: Optional NFO Futures
    if use_futures:
        try:
            from oi_spurt_routes import get_instruments
            insts = get_instruments(kite, "NFO")
            futs = [
                i for i in insts
                if i.get("name") == clean and i.get("instrument_type") == "FUT"
                and i.get("expiry") and i["expiry"] >= today_d
            ]
            futs.sort(key=lambda x: x["expiry"])
            if futs:
                target = futs[0]
                return target["instrument_token"], target["tradingsymbol"], "NFO", False
        except Exception as e:
            print(f"{CLR_YELLOW}[WARN] Stock futures resolution error: {e}{CLR_RESET}")

    # 5. Standard NSE Equity
    try:
        from oi_spurt_routes import get_instruments
        insts = get_instruments(kite, "NSE")
        eqs = [i for i in insts if i.get("tradingsymbol") == clean and i.get("instrument_type") == "EQ"]
        if eqs:
            return eqs[0]["instrument_token"], eqs[0]["tradingsymbol"], "NSE", False
    except Exception as e:
        print(f"{CLR_YELLOW}[WARN] Equity resolution error: {e}{CLR_RESET}")

    raise ValueError(f"Could not resolve token for '{symbol}'. Please verify symbol name.")


# ==============================================================================
# 4. HISTORICAL CANDLE FETCHING WITH SQLITE CACHING & DELTA SYNC
# ==============================================================================

def _init_ohlcv_db():
    """Ensure ohlcv table and indexing exist in tradesignal_cache.db."""
    try:
        if not os.path.exists(DB_PATH):
            os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS ohlcv (
                    instrument_token INTEGER NOT NULL,
                    date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume INTEGER NOT NULL,
                    interval TEXT NOT NULL DEFAULT 'day',
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (instrument_token, date, interval)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ohlcv_token_interval_date ON ohlcv (instrument_token, interval, date);")
            conn.commit()
    except Exception:
        pass


def fetch_daily_candles_with_cache(kite, token: int, target_date: date, warmup_sessions: int = 60) -> pd.DataFrame:
    """
    Fetch Daily candles with SQLite incremental delta sync:
    1. Query tradesignal_cache.db for latest cached date for this token.
    2. If up to date with target_date, read directly from SQLite (0 Kite API calls).
    3. If delta exists, fetch only missing delta days from Kite, upsert into SQLite, and return history.
    4. If no cache exists, fetch historical daily candles once, seed SQLite, and return history.
    5. Returns DataFrame with warmup history (up to warmup_sessions, default 60) for mathematically stable indicators.
    """
    _init_ohlcv_db()
    today_d = date.today()
    target_d = target_date if target_date else today_d
    target_d_str = target_d.strftime("%Y-%m-%d")

    max_cached_date = None
    try:
        with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT MAX(date) FROM ohlcv WHERE instrument_token = ? AND interval = 'day'",
                (token,)
            )
            row = cur.fetchone()
            if row and row[0]:
                max_cached_date = row[0]
    except Exception:
        pass

    need_fetch = False
    fetch_from = None
    fetch_to = target_d + timedelta(days=1)

    if not max_cached_date:
        need_fetch = True
        fetch_from = target_d - timedelta(days=365)
    else:
        try:
            max_d = datetime.strptime(max_cached_date, "%Y-%m-%d").date()
            if max_d < target_d:
                need_fetch = True
                fetch_from = max_d
        except Exception:
            need_fetch = True
            fetch_from = target_d - timedelta(days=365)

    if need_fetch and kite:
        try:
            raw = kite.historical_data(
                instrument_token=token,
                from_date=datetime.combine(fetch_from, datetime.min.time()),
                to_date=datetime.combine(fetch_to, datetime.max.time()),
                interval="day",
                oi=True
            )
            if raw:
                now_iso = datetime.now().isoformat()
                data = []
                for c in raw:
                    c_date = c.get("date")
                    if hasattr(c_date, "strftime"):
                        d_str = c_date.strftime("%Y-%m-%d")
                    else:
                        d_str = str(c_date).split("T")[0].split(" ")[0]
                    if not d_str:
                        continue
                    data.append((
                        token,
                        d_str,
                        float(c.get("open", 0)),
                        float(c.get("high", 0)),
                        float(c.get("low", 0)),
                        float(c.get("close", 0)),
                        int(c.get("volume", 0)),
                        "day",
                        now_iso
                    ))
                if data:
                    with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
                        conn.executemany(
                            "INSERT OR REPLACE INTO ohlcv "
                            "(instrument_token, date, open, high, low, close, volume, interval, fetched_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            data
                        )
                        conn.commit()
        except Exception:
            # If offline or rate-limited, fall back to existing SQLite cached data
            pass

    # Read from SQLite up to target_d_str
    try:
        with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute(
                "SELECT date, open as Open, high as High, low as Low, close as Close, volume as Volume "
                "FROM ohlcv "
                "WHERE instrument_token = ? AND interval = 'day' AND date <= ? "
                "ORDER BY date ASC",
                (token, target_d_str)
            )
            rows = [dict(r) for r in cur.fetchall()]
            if rows:
                df = pd.DataFrame(rows)
                df["date"] = pd.to_datetime(df["date"])
                if len(df) > warmup_sessions:
                    df = df.iloc[-warmup_sessions:].reset_index(drop=True)
                return df
    except Exception as e:
        print(f"{CLR_RED}[ERROR] SQLite history load failed: {e}{CLR_RESET}")

    return pd.DataFrame()


def fetch_candles_with_warmup(kite, token: int, interval_str: str, target_date: date, is_commodity: bool):
    """
    Fetch candles for target_date:
    - Daily: Incremental SQLite delta cache (last 10 sessions evaluated with ~60 session indicator warmup).
    - 5m / 15m intraday: Strictly isolated to the last closed session or current session.
    """
    clean = normalize_interval(interval_str)

    # 1. Daily: Use SQLite incremental cache
    if clean == "day":
        df = fetch_daily_candles_with_cache(kite, token, target_date, warmup_sessions=60)
        if not df.empty:
            return df
        # Fallback to direct Kite fetch if SQLite completely empty
        if kite:
            try:
                raw = kite.historical_data(
                    instrument_token=token,
                    from_date=datetime.combine(target_date - timedelta(days=60), datetime.min.time()),
                    to_date=datetime.combine(target_date + timedelta(days=1), datetime.max.time()),
                    interval="day",
                    oi=True
                )
                if raw:
                    df = pd.DataFrame(raw)
                    df["date"] = pd.to_datetime(df["date"])
                    df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}, inplace=True)
                    return df
            except Exception as e:
                print(f"{CLR_RED}[ERROR] Daily fallback fetch failed: {e}{CLR_RESET}")
        return pd.DataFrame()

    # 2. Intraday (5m, 15m): Only last closed session or current session
    cfg = INTERVAL_CONFIG.get(clean, INTERVAL_CONFIG["5m"])
    kite_interval = cfg["kite"]

    # Look back 4 calendar days to guarantee capturing the last trading session across weekends/holidays
    from_date = target_date - timedelta(days=4)
    to_date = target_date + timedelta(days=1)

    try:
        raw = kite.historical_data(
            instrument_token=token,
            from_date=datetime.combine(from_date, datetime.min.time()),
            to_date=datetime.combine(to_date, datetime.max.time()),
            interval=kite_interval,
            oi=True
        )
        if not raw:
            return pd.DataFrame()

        df = pd.DataFrame(raw)
        df["date"] = pd.to_datetime(df["date"])
        df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}, inplace=True)

        # Isolate strictly to the single latest session (last closed session or current session)
        latest_sess_date = df["date"].dt.date.max()
        df = df[df["date"].dt.date == latest_sess_date].reset_index(drop=True)
        return df
    except Exception as e:
        print(f"{CLR_RED}[ERROR] Intraday fetch failed for {interval_str}: {e}{CLR_RESET}")
        return pd.DataFrame()


# ==============================================================================
# 5. TECHNICAL INDICATORS & SWING PIVOTS
# ==============================================================================

def compute_indicators(df: pd.DataFrame, is_commodity: bool, target_date: date, is_intraday: bool = True):
    """
    Computes CLV, Delta, CVD, VWAP, EMA9, EMA21, RSI14, MACD(12,26,9), ADX14, and Swing Pivots.
    Adapts CVD and VWAP calculations for Intraday vs Daily timeframes.
    """
    if len(df) == 0:
        return df

    # --- 1. Close Location Value (CLV) & Estimated Volume Disparity ---
    hl_range = df["High"] - df["Low"]
    zero_mask = hl_range == 0
    clv = np.where(zero_mask, 0.0, (2.0 * df["Close"] - df["High"] - df["Low"]) / np.where(zero_mask, 1.0, hl_range))
    clv = np.clip(clv, -1.0, 1.0)
    df["CLV"] = clv

    df["BullVol"] = df["Volume"] * (1.0 + df["CLV"]) / 2.0
    df["BearVol"] = df["Volume"] * (1.0 - df["CLV"]) / 2.0
    df["Delta"] = df["Volume"] * df["CLV"]
    df["DeltaRatio"] = df["CLV"]

    # --- 2. EMA(9), EMA(20) & Rolling RVOL(20) ---
    df["EMA9"] = df["Close"].ewm(span=9, adjust=False).mean()
    df["EMA21"] = df["Close"].ewm(span=21, adjust=False).mean()
    df["VolSMA20"] = df["Volume"].rolling(window=20, min_periods=5).mean()
    df["RVOL"] = np.where(df["VolSMA20"] > 0, df["Volume"] / df["VolSMA20"], 1.0)

    # --- 3. RSI(14) ---
    delta_price = df["Close"].diff()
    gain = np.where(delta_price > 0, delta_price, 0.0)
    loss = np.where(delta_price < 0, -delta_price, 0.0)
    roll_gain = pd.Series(gain, index=df.index).ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    roll_loss = pd.Series(loss, index=df.index).ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    rs = np.where(roll_loss == 0, 100.0, roll_gain / np.where(roll_loss == 0, 1.0, roll_loss))
    df["RSI"] = 100.0 - (100.0 / (1.0 + rs))

    # --- 4. MACD(12, 26, 9) ---
    ema12 = df["Close"].ewm(span=12, adjust=False).mean()
    ema26 = df["Close"].ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_Signal"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_Hist"] = df["MACD"] - df["MACD_Signal"]

    # --- 5. ADX(14) Regime Filter ---
    tr1 = df["High"] - df["Low"]
    tr2 = (df["High"] - df["Close"].shift(1)).abs()
    tr3 = (df["Low"] - df["Close"].shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr14 = tr.ewm(alpha=1/14, min_periods=14, adjust=False).mean()

    up_move = df["High"] - df["High"].shift(1)
    down_move = df["Low"].shift(1) - df["Low"]
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1/14, min_periods=14, adjust=False).mean() / atr14
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1/14, min_periods=14, adjust=False).mean() / atr14
    dx = 100.0 * (plus_di - minus_di).abs() / np.where((plus_di + minus_di) == 0, 1.0, (plus_di + minus_di))
    df["ADX"] = pd.Series(dx, index=df.index).ewm(alpha=1/14, min_periods=14, adjust=False).mean()

    # --- 6. Session vs Rolling VWAP & CVD ---
    df["date_only"] = df["date"].dt.date
    df["TypPrice"] = (df["High"] + df["Low"] + df["Close"]) / 3.0
    df["TypVol"] = df["TypPrice"] * df["Volume"]

    if is_intraday:
        # Intraday: reset strictly at market open (09:15 / 09:00)
        df["SessionCVD"] = df.groupby("date_only")["Delta"].cumsum()
        df["CumTypVol"] = df.groupby("date_only")["TypVol"].cumsum()
        df["CumVol"] = df.groupby("date_only")["Volume"].cumsum()
        df["VWAP"] = np.where(df["CumVol"] > 0, df["CumTypVol"] / df["CumVol"], df["Close"])
    else:
        # Daily: Continuous 20-Day Rolling CVD, 20-Day Cumulative Volume, and 20-Day Rolling Anchored VWAP
        df["SessionCVD"] = df["Delta"].rolling(window=20, min_periods=1).sum()
        roll_typ_vol = df["TypVol"].rolling(window=20, min_periods=5).sum()
        df["CumVol"] = df["Volume"].rolling(window=20, min_periods=1).sum()
        df["VWAP"] = np.where(df["CumVol"] > 0, roll_typ_vol / df["CumVol"], df["Close"])

    # VWAP Change, Stance (Bullish if Price > VWAP, Bearish if Price < VWAP) & Price Gap %
    df["VWAP_Chg"] = df["VWAP"].diff().fillna(0.0)
    df["VWAP_Stance"] = np.where(df["Close"] >= df["VWAP"], "🟢 Bullish", "🔴 Bearish")
    df["Gap_EMA9_Pct"] = np.where(df["EMA9"] > 0, ((df["Close"] - df["EMA9"]) / df["EMA9"]) * 100.0, 0.0)
    df["Gap_VWAP_Pct"] = np.where(df["VWAP"] > 0, ((df["Close"] - df["VWAP"]) / df["VWAP"]) * 100.0, 0.0)

    # --- 7. Swing High / Swing Low Fractal Pivots ---
    df["PivotHigh"] = False
    df["PivotLow"] = False
    for i in range(2, len(df) - 2):
        if (df["High"].iloc[i] > df["High"].iloc[i-1] and df["High"].iloc[i] > df["High"].iloc[i-2] and
            df["High"].iloc[i] >= df["High"].iloc[i+1] and df["High"].iloc[i] >= df["High"].iloc[i+2]):
            df.iat[i, df.columns.get_loc("PivotHigh")] = True

        if (df["Low"].iloc[i] < df["Low"].iloc[i-1] and df["Low"].iloc[i] < df["Low"].iloc[i-2] and
            df["Low"].iloc[i] <= df["Low"].iloc[i+1] and df["Low"].iloc[i] <= df["Low"].iloc[i+2]):
            df.iat[i, df.columns.get_loc("PivotLow")] = True

    return df


# ==============================================================================
# 6. DIVERGENCE DETECTION ENGINE
# ==============================================================================

def detect_divergences(df: pd.DataFrame):
    """
    Compares consecutive Swing Highs and Swing Lows for RSI, CVD, and MACD divergence.
    """
    df["Divergence"] = "-"
    pivot_high_indices = df.index[df["PivotHigh"]].tolist()
    pivot_low_indices = df.index[df["PivotLow"]].tolist()

    # Bearish Divergences
    for k in range(1, len(pivot_high_indices)):
        i1 = pivot_high_indices[k - 1]
        i2 = pivot_high_indices[k]
        if i2 - i1 < 2 or i2 - i1 > 25:
            continue
        p1, p2 = df["High"].iloc[i1], df["High"].iloc[i2]
        if p2 > p1:
            if df["RSI"].iloc[i2] < df["RSI"].iloc[i1] and df["RSI"].iloc[i2] > 55:
                df.iat[i2, df.columns.get_loc("Divergence")] = "RSI Bear Div"
            elif df["SessionCVD"].iloc[i2] < df["SessionCVD"].iloc[i1]:
                df.iat[i2, df.columns.get_loc("Divergence")] = "CVD Bear Div"
            elif df["MACD_Hist"].iloc[i2] < df["MACD_Hist"].iloc[i1]:
                df.iat[i2, df.columns.get_loc("Divergence")] = "MACD Bear Div"

    # Bullish Divergences
    for k in range(1, len(pivot_low_indices)):
        i1 = pivot_low_indices[k - 1]
        i2 = pivot_low_indices[k]
        if i2 - i1 < 2 or i2 - i1 > 25:
            continue
        p1, p2 = df["Low"].iloc[i1], df["Low"].iloc[i2]
        if p2 < p1:
            if df["RSI"].iloc[i2] > df["RSI"].iloc[i1] and df["RSI"].iloc[i2] < 45:
                df.iat[i2, df.columns.get_loc("Divergence")] = "RSI Bull Div"
            elif df["SessionCVD"].iloc[i2] > df["SessionCVD"].iloc[i1]:
                df.iat[i2, df.columns.get_loc("Divergence")] = "CVD Bull Div"
            elif df["MACD_Hist"].iloc[i2] > df["MACD_Hist"].iloc[i1]:
                df.iat[i2, df.columns.get_loc("Divergence")] = "MACD Bull Div"

    return df


# ==============================================================================
# 7. SIGNAL EVALUATION & CONFLUENCE SCORING ENGINE
# ==============================================================================

def _classify_candlestick(row, prev, prev2=None):
    """
    Classify candlestick pattern using current + up to 2 previous candles.
    Returns (direction, weight, pattern_name, pattern_behavior, tag)
    where:
      direction: "BULLISH" | "BEARISH" | "NEUTRAL"
      weight: 2 | 1 | 0
      pattern_name: str (e.g. "Shooting Star", "Hammer", "Morning Star")
      pattern_behavior: "Reversal" | "Continuation" | "Neutral"
      tag: formatted label string with indicator emoji
    """
    o = float(row["Open"]);  h = float(row["High"])
    l = float(row["Low"]);   c = float(row["Close"])
    po = float(prev["Open"]); ph = float(prev["High"])
    pl = float(prev["Low"]);  pc = float(prev["Close"])

    cr = h - l
    if cr < 1e-6:
        return ("NEUTRAL", 0, "Flat", "Neutral", "Flat · Neutral ⚪")

    body        = abs(c - o)
    upper_wick  = h - max(c, o)
    lower_wick  = min(c, o) - l
    body_r      = body       / cr
    upper_r     = upper_wick / cr
    lower_r     = lower_wick / cr
    is_bull     = c > o
    is_bear     = c < o

    prev_body   = abs(pc - po)
    prev_body_r = prev_body / max(ph - pl, 1e-6)
    is_p_bull   = pc > po
    is_p_bear   = pc < po
    prev_mid    = (po + pc) / 2.0

    # ── THREE-CANDLE PATTERNS (weight 2) ───────────────────────────────
    if prev2 is not None:
        p2o = float(prev2["Open"]);  p2c = float(prev2["Close"])
        p2h = float(prev2["High"]);  p2l = float(prev2["Low"])
        p2body_r = abs(p2c - p2o) / max(p2h - p2l, 1e-6)
        p2mid    = (p2o + p2c) / 2.0

        # Evening Star: large bull candle → small star → large bear that closes into candle-1
        if (p2c > p2o and p2body_r > 0.5
                and prev_body_r < 0.3
                and is_bear and body_r > 0.5
                and c < p2mid):
            return ("BEARISH", 2, "Evening Star", "Reversal", "Evening Star · Rev 🔻")

        # Morning Star: large bear candle → small star → large bull that closes into candle-1
        if (p2c < p2o and p2body_r > 0.5
                and prev_body_r < 0.3
                and is_bull and body_r > 0.5
                and c > p2mid):
            return ("BULLISH", 2, "Morning Star", "Reversal", "Morning Star · Rev 🟢")

    # ── TWO-CANDLE PATTERNS (weight 2) ─────────────────────────────────

    # Bearish Engulfing: current bear body completely engulfs prior bull body
    if is_bear and is_p_bull and body_r > 0.5 and o >= pc and c <= po:
        return ("BEARISH", 2, "Bear Engulf", "Reversal", "Bear Engulf · Rev 🔻")

    # Dark Cloud Cover: opens above prior high, closes below midpoint of prior bull body
    if is_bear and is_p_bull and prev_body_r > 0.5 and o >= ph and c < prev_mid and c > po:
        return ("BEARISH", 2, "Dark Cloud", "Reversal", "Dark Cloud · Rev 🔻")

    # Bullish Engulfing: current bull body completely engulfs prior bear body
    if is_bull and is_p_bear and body_r > 0.5 and o <= pc and c >= po:
        return ("BULLISH", 2, "Bull Engulf", "Reversal", "Bull Engulf · Rev 🟢")

    # Piercing Line: opens below prior low, closes above midpoint of prior bear body
    if is_bull and is_p_bear and prev_body_r > 0.5 and o <= pl and c > prev_mid and c < po:
        return ("BULLISH", 2, "Piercing Line", "Reversal", "Piercing · Rev 🟢")

    # ── SINGLE-CANDLE PATTERNS (weight 1) ──────────────────────────────

    # Marubozu: near-full body candle with tiny wicks — pure momentum
    if body_r >= 0.85 and upper_r < 0.05 and lower_r < 0.05:
        if is_bull:
            return ("BULLISH", 1, "Bull Marubozu", "Continuation", "Bull Marubozu · Cont 🟢")
        else:
            return ("BEARISH", 1, "Bear Marubozu", "Continuation", "Bear Marubozu · Cont 🔻")

    # Shooting Star / Hanging Man: long upper wick, small body at bottom — selling rejection
    if upper_r >= 0.5 and body_r <= 0.3 and lower_r < 0.2:
        return ("BEARISH", 1, "Shooting Star", "Reversal", "Shooting Star · Rev 🔻")

    # Gravestone Doji: near-doji with dominant upper wick — extreme top rejection
    if body_r < 0.05 and upper_r >= 0.7 and lower_r < 0.1:
        return ("BEARISH", 1, "Gravestone Doji", "Reversal", "Gravestone · Rev 🔻")

    # Hammer: long lower wick, small body at top — buying support
    if lower_r >= 0.5 and body_r <= 0.3 and upper_r < 0.2:
        return ("BULLISH", 1, "Hammer", "Reversal", "Hammer · Rev 🟢")

    # Dragonfly Doji: near-doji with dominant lower wick — extreme bottom support
    if body_r < 0.05 and lower_r >= 0.7 and upper_r < 0.1:
        return ("BULLISH", 1, "Dragonfly Doji", "Reversal", "Dragonfly · Rev 🟢")

    # Standard Doji: indecision, no directional evidence
    if body_r < 0.05:
        return ("NEUTRAL", 0, "Doji", "Neutral", "Doji · Neutral ⚪")

    # Solid Trend Body (Continuation in direction of candle close)
    if body_r >= 0.5:
        if is_bull and c >= h - (cr * 0.25):
            return ("BULLISH", 0, "Bull Trend", "Continuation", "Bull Trend · Cont 🟢")
        elif is_bear and c <= l + (cr * 0.25):
            return ("BEARISH", 0, "Bear Trend", "Continuation", "Bear Trend · Cont 🔻")

    if is_bull:
        return ("NEUTRAL", 0, "Bull Range", "Neutral", "Bull Range · Neutral")
    elif is_bear:
        return ("NEUTRAL", 0, "Bear Range", "Neutral", "Bear Range · Neutral")

    return ("NEUTRAL", 0, "Range", "Neutral", "Range · Neutral ⚪")


def evaluate_signals(df: pd.DataFrame, cfg: dict):
    """
    Evaluates confluence score and final decision tags for each candle.
    """
    signals = []
    scores = []
    candle_patterns = []
    candle_types = []
    candle_tags = []

    prev_is_bull_absorption = False  # Fix 6: track prev candle state for reversal confirmation
    prev_is_bear_exhaustion = False
    for i in range(len(df)):
        if i < 2:
            signals.append("⚪ INITIALIZING")
            scores.append(0)
            candle_patterns.append("—")
            candle_types.append("—")
            candle_tags.append("—")
            continue

        row = df.iloc[i]
        prev = df.iloc[i - 1]
        prev2 = df.iloc[i - 2]

        close = row["Close"]
        ema21 = row["EMA21"]
        vwap = row["VWAP"]
        rvol = row["RVOL"]
        clv = row["CLV"]
        delta_ratio = row["DeltaRatio"]
        rsi = row["RSI"]
        macd_hist = row["MACD_Hist"]
        adx = row["ADX"]
        div = row["Divergence"]

        c_range = max(0.01, row["High"] - row["Low"])
        body = abs(row["Close"] - row["Open"])
        lower_wick = min(row["Open"], row["Close"]) - row["Low"]
        upper_wick = row["High"] - max(row["Open"], row["Close"])

        bull_evidence = 0
        bear_evidence = 0

        # Trend & Location Filters
        if close > vwap:
            bull_evidence += 1
        elif close < vwap:
            bear_evidence += 1

        if close > ema21:
            bull_evidence += 1
        elif close < ema21:
            bear_evidence += 1

        # EMA9 × EMA21 cross detection — 3-tier: fresh cross / sustained / fading
        ema9       = row["EMA9"]
        prev_ema9  = prev["EMA9"]
        prev_ema21 = prev["EMA21"]
        ema9_slope = ema9 - prev_ema9   # positive = EMA9 rising, negative = falling

        fresh_bull_cross = (prev_ema9 <= prev_ema21) and (ema9 > ema21)
        fresh_bear_cross = (prev_ema9 >= prev_ema21) and (ema9 < ema21)
        sustained_bull   = (ema9 > ema21) and (prev_ema9 > prev_ema21)
        sustained_bear   = (ema9 < ema21) and (prev_ema9 < prev_ema21)

        # Minimum separation guard — prevents whipsaw cross signals when EMAs are flat
        ema_gap_pct    = abs(ema9 - ema21) / ema21 * 100.0 if ema21 > 0 else 0.0
        cross_min_sep  = cfg.get("cross_min_sep", 0.10)

        if fresh_bull_cross and adx >= 18.0 and ema_gap_pct >= cross_min_sep:
            bull_evidence += 3      # Fresh bullish cross: highest conviction signal
        elif fresh_bear_cross and adx >= 18.0 and ema_gap_pct >= cross_min_sep:
            bear_evidence += 3      # Fresh bearish cross: highest conviction signal
        elif sustained_bull:
            if ema9_slope > 0:
                bull_evidence += 2  # Sustained bull structure + EMA9 accelerating
            else:
                bull_evidence += 1  # Sustained bull but EMA9 momentum fading
        elif sustained_bear:
            if ema9_slope < 0:
                bear_evidence += 2  # Sustained bear structure + EMA9 accelerating lower
            else:
                bear_evidence += 1  # Sustained bear but EMA9 momentum recovering

        # EMA9 overextension gate — price too far from EMA9 = overbought/oversold
        gap_e9         = float(row["Gap_EMA9_Pct"])
        overext_bull   = cfg.get("overext_bull", 3.5)    # >+3.5% above EMA9 = overbought
        overext_bear   = cfg.get("overext_bear", -3.5)   # <-3.5% below EMA9 = oversold
        is_overextended_bull = gap_e9 > overext_bull
        is_overextended_bear = gap_e9 < overext_bear

        # Momentum & Divergence Filters — gated by previous-session slope
        # Both sign AND slope direction must agree before counting evidence.
        # This prevents crediting a fading MACD histogram or a declining RSI
        # that happens to still sit in bullish territory.
        prev_macd_hist = float(prev["MACD_Hist"])
        prev_rsi       = float(prev["RSI"])
        macd_slope     = macd_hist - prev_macd_hist   # +ve = building, -ve = fading
        rsi_slope      = rsi       - prev_rsi         # +ve = rising,   -ve = falling

        if macd_hist > 0 and macd_slope >= 0:
            bull_evidence += 1   # MACD positive and building momentum
        elif macd_hist < 0 and macd_slope <= 0:
            bear_evidence += 1   # MACD negative and deepening
        # sign/slope disagree → 0 evidence (momentum reversing)

        # RSI zone: neutral band 45-55 gives 0 evidence regardless of slope
        if rsi >= 55.0 and rsi_slope >= 0:
            bull_evidence += 1   # RSI in bull zone and trending higher
        elif rsi <= 45.0 and rsi_slope <= 0:
            bear_evidence += 1   # RSI in bear zone and trending lower
        # zone/slope disagree → 0 evidence (zone losing momentum)

        if "Bull Div" in div:
            bull_evidence += 2
        elif "Bear Div" in div:
            bear_evidence += 2

        # Candlestick Pattern Evidence — 3/2/1-candle patterns (symmetric bull/bear)
        cs_prev2 = df.iloc[i - 2] if i >= 2 else None
        cs_dir, cs_wt, cs_name, cs_type, cs_tag = _classify_candlestick(row, prev, cs_prev2)
        if cs_dir == "BULLISH":
            bull_evidence += cs_wt
        elif cs_dir == "BEARISH":
            bear_evidence += cs_wt

        # Volume Flow & Delta Disparity Filters
        # Fix 5: Use SessionCVD direction instead of DeltaRatio (was a CLV double-count)
        session_cvd = row["SessionCVD"]
        if session_cvd > 0:
            bull_evidence += 1
        elif session_cvd < 0:
            bear_evidence += 1

        if rvol >= cfg["rvol_high"]:
            if clv >= cfg["clv_trigger"]:
                bull_evidence += 1
            elif clv <= -cfg["clv_trigger"]:
                bear_evidence += 1

        # --- Reversal Setups vs Confirmation ---
        is_bull_absorption = (
            rvol >= cfg["rvol_climax"] and
            (lower_wick / c_range) >= 0.40 and
            clv >= 0.20 and
            rsi < 40.0
        )
        is_bull_confirmed = (
            (prev_is_bull_absorption or "Bull Div" in prev["Divergence"]) and  # Fix 6: use PREV candle state
            close > prev["High"] and
            delta_ratio > 0.15
        )

        is_bear_exhaustion = (
            rvol >= cfg["rvol_climax"] and
            (upper_wick / c_range) >= 0.40 and
            clv <= -0.20 and
            rsi > 60.0
        )
        is_bear_confirmed = (
            (prev_is_bear_exhaustion or "Bear Div" in prev["Divergence"]) and  # Fix 6: use PREV candle state
            close < prev["Low"] and
            delta_ratio < -0.15
        )

        # Signal Assignment
        if is_bull_confirmed:
            sig = "🟢 REV (CONF)"
            score = 5
        elif is_bear_confirmed:
            sig = "🔴 REV (CONF)"
            score = -5
        elif is_bull_absorption:
            sig = "🟡 REV CAND (ABSORPTION)"
            score = 3
        elif is_bear_exhaustion:
            sig = "🟡 REV CAND (EXHAUSTION)"
            score = -3
        elif bull_evidence >= 4 and adx >= 22.0:
            if is_overextended_bull:
                sig = "📈 BULL LEAN"      # Overextended above EMA9 — wait for pullback
                score = bull_evidence - 1
            else:
                sig = "🚀 BULL CONT"
                score = bull_evidence
        elif bear_evidence >= 4 and adx >= 22.0:
            if is_overextended_bear:
                sig = "📉 BEAR LEAN"      # Overextended below EMA9 — bounce risk, wait
                score = -(bear_evidence - 1)
            else:
                sig = "🔻 BEAR CONT"
                score = -bear_evidence
        elif bull_evidence >= 3 and adx >= 18.0:  # Fix 4: ADX gate prevents LEAN in pure chop
            sig = "📈 BULL LEAN"
            score = bull_evidence
        elif bear_evidence >= 3 and adx >= 18.0:
            sig = "📉 BEAR LEAN"
            score = -bear_evidence
        else:
            sig = "⚪ CHOP / NEUTRAL"
            score = 0

        signals.append(sig)
        scores.append(score)
        candle_patterns.append(cs_name)
        candle_types.append(cs_type)
        candle_tags.append(cs_tag)
        prev_is_bull_absorption = is_bull_absorption  # Fix 6: update for next iteration
        prev_is_bear_exhaustion = is_bear_exhaustion

    df["Signal"] = signals
    df["ConfluenceScore"] = scores
    df["Candle_Pattern"] = candle_patterns
    df["Candle_Type"] = candle_types
    df["Candle_Tag"] = candle_tags
    return df


# ==============================================================================
# 8. RETAIL HUMAN-READABLE INTERPRETATIONS
# ==============================================================================

def interpret_rsi(rsi: float):
    if rsi >= 75.0:
        return "🔴 Extreme Overbought", "Price stretched, high pullback risk", "🔴"
    elif rsi >= 65.0:
        return "🟢 Strong Bullish", "Strong upward momentum", "🟢"
    elif rsi >= 55.0:
        return "🟢 Mild Bullish", "Buyers in control, upward drift", "🟢"
    elif rsi >= 45.0:
        return "⚪ Neutral", "Balanced market, no clear momentum", "⚪"
    elif rsi >= 35.0:
        return "🔴 Mild Bearish", "Sellers in control, downward drift", "🔴"
    elif rsi >= 25.0:
        return "🔴 Strong Bearish", "Strong downward momentum", "🔴"
    else:
        return "🟢 Extreme Oversold", "Price beaten down, bounce watch", "🟢"


def interpret_macd(macd: float, signal: float, hist: float, prev_hist: float):
    hist_rising = hist > prev_hist
    territory = "Above 0 (Bullish Terr)" if macd > 0 else "Below 0 (Bearish Terr)"

    if macd > signal:
        if hist_rising and hist > 0:
            status = "🟢 Strong Bullish"
            interp = "MACD > Signal and histogram expanding (upward momentum accelerating)"
        elif not hist_rising:
            status = "🟡 Bullish Weakening"
            interp = "MACD > Signal but histogram declining (buying momentum slowing)"
        else:
            status = "🟢 Bullish"
            interp = "MACD > Signal (buyers in control)"
    else:
        if not hist_rising and hist < 0:
            status = "🔴 Strong Bearish"
            interp = "MACD < Signal and histogram decreasing (downward momentum accelerating)"
        elif hist_rising:
            status = "🟡 Bearish Weakening"
            interp = "MACD < Signal but histogram improving (selling momentum declining)"
        else:
            status = "🔴 Bearish"
            interp = "MACD < Signal (sellers in control)"

    return status, interp, territory


def is_market_open(is_commodity: bool, target_date: date) -> bool:
    """Check if market is currently active."""
    today = date.today()
    if target_date < today:
        return False
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    cur_time = now.time()
    if is_commodity:
        return dt_time(9, 0) <= cur_time <= dt_time(23, 30)
    else:
        return dt_time(9, 15) <= cur_time <= dt_time(15, 30)


def is_daily_live_window() -> bool:
    """
    Returns True if current IST time is in the 15:00-15:30 window where today's daily
    candle is NOT yet available from Kite historical API but the session is still active/closing.
    Outside this window the function returns False and no synthetic candle is injected.
    """
    ist_now = datetime.now(tz=IST)
    if ist_now.weekday() >= 5:          # Saturday / Sunday
        return False
    post_3pm  = ist_now.replace(hour=15, minute=0,  second=0, microsecond=0)
    eod_close = ist_now.replace(hour=15, minute=30, second=0, microsecond=0)
    return post_3pm <= ist_now < eod_close


def build_live_daily_candle(kite, quote_key: str, today: date):
    """
    Constructs today's synthetic daily candle from kite.quote() during the 15:00-15:30 IST
    live window. Uses the exchange's own running session OHLCV so all daily-timeframe indicators
    (EMA elevation, CLV buy/sell pressure, wick analysis, RVOL, ADX) compute correctly
    in the daily context without 5m aggregation artefacts.
    Returns a dict (daily-format row) or None on failure.
    """
    try:
        q_data = kite.quote([quote_key]).get(quote_key, {})
        ohlc   = q_data.get("ohlc", {})
        ltp    = q_data.get("last_price") or ohlc.get("close")
        if not ltp:
            return None
        open_p = float(ohlc.get("open") or ltp)
        high_p = float(max(ohlc.get("high") or ltp, ltp))   # ensure High >= LTP
        low_p  = float(min(ohlc.get("low")  or ltp, ltp))   # ensure Low  <= LTP
        vol    = int(q_data.get("volume_traded", q_data.get("volume", 0)))
        return {
            "date":   pd.Timestamp(today),
            "Open":   open_p,
            "High":   high_p,
            "Low":    low_p,
            "Close":  float(ltp),
            "Volume": vol,
        }
    except Exception as e:
        print(f"[WARN] build_live_daily_candle failed for {quote_key}: {e}")
        return None


def enrich_interpretations(df: pd.DataFrame):
    """Enriches dataframe with human-readable interpretation columns."""
    rsi_statuses, rsi_meanings = [], []
    macd_statuses, macd_meanings, macd_territories = [], [], []
    vol_controls, vol_activities, regimes, action_verdicts = [], [], [], []

    for i in range(len(df)):
        r = df.iloc[i]
        prev_r = df.iloc[i - 1] if i > 0 else r

        r_stat, r_mean, _ = interpret_rsi(r["RSI"])
        rsi_statuses.append(r_stat)
        rsi_meanings.append(r_mean)

        m_stat, m_mean, m_terr = interpret_macd(r["MACD"], r["MACD_Signal"], r["MACD_Hist"], prev_r["MACD_Hist"])
        macd_statuses.append(m_stat)
        macd_meanings.append(m_mean)
        macd_territories.append(m_terr)

        disp_pct = r["DeltaRatio"] * 100.0
        if disp_pct >= 60.0:
            vol_ctrl = f"🟢 {disp_pct:+.0f}% Aggressive Buyers"
        elif disp_pct >= 20.0:
            vol_ctrl = f"🟢 {disp_pct:+.0f}% Buyers In Control"
        elif disp_pct <= -60.0:
            vol_ctrl = f"🔴 {disp_pct:+.0f}% Heavy Seller Dumping"
        elif disp_pct <= -20.0:
            vol_ctrl = f"🔴 {disp_pct:+.0f}% Sellers In Control"
        else:
            vol_ctrl = f"⚪ {disp_pct:+.0f}% Balanced Fight"
        vol_controls.append(vol_ctrl)

        rvol = r["RVOL"]
        if rvol >= 2.0:
            vol_act = f"💥 Big Money Spike ({rvol:.1f}x)"
        elif rvol >= 1.5:
            vol_act = f"⚡ Elevated Activity ({rvol:.1f}x)"
        elif rvol < 0.7:
            vol_act = f"💤 Volume Dry-Up ({rvol:.1f}x)"
        else:
            vol_act = f"Normal ({rvol:.1f}x)"
        vol_activities.append(vol_act)

        regimes.append(f"Trending (ADX: {r['ADX']:.1f})" if r["ADX"] >= 22.0 else f"Chop / Range (ADX: {r['ADX']:.1f})")

        sig = r["Signal"]
        if "BULL CONT" in sig:
            verdict = "🚀 RIDE BULL TREND"
        elif "BEAR CONT" in sig:
            verdict = "🔻 RIDE BEAR / SHORT"
        elif "REV (CONF)" in sig and "BULL" in sig:
            verdict = "🔄 BUY REVERSAL CONFIRMED"
        elif "REV (CONF)" in sig and "BEAR" in sig:
            verdict = "⚠️ SELL REVERSAL CONFIRMED"
        elif "REV CAND" in sig and "BULL" in sig:
            verdict = "⚠️ WATCH REVERSAL (ABSORPTION)"
        elif "REV CAND" in sig and "BEAR" in sig:
            verdict = "⚠️ WATCH REVERSAL (EXHAUSTION)"
        elif "BULL LEAN" in sig:
            verdict = "📈 BULL LEAN (WAIT PULLBACK)"
        elif "BEAR LEAN" in sig:
            verdict = "📉 BEAR LEAN (DO NOT BUY)"
        else:
            verdict = "⚪ STAY OUT / CHOP"
        action_verdicts.append(verdict)

    df["RSI_Status"] = rsi_statuses
    df["RSI_Meaning"] = rsi_meanings
    df["MACD_Status"] = macd_statuses
    df["MACD_Meaning"] = macd_meanings
    df["MACD_Territory"] = macd_territories
    df["Volume_Control"] = vol_controls
    df["Volume_Activity"] = vol_activities
    df["Market_Regime"] = regimes
    df["Actionable_Verdict"] = action_verdicts
    return df


def _apply_daily_verdict_guards(verdict: str, rows: pd.DataFrame) -> str:
    """
    Apply backtest-verified Daily EMA alignment, 20d VWAP slope/stretch, and PDH/PDL
    price-action guards to prevent chasing breakouts or riding counter-trend setups.
    """
    if len(rows) < 2:
        return verdict
    last = rows.iloc[-1]
    prev = rows.iloc[-2]

    ema9 = float(last.get("EMA9", 0.0) or 0.0)
    ema21 = float(last.get("EMA21", 0.0) or 0.0)
    vwap_chg = float(last.get("VWAP_Chg", 0.0) or 0.0)
    gap_vwap = float(last.get("Gap_VWAP_Pct", 0.0) or 0.0)
    o_px = float(last.get("Open", 0.0) or 0.0)
    c_px = float(last.get("Close", 0.0) or 0.0)
    prev_c = float(prev.get("Close", 0.0) or 0.0)
    pdh = float(prev.get("High", 0.0) or 0.0)
    pdl = float(prev.get("Low", 0.0) or 0.0)

    if verdict == "\U0001f680 RIDE BULL TREND":
        if (ema21 > 0 and ema9 < ema21) or vwap_chg <= 0:
            return "\u26aa STAY OUT / CHOP"
        if pdh > 0 and prev_c > 0 and o_px < pdh and c_px < prev_c:
            return "\U0001f4c8 BULL LEAN (WAIT PULLBACK)" if c_px > o_px else "\u26aa STAY OUT / CHOP"
        if pdh > 0 and c_px > pdh:
            return "\U0001f4c8 BULL LEAN (WAIT PULLBACK)"
    elif verdict == "\U0001f4c8 BULL LEAN (WAIT PULLBACK)":
        if gap_vwap > 6.0:
            return "\u26aa STAY OUT / CHOP"
    elif verdict == "\U0001f53b RIDE BEAR / SHORT":
        if ema21 > 0 and ema9 > ema21:
            return "\u26aa STAY OUT / CHOP"
        if pdl > 0 and prev_c > 0 and o_px > pdl and c_px > prev_c:
            return "\U0001f4c9 BEAR LEAN (DO NOT BUY)" if c_px < o_px else "\u26aa STAY OUT / CHOP"

    return verdict


def compute_summary_verdict(slice_df: pd.DataFrame, n_sessions: int = 5, is_intraday: bool = False) -> str:
    """
    Multi-session weighted summary verdict.

    Daily (is_intraday=False) — NEXT DAY BIAS:
      - Last 5 sessions, strict thresholds (65%/52% consensus), ADX gates 22/18.
      - During live window (15:00-15:30), today's synthetic candle has weight 2.0
        (highest influence), giving a pre-close next-day stance.

    Intraday (is_intraday=True) — LIVE SESSION SIGNAL:
      - More sessions (12-20 candles), responsive thresholds (55%/48%), ADX gates 18/15.
      - Reflects current momentum without committing to a multi-day view.
    """
    if slice_df.empty:
        return "\u26aa STAY OUT / CHOP"

    rows = slice_df.tail(n_sessions)
    base_weights = [0.5, 0.75, 1.0, 1.5, 2.0]
    weights = base_weights[-len(rows):]  # align to however many rows we have

    weighted_bull = 0.0
    weighted_bear = 0.0
    last_adx = float(rows.iloc[-1]["ADX"])

    for (_, r), w in zip(rows.iterrows(), weights):
        score = float(r.get("ConfluenceScore", 0))
        if score > 0:
            weighted_bull += score * w
        elif score < 0:
            weighted_bear += abs(score) * w

    total = weighted_bull + weighted_bear
    if total == 0:
        return "\u26aa STAY OUT / CHOP"

    bull_share = weighted_bull / total
    bear_share = weighted_bear / total
    last_verdict = str(rows.iloc[-1].get("Actionable_Verdict", ""))

    # Thresholds: daily = strict (next-day commitment), intraday = responsive (live signal)
    cont_threshold = 0.55 if is_intraday else 0.65
    lean_threshold = 0.48 if is_intraday else 0.52
    cont_adx_gate  = 18.0 if is_intraday else 22.0
    lean_adx_gate  = 15.0 if is_intraday else 18.0

    # Score trajectory: is the ConfluenceScore sequence rising or declining across the window?
    # A declining trajectory (negative slope) means momentum is rolling over even if the
    # weighted bull sum still exceeds the threshold — override to avoid false continuation calls.
    scores      = [float(r.get("ConfluenceScore", 0)) for _, r in rows.iterrows()]
    score_slope = (scores[-1] - scores[0]) / max(len(scores) - 1, 1)
    last_bearish = scores[-1] < 0   # most recent session ended bearish

    if bull_share >= cont_threshold and last_adx >= cont_adx_gate:
        if score_slope <= -1.0 and last_bearish:
            verdict = "\U0001f4c9 BEAR LEAN (DO NOT BUY)"   # trajectory declining + last session bear
        else:
            verdict = "\U0001f680 RIDE BULL TREND"
    elif bear_share >= cont_threshold and last_adx >= cont_adx_gate:
        if score_slope >= 1.0 and not last_bearish:
            verdict = "\U0001f4c8 BULL LEAN (WAIT PULLBACK)"  # trajectory recovering + last session bull
        else:
            verdict = "\U0001f53b RIDE BEAR / SHORT"
    elif bull_share >= lean_threshold and last_adx >= lean_adx_gate:
        if score_slope <= -1.0 and last_bearish:
            verdict = "\U0001f4c9 BEAR LEAN (DO NOT BUY)"   # declining lean → flip to bear
        else:
            verdict = "\U0001f4c8 BULL LEAN (WAIT PULLBACK)"
    elif bear_share >= lean_threshold and last_adx >= lean_adx_gate:
        if score_slope >= 1.0 and not last_bearish:
            verdict = "\U0001f4c8 BULL LEAN (WAIT PULLBACK)"  # recovering bear lean → flip to bull
        else:
            verdict = "\U0001f4c9 BEAR LEAN (DO NOT BUY)"
    elif "REVERSAL" in last_verdict or "REV" in last_verdict:
        verdict = last_verdict
    else:
        verdict = "\u26aa STAY OUT / CHOP"

    return verdict if is_intraday else _apply_daily_verdict_guards(verdict, rows)


# ==============================================================================
# 9. TABULAR RENDERING (INTRADAY VS DAILY)
# ==============================================================================

def format_volume(v):
    if v >= 1_000_000:
        return f"{v/1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v/1_000:.1f}K"
    return f"{int(v)}"


def print_table(df: pd.DataFrame, symbol: str, interval: str, target_date: date, is_commodity: bool, num_rows: int = 25):
    """
    Renders human-meaning interpretation table and intelligent disparity summary card.
    Adapts for Intraday vs Daily intervals.
    """
    clean_iv = normalize_interval(interval)
    iv_cfg = INTERVAL_CONFIG.get(clean_iv, INTERVAL_CONFIG["5m"])
    is_intraday = iv_cfg["is_intraday"]

    # Filter rows based on timeframe
    if is_intraday:
        slice_df = df[df["date_only"] == target_date].copy()
        if slice_df.empty:
            # If target_date is today before open or non-trading, use latest available session
            latest_session = df["date_only"].max()
            slice_df = df[df["date_only"] == latest_session].copy()
            target_date = latest_session
        t_col_name = "TIME"
    else:
        slice_df = df[df["date_only"] <= target_date].copy()
        t_col_name = "DATE"

    if slice_df.empty:
        print(f"{CLR_YELLOW}No candles found for session date: {target_date}{CLR_RESET}")
        return

    if not is_intraday and (num_rows == 25 or num_rows <= 0):
        num_rows = 10

    display_df = slice_df.tail(num_rows) if num_rows > 0 else slice_df

    table_rows = []
    for _, r in display_df.iterrows():
        t_str = r["date"].strftime("%H:%M") if is_intraday else r["date"].strftime("%Y-%m-%d")
        close_str = f"₹{r['Close']:,.1f}"

        # VWAP & Stance (Bullish if Price > VWAP, Bearish if Price < VWAP)
        vwap_val = r["VWAP"]
        vwap_stance = r["VWAP_Stance"]
        vwap_chg = r["VWAP_Chg"]
        vwap_str = f"₹{vwap_val:,.1f} ({vwap_stance}, {vwap_chg:+,.1f})"

        # EMA9
        ema9_str = f"₹{r['EMA9']:,.1f}"

        # Price Gap %
        gap_e9 = r["Gap_EMA9_Pct"]
        gap_vw = r["Gap_VWAP_Pct"]
        gap_str = f"{gap_e9:+.1f}% (E9) / {gap_vw:+.1f}% (VW)"

        # Cumulative Volume
        cum_vol_str = format_volume(r["CumVol"])

        vol_ctrl = r["Volume_Control"]
        vol_act = r["Volume_Activity"]
        rsi_txt = f"{r['RSI_Status']} ({r['RSI_Meaning']})"
        macd_txt = f"{r['MACD_Status']} ({r['MACD_Meaning']})"

        verdict = r["Actionable_Verdict"]
        if "BULL" in verdict and "REVERSAL" in verdict:
            verdict_clr = f"{CLR_YELLOW}{CLR_BOLD}{verdict}{CLR_RESET}"
        elif "BEAR" in verdict and "REVERSAL" in verdict:
            verdict_clr = f"{CLR_YELLOW}{CLR_BOLD}{verdict}{CLR_RESET}"
        elif "RIDE BULL" in verdict:
            verdict_clr = f"{CLR_GREEN}{CLR_BOLD}{verdict}{CLR_RESET}"
        elif "RIDE BEAR" in verdict:
            verdict_clr = f"{CLR_RED}{CLR_BOLD}{verdict}{CLR_RESET}"
        elif "WATCH" in verdict:
            verdict_clr = f"{CLR_MAGENTA}{verdict}{CLR_RESET}"
        elif "BULL LEAN" in verdict:
            verdict_clr = f"{CLR_GREEN}{verdict}{CLR_RESET}"
        elif "BEAR LEAN" in verdict:
            verdict_clr = f"{CLR_RED}{verdict}{CLR_RESET}"
        else:
            verdict_clr = f"{CLR_DIM}{verdict}{CLR_RESET}"

        table_rows.append([t_str, close_str, vwap_str, ema9_str, gap_str, cum_vol_str, vol_ctrl, vol_act, rsi_txt, macd_txt, verdict_clr])

    headers = [
        t_col_name, "PRICE", "VWAP (STANCE & CHG)", "EMA9", "PRICE GAP %", "CUM VOL",
        "BUY vs SELL POWER", "BIG MONEY ACTIVITY", "RSI INTERPRETATION", "MACD STATUS", "ACTIONABLE VERDICT"
    ]

    try:
        from tabulate import tabulate
        print("\n" + tabulate(table_rows, headers=headers, tablefmt="fancy_grid", stralign="left", numalign="left"))
    except ImportError:
        print("\n" + " | ".join(headers))
        for row in table_rows:
            print(" | ".join(str(c) for c in row))

    # --- SUMMARY CARD (INTRADAY VS DAILY) ---
    tot_vol = slice_df["Volume"].sum()
    tot_bull = slice_df["BullVol"].sum()
    tot_bear = slice_df["BearVol"].sum()
    net_disp = tot_bull - tot_bear
    bull_pct = (tot_bull / tot_vol * 100.0) if tot_vol > 0 else 50.0
    bear_pct = (tot_bear / tot_vol * 100.0) if tot_vol > 0 else 50.0
    ratio = (tot_bull / tot_bear) if tot_bear > 0 else 1.0

    bull_blocks = int(round(bull_pct / 5.0))
    bear_blocks = 20 - bull_blocks
    bar = f"{CLR_GREEN}{'█' * bull_blocks}{CLR_RED}{'░' * bear_blocks}{CLR_RESET}"

    last_r = slice_df.iloc[-1]
    prev_r = slice_df.iloc[-2] if len(slice_df) >= 2 else last_r

    adx_val = last_r["ADX"]
    regime = f"{CLR_GREEN}TRENDING{CLR_RESET} (ADX: {adx_val:.1f})" if adx_val >= 22 else f"{CLR_YELLOW}CHOP / RANGE{CLR_RESET} (ADX: {adx_val:.1f})"
    edge_text = f"{CLR_GREEN}Bulls dominant (+{bull_pct - 50:.1f}% edge){CLR_RESET}" if net_disp >= 0 else f"{CLR_RED}Bears dominant (+{bear_pct - 50:.1f}% edge){CLR_RESET}"

    live_mode = is_market_open(is_commodity, target_date)
    if is_intraday:
        verdict_title = f"{CLR_CYAN}⚡ LIVE INTRADAY VERDICT (Active: {last_r['date'].strftime('%H:%M')} | Market Open){CLR_RESET}" if live_mode else f"{CLR_YELLOW}🏁 FINAL EOD VERDICT (Session Closed | Complete EOD Stance){CLR_RESET}"
        card_title = "BULL vs. BEAR DISPARITY SUMMARY (INTRADAY SESSION)"
        vwap_label = f"Session VWAP (₹{last_r['VWAP']:,.1f})"
        cvd_label = f"Session CVD: {last_r['SessionCVD']:+,.0f}"
    else:
        verdict_title = f"{CLR_CYAN}📊 DAILY INSTITUTIONAL REGIME & ACCUMULATION PROFILE{CLR_RESET}"
        card_title = f"20-DAY INSTITUTIONAL ACCUMULATION vs. DISTRIBUTION (DAILY TIMEFRAME)"
        vwap_label = f"20-Day Anchored VWAP (₹{last_r['VWAP']:,.1f})"
        cvd_label = f"20-Day Rolling CVD: {last_r['SessionCVD']:+,.0f}"

    close_val = last_r["Close"]
    ema9_check = f"{CLR_GREEN}Price > EMA9 (₹{last_r['EMA9']:,.1f}){CLR_RESET}" if close_val >= last_r["EMA9"] else f"{CLR_RED}Price < EMA9 (₹{last_r['EMA9']:,.1f}){CLR_RESET}"
    ema21_check = f"{CLR_GREEN}Price > EMA21 (₹{last_r['EMA21']:,.1f}){CLR_RESET}" if close_val >= last_r["EMA21"] else f"{CLR_RED}Price < EMA21 (₹{last_r['EMA21']:,.1f}){CLR_RESET}"
    vwap_check = f"{CLR_GREEN}Price > {vwap_label}{CLR_RESET}" if close_val >= last_r["VWAP"] else f"{CLR_RED}Price < {vwap_label}{CLR_RESET}"
    gap_summary = f"Gap vs EMA9: {last_r['Gap_EMA9_Pct']:+.2f}% | Gap vs VWAP: {last_r['Gap_VWAP_Pct']:+.2f}%"

    rsi_status, rsi_interp, rsi_icon = interpret_rsi(last_r["RSI"])
    rsi_rising = last_r["RSI"] >= prev_r["RSI"]
    rsi_dir = "Rising ▲" if rsi_rising else "Falling ▼"
    macd_status, macd_interp, macd_terr = interpret_macd(last_r["MACD"], last_r["MACD_Signal"], last_r["MACD_Hist"], prev_r["MACD_Hist"])

    print(f"\n{CLR_BOLD}┌─────────────────────────────────────── {card_title} ───────────────────────────────────────┐{CLR_RESET}")
    print(f"│ {CLR_CYAN}Symbol:{CLR_RESET} {symbol:<14} {CLR_CYAN}Interval:{CLR_RESET} {iv_cfg['label']:<8} {CLR_CYAN}Date:{CLR_RESET} {target_date.isoformat():<12} {CLR_CYAN}Regime:{CLR_RESET} {regime:<28} │")
    print(f"├───────────────────────────────────────────────────────────────────────────────────────────────────────────────┤")
    print(f"│ {CLR_BOLD}Volume Disparity:{CLR_RESET}  [{bar}] {bull_pct:.1f}% Bull vs {bear_pct:.1f}% Bear (Ratio: {ratio:.2f}x) {'':<22} │")
    print(f"│ {CLR_BOLD}Net Delta Flow:{CLR_RESET}    {net_disp:+,.0f} ({edge_text}) │ {CLR_BOLD}{cvd_label}{CLR_RESET} {'':<24} │")
    print(f"│ {CLR_BOLD}Price vs Trend:{CLR_RESET}    {ema9_check} │ {ema21_check} │ {vwap_check} │")
    print(f"│ {CLR_BOLD}Price Gap %:{CLR_RESET}       {gap_summary:<93} │")
    print(f"│ {CLR_BOLD}RSI(14):{CLR_RESET}           {last_r['RSI']:.1f} ({rsi_status} | {rsi_dir}) │ {rsi_interp:<45} │")
    print(f"│ {CLR_BOLD}MACD(12,26,9):{CLR_RESET}     Hist: {last_r['MACD_Hist']:+.2f} ({macd_status}) │ {macd_terr:<45} │")
    print(f"├───────────────────────────────────────────────────────────────────────────────────────────────────────────────┤")
    print(f"│ {verdict_title:<107} │")
    print(f"│ {CLR_BOLD}Actionable Verdict:{CLR_RESET} {last_r['Actionable_Verdict']:<89} │")
    print(f"└───────────────────────────────────────────────────────────────────────────────────────────────────────────────┘\n")


# ==============================================================================
# 10. MULTI-TIMEFRAME CONFLUENCE MATRIX
# ==============================================================================

def print_multi_confluence_card(results: dict, symbol: str, target_date: date):
    """
    Renders an integrated Multi-Timeframe Confluence Matrix across 5m, 15m, and Daily intervals.
    """
    if not results:
        return

    print(f"\n{CLR_BOLD}╔══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════╗{CLR_RESET}")
    print(f"║ {CLR_CYAN}{CLR_BOLD}🌐 MULTI-TIMEFRAME CONFLUENCE MATRIX: {symbol:<20} Session Date: {target_date.isoformat():<12}{CLR_RESET}                      ║")
    print(f"╠═════════════╦══════════════╦═════════════════════════════╦═══════════════════════════════════════════╦══════════════════════════╦════════════════════════════════════╣")
    print(f"║ TIMEFRAME   ║ CLOSE PRICE  ║ ACTIONABLE VERDICT          ║ VWAP / EMA9 / PRICE GAP %                 ║ RSI & MACD MOMENTUM      ║ VOLUME FLOW & ACCUMULATION         ║")
    print(f"╠═════════════╬══════════════╬═════════════════════════════╬═══════════════════════════════════════════╬══════════════════════════╬════════════════════════════════════╣")

    verdicts = {}
    bull_count = 0
    bear_count = 0

    order = ["day", "15m", "5m"]
    sorted_ivs = [iv for iv in order if iv in results] + [iv for iv in results if iv not in order]

    for iv in sorted_ivs:
        df = results[iv]
        if df.empty:
            continue
        last_r = df.iloc[-1]
        iv_label = INTERVAL_CONFIG.get(iv, {}).get("label", iv)
        verdict = last_r["Actionable_Verdict"]
        verdicts[iv] = verdict

        if "BULL" in verdict or "BUY" in verdict:
            bull_count += 1
        elif "BEAR" in verdict or "SELL" in verdict:
            bear_count += 1

        p_str = f"₹{last_r['Close']:,.1f}"
        vwap_gap_str = f"{last_r['VWAP_Stance'][:10]} | E9:{last_r['Gap_EMA9_Pct']:+.1f}% VW:{last_r['Gap_VWAP_Pct']:+.1f}%"
        rsi_str = f"RSI {last_r['RSI']:.0f}"
        macd_str = "MACD ▲" if last_r['MACD_Hist'] > 0 else "MACD ▼"
        mom_str = f"{rsi_str} | {macd_str}"
        flow_str = f"{last_r['Volume_Control'][:16]} (Cum: {format_volume(last_r['CumVol'])})"

        print(f"║ {iv_label:<11} ║ {p_str:<12} ║ {verdict:<27} ║ {vwap_gap_str:<41} ║ {mom_str:<24} ║ {flow_str:<34} ║")

    print(f"╠═════════════╩══════════════╩═════════════════════════════╩═══════════════════════════════════════════╩══════════════════════════╩════════════════════════════════════╣")

    # Unified Alignment Verdict
    total_ivs = len(results)
    if bull_count == total_ivs and total_ivs >= 2:
        alignment = f"{CLR_GREEN}{CLR_BOLD}🚀 TRIPLE-TIMEFRAME STRONG BULL ALIGNMENT (Daily Trend + 15m Structure + 5m Flow){CLR_RESET}"
    elif bear_count == total_ivs and total_ivs >= 2:
        alignment = f"{CLR_RED}{CLR_BOLD}🔻 TRIPLE-TIMEFRAME STRONG BEAR ALIGNMENT (Daily Downtrend + 15m Short + 5m Dumping){CLR_RESET}"
    elif "day" in verdicts and ("BULL" in verdicts["day"] or "BUY" in verdicts["day"]) and "5m" in verdicts and ("BEAR" in verdicts["5m"] or "SELL" in verdicts["5m"]):
        alignment = f"{CLR_YELLOW}{CLR_BOLD}⚡ INTRADAY PULLBACK IN MACRO BULL REGIME (Daily Bullish, 5m Dip - Look for Support Reversal){CLR_RESET}"
    elif "day" in verdicts and ("BEAR" in verdicts["day"] or "SELL" in verdicts["day"]) and "5m" in verdicts and ("BULL" in verdicts["5m"] or "BUY" in verdicts["5m"]):
        alignment = f"{CLR_YELLOW}{CLR_BOLD}⚡ COUNTER-TREND BOUNCE IN MACRO BEAR REGIME (Daily Bearish, 5m Bounce - Caution on Longs){CLR_RESET}"
    elif bull_count > bear_count:
        alignment = f"{CLR_GREEN}📈 PREDOMINANT BULL BIAS ({bull_count}/{total_ivs} Timeframes Aligned Bullish){CLR_RESET}"
    elif bear_count > bull_count:
        alignment = f"{CLR_RED}📉 PREDOMINANT BEAR BIAS ({bear_count}/{total_ivs} Timeframes Aligned Bearish){CLR_RESET}"
    else:
        alignment = f"{CLR_DIM}⚪ MIXED CONFLICTING TIMEFRAMES / MARKET CONSOLIDATION{CLR_RESET}"

    print(f"║ {CLR_BOLD}UNIFIED ALIGNMENT:{CLR_RESET} {alignment:<102} ║")
    print(f"╚══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════╝\n")


# ==============================================================================
# 11. LIVE WEBSOCKET TICKS & STREAMING ENGINE (KITETICKER)
# ==============================================================================

class LiveWebSocketEngine:
    """
    Real-time streaming engine using KiteTicker (WebSocket) in MODE_FULL.
    Aggregates incoming ticks into active forming candles across multiple intervals
    (5m, 15m, Daily) concurrently.
    """
    def __init__(self, api_key: str, access_token: str, token: int, tradingsymbol: str,
                 exchange: str, intervals: list, cfg: dict, is_commodity: bool, target_date: date, rows: int = 25):
        self.api_key = api_key
        self.access_token = access_token
        self.token = token
        self.tradingsymbol = tradingsymbol
        self.exchange = exchange
        self.intervals = intervals
        self.cfg = cfg
        self.is_commodity = is_commodity
        self.target_date = target_date
        self.rows = rows

        self.kws = None
        self.running = False
        self.lock = threading.Lock()
        self.history_dfs = {}       # interval -> DataFrame
        self.active_candles = {}     # interval -> dict(open, high, low, close, volume, start_time)
        self.last_tick_time = None
        self.last_ltp = None
        self.last_cum_volume = 0

    def initialize_history(self, kite):
        """Fetch historical warmup candles for each interval before starting WebSocket stream."""
        for iv in self.intervals:
            clean_iv = normalize_interval(iv)
            iv_cfg = INTERVAL_CONFIG.get(clean_iv, INTERVAL_CONFIG["5m"])
            df = fetch_candles_with_warmup(kite, self.token, clean_iv, self.target_date, self.is_commodity)
            if not df.empty:
                df = compute_indicators(df, self.is_commodity, self.target_date, is_intraday=iv_cfg["is_intraday"])
                df = detect_divergences(df)
                df = evaluate_signals(df, self.cfg)
                df = enrich_interpretations(df)
                self.history_dfs[clean_iv] = df
            else:
                self.history_dfs[clean_iv] = pd.DataFrame()

    def on_ticks(self, ws, ticks):
        """Callback for incoming KiteTicker live ticks."""
        for tick in ticks:
            if tick.get("instrument_token") == self.token:
                self.process_tick(tick)

    def process_tick(self, tick):
        """Process incoming full-quote tick and update interval candles."""
        ltp = tick.get("last_price")
        if not ltp:
            return

        with self.lock:
            now = datetime.now()
            self.last_tick_time = now
            self.last_ltp = ltp

            cur_vol = tick.get("volume_traded", 0)
            delta_vol = max(0, cur_vol - self.last_cum_volume) if self.last_cum_volume > 0 else 0
            self.last_cum_volume = cur_vol if cur_vol > 0 else self.last_cum_volume

            for iv in self.intervals:
                clean_iv = normalize_interval(iv)
                iv_cfg = INTERVAL_CONFIG.get(clean_iv, INTERVAL_CONFIG["5m"])
                sec_span = iv_cfg["sec"]

                candle = self.active_candles.get(clean_iv)

                # Check boundary for candle close
                if candle is None or (now - candle["start_time"]).total_seconds() >= sec_span:
                    # Seal previous candle if exists
                    if candle is not None:
                        self.seal_candle(clean_iv, candle)
                    # Start new forming candle
                    self.active_candles[clean_iv] = {
                        "date": now,
                        "start_time": now,
                        "Open": ltp,
                        "High": ltp,
                        "Low": ltp,
                        "Close": ltp,
                        "Volume": delta_vol
                    }
                else:
                    # Update active forming candle
                    candle["High"] = max(candle["High"], ltp)
                    candle["Low"] = min(candle["Low"], ltp)
                    candle["Close"] = ltp
                    candle["Volume"] += delta_vol

    def seal_candle(self, iv: str, candle: dict):
        """Commit closed candle into historical DataFrame and recompute signals."""
        df = self.history_dfs.get(iv)
        if df is None:
            return

        new_row = pd.DataFrame([{
            "date": candle["date"],
            "Open": candle["Open"],
            "High": candle["High"],
            "Low": candle["Low"],
            "Close": candle["Close"],
            "Volume": candle["Volume"],
            "oi": 0
        }])
        df = pd.concat([df, new_row], ignore_index=True)
        iv_cfg = INTERVAL_CONFIG.get(iv, INTERVAL_CONFIG["5m"])
        df = compute_indicators(df, self.is_commodity, self.target_date, is_intraday=iv_cfg["is_intraday"])
        df = detect_divergences(df)
        df = evaluate_signals(df, self.cfg)
        df = enrich_interpretations(df)
        self.history_dfs[iv] = df

    def on_connect(self, ws, response):
        """Subscribe to token in MODE_FULL on connection."""
        print(f"{CLR_GREEN}✅ KiteTicker WebSocket Connected! Subscribing to {self.tradingsymbol} ({self.token}) in MODE_FULL...{CLR_RESET}")
        ws.subscribe([self.token])
        ws.set_mode(ws.MODE_FULL, [self.token])

    def on_close(self, ws, code, reason):
        print(f"{CLR_YELLOW}[WARN] KiteTicker WebSocket connection closed ({code}): {reason}{CLR_RESET}")

    def on_error(self, ws, code, reason):
        print(f"{CLR_RED}[ERROR] KiteTicker WebSocket error ({code}): {reason}{CLR_RESET}")

    def start(self):
        """Start KiteTicker in background thread and render live dashboard in main loop."""
        from kiteconnect import KiteTicker

        self.kws = KiteTicker(self.api_key, self.access_token)
        self.kws.on_ticks = self.on_ticks
        self.kws.on_connect = self.on_connect
        self.kws.on_close = self.on_close
        self.kws.on_error = self.on_error

        self.running = True
        self.kws.connect(threaded=True)

        print(f"\n{CLR_CYAN}{CLR_BOLD}>>> Live WebSocket Streaming Active ({', '.join(self.intervals)}) <<<{CLR_RESET}")
        print(f"{CLR_DIM}Press Ctrl+C at any time to exit live watch.{CLR_RESET}\n")

        try:
            refresh_counter = 0
            while self.running:
                time.sleep(5)
                refresh_counter += 1

                # Re-render every 10 seconds or on demand
                if refresh_counter % 2 == 0 and self.last_ltp is not None:
                    with self.lock:
                        now_str = datetime.now().strftime("%H:%M:%S")
                        print(f"\033[2K\r{CLR_BOLD}[LIVE TICK] {now_str} | {self.tradingsymbol}: ₹{self.last_ltp:,.2f} | Intervals: {', '.join(self.intervals)}{CLR_RESET}", end="", flush=True)

                        # Render tables every 30s
                        if refresh_counter % 6 == 0:
                            print("\n")
                            results = {}
                            for iv in self.intervals:
                                clean_iv = normalize_interval(iv)
                                df = self.history_dfs.get(clean_iv)
                                if df is not None and not df.empty:
                                    print_table(df, self.tradingsymbol, clean_iv, self.target_date, is_commodity=self.is_commodity, num_rows=min(self.rows, 15))
                                    results[clean_iv] = df
                            if len(results) > 1:
                                print_multi_confluence_card(results, self.tradingsymbol, self.target_date)

        except KeyboardInterrupt:
            print(f"\n{CLR_YELLOW}Stopping KiteTicker WebSocket...{CLR_RESET}")
            self.stop()

    def stop(self):
        self.running = False
        if self.kws:
            try:
                self.kws.close()
            except Exception:
                pass


# ==============================================================================
# 12. MAIN CLI ENTRY POINT & ORCHESTRATION
# ==============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Professional Volume Imbalance + RSI + MACD Signal Engine (5m, 15m, Daily & Live WebSocket)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--symbol", "-s", required=True, help="Stock, Index, or Commodity symbol (e.g. CRUDEOILM, NIFTY, RELIANCE)")
    parser.add_argument("--interval", "-i", default="5m", help="Candle interval: 5m, 15m, day (or 'multi' / '5m,15m,day')")
    parser.add_argument("--date", "-d", default=None, help="Target session date (YYYY-MM-DD). Defaults to today.")
    parser.add_argument("--live", action="store_true", help="Live watch mode: real-time WebSocket ticks & auto-polling.")
    parser.add_argument("--poll", action="store_true", help="Force REST API polling instead of WebSocket in live mode.")
    parser.add_argument("--refresh-sec", type=int, default=15, help="REST polling refresh cycle in seconds.")
    parser.add_argument("--rows", "-n", type=int, default=25, help="Number of recent candles to display (0 for all)")
    parser.add_argument("--fut", action="store_true", help="Force resolution to F&O futures contract for equities")
    parser.add_argument("--csv", default=None, help="Export analyzed candles table to CSV file")
    parser.add_argument("--json", default=None, help="Export analyzed candles table to JSON file")

    # Configurable Thresholds
    parser.add_argument("--rvol-high", type=float, default=1.5, help="Elevated RVOL threshold")
    parser.add_argument("--rvol-climax", type=float, default=2.0, help="Climax / Absorption RVOL threshold")
    parser.add_argument("--delta-ratio", type=float, default=0.40, help="Strong Delta Ratio threshold")
    parser.add_argument("--clv-trigger", type=float, default=0.60, help="Extreme CLV trigger threshold")

    args = parser.parse_args()

    target_date = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else date.today()
    cfg = {
        "rvol_high": args.rvol_high,
        "rvol_climax": args.rvol_climax,
        "delta_ratio": args.delta_ratio,
        "clv_trigger": args.clv_trigger
    }

    intervals = parse_intervals(args.interval)
    api_key, access_token = get_kite_session()
    kite = get_kite_client()
    token, tradingsymbol, exchange, is_commodity = resolve_instrument(kite, args.symbol, use_futures=args.fut)

    print(f"\n{CLR_CYAN}{CLR_BOLD}>>> Professional Volume Imbalance & Confluence Signal Engine <<<{CLR_RESET}")
    print(f"Target: {CLR_BOLD}{tradingsymbol}{CLR_RESET} (Token: {token}, Exch: {exchange}) | Intervals: {', '.join(intervals)} | Date: {target_date}")

    # ==========================================
    # BRANCH A: LIVE WEBSOCKET MODE (--live and not --poll)
    # ==========================================
    if args.live and not args.poll:
        try:
            ws_engine = LiveWebSocketEngine(
                api_key=api_key,
                access_token=access_token,
                token=token,
                tradingsymbol=tradingsymbol,
                exchange=exchange,
                intervals=intervals,
                cfg=cfg,
                is_commodity=is_commodity,
                target_date=target_date,
                rows=args.rows
            )
            print(f"{CLR_CYAN}Initializing historical warmup data across {', '.join(intervals)}...{CLR_RESET}")
            ws_engine.initialize_history(kite)
            ws_engine.start()
            return
        except Exception as e:
            print(f"{CLR_YELLOW}[WARN] WebSocket connection could not start ({e}). Falling back to REST polling...{CLR_RESET}")

    # ==========================================
    # BRANCH B: HISTORICAL & REST POLLING MODE
    # ==========================================
    while True:
        results = {}
        for iv in intervals:
            clean_iv = normalize_interval(iv)
            iv_cfg = INTERVAL_CONFIG.get(clean_iv, INTERVAL_CONFIG["5m"])
            is_intraday = iv_cfg["is_intraday"]

            df = fetch_candles_with_warmup(kite, token, clean_iv, target_date, is_commodity)
            if df.empty:
                print(f"{CLR_RED}No candle data returned for {clean_iv} from Kite.{CLR_RESET}")
                continue

            df = compute_indicators(df, is_commodity, target_date, is_intraday=is_intraday)
            df = detect_divergences(df)
            df = evaluate_signals(df, cfg)
            df = enrich_interpretations(df)

            results[clean_iv] = df
            print_table(df, tradingsymbol, clean_iv, target_date, is_commodity=is_commodity, num_rows=args.rows)

            # Optional CSV / JSON Export for the primary timeframe
            if args.csv and iv == intervals[0]:
                export_df = df.copy()
                export_df["Price"] = export_df["Close"].round(1)
                export_df["VWAP"] = export_df["VWAP"].round(1)
                export_df["VWAP_Chg"] = export_df["VWAP_Chg"].round(2)
                export_df["EMA9"] = export_df["EMA9"].round(1)
                export_df["EMA20"] = export_df["EMA20"].round(1)
                export_df["Gap_EMA9_Pct"] = export_df["Gap_EMA9_Pct"].round(2)
                export_df["Gap_VWAP_Pct"] = export_df["Gap_VWAP_Pct"].round(2)
                export_df["RSI"] = export_df["RSI"].round(1)
                export_df["MACD"] = export_df["MACD"].round(2)
                export_df["MACD_Hist"] = export_df["MACD_Hist"].round(2)
                export_df["ADX"] = export_df["ADX"].round(1)
                export_df["CVD"] = export_df["SessionCVD"].round(0)
                export_df["Delta"] = export_df["Delta"].round(0)
                cols_order = [
                    "date", "Price", "VWAP", "VWAP_Stance", "VWAP_Chg", "EMA9", "Gap_EMA9_Pct", "Gap_VWAP_Pct",
                    "CumVol", "Volume_Control", "Volume_Activity",
                    "RSI_Status", "RSI_Meaning", "MACD_Status", "MACD_Meaning",
                    "Market_Regime", "Actionable_Verdict", "Divergence",
                    "RSI", "MACD", "MACD_Hist", "EMA21", "Delta", "CVD", "Volume"
                ]
                cols = [c for c in cols_order if c in export_df.columns]
                export_df[cols].to_csv(args.csv, index=False)
                print(f"{CLR_GREEN}Exported {len(export_df)} candles to {args.csv}{CLR_RESET}")

            if args.json and iv == intervals[0]:
                df.to_json(args.json, orient="records", date_format="iso")
                print(f"{CLR_GREEN}Exported {len(df)} candles to {args.json}{CLR_RESET}")

        # Render Multi-Timeframe Confluence Card if multiple intervals requested
        if len(results) > 1:
            print_multi_confluence_card(results, tradingsymbol, target_date)

        if not args.live:
            break

        print(f"{CLR_DIM}[REST POLLING] Next refresh in {args.refresh_sec}s... (Press Ctrl+C to stop){CLR_RESET}")
        try:
            time.sleep(args.refresh_sec)
        except KeyboardInterrupt:
            print("\nStopped.")
            break


if __name__ == "__main__":
    main()
