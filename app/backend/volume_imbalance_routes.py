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
import pandas as pd
import candle_volume_imbalance as cvi


def _safe_float(val, precision=2, fallback=0.0):
    """Convert a value to float, replacing NaN/Inf with fallback. Prevents invalid JSON."""
    try:
        v = float(val)
        if math.isnan(v) or math.isinf(v):
            return fallback
        return round(v, precision)
    except (TypeError, ValueError):
        return fallback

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
    return cvi.get_kite_client()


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


def _compute_stock_summary(kite, symbol: str, target_date: date, cfg: dict):
    """Computes latest Volume Imbalance metrics for a single stock/commodity/index on Daily timeframe."""
    try:
        token, tradingsymbol, exchange, is_commodity = cvi.resolve_instrument(kite, symbol)
        df = cvi.fetch_candles_with_warmup(kite, token, "day", target_date, is_commodity)
        if df.empty or len(df) < 5:
            return None

        # Daily live window (15:00-15:30 IST): inject today's candle from kite.quote()
        # so all daily indicators reflect the current session for a next-day verdict.
        if target_date == date.today() and cvi.is_daily_live_window():
            quote_key_lw = f"{exchange}:{tradingsymbol}"
            live_row = cvi.build_live_daily_candle(kite, quote_key_lw, target_date)
            if live_row is not None and df.iloc[-1]["date"].date() < target_date:
                df = pd.concat([df, pd.DataFrame([live_row])], ignore_index=True)

        df = cvi.compute_indicators(df, is_commodity, target_date, is_intraday=False)
        df = cvi.detect_divergences(df)
        df = cvi.evaluate_signals(df, cfg)
        df = cvi.enrich_interpretations(df)

        last_r = df.iloc[-1]
        prev_r = df.iloc[-2] if len(df) >= 2 else last_r

        # Calculate daily change % from live Kite quote (authoritative).
        # Using SQLite candle rows causes wrong % when cache is stale (fetched before EOD
        # or failed silently on rate-limit). kite.quote() ohlc.close = prev session EOD close.
        close = float(last_r["Close"])
        chg_pct = 0.0
        try:
            quote_key = f"{exchange}:{tradingsymbol}"
            q_data = kite.quote([quote_key]).get(quote_key, {})
            ltp = float(q_data.get("last_price", 0))
            ohlc_prev = float(q_data.get("ohlc", {}).get("close", 0))
            if ltp > 0:
                close = ltp
            if ohlc_prev > 0 and ltp > 0:
                chg_pct = round(((ltp - ohlc_prev) / ohlc_prev * 100.0), 2)
            elif float(prev_r["Close"]) > 0:
                chg_pct = round(((close - float(prev_r["Close"])) / float(prev_r["Close"]) * 100.0), 2)
        except Exception:
            # Fallback: use SQLite candle rows if quote call fails
            prev_close = float(prev_r["Close"])
            chg_pct = round(((close - prev_close) / prev_close * 100.0), 2) if prev_close > 0 else 0.0

        return {
            "symbol": symbol,
            "tradingsymbol": tradingsymbol,
            "token": int(token),
            "exchange": str(exchange),
            "is_commodity": bool(is_commodity),
            "close": round(float(close), 2),
            "chg_pct": round(float(chg_pct), 2),
            "vwap": round(float(last_r["VWAP"]), 2),
            "vwap_stance": str(last_r["VWAP_Stance"]),
            "vwap_chg": round(float(last_r["VWAP_Chg"]), 2),
            "ema9": round(float(last_r["EMA9"]), 2),
            "ema21": round(float(last_r["EMA21"]), 2),
            "candle_tag": str(last_r.get("Candle_Tag", "—")),
            "candle_pattern": str(last_r.get("Candle_Pattern", "—")),
            "candle_type": str(last_r.get("Candle_Type", "—")),
            "gap_ema9_pct": round(float(last_r["Gap_EMA9_Pct"]), 2),
            "gap_vwap_pct": round(float(last_r["Gap_VWAP_Pct"]), 2),
            "cum_vol": float(last_r["CumVol"]),
            "cum_vol_fmt": cvi.format_volume(float(last_r["CumVol"])),
            "volume": float(last_r["Volume"]),
            "vol_fmt": cvi.format_volume(float(last_r["Volume"])),
            "delta": round(float(last_r["Delta"]), 0),
            "delta_ratio": round(float(last_r["DeltaRatio"]), 3),
            "vol_control": str(last_r["Volume_Control"]),
            "vol_activity": str(last_r["Volume_Activity"]),
            "rvol": round(float(last_r["RVOL"]), 2),
            "rsi": round(float(last_r["RSI"]), 1),
            "rsi_status": str(last_r["RSI_Status"]),
            "macd": round(float(last_r["MACD"]), 2),
            "macd_hist": round(float(last_r["MACD_Hist"]), 2),
            "macd_status": str(last_r["MACD_Status"]),
            "adx": round(float(last_r["ADX"]), 1),
            "market_regime": str(last_r["Market_Regime"]),
            "actionable_verdict": cvi.compute_summary_verdict(df.tail(5), n_sessions=5, is_intraday=False),
            "divergence": str(last_r["Divergence"]),
        }
    except Exception:
        return None


def _background_board_scan(kite, symbols, target_date, cfg):
    """Background worker to scan all F&O stocks with rate-limiting."""
    results = []
    # Save snapshot path
    snap_cache_file = os.path.join(SCRIPT_DIR, "vol_imbalance_cache.json")

    for i, sym in enumerate(symbols):
        try:
            res = _compute_stock_summary(kite, sym, target_date, cfg)
            if res:
                results.append(res)
            # Throttle to stay well within Kite API rate limits (3 req/sec)
            time.sleep(0.35)
        except Exception:
            continue

    if results:
        # Sort by best absolute gap or volume
        results.sort(key=lambda x: abs(x.get("gap_ema9_pct", 0)), reverse=True)
        payload = {
            "stocks": results,
            "count": len(results),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with _board_lock:
            _board_cache["data"] = payload
            _board_cache["ts"] = time.time()
            _board_cache["is_scanning"] = False

        try:
            with open(snap_cache_file, "w") as f:
                json.dump(payload, f)
        except Exception:
            pass
    else:
        with _board_lock:
            _board_cache["is_scanning"] = False


# ==============================================================================
# ROUTE 1: BOARD SUMMARY FOR ALL F&O STOCKS
# ==============================================================================

@vol_imbalance_bp.route("/board", methods=["GET"])
def get_vol_imbalance_board():
    """
    Returns latest Volume Imbalance analysis across all F&O stocks.
    Fast response from memory cache (<5ms); triggers background update if stale.
    """
    kite = _get_kite()
    if not kite:
        return jsonify({"error": "Kite session unavailable. Please authenticate.", "stocks": []}), 503

    target_date = date.today()
    cfg = {"rvol_high": 1.5, "rvol_climax": 2.0, "delta_ratio": 0.40, "clv_trigger": 0.60,
           "cross_min_sep": 0.10, "overext_bull": 3.5, "overext_bear": -3.5}

    with _board_lock:
        cached_data = _board_cache.get("data")
        cache_age = time.time() - _board_cache.get("ts", 0.0)
        is_fresh = cached_data is not None and cache_age < _BOARD_TTL_SEC
        is_scanning = _board_cache.get("is_scanning", False)

    # Cold start check: try persistent JSON file if memory cache is empty
    if cached_data is None:
        snap_file = os.path.join(SCRIPT_DIR, "vol_imbalance_cache.json")
        if os.path.exists(snap_file):
            try:
                with open(snap_file, "r") as f:
                    file_data = json.load(f)
                with _board_lock:
                    _board_cache["data"] = file_data
                    _board_cache["ts"] = time.time() - (_BOARD_TTL_SEC - 30)  # schedule refresh soon
                cached_data = file_data
            except Exception:
                pass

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
        stocks = cached_data.get("stocks", [])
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
    target_date = datetime.strptime(target_date_str, "%Y-%m-%d").date() if target_date_str else date.today()

    kite = _get_kite()
    if not kite:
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

        # Compute spot % change vs previous session/candle close
        df["Chg_Pct"] = ((df["Close"] - df["Close"].shift(1)) / df["Close"].shift(1) * 100.0).round(2).fillna(0.0)

        # Slice relevant rows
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

        # Format candle rows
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

        # Calculate Summary Card metrics
        tot_vol = float(slice_df["Volume"].sum())
        tot_bull = float(slice_df["BullVol"].sum())
        tot_bear = float(slice_df["BearVol"].sum())
        net_disp = tot_bull - tot_bear
        bull_pct = round((tot_bull / tot_vol * 100.0) if tot_vol > 0 else 50.0, 1)
        bear_pct = round((tot_bear / tot_vol * 100.0) if tot_vol > 0 else 50.0, 1)
        ratio = round((tot_bull / tot_bear) if tot_bear > 0 else 1.0, 2)

        last_r = slice_df.iloc[-1]
        prev_r = slice_df.iloc[-2] if len(slice_df) >= 2 else last_r

        rsi_status, rsi_interp, rsi_icon = cvi.interpret_rsi(float(last_r["RSI"]))
        rsi_rising = float(last_r["RSI"]) >= float(prev_r["RSI"])
        rsi_dir = "Rising ▲" if rsi_rising else "Falling ▼"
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

        return jsonify({
            "symbol": sym,
            "tradingsymbol": tradingsymbol,
            "interval": iv,
            "candles": candles,
            "summary": summary
        })

    except Exception as e:
        return jsonify({"error": f"Failed to compute volume imbalance for {sym}: {e}"}), 500
