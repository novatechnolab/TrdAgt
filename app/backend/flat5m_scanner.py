"""
Zero-Kite 5-Minute Flat / Tight-Coil Scanner across F&O stocks.

Scans locally stored 5-minute bars (resampled live WebSocket 1m bars from
orderflow.db + SQLite 5minute ohlcv cache in tradesignal_cache.db) without
making any Kite REST calls or extra WebSocket subscriptions.
"""

from __future__ import annotations

import os
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from indicators import compute_ema
from orderflow_aggregator import IST, bucket_timestamp
from session_utils import is_market_hours, now_ist


def _parse_iso_to_epoch(date_str: str) -> int | None:
    s = str(date_str or "").strip()
    if not s:
        return None
    try:
        dt_val = datetime.fromisoformat(s)
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=IST)
        return int(dt_val.timestamp())
    except Exception:
        return None


def _epoch_to_ist_dt(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=IST)


def _canonical_fno_token_map() -> dict[int, str]:
    """Return deduplicated {token: symbol} for F&O stocks/indices from local DB."""
    from ema_crossover_scanner import _get_token_map

    raw_map = _get_token_map() or {}
    preferred_short = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
    tok_to_sym: dict[int, str] = {}
    for sym, tok in raw_map.items():
        t = int(tok)
        cur = tok_to_sym.get(t)
        if cur is None or (sym in preferred_short and cur not in preferred_short):
            tok_to_sym[t] = sym
    return tok_to_sym


def _load_orderflow_5m_by_token(since_ts: int, valid_tokens: set[int]) -> dict[int, list[dict[str, Any]]]:
    """Load recent 1m bars from orderflow.db (+ in-memory aggregator) and bucket to 5m."""
    backend_dir = os.path.dirname(os.path.abspath(__file__))
    of_db = os.environ.get("ORDERFLOW_DB_PATH") or os.path.join(backend_dir, "orderflow.db")

    raw_1m: dict[int, dict[int, dict[str, Any]]] = {}
    if os.path.isfile(of_db):
        try:
            conn = sqlite3.connect(f"file:{of_db}?mode=ro", uri=True, timeout=5.0)
            try:
                rows = conn.execute(
                    "SELECT token, ts, o, h, l, c, vol, buy_vol, sell_vol "
                    "FROM bars WHERE ts >= ? ORDER BY token ASC, ts ASC",
                    (int(since_ts),),
                ).fetchall()
            finally:
                conn.close()
            for tok, ts, o, h, l, c, vol, bvol, svol in rows:
                itok = int(tok)
                if itok not in valid_tokens:
                    continue
                tmap = raw_1m.setdefault(itok, {})
                tmap[int(ts)] = {
                    "ts": int(ts),
                    "o": float(o),
                    "h": float(h),
                    "l": float(l),
                    "c": float(c),
                    "vol": float(vol or 0.0),
                    "buy_vol": float(bvol or 0.0),
                    "sell_vol": float(svol or 0.0),
                }
        except Exception:
            pass

    # Overlay un-flushed in-memory 1m bars from live OrderFlow writer if active
    try:
        import orderflow_routes as ofr

        writer = getattr(ofr, "_writer", None)
        agg = getattr(writer, "aggregator", None) if writer else None
        if agg is not None:
            with agg._lock:
                open_bars = dict(getattr(agg, "_open_bars", {}) or {})
            for tok, bar_state in open_bars.items():
                itok = int(tok)
                if itok not in valid_tokens or bar_state is None:
                    continue
                bts = int(getattr(bar_state, "ts", 0) or 0)
                if bts < since_ts:
                    continue
                tmap = raw_1m.setdefault(itok, {})
                tmap[bts] = {
                    "ts": bts,
                    "o": float(bar_state.o),
                    "h": float(bar_state.h),
                    "l": float(bar_state.l),
                    "c": float(bar_state.c),
                    "vol": float(getattr(bar_state, "vol", 0.0) or 0.0),
                    "buy_vol": float(getattr(bar_state, "buy_vol", 0.0) or 0.0),
                    "sell_vol": float(getattr(bar_state, "sell_vol", 0.0) or 0.0),
                }
    except Exception:
        pass

    out: dict[int, list[dict[str, Any]]] = {}
    for tok, ts_dict in raw_1m.items():
        buckets: dict[int, dict[str, Any]] = {}
        for ts in sorted(ts_dict.keys()):
            b = ts_dict[ts]
            b5 = bucket_timestamp(ts, "5m", "NSE")
            cur = buckets.get(b5)
            if cur is None:
                buckets[b5] = {
                    "ts": b5,
                    "o": b["o"],
                    "h": b["h"],
                    "l": b["l"],
                    "c": b["c"],
                    "vol": b["vol"],
                    "buy_vol": b["buy_vol"],
                    "sell_vol": b["sell_vol"],
                    "has_delta": True,
                    "source": "orderflow_ws",
                }
            else:
                cur["h"] = max(cur["h"], b["h"])
                cur["l"] = min(cur["l"], b["l"])
                cur["c"] = b["c"]
                cur["vol"] += b["vol"]
                cur["buy_vol"] += b["buy_vol"]
                cur["sell_vol"] += b["sell_vol"]
        if buckets:
            out[tok] = [buckets[k] for k in sorted(buckets.keys())]
    return out


def _load_cache_5m_by_token(since_date_str: str, valid_tokens: set[int]) -> dict[int, list[dict[str, Any]]]:
    """Load cached 5minute candles from tradesignal_cache.db without calling Kite."""
    backend_dir = os.path.dirname(os.path.abspath(__file__))
    cache_db = os.environ.get("DB_PATH") or os.path.join(backend_dir, "tradesignal_cache.db")
    if not os.path.isfile(cache_db):
        return {}

    out: dict[int, list[dict[str, Any]]] = {}
    try:
        conn = sqlite3.connect(f"file:{cache_db}?mode=ro", uri=True, timeout=5.0)
        try:
            rows = conn.execute(
                "SELECT instrument_token, date, open, high, low, close, volume "
                "FROM ohlcv WHERE interval = '5minute' AND date >= ? "
                "ORDER BY instrument_token ASC, date ASC",
                (since_date_str,),
            ).fetchall()
        finally:
            conn.close()
        for tok, dt_s, o, h, l, c, vol in rows:
            itok = int(tok)
            if itok not in valid_tokens:
                continue
            ep = _parse_iso_to_epoch(dt_s)
            if ep is None:
                continue
            out.setdefault(itok, []).append({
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
    except Exception:
        pass
    return out


def evaluate_symbol_compression(
    symbol: str,
    tok: int,
    bars: list[dict[str, Any]],
    target_date: str,
    as_of_time: str | None = None,
    min_pct: float = 0.0,
    max_pct: float = 0.1,
    break_pct: float = 0.45,
    min_streak: int = 2,
    metric: str = "kite",
    max_range_pct: float | None = None,
    state_filter: str = "all",
    expected_bar_ts: int | None = None,
    stale_after_sec: int = 600,
) -> tuple[bool, dict[str, Any] | None]:
    """
    Evaluate exact 5m Compression Zone state machine for one symbol.

    1. TRIGGER: minimum `min_streak` (2) consecutive candles in [min_pct, max_pct] abs.
    2. HOLD: remains in compression until candle > `break_pct` (0.45% abs).
    3. EXIT: candle > `break_pct` closes zone cleanly (`broken_expansion = True`).
    4. RE-TRIGGER: next >=2 consecutive flat candles start `C#2`, `C#3`, ...
    Returns `(had_session_bars, match_dict_or_none)`.
    """
    session_bars = []
    for idx, bar in enumerate(bars):
        bdt = _epoch_to_ist_dt(bar["ts"])
        if bdt.strftime("%Y-%m-%d") != target_date:
            continue
        hm = bdt.strftime("%H:%M")
        # Strictly exclude pre-open (<09:15) or post-close (>=15:30) noise ticks
        if hm < "09:15" or hm >= "15:30":
            continue
        if as_of_time and hm > as_of_time:
            continue
        session_bars.append((idx, bar))
    if not session_bars:
        return (False, None)

    last_cutoff_idx = session_bars[-1][0]
    closes_seq = [float(b["c"]) for b in bars[: last_cutoff_idx + 1]]
    ema9_arr = compute_ema(closes_seq, 9)
    ema21_arr = compute_ema(closes_seq, 21)

    def _ema_gap_at(bar_idx: int) -> tuple[float | None, float | None, float | None, float | None]:
        if bar_idx < 0 or bar_idx >= len(ema9_arr) or bar_idx >= len(ema21_arr):
            return (None, None, None, None)
        e9 = ema9_arr[bar_idx]
        e21 = ema21_arr[bar_idx]
        px = bars[bar_idx]["c"]
        if e9 is None or e21 is None or px <= 0:
            return (None, None, None, None)
        signed_gap = ((float(e9) - float(e21)) / float(px)) * 100.0
        return (round(abs(signed_gap), 3), round(signed_gap, 3), round(float(e9), 2), round(float(e21), 2))

    prev_close = None
    session_open = None
    for bar in bars:
        bdate = _epoch_to_ist_dt(bar["ts"]).strftime("%Y-%m-%d")
        if bdate < target_date:
            prev_close = bar["c"]
        elif bdate == target_date and session_open is None:
            session_open = bar["o"]
    day_ref = prev_close if (prev_close and prev_close > 0) else session_open

    def _classify(b: dict[str, Any], prev_b: dict[str, Any] | None) -> tuple[bool, bool, float, float, float]:
        bo, bc, bh, bl = b["o"], b["c"], b["h"], b["l"]
        if bo <= 0:
            return (False, False, 0.0, 0.0, 0.0)
        ref = prev_b["c"] if (metric == "kite" and prev_b and prev_b["c"] > 0) else bo
        s_pct = ((bc - ref) / ref) * 100.0
        b_pct = abs(s_pct)
        r_pct = max(0.0, ((bh - bl) / bo) * 100.0)
        is_flat = (min_pct <= b_pct <= max_pct) and (max_range_pct is None or r_pct <= max_range_pct)
        is_break = b_pct > break_pct
        return (is_flat, is_break, b_pct, s_pct, r_pct)

    zones: list[dict[str, Any]] = []
    pending_flat: list[tuple[int, dict[str, Any], float, float, float]] = []
    active_zone: dict[str, Any] | None = None

    for sb_pos, (idx, bar) in enumerate(session_bars):
        prev_bar = session_bars[sb_pos - 1][1] if sb_pos > 0 else None
        is_flat, is_break, b_pct, s_pct, r_pct = _classify(bar, prev_bar)
        btime = _epoch_to_ist_dt(bar["ts"]).strftime("%H:%M")

        if active_zone is None:
            if is_flat:
                pending_flat.append((idx, bar, b_pct, s_pct, r_pct))
                if len(pending_flat) >= min_streak:
                    _, first_bar, _, _, _ = pending_flat[0]
                    first_idx = pending_flat[0][0]
                    first_time = _epoch_to_ist_dt(first_bar["ts"]).strftime("%H:%M")
                    gap_pairs = [_ema_gap_at(p_idx)[:2] for p_idx, _, _, _, _ in pending_flat]
                    valid_abs = [g[0] for g in gap_pairs if g[0] is not None]
                    start_signed = gap_pairs[0][1] if gap_pairs else None
                    end_abs, end_signed = gap_pairs[-1] if gap_pairs else (None, None)
                    active_zone = {
                        "cycle_num": len(zones) + 1,
                        "count": len(pending_flat),
                        "zone_bars": len(pending_flat),
                        "start_time": first_time,
                        "end_time": btime,
                        "last_flat_idx": idx,
                        "last_flat_bar": bar,
                        "active": True,
                        "broken_expansion": False,
                        "expansion_pct": None,
                        "expansion_time": None,
                        "ema_gap_start_signed": start_signed,
                        "ema_gap_end": end_abs,
                        "ema_gap_end_signed": end_signed,
                        "ema_gap_min": min(valid_abs) if valid_abs else None,
                    }
                    zones.append(active_zone)
                    pending_flat = []
            else:
                pending_flat = []
        else:
            if is_break:
                active_zone["active"] = False
                active_zone["broken_expansion"] = True
                active_zone["expansion_pct"] = round(s_pct, 2)
                active_zone["expansion_time"] = btime
                active_zone = None
                pending_flat = []
            else:
                active_zone["zone_bars"] += 1
                active_zone["end_time"] = btime
                abs_g, s_g, _, _ = _ema_gap_at(idx)
                if abs_g is not None:
                    active_zone["ema_gap_end"] = abs_g
                    active_zone["ema_gap_end_signed"] = s_g
                    cur_min = active_zone.get("ema_gap_min")
                    active_zone["ema_gap_min"] = abs_g if cur_min is None else min(cur_min, abs_g)
                if is_flat:
                    active_zone["count"] += 1
                    active_zone["last_flat_idx"] = idx
                    active_zone["last_flat_bar"] = bar

    if not zones:
        return (True, None)

    is_compressing = active_zone is not None
    if state_filter == "active" and not is_compressing:
        return (True, None)

    latest_zone = zones[-1]
    _, last_session_bar = session_bars[-1]
    prev_last_bar = session_bars[-2][1] if len(session_bars) > 1 else None
    _, _, last_b_pct, last_s_pct, last_r_pct = _classify(last_session_bar, prev_last_bar)
    last_btime = _epoch_to_ist_dt(last_session_bar["ts"]).strftime("%H:%M")

    ref_idx = latest_zone["last_flat_idx"] if is_compressing else session_bars[-1][0]
    hist_vols = [bars[k]["vol"] for k in range(max(0, ref_idx - 12), ref_idx) if bars[k]["vol"] > 0]
    med_vol = statistics.median(hist_vols) if hist_vols else 0.0
    vol_ratio = round(last_session_bar["vol"] / med_vol, 2) if med_vol > 0 and last_session_bar["vol"] > 0 else None

    day_chg_pct = round(((last_session_bar["c"] - day_ref) / day_ref) * 100.0, 2) if (day_ref and day_ref > 0) else None
    delta_val = round(last_session_bar["buy_vol"] - last_session_bar["sell_vol"], 0) if last_session_bar["has_delta"] else None
    cur_ema_gap_abs, cur_ema_gap_signed, cur_ema9, cur_ema21 = _ema_gap_at(last_cutoff_idx)
    px_now = float(last_session_bar["c"] or 0.0)
    price_ema9_gap_pct = (
        round(((px_now - cur_ema9) / cur_ema9) * 100.0, 3)
        if (cur_ema9 is not None and cur_ema9 > 0 and px_now > 0)
        else None
    )
    price_ema21_gap_pct = (
        round(((px_now - cur_ema21) / cur_ema21) * 100.0, 3)
        if (cur_ema21 is not None and cur_ema21 > 0 and px_now > 0)
        else None
    )

    bar_age_min = 0
    bar_stale = False
    if expected_bar_ts is not None and last_session_bar["ts"] < expected_bar_ts:
        age_sec = int(expected_bar_ts - last_session_bar["ts"])
        bar_age_min = max(0, int(round(age_sec / 60.0)))
        bar_stale = age_sec > int(stale_after_sec)

    cycles_out = [
        {
            "cycle_num": z["cycle_num"],
            "count": z["count"],
            "zone_bars": z["zone_bars"],
            "start_time": z["start_time"],
            "end_time": z["end_time"],
            "active": z["active"],
            "broken_expansion": z["broken_expansion"],
            "expansion_pct": z["expansion_pct"],
            "expansion_time": z["expansion_time"],
            "ema_gap_pct": z.get("ema_gap_end"),
            "ema_gap_signed": z.get("ema_gap_end_signed"),
            "ema_gap_min": z.get("ema_gap_min"),
            "ema_gap_start_signed": z.get("ema_gap_start_signed"),
        }
        for z in zones
    ]

    return (True, {
        "symbol": symbol,
        "token": tok,
        "bar_ts": last_session_bar["ts"],
        "bar_date": target_date,
        "bar_time": last_btime,
        "open": round(last_session_bar["o"], 2),
        "high": round(last_session_bar["h"], 2),
        "low": round(last_session_bar["l"], 2),
        "close": round(last_session_bar["c"], 2),
        "body_pct": round(last_b_pct, 4),
        "signed_pct": round(last_s_pct, 4),
        "range_pct": round(last_r_pct, 4),
        "ema9": cur_ema9,
        "ema21": cur_ema21,
        "ema_gap_pct": cur_ema_gap_abs,
        "ema_gap_signed": cur_ema_gap_signed,
        "price_ema9_gap_pct": price_ema9_gap_pct,
        "price_ema21_gap_pct": price_ema21_gap_pct,
        "is_compressing": is_compressing,
        "active_counter": active_zone["count"] if active_zone else 0,
        "streak": latest_zone["count"],
        "cycle_num": latest_zone["cycle_num"],
        "total_cycles": len(cycles_out),
        "max_cycle_streak": max(c["count"] for c in cycles_out),
        "cycles": cycles_out,
        "volume": int(round(last_session_bar["vol"])),
        "vol_ratio": vol_ratio,
        "delta": int(delta_val) if delta_val is not None else None,
        "day_chg_pct": day_chg_pct,
        "bar_stale": bar_stale,
        "bar_age_min": bar_age_min,
        "source": last_session_bar["source"],
    })


def scan_5m_flat_stocks(
    min_pct: float = 0.0,
    max_pct: float = 0.1,
    break_pct: float = 0.45,
    min_streak: int = 2,
    bar_mode: str = "closed",
    state_filter: str = "all",
    metric: str = "kite",
    max_range_pct: float | None = None,
    target_date: str | None = None,
    as_of_time: str | None = None,
    lookback: int = 1,
) -> dict[str, Any]:
    """
    Scan F&O stocks for strict consecutive 5m Compression Zones & Expansion Breaks.

    Rules:
      1. Compression candle: min_pct <= |close-open|/open*100 <= max_pct (default 0–0.1%).
      2. Mandatory minimum consecutive bars in band (`min_streak`, default 2) defines a
         Compression Zone (`count >= 2`). Isolated single flat bars never qualify.
      3. Strictly consecutive band candles increment the active counter (+1 -> 2, 3, 4...).
      4. Any candle outside [min_pct, max_pct] ends the active consecutive run (so a 0.13%
         candle at the end is NOT eligible as actively compressing); any bar > break_pct
         (default > 0.45%) or post-zone move > break_pct marks an Expansion Break.
      5. When >=2 consecutive band candles happen again later in the session, a new
         compression counter (`C#2`, `C#3`, ...) begins cleanly. All cycles for the stock
         are returned in ONE single expandable row.
    """
    min_pct = max(0.0, float(min_pct))
    max_pct = max(min_pct, float(max_pct))
    break_pct = max(max_pct, float(break_pct))
    min_streak = max(2, min(20, int(min_streak)))
    bar_mode = "live" if str(bar_mode).lower() == "live" else "closed"
    state_filter = str(state_filter or "all").lower()
    metric = "body" if str(metric or "kite").lower() == "body" else "kite"
    req_date = str(target_date or "").strip() or None
    req_as_of = str(as_of_time or "").strip()[:5] or None

    tok_to_sym = _canonical_fno_token_map()
    valid_tokens = set(tok_to_sym.keys())
    now_dt = now_ist()
    since_dt = now_dt - timedelta(days=10)
    since_ts = int(since_dt.timestamp())
    since_date_str = since_dt.strftime("%Y-%m-%d")

    of_bars = _load_orderflow_5m_by_token(since_ts, valid_tokens)
    db_bars = _load_cache_5m_by_token(since_date_str, valid_tokens)

    in_mkt = is_market_hours()
    cur_bucket_ts = bucket_timestamp(int(now_dt.timestamp()), "5m", "NSE") if in_mkt else None
    today_ymd = now_dt.strftime("%Y-%m-%d")

    merged_by_token: dict[int, list[dict[str, Any]]] = {}
    date_token_counts: dict[str, int] = {}
    for tok in valid_tokens:
        a = of_bars.get(tok) or []
        b = db_bars.get(tok) or []
        # Filter out incomplete forming 5m bar during live market when bar_mode == "closed"
        if bar_mode == "closed" and cur_bucket_ts is not None and not req_as_of:
            a = [x for x in a if not (_epoch_to_ist_dt(x["ts"]).strftime("%Y-%m-%d") == today_ymd and x["ts"] >= cur_bucket_ts)]
            b = [x for x in b if not (_epoch_to_ist_dt(x["ts"]).strftime("%Y-%m-%d") == today_ymd and x["ts"] >= cur_bucket_ts)]

        all_dates = {
            _epoch_to_ist_dt(x["ts"]).strftime("%Y-%m-%d")
            for x in a
        } | {
            _epoch_to_ist_dt(x["ts"]).strftime("%Y-%m-%d")
            for x in b
        }
        for d in all_dates:
            date_token_counts[d] = date_token_counts.get(d, 0) + 1

        # Merge bars chronologically by ts (preferring orderflow_ws when timestamps collide)
        combined: dict[int, dict[str, Any]] = {}
        for x in b:
            combined[x["ts"]] = x
        for x in a:
            combined[x["ts"]] = x
        if combined:
            merged_by_token[tok] = [combined[k] for k in sorted(combined.keys())]

    try:
        from ema_crossover_scanner import _get_expected_trading_date
        expected_date = _get_expected_trading_date(now_dt).strftime("%Y-%m-%d")
    except Exception:
        expected_date = today_ymd

    # Strict current/expected session rule: NEVER fall back silently to an older
    # historical trading day (e.g. 2026-12-15 when expected_date is 2026-12-16).
    available_dates = [
        {"date": d, "tokens": date_token_counts[d]}
        for d in sorted(date_token_counts.keys(), reverse=True)
        if d == expected_date or d == req_date
    ]
    if not any(d["date"] == expected_date for d in available_dates):
        available_dates.insert(0, {"date": expected_date, "tokens": date_token_counts.get(expected_date, 0)})

    latest_date_global = req_date if (req_date and req_date == expected_date) else expected_date

    # Collect all distinct 5m bar timestamps available for target session (for Replay slider)
    session_times_set: set[str] = set()
    if latest_date_global:
        for bars in merged_by_token.values():
            for bar in bars:
                bdt = _epoch_to_ist_dt(bar["ts"])
                if bdt.strftime("%Y-%m-%d") == latest_date_global:
                    session_times_set.add(bdt.strftime("%H:%M"))
    bar_times = sorted(session_times_set)
    effective_as_of = req_as_of if (req_as_of and bar_times) else (bar_times[-1] if bar_times else None)

    # Expected latest 5m bar timestamp for per-stock staleness guard
    expected_bar_ts: int | None = None
    expected_bar_hhmm: str | None = None
    is_live_warmup = False
    stale_after_sec = 600
    if latest_date_global:
        if req_as_of:
            ref_dt = _parse_iso_to_epoch(f"{latest_date_global}T{req_as_of}:00+05:30")
            expected_bar_ts = ref_dt
            expected_bar_hhmm = req_as_of
        elif in_mkt and latest_date_global == today_ymd and cur_bucket_ts is not None:
            mkt_open_ts = _parse_iso_to_epoch(f"{today_ymd}T09:15:00+05:30") or cur_bucket_ts
            cand_ts = cur_bucket_ts if bar_mode == "live" else (cur_bucket_ts - 300)
            if cand_ts < mkt_open_ts or (bar_mode == "closed" and cur_bucket_ts - mkt_open_ts < 600):
                # First 10 minutes (09:15-09:24): fewer than 2 closed 5m bars exist yet
                is_live_warmup = True
            if cand_ts >= mkt_open_ts:
                expected_bar_ts = cand_ts
                expected_bar_hhmm = _epoch_to_ist_dt(cand_ts).strftime("%H:%M")
        elif not in_mkt:
            eod_ts = _parse_iso_to_epoch(f"{latest_date_global}T15:25:00+05:30")
            expected_bar_ts = eod_ts
            expected_bar_hhmm = "15:25"
            stale_after_sec = 300  # EOD missing final 15:20/15:25 bar

    matches: list[dict[str, Any]] = []
    latest_bar_time = ""
    scanned_count = 0
    stale_count = 0

    for tok, bars in merged_by_token.items():
        if not bars or not latest_date_global:
            continue
        had_bars, item = evaluate_symbol_compression(
            symbol=tok_to_sym[tok],
            tok=tok,
            bars=bars,
            target_date=latest_date_global,
            as_of_time=effective_as_of,
            min_pct=min_pct,
            max_pct=max_pct,
            break_pct=break_pct,
            min_streak=min_streak,
            metric=metric,
            max_range_pct=max_range_pct,
            state_filter=state_filter,
            expected_bar_ts=expected_bar_ts,
            stale_after_sec=stale_after_sec,
        )
        if had_bars:
            scanned_count += 1
        if item is not None:
            if item["bar_time"] > latest_bar_time:
                latest_bar_time = item["bar_time"]
            if item.get("bar_stale"):
                stale_count += 1
            matches.append(item)

    # Fresh stocks first, active compressing first, then higher active/max streak
    matches.sort(key=lambda m: (
        1 if m.get("bar_stale") else 0,
        0 if m["is_compressing"] else 1,
        -m["active_counter"],
        -m["max_cycle_streak"],
        -m["total_cycles"],
        m["body_pct"],
    ))

    active_count = sum(1 for m in matches if m["is_compressing"] and not m.get("bar_stale"))
    min_full_coverage = max(20, int(len(valid_tokens) * 0.85)) if valid_tokens else 20
    needs_backfill = (not is_live_warmup) and (scanned_count < min_full_coverage)
    needs_eod_feed = (not in_mkt) and needs_backfill

    ws_connected = False
    try:
        from orderflow_routes import _get_gtm_safe
        gtm = _get_gtm_safe()
        ws_connected = bool(gtm and getattr(gtm, "kws", None) and gtm.kws.is_connected())
    except Exception:
        ws_connected = False

    return {
        "stocks": matches,
        "matched_count": len(matches),
        "active_count": active_count,
        "stale_count": stale_count,
        "scanned_tokens": scanned_count,
        "total_fno": len(valid_tokens),
        "needs_eod_feed": needs_eod_feed,
        "needs_backfill": needs_backfill,
        "is_live_warmup": is_live_warmup,
        "expected_live_bar": expected_bar_hhmm,
        "ws_connected": ws_connected,
        "session_date": latest_date_global or expected_date,
        "expected_date": expected_date,
        "latest_bar_time": latest_bar_time or effective_as_of,
        "as_of_time": effective_as_of,
        "bar_times": bar_times,
        "available_dates": available_dates,
        "bar_mode": bar_mode,
        "state_filter": state_filter,
        "metric": metric,
        "min_pct": min_pct,
        "max_pct": max_pct,
        "break_pct": break_pct,
        "min_streak": min_streak,
        "kite_calls": 0,
        "market_open": in_mkt,
    }


_eod_feed_lock = threading.Lock()
_eod_feed_state: dict[str, Any] = {
    "running": False,
    "target_date": None,
    "total": 0,
    "done": 0,
    "fetched": 0,
    "skipped": 0,
    "errors": 0,
    "message": "Idle",
    "finished_at": None,
}


def get_eod_5m_feed_status() -> dict[str, Any]:
    with _eod_feed_lock:
        return dict(_eod_feed_state)


def start_eod_5m_feed(kite: Any, target_date: str | None = None) -> dict[str, Any]:
    """Backfill missing F&O 5minute candles into SQLite ohlcv for EOD snapshot & replay."""
    if not kite:
        return {"ok": False, "error": "Kite session not connected", **get_eod_5m_feed_status()}

    with _eod_feed_lock:
        if _eod_feed_state["running"]:
            return {"ok": True, "already_running": True, **dict(_eod_feed_state)}

    from ema_crossover_scanner import _get_expected_trading_date
    now_dt = now_ist()
    exp_dt = _get_expected_trading_date(now_dt)
    resolved_date = str(target_date or "").strip() or exp_dt.strftime("%Y-%m-%d")

    tok_to_sym = _canonical_fno_token_map()
    valid_tokens = set(tok_to_sym.keys())

    with _eod_feed_lock:
        _eod_feed_state.update({
            "running": True,
            "target_date": resolved_date,
            "total": len(valid_tokens),
            "done": 0,
            "fetched": 0,
            "skipped": 0,
            "errors": 0,
            "message": f"Checking local 5m cache for {resolved_date}...",
            "finished_at": None,
        })

    def _worker() -> None:
        from server import DB_PATH, cache_store_ohlcv

        try:
            since_ts = int((now_ist() - timedelta(days=5)).timestamp())
            of_bars = _load_orderflow_5m_by_token(since_ts, valid_tokens)
            db_bars = _load_cache_5m_by_token(resolved_date, valid_tokens)

            in_mkt_now = is_market_hours()
            cur_closed_hhmm = "15:20"
            if in_mkt_now and resolved_date == now_ist().strftime("%Y-%m-%d"):
                cb = bucket_timestamp(int(now_ist().timestamp()), "5m", "NSE") - 300
                cur_closed_hhmm = max("09:15", _epoch_to_ist_dt(cb).strftime("%H:%M"))

            need_tokens: list[int] = []
            skipped = 0
            for tok in sorted(valid_tokens):
                has_full = False
                for src in (of_bars.get(tok) or [], db_bars.get(tok) or []):
                    day_bars = [
                        b for b in src
                        if _epoch_to_ist_dt(b["ts"]).strftime("%Y-%m-%d") == resolved_date
                        and "09:15" <= _epoch_to_ist_dt(b["ts"]).strftime("%H:%M") < "15:30"
                    ]
                    if day_bars:
                        first_hm = _epoch_to_ist_dt(day_bars[0]["ts"]).strftime("%H:%M")
                        last_hm = _epoch_to_ist_dt(day_bars[-1]["ts"]).strftime("%H:%M")
                        # Require both morning start (<=09:20) and latest/EOD bar so mid-day restarts still backfill morning gaps
                        if first_hm <= "09:20" and last_hm >= cur_closed_hhmm:
                            has_full = True
                            break
                if has_full:
                    skipped += 1
                else:
                    need_tokens.append(tok)

            with _eod_feed_lock:
                _eod_feed_state["skipped"] = skipped
                _eod_feed_state["done"] = skipped
                _eod_feed_state["message"] = f"Fetching {len(need_tokens)}/{len(valid_tokens)} missing EOD 5m stocks for {resolved_date}..."

            from_dt = datetime.strptime(resolved_date, "%Y-%m-%d") - timedelta(days=1)
            to_dt = datetime.strptime(resolved_date, "%Y-%m-%d") + timedelta(days=1)

            conn = sqlite3.connect(DB_PATH, timeout=10.0)
            try:
                for tok in need_tokens:
                    fetched_ok = False
                    for attempt in range(2):
                        try:
                            time.sleep(0.36)
                            data = kite.historical_data(int(tok), from_dt, to_dt, "5minute")
                            if data:
                                cache_store_ohlcv(conn, int(tok), data, "5minute")
                            fetched_ok = True
                            break
                        except Exception as exc:
                            if "429" in str(exc) or "rate" in str(exc).lower():
                                time.sleep(1.0 * (attempt + 1))
                                continue
                            break
                    with _eod_feed_lock:
                        _eod_feed_state["done"] += 1
                        if fetched_ok:
                            _eod_feed_state["fetched"] += 1
                        else:
                            _eod_feed_state["errors"] += 1
                        _eod_feed_state["message"] = (
                            f"Feeding EOD {resolved_date}: {_eod_feed_state['done']}/{_eod_feed_state['total']} "
                            f"(+{_eod_feed_state['fetched']} fetched, {_eod_feed_state['skipped']} cached)"
                        )
            finally:
                conn.close()

            with _eod_feed_lock:
                _eod_feed_state["running"] = False
                _eod_feed_state["finished_at"] = now_ist().strftime("%H:%M:%S")
                _eod_feed_state["message"] = (
                    f"EOD {resolved_date} ready: {_eod_feed_state['fetched']} fetched, "
                    f"{_eod_feed_state['skipped']} cached, {_eod_feed_state['errors']} errors"
                )
        except Exception as exc:
            with _eod_feed_lock:
                _eod_feed_state["running"] = False
                _eod_feed_state["finished_at"] = now_ist().strftime("%H:%M:%S")
                _eod_feed_state["message"] = f"EOD feed failed: {exc}"

    t = threading.Thread(target=_worker, daemon=True, name="Flat5mEodFeed")
    t.start()
    return {"ok": True, **get_eod_5m_feed_status()}
