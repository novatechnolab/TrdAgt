#!/usr/bin/env python3
"""
Standalone 5-Minute Compression Zone Scanner for Non-F&O NSE Equities -> CSV.

Reuses the exact same compression state machine (`evaluate_symbol_compression`
from flat5m_scanner.py):
  - TRIGGER: min 2 consecutive 5m candles in [0.0%, 0.1%] (absolute).
  - HOLD: remains in compression zone until an exit candle > 0.45% (absolute).
  - RE-TRIGGER: next >= 2 consecutive 0–0.1% candles start C#2, C#3, ...

Runs independently from server.py (never boots Flask/SocketIO/GlobalTicker).

Examples:
  # Scan liquid non-F&O stocks (volume >= 100k) for today's EOD & save CSV:
  python scan_nonfno_5m_compression.py --min-volume 100000

  # Scan specific symbols:
  python scan_nonfno_5m_compression.py --symbols ACC,AEGISLOG,HAPPSTMNDS

  # Replay or re-filter using only cached SQLite 5m bars (0 Kite calls):
  python scan_nonfno_5m_compression.py --cache-only --as-of 11:30 --state active
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv
from kiteconnect import KiteConnect

from flat5m_scanner import IST, _parse_iso_to_epoch, evaluate_symbol_compression
from session_utils import now_ist


def _get_db_path() -> Path:
    env_db = os.environ.get("DB_PATH")
    return Path(env_db) if env_db else (BACKEND_DIR / "tradesignal_cache.db")


def _load_standalone_kite() -> KiteConnect | None:
    """Create a standalone KiteConnect client without importing server.py."""
    for candidate in (BACKEND_DIR.parent.parent / ".env", BACKEND_DIR.parent / ".env", BACKEND_DIR / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=True)
            break

    api_key = os.environ.get("KITE_API_KEY", "").strip()
    if not api_key:
        return None

    access_token = os.environ.get("KITE_ACCESS_TOKEN", "").strip()
    sess_file = BACKEND_DIR / ".kite_session.json"
    if not access_token and sess_file.is_file():
        try:
            sess = json.loads(sess_file.read_text(encoding="utf-8"))
            access_token = str(sess.get("access_token") or "").strip()
        except Exception:
            access_token = ""
    if not access_token:
        return None

    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    return kite


def load_nonfno_universe(db_path: Path, symbols_filter: set[str] | None = None) -> dict[str, int]:
    """Return {tradingsymbol: token} for mainboard NSE non-F&O equities."""
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        fno_names = {
            str(r[0]).upper()
            for r in conn.execute(
                "SELECT DISTINCT name FROM instruments WHERE exchange='NFO' AND instrument_type IN ('CE','PE')"
            ).fetchall()
            if r[0]
        }
        rows = conn.execute(
            "SELECT tradingsymbol, instrument_token FROM instruments "
            "WHERE exchange='NSE' AND instrument_type='EQ' AND segment='NSE'"
        ).fetchall()
    finally:
        conn.close()

    out: dict[str, int] = {}
    for sym, tok in rows:
        if not sym or not tok:
            continue
        u = str(sym).upper()
        if symbols_filter is not None:
            if u in symbols_filter:
                out[u] = int(tok)
            continue
        # Exclude F&O underlyings, '-' suffixed debt/SME/BE series, and digit-prefixed bonds
        if u in fno_names or "-" in u or u[0].isdigit():
            continue
        out[u] = int(tok)
    return dict(sorted(out.items()))


def load_cached_5m_for_tokens(
    db_path: Path,
    tokens: list[int],
    since_date: str,
) -> dict[int, list[dict[str, Any]]]:
    """Read cached 5minute bars from tradesignal_cache.db for a token set."""
    if not tokens or not db_path.is_file():
        return {}
    out: dict[int, list[dict[str, Any]]] = {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    try:
        chunk = 800
        for i in range(0, len(tokens), chunk):
            sub = tokens[i : i + chunk]
            placeholders = ",".join("?" for _ in sub)
            sql = (
                f"SELECT instrument_token, date, open, high, low, close, volume "
                f"FROM ohlcv WHERE interval='5minute' AND date >= ? "
                f"AND instrument_token IN ({placeholders}) "
                f"ORDER BY instrument_token ASC, date ASC"
            )
            rows = conn.execute(sql, [since_date, *sub]).fetchall()
            for tok, dt_s, o, h, l, c, vol in rows:
                ep = _parse_iso_to_epoch(dt_s)
                if ep is None:
                    continue
                out.setdefault(int(tok), []).append({
                    "ts": ep,
                    "o": float(o),
                    "h": float(h),
                    "l": float(l),
                    "c": float(c),
                    "vol": float(vol or 0.0),
                    "buy_vol": 0.0,
                    "sell_vol": 0.0,
                    "has_delta": False,
                    "source": "sqlite_5m",
                })
    finally:
        conn.close()
    return out


def store_5m_ohlcv(db_path: Path, token: int, candles: list[dict[str, Any]]) -> None:
    if not candles:
        return
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    now_iso = now_ist().isoformat()
    try:
        rows = []
        for c in candles:
            d = c.get("date")
            d_str = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
            if not d_str:
                continue
            rows.append((
                int(token),
                d_str,
                float(c.get("open") or 0.0),
                float(c.get("high") or 0.0),
                float(c.get("low") or 0.0),
                float(c.get("close") or 0.0),
                int(c.get("volume") or 0),
                "5minute",
                now_iso,
            ))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO ohlcv "
                "(instrument_token, date, open, high, low, close, volume, interval, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
    finally:
        conn.close()


def prefilter_liquid_quotes(
    kite: KiteConnect,
    sym_to_tok: dict[str, int],
    min_volume: int,
    min_price: float,
) -> dict[str, int]:
    """Filter NSE symbols using batched kite.quote() (500/req) by day volume & LTP."""
    syms = list(sym_to_tok.keys())
    kept: dict[str, int] = {}
    for i in range(0, len(syms), 500):
        batch = [f"NSE:{s}" for s in syms[i : i + 500]]
        try:
            qmap = kite.quote(batch)
        except Exception as exc:
            print(f"[WARN] Quote batch {i // 500 + 1} failed: {exc}", file=sys.stderr)
            continue
        for key, q in qmap.items():
            sym = key.split(":")[-1]
            vol = int(q.get("volume") or 0)
            ltp = float(q.get("last_price") or 0.0)
            if vol >= min_volume and ltp >= min_price and sym in sym_to_tok:
                kept[sym] = sym_to_tok[sym]
        time.sleep(0.35)
    return kept


def format_cycles_summary(cycles: list[dict[str, Any]]) -> str:
    parts = []
    for c in cycles:
        bars_lbl = f"{c['count']}f/{c['zone_bars']}b" if c.get("zone_bars", 0) > c["count"] else f"{c['count']}f"
        if c["active"]:
            status = "IN_ZONE"
        elif c["expansion_pct"] is not None:
            sign = "+" if c["expansion_pct"] >= 0 else ""
            status = f"EXIT {sign}{c['expansion_pct']}%@{c.get('expansion_time') or ''}"
        else:
            status = "ENDED"
        parts.append(f"C#{c['cycle_num']}: {bars_lbl} ({c['start_time']}-{c['end_time']}) {status}")
    return " | ".join(parts)


def run_scan(args: argparse.Namespace) -> Path:
    db_path = _get_db_path()
    now_dt = now_ist()
    target_date = args.date or now_dt.strftime("%Y-%m-%d")
    symbols_filter = (
        {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        if args.symbols
        else None
    )

    universe = load_nonfno_universe(db_path, symbols_filter=symbols_filter)
    if args.limit and args.limit > 0 and len(universe) > args.limit and symbols_filter is None:
        # Take deterministic sorted slice when not quote-filtered, or filter first below
        pass

    kite = None if args.cache_only else _load_standalone_kite()
    if not args.cache_only and kite is None:
        raise RuntimeError("Kite session unavailable. Log in via backend or pass --cache-only.")

    if not args.cache_only and symbols_filter is None and (args.min_volume > 0 or args.min_price > 0):
        print(f"[INFO] Filtering {len(universe)} non-F&O NSE stocks via batched quotes (vol >= {args.min_volume}, price >= {args.min_price})...")
        universe = prefilter_liquid_quotes(kite, universe, args.min_volume, args.min_price)
        print(f"[INFO] {len(universe)} liquid non-F&O stocks matched quote filter.")

    if args.limit and args.limit > 0 and len(universe) > args.limit:
        limited_keys = list(universe.keys())[: args.limit]
        universe = {k: universe[k] for k in limited_keys}

    tokens = list(universe.values())
    since_date = (datetime.strptime(target_date, "%Y-%m-%d") - timedelta(days=3)).strftime("%Y-%m-%d")
    bars_by_tok = load_cached_5m_for_tokens(db_path, tokens, since_date)

    # Fetch missing 5m bars cleanly at rate-limited pacing when not --cache-only
    if not args.cache_only and kite is not None:
        from_dt = datetime.strptime(target_date, "%Y-%m-%d") - timedelta(days=1)
        to_dt = datetime.strptime(target_date, "%Y-%m-%d") + timedelta(days=1)
        need: list[tuple[str, int]] = []
        for sym, tok in universe.items():
            cur_bars = [
                b for b in (bars_by_tok.get(tok) or [])
                if datetime.fromtimestamp(b["ts"], tz=IST).strftime("%Y-%m-%d") == target_date
            ]
            # Consider complete if bars exist through >= 15:20 (or forced refresh)
            if args.refresh or not cur_bars or datetime.fromtimestamp(cur_bars[-1]["ts"], tz=IST).strftime("%H:%M") < "15:20":
                need.append((sym, tok))

        if need:
            print(f"[INFO] Fetching 5m bars from Kite for {len(need)} stocks ({len(universe) - len(need)} already cached)...")
        for idx, (sym, tok) in enumerate(need, start=1):
            for attempt in range(2):
                try:
                    time.sleep(args.delay)
                    raw_candles = kite.historical_data(tok, from_dt, to_dt, "5minute")
                    if raw_candles:
                        store_5m_ohlcv(db_path, tok, raw_candles)
                        parsed = []
                        for c in raw_candles:
                            ep = _parse_iso_to_epoch(c.get("date"))
                            if ep is not None:
                                parsed.append({
                                    "ts": ep,
                                    "o": float(c["open"]),
                                    "h": float(c["high"]),
                                    "l": float(c["low"]),
                                    "c": float(c["close"]),
                                    "vol": float(c.get("volume") or 0.0),
                                    "buy_vol": 0.0,
                                    "sell_vol": 0.0,
                                    "has_delta": False,
                                    "source": "kite_5m",
                                })
                        bars_by_tok[tok] = parsed
                    break
                except Exception as exc:
                    if "429" in str(exc) or "rate" in str(exc).lower():
                        time.sleep(1.0 * (attempt + 1))
                        continue
                    print(f"[WARN] {sym} ({tok}) historical fetch failed: {exc}", file=sys.stderr)
                    break
            if idx % 25 == 0 or idx == len(need):
                print(f"[INFO] Progress: {idx}/{len(need)} fetched")

    results: list[dict[str, Any]] = []
    scanned = 0
    for sym, tok in universe.items():
        bars = bars_by_tok.get(tok) or []
        if not bars:
            continue
        had_bars, item = evaluate_symbol_compression(
            symbol=sym,
            tok=tok,
            bars=bars,
            target_date=target_date,
            as_of_time=args.as_of,
            min_pct=args.min_pct,
            max_pct=args.max_pct,
            break_pct=args.break_pct,
            min_streak=args.min_streak,
            metric=args.metric,
            max_range_pct=args.max_range_pct,
            state_filter=args.state,
        )
        if had_bars:
            scanned += 1
        if item is not None:
            results.append(item)

    results.sort(key=lambda m: (
        0 if m["is_compressing"] else 1,
        -m["active_counter"],
        -m["max_cycle_streak"],
        -m["total_cycles"],
        m["body_pct"],
    ))

    out_path = Path(args.out) if args.out else (BACKEND_DIR / "exports" / f"nonfno_5m_compression_{target_date}.csv")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    fieldnames = [
        "symbol", "token", "session_date", "bar_time",
        "open", "high", "low", "close",
        "last_bar_pct", "range_pct", "day_chg_pct",
        "state", "active_counter", "total_cycles", "max_cycle_streak",
        "volume", "vol_ratio", "cycles_summary",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            writer.writerow({
                "symbol": r["symbol"],
                "token": r["token"],
                "session_date": r["bar_date"],
                "bar_time": r["bar_time"],
                "open": r["open"],
                "high": r["high"],
                "low": r["low"],
                "close": r["close"],
                "last_bar_pct": r["body_pct"],
                "range_pct": r["range_pct"],
                "day_chg_pct": r["day_chg_pct"] if r["day_chg_pct"] is not None else "",
                "state": "COMPRESSING" if r["is_compressing"] else "BROKEN",
                "active_counter": r["active_counter"],
                "total_cycles": r["total_cycles"],
                "max_cycle_streak": r["max_cycle_streak"],
                "volume": r["volume"],
                "vol_ratio": r["vol_ratio"] if r["vol_ratio"] is not None else "",
                "cycles_summary": format_cycles_summary(r["cycles"]),
            })

    active_n = sum(1 for r in results if r["is_compressing"])
    print(f"[DONE] Scanned {scanned}/{len(universe)} non-F&O stocks for {target_date} | Matched {len(results)} ({active_n} active) -> {out_path}")
    return out_path


def main() -> None:
    p = argparse.ArgumentParser(description="Standalone Non-F&O 5m Compression Zone Scanner -> CSV")
    p.add_argument("--date", default=None, help="Trading session YYYY-MM-DD (default: today IST)")
    p.add_argument("--as-of", default=None, help="Replay cutoff time HH:MM (e.g. 11:30)")
    p.add_argument("--symbols", default=None, help="Comma-separated NSE symbols (overrides quote filter)")
    p.add_argument("--min-volume", type=int, default=100000, help="Min day volume via kite.quote pre-filter (default: 100000)")
    p.add_argument("--min-price", type=float, default=20.0, help="Min stock price INR via quote pre-filter (default: 20)")
    p.add_argument("--limit", type=int, default=0, help="Optional cap on stocks scanned (0 = no cap)")
    p.add_argument("--min-pct", type=float, default=0.0, help="Compression min %% move (default: 0.0)")
    p.add_argument("--max-pct", type=float, default=0.1, help="Compression max %% move (default: 0.1)")
    p.add_argument("--break-pct", type=float, default=0.45, help="Exit compression candle > %% (default: 0.45)")
    p.add_argument("--min-streak", type=int, default=2, help="Mandatory min consecutive bars to enter (default: 2)")
    p.add_argument("--max-range-pct", type=float, default=None, help="Optional max candle High-Low range %%")
    p.add_argument("--metric", choices=["kite", "body"], default="kite", help="|C-prevC|%% (kite) or |C-O|%% (body)")
    p.add_argument("--state", choices=["all", "active"], default="all", help="Export all zones or active compressing only")
    p.add_argument("--delay", type=float, default=0.36, help="Seconds between Kite historical calls (default: 0.36)")
    p.add_argument("--cache-only", action="store_true", help="Scan strictly from local SQLite ohlcv (0 Kite calls)")
    p.add_argument("--refresh", action="store_true", help="Re-fetch from Kite even if cached in SQLite")
    p.add_argument("--out", default=None, help="Output CSV path")
    run_scan(p.parse_args())


if __name__ == "__main__":
    main()
