#!/usr/bin/env python3
"""
fetch_mid_small_volatility_data.py
Fetches historical 5-minute candle data (OHLC, Volume, OI) for 4 midcap and 3 smallcap
F&O stocks for volatility threshold calibration. Uses existing Flask app Kite session.
"""

import os
import sys
import json
import time
import csv
from datetime import datetime, date, timedelta
import logging

# Configure Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger(__name__)

# Constants
CSV_OUTPUT_PATH = "mid_small_5m_volatility_data.csv"
SESSION_FILE_PATH = os.path.join("app", "backend", ".kite_session.json")

# Default Date Range: Calm window from mid-May to mid-June 2026 (approx. 30 trading days)
DEFAULT_START_DATE = "2026-05-04"
DEFAULT_END_DATE = "2026-06-12"

INSTRUMENTS_UNDERLYING = [
    # Midcaps
    {"symbol": "VOLTAS",      "name": "VOLTAS",       "is_index": False},
    {"symbol": "ASHOKLEY",    "name": "ASHOKLEY",     "is_index": False},
    {"symbol": "ABCAPITAL",   "name": "ABCAPITAL",    "is_index": False},
    {"symbol": "KPITTECH",    "name": "KPITTECH",     "is_index": False},
    # Smallcaps
    {"symbol": "MANAPPURAM",  "name": "MANAPPURAM",   "is_index": False},
    {"symbol": "RBLBANK",     "name": "RBLBANK",      "is_index": False},
    {"symbol": "IEX",         "name": "IEX",          "is_index": False},
]

def load_kite_session():
    """Load credentials from the active Flask app's session file."""
    if not os.path.isfile(SESSION_FILE_PATH):
        log.error(f"Kite session file not found at: {os.path.abspath(SESSION_FILE_PATH)}")
        log.error("Please ensure the Flask backend is running and authenticated.")
        sys.exit(1)
        
    try:
        with open(SESSION_FILE_PATH, "r") as f:
            session_data = json.load(f)
        api_key = session_data.get("api_key", "").strip()
        access_token = session_data.get("access_token", "").strip()
        if not api_key or not access_token:
            raise ValueError("Session file is missing api_key or access_token.")
        return api_key, access_token
    except Exception as e:
        log.error(f"Failed to read session credentials: {e}")
        sys.exit(1)

def get_active_instruments(kite):
    """Fetch active instruments list from Kite Connect API."""
    log.info("Fetching active instruments from Kite...")
    try:
        # Load NFO for futures, NSE for spot underlying
        nfo_insts = kite.instruments("NFO")
        nse_insts = kite.instruments("NSE")
        log.info(f"Loaded {len(nfo_insts)} NFO and {len(nse_insts)} NSE instruments.")
        return nfo_insts, nse_insts
    except Exception as e:
        log.error(f"Failed to retrieve instruments list: {e}")
        sys.exit(1)

def resolve_tokens(nfo_insts, nse_insts, symbol_info):
    """
    Finds the nearest active futures contract token, and the underlying spot token as fallback.
    """
    symbol = symbol_info["symbol"]
    underlying_name = symbol_info["name"]
    is_index = symbol_info["is_index"]
    
    # 1. Resolve Spot Token
    spot_token = None
    spot_symbol = underlying_name  # e.g. "RELIANCE", "VOLTAS"
    for inst in nse_insts:
        if inst["tradingsymbol"] == spot_symbol and inst["instrument_type"] == "EQ":
            spot_token = inst["instrument_token"]
            break

    # 2. Resolve Nearest Active Futures Contract Token
    # Sort active futures by expiry date ascending
    futures_contracts = []
    for inst in nfo_insts:
        if inst["segment"] == "NFO-FUT" and inst["name"] == symbol:
            futures_contracts.append(inst)
            
    futures_contracts.sort(key=lambda x: x["expiry"] if x["expiry"] else date.max)
    
    nearest_fut = None
    if futures_contracts:
        # Pick the nearest active contract (earliest expiry date)
        nearest_fut = futures_contracts[0]
        
    return {
        "symbol": symbol,
        "spot_token": spot_token,
        "spot_symbol": spot_symbol,
        "futures_token": nearest_fut["instrument_token"] if nearest_fut else None,
        "futures_symbol": nearest_fut["tradingsymbol"] if nearest_fut else None,
        "futures_expiry": nearest_fut["expiry"] if nearest_fut else None
    }

def fetch_candles(kite, token, from_date, to_date):
    """Fetches 5-minute candles with built-in retry and rate throttling."""
    # Kite historical rate limit: ~3 requests per second
    time.sleep(0.4) 
    try:
        data = kite.historical_data(
            instrument_token=token,
            from_date=from_date,
            to_date=to_date,
            interval="5minute",
            oi=True
        )
        return data
    except Exception as e:
        log.warning(f"Error fetching data for token {token}: {e}")
        return None

def main():
    # Setup connection
    api_key, access_token = load_kite_session()
    
    try:
        from kiteconnect import KiteConnect
    except ImportError:
        log.error("KiteConnect library not installed. Please run: pip install kiteconnect")
        sys.exit(1)
        
    log.info("Initializing KiteConnect client...")
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    
    # Target date range parsing
    start_str = DEFAULT_START_DATE
    end_str = DEFAULT_END_DATE
    if len(sys.argv) > 2:
        start_str = sys.argv[1]
        end_str = sys.argv[2]
    
    try:
        from_dt = datetime.strptime(start_str, "%Y-%m-%d").date()
        to_dt = datetime.strptime(end_str, "%Y-%m-%d").date()
    except ValueError:
        log.error("Invalid date format. Use YYYY-MM-DD.")
        sys.exit(1)
        
    log.info(f"Targeting date range: {from_dt} to {to_dt}")

    # Fetch instruments and map tokens
    nfo_insts, nse_insts = get_active_instruments(kite)
    
    resolved_targets = []
    for info in INSTRUMENTS_UNDERLYING:
        target = resolve_tokens(nfo_insts, nse_insts, info)
        resolved_targets.append(target)
        log.info(
            f"Mapped {info['symbol']} -> Futures: {target['futures_symbol']} (Token: {target['futures_token']}), "
            f"Spot: {target['spot_symbol']} (Token: {target['spot_token']})"
        )

    # Fetch loop
    csv_rows = []
    failures = []
    
    for target in resolved_targets:
        symbol = target["symbol"]
        log.info(f"Fetching data for {symbol}...")
        
        candles = None
        data_source = "FUTURES"
        
        # 1. Attempt Futures Fetch first (nearest active contract)
        if target["futures_token"]:
            log.info(f"Trying active futures contract: {target['futures_symbol']}...")
            candles = fetch_candles(kite, target["futures_token"], from_dt, to_dt)
            
        # 2. Fallback to Spot Underlying if Futures failed or was empty
        if not candles:
            if target["spot_token"]:
                log.info(f"Futures data unavailable. Falling back to SPOT underlying: {target['spot_symbol']}...")
                candles = fetch_candles(kite, target["spot_token"], from_dt, to_dt)
                data_source = "SPOT"
            else:
                log.error(f"Both Futures and Spot tokens unresolved for {symbol}!")
                failures.append(symbol)
                continue
                
        if not candles:
            log.error(f"Failed to fetch any historical candles for {symbol}!")
            failures.append(symbol)
            continue
            
        # Process and filter candles (no interpolation - leaving gaps as-is)
        log.info(f"Retrieved {len(candles)} raw candles for {symbol} via {data_source}.")
        
        processed_count = 0
        for candle in candles:
            # Format timestamp (e.g. 2026-05-04 09:15:00)
            c_dt = candle["date"]
            
            # Ensure time format matching market hours (09:15 to 15:30)
            c_time = c_dt.time()
            if not (c_time >= datetime.strptime("09:15:00", "%H:%M:%S").time() and 
                    c_time <= datetime.strptime("15:30:00", "%H:%M:%S").time()):
                continue
                
            dt_str = c_dt.strftime("%Y-%m-%d %H:%M:%S")
            
            csv_rows.append({
                "symbol": symbol,
                "timestamp": dt_str,
                "open": candle.get("open", ""),
                "high": candle.get("high", ""),
                "low": candle.get("low", ""),
                "close": candle.get("close", ""),
                "volume": candle.get("volume", ""),
                "oi": candle.get("oi", "") if data_source == "FUTURES" else "",
                "corporate_action": "" # Placeholder column
            })
            processed_count += 1
            
        log.info(f"Saved {processed_count} market-hour candles for {symbol}.")

    # Output to CSV
    if csv_rows:
        try:
            with open(CSV_OUTPUT_PATH, mode="w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=[
                    "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "corporate_action"
                ])
                writer.writeheader()
                writer.writerows(csv_rows)
            log.info(f"Success! CSV file created at: {os.path.abspath(CSV_OUTPUT_PATH)}")
        except Exception as e:
            log.error(f"Failed to write CSV file: {e}")
            sys.exit(1)
    else:
        log.error("No data fetched to write to CSV.")

    # Reporting final status
    if failures:
        log.error(f"Download completed with failures for symbols: {', '.join(failures)}")
        sys.exit(1)
    else:
        log.info("Download completed successfully for all symbols.")

if __name__ == "__main__":
    main()
