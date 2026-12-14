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
_REST_POLL_INTERVAL_SEC = float(os.environ.get("RETA_REST_POLL_SEC", "40"))


def is_live_ws_enabled() -> bool:
    """Opt-in flag (PREMGAIN_LIVE_WS=1) for continuous KiteTicker WS; default Hybrid REST."""
    return os.environ.get("PREMGAIN_LIVE_WS", "0").strip().lower() in ("1", "true", "yes")


_lock = threading.Lock()
_started = False
_eod_started = False
_eod_baseline_ready = False
_seed_date = None
_tickers = []
_subscribed_tokens: set[int] = set()
_last_tick_ts = 0.0
_ticks = {}          # token (int) -> {"ltp": float, "oi": int, "ohlc_close": float, "vol": int}
_baselines = {}      # token (int) -> {"prev_oi": int, "prev_close": float}
_symbol_chains = {}  # symbol -> {"expiry": date, "strikes": [{"strike": float, "ce_token": int, "pe_token": int}]}
_last_results = {}   # symbol -> {"ret_action": str, "h_action": str}
_latest_spots: dict[str, float] = {}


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


def is_eod_baseline_ready() -> bool:
    """Return True once all ATM option prev_oi baselines are seeded for EOD."""
    return _eod_baseline_ready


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

            # Also reuse options_eod_baseline (shared with NiftyOI / oi_spurt_routes)
            try:
                eod_rows = conn.execute(
                    "SELECT tradingsymbol, eod_oi FROM options_eod_baseline WHERE date = ?",
                    (date_str,),
                ).fetchall()
                if eod_rows:
                    eod_oi_map = {ts: int(oi or 0) for ts, oi in eod_rows}
                    from db_instruments import get_cached_instruments
                    for inst in (get_cached_instruments("NFO") or []):
                        ts = inst.get("tradingsymbol")
                        tok = inst.get("instrument_token")
                        if ts and tok and ts in eod_oi_map and int(tok) not in loaded:
                            loaded[int(tok)] = {"prev_oi": eod_oi_map[ts], "prev_close": 0.0}
            except Exception:
                pass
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
    global _last_tick_ts
    if not ticks:
        return
    now_ts = time.time()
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
                "vol": int(t.get("volume_traded") or t.get("volume") or 0),
                "ts": now_ts,
            }
        _last_tick_ts = now_ts


def get_ws_ltp_map(tokens: list[int] | None = None, max_age_sec: float | None = None) -> dict[int, float]:
    """Return {token: ltp} from cached/live option ticks, optionally bounded by max_age_sec."""
    now_ts = time.time()
    with _lock:
        items = _ticks.items() if tokens is None else ((int(tok), _ticks.get(int(tok))) for tok in tokens)
        out: dict[int, float] = {}
        for tok, t in items:
            if not t or t.get("ltp", 0) <= 0:
                continue
            if max_age_sec is not None and (now_ts - float(t.get("ts") or 0.0)) > max_age_sec:
                continue
            out[int(tok)] = t["ltp"]
        return out


def get_last_tick_ts() -> float:
    return _last_tick_ts


def subscribe_extra_tokens(extra_tokens: list[int]) -> None:
    """Subscribe any open_premiums tokens not yet covered by WSRetA sockets (up to 2x2950 capacity)."""
    if not extra_tokens or not is_live_ws_enabled():
        return
    with _lock:
        if not _tickers:
            return
        max_total = _MAX_TOKENS_PER_WS * len(_tickers)
        room = max_total - len(_subscribed_tokens)
        if room <= 0:
            return
        to_add = [int(tok) for tok in extra_tokens if int(tok) not in _subscribed_tokens][:room]
        tickers_snap = list(_tickers)
    if not to_add or not tickers_snap:
        return
    # Split across available sockets (prefer the last socket which has remaining capacity)
    target_ws = tickers_snap[-1]
    try:
        if target_ws.is_connected():
            target_ws.subscribe(to_add)
            target_ws.set_mode(target_ws.MODE_FULL, to_add)
            with _lock:
                _subscribed_tokens.update(to_add)
            log.info(f"[WSRetA] Subscribed {len(to_add)} extra board option tokens in MODE_FULL.")
    except Exception as exc:
        log.warning(f"[WSRetA] Extra token subscribe failed: {exc}")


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

        all_strikes = sorted(strike_map.keys())
        strike_step = (all_strikes[1] - all_strikes[0]) if len(all_strikes) >= 2 else (spot * 0.01)

        sorted_rows = sorted(strike_map.values(), key=lambda r: abs(r["strike"] - spot))
        window_rows = sorted_rows[: (_ATM_STRIKE_RADIUS * 2 + 1)]
        if not window_rows:
            continue

        chains[sym] = {"expiry": nearest_exp, "strikes": window_rows, "strike_step": strike_step}
        for r in window_rows:
            for tok in (r["ce_token"], r["pe_token"]):
                if tok and tok not in seen_tokens:
                    seen_tokens.add(tok)
                    all_tokens.append(tok)

    return chains, all_tokens


def _poll_reta_quotes_once(kite, all_tokens: list[int], spot_prices: dict[str, float]) -> int:
    """Fetch option quotes via batched REST kite.quote() and update _ticks & RetA/H-Act."""
    global _last_tick_ts
    if not kite or not all_tokens:
        return 0
    now_ts = time.time()
    rest_ticks: dict[int, dict] = {}
    for i in range(0, len(all_tokens), 500):
        batch = all_tokens[i : i + 500]
        try:
            q_res = kite.quote([str(t) for t in batch])
            for q in q_res.values():
                tok = q.get("instrument_token")
                if tok is None:
                    continue
                ohlc = q.get("ohlc") or {}
                rest_ticks[int(tok)] = {
                    "ltp": float(q.get("last_price") or 0.0),
                    "oi": int(q.get("oi") or 0),
                    "ohlc_close": float(ohlc.get("close") or 0.0),
                    "vol": int(q.get("volume") or 0),
                    "ts": now_ts,
                }
        except Exception:
            pass
        if i + 500 < len(all_tokens):
            time.sleep(0.25)

    if rest_ticks:
        with _lock:
            _ticks.update(rest_ticks)
            spots_arg = dict(_latest_spots or spot_prices)
            _last_tick_ts = time.time()
        get_reta_map(spots_arg)
    return len(rest_ticks)


def _rest_poll_loop(kite, initial_tokens: list[int], initial_spots: dict[str, float]) -> None:
    """Periodic REST poller (~40s) for RetA/H-Act when PREMGAIN_LIVE_WS is disabled."""
    all_tokens = list(initial_tokens)
    while True:
        time.sleep(max(15.0, _REST_POLL_INTERVAL_SEC))
        try:
            from session_utils import is_market_hours, now_ist
            today_str = now_ist().strftime("%Y-%m-%d")
            _reset_if_new_day(today_str)
            with _lock:
                if not _started:
                    return
                spots_snap = dict(_latest_spots or initial_spots)
            if not is_market_hours():
                continue
            _poll_reta_quotes_once(kite, all_tokens, spots_snap)
        except Exception as exc:
            log.debug(f"[WSRetA-REST] poll error: {exc}")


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
            _latest_spots.update(spot_prices)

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

        if not is_live_ws_enabled():
            updated = _poll_reta_quotes_once(kite, all_tokens, spot_prices)
            log.info(f"[WSRetA] Hybrid REST mode active (no continuous WS); initial sweep updated {updated} tokens, interval={_REST_POLL_INTERVAL_SEC:.0f}s.")
            threading.Thread(
                target=_rest_poll_loop,
                args=(kite, all_tokens, dict(spot_prices)),
                daemon=True,
                name="WSRetARestPoller",
            ).start()
            return

        # Optional Opt-in: Open up to 2 dedicated MODE_FULL WebSocket connections (PREMGAIN_LIVE_WS=1)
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
                _subscribed_tokens.update(int(t) for c in chunks for t in c)
            log.info(f"[WSRetA] Started {len(new_tickers)} WebSocket(s) for {sum(len(c) for c in chunks)} option tokens.")
    except Exception as exc:
        log.warning(f"[WSRetA] Worker init failed: {exc}")


def _reset_if_new_day(today_str: str) -> None:
    """Clear prior-day in-memory state on date rollover so stale EOD data never leaks into live."""
    global _started, _eod_started, _eod_baseline_ready, _seed_date, _last_tick_ts
    with _lock:
        if _seed_date and _seed_date != today_str:
            _started = False
            _eod_started = False
            _eod_baseline_ready = False
            _seed_date = None
            _last_tick_ts = 0.0
            _subscribed_tokens.clear()
            _ticks.clear()
            _baselines.clear()
            _symbol_chains.clear()
            _last_results.clear()
            _sym_history.clear()
            _latest_spots.clear()


def ensure_ws_reta_started(kite, symbols: list[str], spot_prices: dict[str, float]) -> None:
    """Start the background RetA/H-Action tracker (Hybrid REST by default; WS if PREMGAIN_LIVE_WS=1)."""
    global _started
    if not symbols or not spot_prices or not kite:
        return
    try:
        from session_utils import now_ist
        _reset_if_new_day(now_ist().strftime("%Y-%m-%d"))
    except Exception:
        pass
    with _lock:
        _latest_spots.update(spot_prices)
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
    global _eod_baseline_ready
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
            _eod_baseline_ready = True
            get_reta_map(spot_prices)
            log.info(f"[WSRetA] EOD baseline seed finished ({len(_last_results)} symbols).")
        else:
            _eod_baseline_ready = True
    except Exception as exc:
        log.warning(f"[WSRetA] EOD baseline worker failed: {exc}")
        _eod_baseline_ready = True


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
    loc_str: str,
    spot: float = 0.0,
    strike: float = 0.0,
    futures_oi_change: float = 0.0,
    is_flat_futures: bool = False,
    oi_velocity: str = "Flat",
    basis_trend: str = "Flat",
    is_atm_consolidation: bool = False,
    is_atm_ce_writers_dominating: bool = False,
    is_atm_pe_writers_dominating: bool = False,
) -> tuple[str, str, int]:
    """Evaluate Retail Action & H-Action using exact NiftyOI (oi_spurt_routes) rules."""
    action = ""
    h_action = ""

    if is_flat_futures:
        action = "IGNORE"
        h_action = "❌ IGNORE — No institutional flow"
    elif loc_str == "At Wall Zone":
        action = "IGNORE"
        h_action = "❌ NO ENTRY — At Wall/Floor Zone"
    else:
        # High Conviction Institutional H-Action Logic (exact match to oi_spurt_routes.py)
        # 1. ★★★★★ CE BUY (Breakout)
        if opt_type == "CE" and oi_trend == "Reducing" and px_trend == "Rising" and futures_oi_change > 0 and spot >= strike:
            h_action = "★★★★★ CE BUY"
        # 2. ★★★★★ PE BUY (Breakdown)
        elif opt_type == "PE" and oi_trend == "Reducing" and px_trend == "Rising" and futures_oi_change > 0 and spot <= strike:
            h_action = "★★★★★ PE BUY"
        # 3. ★★★★★ CE BUY Preemptive
        elif opt_type == "CE" and oi_trend == "Reducing" and px_trend in ("Rising", "Flat") and loc_str == "Testing" and is_above and futures_oi_change > 0:
            h_action = "★★★★★ CE BUY Preemptive"
        # 4. ★★★★★ PE BUY Preemptive
        elif opt_type == "PE" and oi_trend == "Reducing" and px_trend in ("Rising", "Flat") and loc_str == "Testing" and is_below and futures_oi_change > 0:
            h_action = "★★★★★ PE BUY Preemptive"
        # 5. ★★★★ CE BUY
        elif opt_type == "CE" and oi_trend == "Increasing" and px_trend == "Rising" and futures_oi_change > 0 and loc_str == "Testing" and is_above:
            h_action = "★★★★ CE BUY"
        # 6. ★★★★ PE BUY
        elif opt_type == "PE" and oi_trend == "Increasing" and px_trend == "Rising" and futures_oi_change > 0 and loc_str == "Testing" and is_below:
            h_action = "★★★★ PE BUY"
        # 7. ⭐⭐⭐ PREPARE for CE BUY
        elif opt_type == "CE" and oi_trend == "Increasing" and px_trend == "Falling" and oi_velocity == "Decelerating" and loc_str == "Testing" and is_above:
            h_action = "⭐⭐⭐ PREPARE for CE BUY"
        # 8. ⭐⭐⭐ PREPARE for PE BUY
        elif opt_type == "PE" and oi_trend == "Increasing" and px_trend == "Falling" and oi_velocity == "Decelerating" and loc_str == "Testing" and is_below:
            h_action = "⭐⭐⭐ PREPARE for PE BUY"
        # 9. ⭐⭐⭐ WAIT — Floor/Wall forming
        elif opt_type in ("CE", "PE") and oi_trend == "Increasing" and oi_velocity == "Accelerating" and px_trend == "Falling" and loc_str == "Approaching":
            h_action = "⭐⭐⭐ WAIT — Floor/Wall forming"

        # Step 2 / Step 3 / Step 4 Checklist Gates
        if "BUY" in h_action:
            if is_atm_consolidation:
                h_action = "⚠️ CONSOLIDATION — Strike OI Bias Neutral"
            elif opt_type == "CE" and is_atm_ce_writers_dominating:
                h_action = "⚠️ WAIT — Call Writers Dominating ATM"
            elif opt_type == "PE" and is_atm_pe_writers_dominating:
                h_action = "⚠️ WAIT — Put Writers Dominating ATM"
            else:
                size_tag = " (Full Size)"
                if basis_trend == "Flat":
                    size_tag = " (Half Size — Flat Basis)"
                elif basis_trend == "Contracting":
                    size_tag = " (Quarter Size — Contracting Basis)"
                h_action += size_tag

        # Retail Action Matrix
        if opt_type == "CE":
            if oi_trend == "Increasing" and px_trend == "Falling" and iv_trend == "Falling":
                action = "WAIT (Building wall)" if is_above else "PE BUY"
            elif oi_trend == "Increasing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "CE BUY"
            elif oi_trend == "Reducing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "CE BUY" if is_above else "IGNORE"
            elif oi_trend == "Flat" and px_trend == "Rising" and iv_trend == "Rising":
                action = "WAIT"
        elif opt_type == "PE":
            if oi_trend == "Increasing" and px_trend == "Falling" and iv_trend == "Falling":
                action = "WAIT (Building floor)" if is_below else "CE BUY"
            elif oi_trend == "Increasing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "PE BUY"
            elif oi_trend == "Reducing" and px_trend == "Rising" and iv_trend == "Rising":
                action = "PE BUY" if is_below else "IGNORE"
            elif oi_trend == "Flat" and px_trend == "Rising" and iv_trend == "Rising":
                action = "WAIT"

    score = 0
    if "★★★★★" in h_action:
        score = 5
    elif "★★★★" in h_action:
        score = 4
    elif "⭐⭐⭐" in h_action:
        score = 3
    elif "WAIT — " in h_action or "CONSOLIDATION" in h_action or "NO ENTRY" in h_action:
        score = 2
    elif "IGNORE" in h_action:
        score = 1
    return action, h_action, score


_sym_history: dict[str, list[dict]] = {}


def get_reta_map(
    spot_prices: dict[str, float],
    prev_close_map: dict[str, float] | None = None,
    gap_map: dict[str, float] | None = None,
    fut_map: dict[str, dict] | None = None,
) -> dict[str, dict[str, str]]:
    """Compute {symbol: {'ret_action': str, 'h_action': str}} matching NiftyOI rules 1-to-1."""
    try:
        from oi_spurt_routes import INDEX_SYMBOLS, RISK_FREE_RATE, implied_vol, trading_time_to_expiry
        from session_utils import now_ist
        _reset_if_new_day(now_ist().strftime("%Y-%m-%d"))
    except Exception:
        return dict(_last_results)

    prev_close_map = prev_close_map or {}
    gap_map = gap_map or {}
    if fut_map is None:
        fut_map = {}
        try:
            import server as _srv
            with _srv._fut_buildup_lock:
                c = _srv._fut_buildup_cache.get("data") or {}
            if not c.get("stocks") and hasattr(_srv, "_get_fut_buildup_db_snapshot"):
                c = _srv._get_fut_buildup_db_snapshot() or {}
            for fs in c.get("stocks", []):
                if fs.get("symbol"):
                    fut_map[fs["symbol"]] = fs
        except Exception:
            pass

    out: dict[str, dict[str, str]] = {}

    with _lock:
        _latest_spots.update({k: float(v) for k, v in spot_prices.items() if v})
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
        strike_step = float(info.get("strike_step") or (spot * 0.01))

        # Futures OI & LTP context (from futures buildup scanner/snapshot)
        finfo = fut_map.get(sym) or {}
        fut_oi_chg_pct = float(finfo.get("oi_chg_pct") or finfo.get("futures_oi_chg_pct") or 0.0)
        fut_bu = str(finfo.get("buildup") or finfo.get("futures_buildup") or "")
        futures_ltp = float(finfo.get("fut_ltp") or spot)
        futures_oi_change = fut_oi_chg_pct if fut_oi_chg_pct != 0 else (1.0 if fut_bu in ("Long Buildup", "Short Buildup") else 0.0)
        is_flat_futures = (fut_bu == "Flat" and fut_oi_chg_pct == 0)

        sorted_rows = sorted(info["strikes"], key=lambda r: abs(r["strike"] - spot))
        if not sorted_rows:
            continue

        # Update short per-symbol tick history only when ATM OI/price actually moves
        atm_row = sorted_rows[0]
        atm_ce_tk = ticks_snap.get(atm_row.get("ce_token")) or {}
        atm_pe_tk = ticks_snap.get(atm_row.get("pe_token")) or {}
        strike_oi_snap = {}
        for r in sorted_rows:
            ce_tk = ticks_snap.get(r.get("ce_token")) or {}
            pe_tk = ticks_snap.get(r.get("pe_token")) or {}
            strike_oi_snap[r["strike"]] = {
                "ce_oi": int(ce_tk.get("oi") or 0),
                "pe_oi": int(pe_tk.get("oi") or 0),
            }

        snap_tick = {
            "futures_ltp": futures_ltp,
            "spot_ltp": spot,
            "atm_ce_oi": int(atm_ce_tk.get("oi") or 0),
            "atm_pe_oi": int(atm_pe_tk.get("oi") or 0),
            "atm_ce_ltp": float(atm_ce_tk.get("ltp") or 0.0),
            "atm_pe_ltp": float(atm_pe_tk.get("ltp") or 0.0),
            "strikes": strike_oi_snap,
        }
        hist = _sym_history.setdefault(sym, [])
        if not hist or (
            hist[-1]["atm_ce_oi"] != snap_tick["atm_ce_oi"]
            or hist[-1]["atm_pe_oi"] != snap_tick["atm_pe_oi"]
        ):
            hist.append(snap_tick)
            if len(hist) > 4:
                del hist[:-4]

        basis_trend = "Flat"
        is_atm_consolidation = False
        is_atm_ce_writers_dominating = False
        is_atm_pe_writers_dominating = False
        if len(hist) >= 2:
            basis = futures_ltp - spot
            prev_basis = hist[-2]["futures_ltp"] - hist[-2]["spot_ltp"]
            if basis > prev_basis:
                basis_trend = "Expanding"
            elif basis < prev_basis:
                basis_trend = "Contracting"

            prev_t, curr_t = hist[-2], hist[-1]
            atm_ce_oi_c = curr_t["atm_ce_oi"] - prev_t["atm_ce_oi"]
            atm_pe_oi_c = curr_t["atm_pe_oi"] - prev_t["atm_pe_oi"]
            atm_ce_ltp_c = curr_t["atm_ce_ltp"] - prev_t["atm_ce_ltp"]
            atm_pe_ltp_c = curr_t["atm_pe_ltp"] - prev_t["atm_pe_ltp"]
            noise_limit = 25000 if is_idx else 2000
            if abs(atm_ce_oi_c - atm_pe_oi_c) < (noise_limit * 0.5):
                is_atm_consolidation = True
            if atm_ce_oi_c > 0 and atm_ce_ltp_c < 0:
                is_atm_ce_writers_dominating = True
            if atm_pe_oi_c > 0 and atm_pe_ltp_c < 0:
                is_atm_pe_writers_dominating = True

        final_retail = ""
        final_h = ""
        best_score = 0

        for row in sorted_rows:
            strike = row["strike"]
            dist = abs(strike - spot)
            if dist <= 0.5 * strike_step:
                loc_str = "At Wall Zone"
            elif dist <= 2.5 * strike_step:
                loc_str = "Testing"
            else:
                loc_str = "Approaching"

            is_above = strike >= spot
            is_below = strike < spot
            for opt_type, key in (("CE", "ce_token"), ("PE", "pe_token")):
                tok = row.get(key)
                if not tok:
                    continue
                tk = ticks_snap.get(tok)
                if not tk or tk["ltp"] <= 0 or tk["oi"] < min_sig_oi:
                    continue
                if tok not in base_snap:
                    continue
                bs = base_snap[tok]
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
                    iv_curr = implied_vol(tk["ltp"], spot, strike, T, RISK_FREE_RATE, opt_type)
                    iv_prev = implied_vol(prev_ltp, prev_spot, strike, T, RISK_FREE_RATE, opt_type)
                    iv_trend = "Flat" if iv_prev == 0 else ("Rising" if iv_curr > iv_prev * 1.01 else "Falling" if iv_curr < iv_prev * 0.99 else "Flat")

                oi_velocity = "Flat"
                if len(hist) >= 3:
                    okey = f"{opt_type.lower()}_oi"
                    h_st = [h["strikes"].get(strike, {}).get(okey, tk["oi"]) for h in hist[-3:]]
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

                act, h_act, score = _classify_option_action(
                    opt_type=opt_type,
                    oi_trend=oi_trend,
                    px_trend=px_trend,
                    iv_trend=iv_trend,
                    is_above=is_above,
                    is_below=is_below,
                    loc_str=loc_str,
                    spot=spot,
                    strike=strike,
                    futures_oi_change=futures_oi_change,
                    is_flat_futures=is_flat_futures,
                    oi_velocity=oi_velocity,
                    basis_trend=basis_trend,
                    is_atm_consolidation=is_atm_consolidation,
                    is_atm_ce_writers_dominating=is_atm_ce_writers_dominating,
                    is_atm_pe_writers_dominating=is_atm_pe_writers_dominating,
                )
                if act and "IGNORE" not in act and not final_retail:
                    final_retail = act
                if h_act and score > best_score:
                    best_score = score
                    final_h = h_act

        if final_retail or final_h:
            out[sym] = {
                "ret_action": final_retail or "WAIT",
                "h_action": final_h or "❌ NO ENTRY — At Wall/Floor Zone",
            }

    if out:
        with _lock:
            _last_results.clear()
            _last_results.update(out)
    return out or dict(_last_results)
