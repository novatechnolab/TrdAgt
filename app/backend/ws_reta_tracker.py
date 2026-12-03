"""
ws_reta_tracker.py — WebSocket-backed Retail Action (RetA) & H-Action Tracker
============================================================================
Streams ATM ±4 option contracts for F&O stocks across up to 2 dedicated
KiteTicker MODE_FULL connections (leaving GlobalTickerManager's 1 connection
untouched, staying within Kite's 3-WebSocket / 3,000-token-per-socket limits).

Seeds prev_oi / prev_close once per day (persisted in SQLite) and computes
both `ret_action` and `h_action` in-memory using the exact NiftyOI rules.
"""

from __future__ import annotations

import datetime
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("WSRetATracker")

_MAX_TOKENS_PER_WS = 2950
_ATM_STRIKE_RADIUS = 4  # 9 strikes (ATM ±4) = "Close" zone in NiftyOI

_lock = threading.Lock()
_started = False
_eod_started = False
_seed_date = None
_tickers = []
_ticks = {}          # token (int) -> {"ltp": float, "oi": int, "ohlc_close": float}
_baselines = {}      # token (int) -> {"prev_oi": int, "prev_close": float}
_symbol_chains = {}  # symbol -> {"expiry": date, "strikes": [{"strike": float, "ce_token": int, "pe_token": int}]}
_last_results = {}   # symbol -> {"ret_action": str, "h_action": str}


def _db_path() -> str:
    return os.path.join(os.path.dirname(__file__), "tradesignal_cache.db")


def _init_baseline_table() -> None:
    try:
        with sqlite3.connect(_db_path(), timeout=10.0) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS ws_reta_baseline (
                    trade_date TEXT NOT NULL,
                    token INTEGER NOT NULL,
                    prev_oi INTEGER DEFAULT 0,
                    prev_close REAL DEFAULT 0.0,
                    PRIMARY KEY (trade_date, token)
                )
            """)
            conn.execute("DELETE FROM ws_reta_baseline WHERE trade_date < date('now', '-7 days')")
            conn.commit()
    except Exception as exc:
        log.warning(f"[WSRetA] DB init failed: {exc}")


def _load_baselines_from_db(date_str: str) -> dict[int, dict]:
    loaded: dict[int, dict] = {}
    try:
        _init_baseline_table()
        with sqlite3.connect(_db_path(), timeout=10.0) as conn:
            rows = conn.execute(
                "SELECT token, prev_oi, prev_close FROM ws_reta_baseline WHERE trade_date = ?",
                (date_str,),
            ).fetchall()
        for tok, p_oi, p_cls in rows:
            loaded[int(tok)] = {"prev_oi": int(p_oi or 0), "prev_close": float(p_cls or 0.0)}
    except Exception as exc:
        log.warning(f"[WSRetA] Baseline DB load failed: {exc}")
    return loaded


def _save_baselines_to_db(date_str: str, items: dict[int, dict]) -> None:
    if not items:
        return
    try:
        _init_baseline_table()
        rows = [(date_str, int(tok), int(v["prev_oi"]), float(v["prev_close"])) for tok, v in items.items()]
        with sqlite3.connect(_db_path(), timeout=10.0) as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO ws_reta_baseline (trade_date, token, prev_oi, prev_close) VALUES (?, ?, ?, ?)",
                rows,
            )
            conn.commit()
    except Exception as exc:
        log.warning(f"[WSRetA] Baseline DB save failed: {exc}")


def _on_ws_ticks(ws, ticks) -> None:
    if not ticks:
        return
    with _lock:
        for t in ticks:
            tok = t.get("instrument_token")
            if tok is None:
                continue
            ohlc = t.get("ohlc") or {}
            _ticks[int(tok)] = {
                "ltp": float(t.get("last_price") or 0.0),
                "oi": int(t.get("oi") or 0),
                "ohlc_close": float(ohlc.get("close") or 0.0),
            }


def _resolve_atm_chains(symbols: list[str], spot_prices: dict[str, float]) -> tuple[dict, list[int]]:
    """Build ATM ±4 CE/PE strike map for each symbol using cached NFO instruments."""
    from db_instruments import get_cached_instruments

    nfo = get_cached_instruments("NFO") or []
    if not nfo:
        return {}, []

    today = datetime.date.today()
    sym_set = {s.upper() for s in symbols}
    by_sym: dict[str, list[dict]] = {}
    for inst in nfo:
        if inst.get("instrument_type") not in ("CE", "PE"):
            continue
        name = (inst.get("name") or "").upper()
        if name not in sym_set:
            continue
        exp = inst.get("expiry")
        if isinstance(exp, datetime.datetime):
            exp = exp.date()
        elif isinstance(exp, str):
            try:
                exp = datetime.date.fromisoformat(exp[:10])
            except ValueError:
                continue
        if not exp or exp < today:
            continue
        by_sym.setdefault(name, []).append({**inst, "_exp": exp})

    chains: dict[str, dict] = {}
    all_tokens: list[int] = []
    seen_tokens: set[int] = set()

    for sym, insts in by_sym.items():
        spot = float(spot_prices.get(sym) or 0.0)
        if spot <= 0:
            continue
        nearest_exp = min(i["_exp"] for i in insts)
        exp_insts = [i for i in insts if i["_exp"] == nearest_exp]

        strike_map: dict[float, dict] = {}
        for i in exp_insts:
            st = float(i.get("strike") or 0.0)
            if st <= 0:
                continue
            row = strike_map.setdefault(st, {"strike": st, "ce_token": None, "pe_token": None})
            if i["instrument_type"] == "CE":
                row["ce_token"] = int(i["instrument_token"])
            else:
                row["pe_token"] = int(i["instrument_token"])

        sorted_rows = sorted(strike_map.values(), key=lambda r: abs(r["strike"] - spot))
        window_rows = sorted_rows[: (_ATM_STRIKE_RADIUS * 2 + 1)]
        if not window_rows:
            continue

        chains[sym] = {"expiry": nearest_exp, "strikes": window_rows}
        for r in window_rows:
            for tok in (r["ce_token"], r["pe_token"]):
                if tok and tok not in seen_tokens:
                    seen_tokens.add(tok)
                    all_tokens.append(tok)

    return chains, all_tokens


def _seed_and_subscribe_worker(kite, symbols: list[str], spot_prices: dict[str, float]) -> None:
    global _seed_date, _tickers
    try:
        from session_utils import now_ist
        today_str = now_ist().strftime("%Y-%m-%d")
        chains, all_tokens = _resolve_atm_chains(symbols, spot_prices)
        if not all_tokens:
            return

        with _lock:
            _symbol_chains.clear()
            _symbol_chains.update(chains)

        cached = _load_baselines_from_db(today_str)
        missing = [t for t in all_tokens if t not in cached]

        with _lock:
            _baselines.update(cached)
            _seed_date = today_str

        # Seed missing prev_oi baselines progressively in background (chunks of 50)
        if missing and kite:
            threading.Thread(
                target=_eod_baseline_bg_worker,
                args=(kite, all_tokens, dict(spot_prices), today_str, cached),
                daemon=True,
                name="WSRetABaselineSeed",
            ).start()

        # Open up to 2 dedicated MODE_FULL WebSocket connections immediately (within Kite's 3-conn limit)
        # so live RetA / H-Action ticks start populating without waiting 15+ mins for baseline seeding.
        from kiteconnect import KiteTicker
        api_key = getattr(kite, "api_key", None)
        access_token = getattr(kite, "access_token", None)
        if api_key and access_token:
            chunks = [
                all_tokens[i : i + _MAX_TOKENS_PER_WS]
                for i in range(0, min(len(all_tokens), _MAX_TOKENS_PER_WS * 2), _MAX_TOKENS_PER_WS)
            ]
            new_tickers = []
            for idx, chunk in enumerate(chunks):
                try:
                    kws = KiteTicker(api_key, access_token)
                    kws.on_ticks = _on_ws_ticks

                    def _make_on_connect(toks, name):
                        def _on_connect(ws, response):
                            try:
                                ws.subscribe(toks)
                                ws.set_mode(ws.MODE_FULL, toks)
                                log.info(f"[WSRetA] {name} subscribed {len(toks)} tokens in MODE_FULL.")
                            except Exception as sub_exc:
                                log.warning(f"[WSRetA] {name} subscribe failed: {sub_exc}")
                        return _on_connect

                    kws.on_connect = _make_on_connect(chunk, f"WSRetA_{idx + 1}")
                    kws.on_error = lambda ws, code, reason, n=f"WSRetA_{idx + 1}": log.warning(f"[WSRetA] {n} error {code}: {reason}")
                    kws.connect(threaded=True)
                    new_tickers.append(kws)
                except Exception as ws_exc:
                    log.warning(f"[WSRetA] WSRetA_{idx + 1} start failed: {ws_exc}")
            with _lock:
                _tickers = new_tickers
            log.info(f"[WSRetA] Started {len(new_tickers)} WebSocket(s) for {sum(len(c) for c in chunks)} option tokens.")
    except Exception as exc:
        log.warning(f"[WSRetA] Worker init failed: {exc}")


def _reset_if_new_day(today_str: str) -> None:
    """Clear prior-day in-memory state on date rollover so stale EOD data never leaks into live."""
    global _started, _eod_started, _seed_date
    with _lock:
        if _seed_date and _seed_date != today_str:
            _started = False
            _eod_started = False
            _seed_date = None
            _ticks.clear()
            _baselines.clear()
            _symbol_chains.clear()
            _last_results.clear()


def ensure_ws_reta_started(kite, symbols: list[str], spot_prices: dict[str, float]) -> None:
    """Start the background WebSocket RetA/H-Action tracker once per trading day."""
    global _started
    if not symbols or not spot_prices or not kite:
        return
    try:
        from session_utils import now_ist
        _reset_if_new_day(now_ist().strftime("%Y-%m-%d"))
    except Exception:
        pass
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(
        target=_seed_and_subscribe_worker,
        args=(kite, list(symbols), dict(spot_prices)),
        daemon=True,
        name="WSRetATrackerInit",
    ).start()


def _eod_baseline_bg_worker(kite, all_tokens: list[int], spot_prices: dict[str, float], today_str: str, cached: dict[int, dict]) -> None:
    """Background worker to seed missing prev_oi baselines progressively without blocking EOD response."""
    try:
        missing = [t for t in all_tokens if t not in cached]
        if missing and kite:
            from_dt = datetime.datetime.now() - datetime.timedelta(days=5)
            to_dt = datetime.datetime.now() - datetime.timedelta(days=1)
            chunk_baselines: dict[int, dict] = {}
            for idx, tok in enumerate(missing):
                try:
                    hist = kite.historical_data(tok, from_dt, to_dt, "day", oi=True)
                    if hist:
                        last_bar = hist[-1]
                        chunk_baselines[tok] = {
                            "prev_oi": int(last_bar.get("oi") or 0),
                            "prev_close": float(last_bar.get("close") or 0.0),
                        }
                except Exception:
                    pass
                if len(chunk_baselines) >= 50:
                    _save_baselines_to_db(today_str, chunk_baselines)
                    with _lock:
                        _baselines.update(chunk_baselines)
                    chunk_baselines.clear()
                    get_reta_map(spot_prices)
                if idx % 2 == 1:
                    time.sleep(0.35)
            if chunk_baselines:
                _save_baselines_to_db(today_str, chunk_baselines)
                with _lock:
                    _baselines.update(chunk_baselines)
            get_reta_map(spot_prices)
            log.info(f"[WSRetA] EOD baseline seed finished ({len(_last_results)} symbols).")
    except Exception as exc:
        log.warning(f"[WSRetA] EOD baseline worker failed: {exc}")


def ensure_eod_reta_populated(kite, symbols: list[str], spot_prices: dict[str, float]) -> None:
    """Synchronously populate EOD RetA/H-Action on first EOD request (~3s), then seed prev_oi in background."""
    global _eod_started, _seed_date
    if not symbols or not spot_prices or not kite:
        return
    with _lock:
        if _eod_started or _last_results:
            return
        _eod_started = True

    try:
        from session_utils import now_ist
        today_str = now_ist().strftime("%Y-%m-%d")
        chains, all_tokens = _resolve_atm_chains(symbols, spot_prices)
        if not all_tokens:
            return

        with _lock:
            _symbol_chains.clear()
            _symbol_chains.update(chains)

        eod_ticks: dict[int, dict] = {}
        for i in range(0, len(all_tokens), 500):
            batch = all_tokens[i : i + 500]
            try:
                q_res = kite.quote([str(t) for t in batch])
                for q in q_res.values():
                    tok = q.get("instrument_token")
                    if tok is None:
                        continue
                    ohlc = q.get("ohlc") or {}
                    eod_ticks[int(tok)] = {
                        "ltp": float(q.get("last_price") or 0.0),
                        "oi": int(q.get("oi") or 0.0),
                        "ohlc_close": float(ohlc.get("close") or 0.0),
                    }
            except Exception:
                pass
            time.sleep(0.20)

        cached = _load_baselines_from_db(today_str)
        with _lock:
            _ticks.update(eod_ticks)
            _baselines.update(cached)
            _seed_date = today_str

        get_reta_map(spot_prices)
        log.info(f"[WSRetA] EOD immediate sync populated {len(_last_results)} symbols.")

        threading.Thread(
            target=_eod_baseline_bg_worker,
            args=(kite, all_tokens, dict(spot_prices), today_str, cached),
            daemon=True,
            name="WSRetAEODBaselineWorker",
        ).start()
    except Exception as exc:
        log.warning(f"[WSRetA] EOD sync population failed: {exc}")


def _classify_option_action(
    opt_type: str,
    oi_trend: str,
    px_trend: str,
    iv_trend: str,
    is_above: bool,
    is_below: bool,
    is_close: bool,
) -> tuple[str, str, int]:
    """Evaluate Retail Action & H-Action using the exact NiftyOI rules."""
    action = ""
    h_action = ""
    if is_close:
        if opt_type == "CE":
            if oi_trend == "Increasing" and px_trend == "Falling" and iv_trend == "Falling":
                action = "WAIT (Building wall)" if is_above else "PE BUY"
                h_action = "NO ENTRY — At Wall/Floor Zone"
            elif oi_trend == "Increasing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "CE BUY"
                h_action = "★★★★★ STRONG CE BUY"
            elif oi_trend == "Reducing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "CE BUY" if is_above else "IGNORE"
                h_action = "★★★★ SHORT COVERING CE" if is_above else "IGNORE"
            elif oi_trend == "Flat" and px_trend == "Rising" and iv_trend == "Rising":
                action = "WAIT"
                h_action = "WAIT — Consolidation"
        elif opt_type == "PE":
            if oi_trend == "Increasing" and px_trend == "Falling" and iv_trend == "Falling":
                action = "WAIT (Building floor)" if is_below else "CE BUY"
                h_action = "NO ENTRY — At Wall/Floor Zone"
            elif oi_trend == "Increasing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "PE BUY"
                h_action = "★★★★★ STRONG PE BUY"
            elif oi_trend == "Reducing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "PE BUY" if is_below else "IGNORE"
                h_action = "★★★★ SHORT COVERING PE" if is_below else "IGNORE"
            elif oi_trend == "Flat" and px_trend == "Rising" and iv_trend == "Rising":
                action = "WAIT"
                h_action = "WAIT — Consolidation"

    score = 0
    if "★★★★★" in h_action:
        score = 5
    elif "★★★★" in h_action:
        score = 4
    elif "WAIT" in h_action or "NO ENTRY" in h_action:
        score = 2
    elif "IGNORE" in h_action:
        score = 1
    return action, h_action, score


def get_reta_map(
    spot_prices: dict[str, float],
    prev_close_map: dict[str, float] | None = None,
    gap_map: dict[str, float] | None = None,
) -> dict[str, dict[str, str]]:
    """Compute {symbol: {'ret_action': str, 'h_action': str}} in-memory from live WS ticks."""
    try:
        from oi_spurt_routes import INDEX_SYMBOLS, RISK_FREE_RATE, implied_vol, trading_time_to_expiry
        from session_utils import now_ist
        _reset_if_new_day(now_ist().strftime("%Y-%m-%d"))
    except Exception:
        return dict(_last_results)

    prev_close_map = prev_close_map or {}
    gap_map = gap_map or {}
    out: dict[str, dict[str, str]] = {}

    with _lock:
        chains_snap = dict(_symbol_chains)
        ticks_snap = dict(_ticks)
        base_snap = dict(_baselines)

    for sym, info in chains_snap.items():
        spot = float(spot_prices.get(sym) or 0.0)
        if spot <= 0:
            continue
        prev_spot = float(prev_close_map.get(sym) or spot)
        open_gap_pct = float(gap_map.get(sym) or 0.0)
        is_idx = sym in INDEX_SYMBOLS
        gap_detected = abs(open_gap_pct) >= (0.5 if is_idx else 0.75)
        min_sig_oi = 25_000 if is_idx else 2_000
        T = trading_time_to_expiry(info["expiry"])

        final_retail = ""
        final_h = ""
        best_score = 0

        sorted_rows = sorted(info["strikes"], key=lambda r: abs(r["strike"] - spot))
        for i, row in enumerate(sorted_rows):
            is_close = i <= 8
            is_above = row["strike"] >= spot
            is_below = row["strike"] < spot
            for opt_type, key in (("CE", "ce_token"), ("PE", "pe_token")):
                tok = row.get(key)
                if not tok:
                    continue
                tk = ticks_snap.get(tok)
                if not tk or tk["ltp"] <= 0 or tk["oi"] < min_sig_oi:
                    continue
                bs = base_snap.get(tok, {})
                prev_oi = int(bs.get("prev_oi") or 0)
                prev_ltp = float(tk["ohlc_close"] or bs.get("prev_close") or tk["ltp"])
                oi_chg = tk["oi"] - prev_oi

                if prev_oi == 0:
                    oi_trend = "Increasing" if oi_chg > 0 else "Flat"
                else:
                    oi_trend = (
                        "Increasing" if oi_chg > prev_oi * 0.02
                        else "Reducing" if oi_chg < -prev_oi * 0.02
                        else "Flat"
                    )

                if gap_detected or prev_ltp <= 0:
                    px_trend = "Flat"
                    iv_trend = "Flat"
                else:
                    px_trend = "Rising" if tk["ltp"] > prev_ltp * 1.01 else "Falling" if tk["ltp"] < prev_ltp * 0.99 else "Flat"
                    iv_curr = implied_vol(tk["ltp"], spot, row["strike"], T, RISK_FREE_RATE, opt_type)
                    iv_prev = implied_vol(prev_ltp, prev_spot, row["strike"], T, RISK_FREE_RATE, opt_type)
                    iv_trend = "Flat" if iv_prev == 0 else ("Rising" if iv_curr > iv_prev * 1.01 else "Falling" if iv_curr < iv_prev * 0.99 else "Flat")

                act, h_act, score = _classify_option_action(opt_type, oi_trend, px_trend, iv_trend, is_above, is_below, is_close)
                if act and "IGNORE" not in act and not final_retail:
                    final_retail = act
                if h_act and score > best_score:
                    best_score = score
                    final_h = h_act

        if final_retail or final_h:
            out[sym] = {
                "ret_action": final_retail or "WAIT",
                "h_action": final_h or "NO ENTRY",
            }

    if out:
        with _lock:
            _last_results.update(out)
    return out or dict(_last_results)
