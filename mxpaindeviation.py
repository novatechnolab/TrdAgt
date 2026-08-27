#!/usr/bin/env python3
"""
mxpaindeviation.py — Max Pain Deviation & Futures Buildup Scanner
Queries the OI Spurt Scanner feed, evaluates near-month option chains, computes
ATM strike vs Max Pain deviation, classifies Futures Buildup (LB, SC, LU, SB, Flat),
and exports the dataset to CSV.
"""

import os
import sys
import csv
import argparse
import time
from datetime import datetime

# Setup backend path
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.join(ROOT_DIR, "app", "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

try:
    from oi_spurt_routes import (
        _get_kite,
        fetch_oi_spurt,
        get_ltp_and_pivots,
        get_option_chain,
        compute_max_pain,
        compute_pcr,
    )
    from server import _classify_fut_buildup
except ImportError as e:
    print(f"Error importing backend modules: {e}")
    print("Please make sure you are executing with the TradeSignal Python environment.")
    sys.exit(1)

BUILDUP_ABBR = {
    "Long Buildup": "LB",
    "Short Covering": "SC",
    "Long Unwinding": "LU",
    "Short Buildup": "SB",
    "Flat": "Flat",
    "–": "–",
}


def scan_max_pain_deviation(min_pct: float = 0.0, output_file: str = "maxpaindiff.csv", show_summary: bool = True):
    """Run full scan on all F&O spurt instruments."""
    print("=" * 80)
    print("  TradeSignal — Max Pain Deviation & Futures Buildup Scanner")
    print("=" * 80)
    
    start_time = time.time()
    kite = _get_kite()
    if not kite:
        print("[ERROR] Failed to initialize Kite connection. Please verify credentials or session.")
        return []

    print(f"[*] Fetching OI spurt instruments (min_pct={min_pct}%)...")
    spurts, source, err = fetch_oi_spurt(min_pct=min_pct)
    if err:
        print(f"[ERROR] Failed to fetch OI spurts: {err}")
        return []

    total = len(spurts)
    print(f"[+] Retrieved {total} instruments from source: '{source}'. Scanning option chains...")

    rows = []
    for idx, item in enumerate(spurts, 1):
        sym = item.get("symbol", "")
        if not sym:
            continue

        try:
            ltp, price_change_pct, pivots, pivot_source, prev_close, open_gap_pct, perr = get_ltp_and_pivots(kite, sym)
            if not ltp or ltp <= 0:
                continue

            chain, expiry, futures_oi, futures_oi_prev, futures_ltp, futures_prev_close, cerr = get_option_chain(kite, sym)
            if not chain:
                continue

            chain_sorted = sorted(chain, key=lambda r: r["strike"])
            atm_idx = min(range(len(chain_sorted)), key=lambda i: abs(chain_sorted[i]["strike"] - ltp))
            atm_strike = chain_sorted[atm_idx]["strike"]

            max_pain = compute_max_pain(chain)
            if max_pain is None:
                continue

            pcr = compute_pcr(chain)

            # Futures Buildup calculation using Layer 1 noise thresholds
            f_oi = futures_oi or 0
            f_oi_prev = futures_oi_prev or f_oi
            f_oi_chg_pct = ((f_oi - f_oi_prev) / f_oi_prev * 100) if f_oi_prev > 0 else item.get("oi_change_pct", 0.0)
            f_price_chg = (
                ((futures_ltp - futures_prev_close) / futures_prev_close * 100)
                if (futures_ltp and futures_prev_close and futures_prev_close > 0)
                else price_change_pct
            )

            raw_buildup = _classify_fut_buildup(f_oi_chg_pct, f_price_chg, symbol=sym)
            buildup_code = BUILDUP_ABBR.get(raw_buildup, raw_buildup)

            diff = max_pain - atm_strike
            diff_pct = round((diff / atm_strike) * 100, 2)

            if diff > 0:
                pain_bias = "Max Pain > ATM"
            elif diff < 0:
                pain_bias = "ATM > Max Pain"
            else:
                pain_bias = "ATM == Max Pain"

            rows.append({
                "Symbol": sym,
                "Spot_LTP": round(ltp, 2),
                "ATM_Strike": atm_strike,
                "Max_Pain": max_pain,
                "Spread_Pts": round(diff, 2),
                "Spread_Pct": diff_pct,
                "Pain_Bias": pain_bias,
                "Fut_Buildup": buildup_code,
                "OI_Spurt_Pct": item.get("oi_change_pct", 0),
                "PCR": round(pcr, 3) if pcr is not None else "",
                "Expiry": expiry,
            })
        except Exception as ex:
            pass

        if idx % 25 == 0 or idx == total:
            print(f"    Progress: {idx}/{total} processed ({len(rows)} valid records)...")

    # Sort descending by Spread_Pct (highest positive deviation first)
    rows.sort(key=lambda x: x["Spread_Pct"], reverse=True)

    # Write CSV
    if output_file:
        fieldnames = [
            "Symbol",
            "Spot_LTP",
            "ATM_Strike",
            "Max_Pain",
            "Spread_Pts",
            "Spread_Pct",
            "Pain_Bias",
            "Fut_Buildup",
            "OI_Spurt_Pct",
            "PCR",
            "Expiry",
        ]
        out_path = os.path.join(ROOT_DIR, output_file) if not os.path.isabs(output_file) else output_file
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        print(f"\n[✓] Saved {len(rows)} records to: {out_path}")

    elapsed = round(time.time() - start_time, 2)
    print(f"[✓] Scan completed in {elapsed}s.")

    if show_summary and rows:
        above = [r for r in rows if r["Spread_Pts"] > 0]
        below = [r for r in rows if r["Spread_Pts"] < 0]
        equal = [r for r in rows if r["Spread_Pts"] == 0]

        print("\n" + "=" * 80)
        print(f"  SCAN SUMMARY (Total: {len(rows)} | Max Pain > ATM: {len(above)} | ATM > Max Pain: {len(below)} | ATM == Max Pain: {len(equal)})")
        print("=" * 80)

        print("\n⚡ Top 5 Bullish Bias (Max Pain > ATM):")
        print(f"  {'SYMBOL':<14} {'LTP':<9} {'ATM':<9} {'MAX PAIN':<9} {'SPREAD %':<11} {'BUILDUP':<8} {'PCR':<6} {'EXPIRY'}")
        print("  " + "-" * 74)
        for r in above[:5]:
            print(f"  {r['Symbol']:<14} {r['Spot_LTP']:<9} {r['ATM_Strike']:<9} {r['Max_Pain']:<9} +{r['Spread_Pct']:<9.2f}% {r['Fut_Buildup']:<8} {str(r['PCR']):<6} {r['Expiry']}")

        print("\n⚡ Top 5 Bearish Bias (ATM > Max Pain):")
        print(f"  {'SYMBOL':<14} {'LTP':<9} {'ATM':<9} {'MAX PAIN':<9} {'SPREAD %':<11} {'BUILDUP':<8} {'PCR':<6} {'EXPIRY'}")
        print("  " + "-" * 74)
        for r in below[-5:][::-1]:
            print(f"  {r['Symbol']:<14} {r['Spot_LTP']:<9} {r['ATM_Strike']:<9} {r['Max_Pain']:<9} {r['Spread_Pct']:<10.2f}% {r['Fut_Buildup']:<8} {str(r['PCR']):<6} {r['Expiry']}")
        print("=" * 80 + "\n")

    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Max Pain vs ATM Deviation Scanner with Futures Buildup.")
    parser.add_argument("-o", "--output", default="maxpaindiff.csv", help="Output CSV filename (default: maxpaindiff.csv)")
    parser.add_argument("-m", "--min-pct", type=float, default=0.0, help="Minimum OI Spurt percentage filter (default: 0.0)")
    parser.add_argument("--no-summary", action="store_true", help="Suppress terminal summary tables")
    args = parser.parse_args()

    scan_max_pain_deviation(
        min_pct=args.min_pct,
        output_file=args.output,
        show_summary=not args.no_summary,
    )
