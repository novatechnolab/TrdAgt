"""
Isolated Flask Blueprint for Order Flow & Pre-Breakout Intelligence tab.
Reuses TradeSignal's existing Kite session + GlobalTickerManager without modifying them,
while storing all tick/bar/footprint/backfill data in isolated orderflow.db (WAL mode).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable

from flask import Blueprint, Response, jsonify, request, stream_with_context

from orderflow_aggregator import IST, OrderFlowWriter, bucket_timestamp, in_exchange_session, resample_bars
from orderflow_db import (
    add_watch,
    ensure_schema,
    export_csv,
    get_active_watch_tokens,
    get_conn,
    get_data_version,
    get_status_map,
    get_token_tail_sig,
    list_recorded_dates,
    load_1m_bars,
    load_backfill_bars,
    mark_unwatch,
    save_backfill_bars,
)
from orderflow_engines import analyze_candles, js_round
from orderflow_engines.config import (
    EXCHANGE_SESSIONS,
    FETCH_MIN_CANDLES,
    FORMING_STALE_SEC,
    MAX_TABS,
    MAX_WS_INSTRUMENTS,
    ORDERFLOW_DB_PATH,
    STREAM_BEAT_SEC,
    STREAM_POLL_SEC,
    TIMEFRAMES,
    TRADESIGNAL_DB_PATH,
    UNWATCH_GRACE_SEC,
)
from orderflow_instruments import get_catalog

try:
    from session_utils import is_market_hours, today_ist
except ImportError:
    def is_market_hours() -> bool:
        return False

    def today_ist() -> str:
        return datetime.now(IST).strftime("%Y-%m-%d")

log = logging.getLogger("OrderFlowRoutes")

orderflow_bp = Blueprint("orderflow", __name__, url_prefix="/api/orderflow")

_GTM_KEY = "orderflow_terminal"
_init_lock = threading.RLock()
_get_kite_fn: Callable[[], Any] | None = None
_writer: OrderFlowWriter | None = None
_watched_tokens: set[int] = set()
_mode_upgraded_tokens: set[int] = set()
_hist_lock = threading.Lock()
_last_hist_call = 0.0
_live_bf_attempt: dict[tuple[int, str], float] = {}
_analysis_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
_meta_ttl_cache: dict[tuple[Any, ...], tuple[float, Any]] = {}
_cache_lock = threading.Lock()


def init_orderflow_bp(get_kite_fn: Callable[[], Any] | None = None) -> None:
    """Called safely from server.py; lazy-initializes DB, writer, and GTM binding."""
    global _get_kite_fn, _writer
    with _init_lock:
        if get_kite_fn is not None:
            _get_kite_fn = get_kite_fn
        ensure_schema(ORDERFLOW_DB_PATH)
        if _writer is None:
            _writer = OrderFlowWriter(db_path=ORDERFLOW_DB_PATH, enforce_session=True)
            _writer.start()
        _sync_watch_subscriptions()


def _ensure_orderflow_ready() -> None:
    """Ensure writer + GTM watch subscriptions are active if orderflow routes are hit lazily."""
    global _writer
    with _init_lock:
        ensure_schema(ORDERFLOW_DB_PATH)
        if _writer is None or (_writer._thread and not _writer._thread.is_alive()):
            _writer = OrderFlowWriter(db_path=ORDERFLOW_DB_PATH, enforce_session=True)
            _writer.start()
        if not _watched_tokens:
            _sync_watch_subscriptions()
        else:
            gtm = _get_gtm_safe()
            if gtm and _GTM_KEY not in getattr(gtm, "callbacks", {}):
                _sync_watch_subscriptions()


def _get_kite_safe() -> Any:
    if _get_kite_fn is None:
        return None
    try:
        return _get_kite_fn()
    except Exception:
        return None


def _get_gtm_safe() -> Any:
    try:
        from global_ticker import get_global_ticker_manager
        return get_global_ticker_manager()
    except Exception:
        return None


def _on_ticks_from_gtm(ticks: list[dict[str, Any]]) -> None:
    """Non-blocking O(1) filter + enqueue so GlobalTickerManager executor is never delayed."""
    if not _writer or not ticks:
        return
    watched = _watched_tokens
    if not watched:
        return
    relevant = []
    need_full: list[int] = []
    for t in ticks:
        tok = int(t.get("instrument_token") or 0)
        if tok in watched:
            relevant.append(t)
            # Guard against tokens pre-subscribed in LTP mode by other scanners
            if (
                tok not in _mode_upgraded_tokens
                and "depth" not in t
                and "volume_traded" not in t
                and (t.get("mode") or "") == "ltp"
            ):
                need_full.append(tok)
    if relevant:
        _writer.enqueue_ticks(relevant)
    if need_full:
        gtm = _get_gtm_safe()
        if gtm and getattr(gtm, "kws", None) and gtm.kws.is_connected():
            try:
                gtm.kws.set_mode(gtm.kws.MODE_FULL, need_full)
                _mode_upgraded_tokens.update(need_full)
            except Exception:
                pass


def _default_fno_watch_tokens(cat: Any) -> list[int]:
    """Return core index, linked front-month index future, and NSE F&O spot equity tokens for MODE_FULL recording."""
    try:
        cat.ensure_loaded()
        with cat._lock:
            items = list(cat._items)
    except Exception:
        return []
    tokens: list[int] = []
    seen: set[int] = set()
    idx_names = {"NIFTY 50", "NIFTY BANK", "NIFTY FIN SERVICE", "NIFTY MID SELECT", "SENSEX"}
    record_all_fno = (
        os.environ.get("TRADESIGNAL_MOBILE_APK") != "1"
        or os.environ.get("ORDERFLOW_MOBILE_ALL_FNO") == "1"
    )
    for it in items:
        tok = int(it.get("token") or 0)
        if tok <= 0:
            continue
        ex = (it.get("exchange") or "").upper()
        subcat = it.get("category")
        sym = (it.get("symbol") or "").upper()
        if subcat == "IDX" and sym in idx_names:
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
            linked = cat.get_linked_future(tok)
            if linked and int(linked.get("token") or 0) not in seen:
                lt = int(linked["token"])
                seen.add(lt)
                tokens.append(lt)
        elif record_all_fno and ex == "NSE" and subcat == "EQ" and it.get("fno"):
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return tokens


def _sync_watch_subscriptions() -> None:
    """Sync active tokens (explicit tabs + NSE F&O universe) into GlobalTickerManager in MODE_FULL."""
    global _watched_tokens
    cat = get_catalog()
    explicit_tokens = get_active_watch_tokens(grace_sec=UNWATCH_GRACE_SEC, db_path=ORDERFLOW_DB_PATH)
    auto_fno_tokens = _default_fno_watch_tokens(cat)

    tokens: list[int] = []
    seen: set[int] = set()
    for tok in explicit_tokens + auto_fno_tokens:
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    if len(tokens) > MAX_WS_INSTRUMENTS:
        tokens = tokens[:MAX_WS_INSTRUMENTS]
    _watched_tokens = set(tokens)

    if _writer and tokens:
        for tok in tokens:
            meta = cat.get_by_token(tok)
            if meta:
                _writer.aggregator.configure_token(tok, exchange=meta["exchange"], tick_size=meta["tick"])

    gtm = _get_gtm_safe()
    has_creds = bool(gtm and getattr(gtm, "access_token", None))
    if gtm and tokens:
        try:
            connected = bool(getattr(gtm, "kws", None) and gtm.kws.is_connected())
            if _writer:
                _writer.set_connection_state(connected, len(tokens), login_needed=(not has_creds))
            gtm.register(_GTM_KEY, _on_ticks_from_gtm, tokens, mode="FULL")
        except Exception as e:
            log.warning("[OrderFlowRoutes] GTM register skipped: %s", e)
    elif gtm and not tokens:
        try:
            gtm.unregister(_GTM_KEY)
            if _writer:
                connected = bool(getattr(gtm, "kws", None) and gtm.kws.is_connected())
                _writer.set_connection_state(connected, 0, login_needed=(not has_creds))
        except Exception:
            pass


def _fetch_historical_throttled(token: int, from_dt: datetime, to_dt: datetime, interval: str) -> list[dict[str, Any]]:
    """Rate-limited wrapper around kite.historical_data (<= 2 req/s, inside 3 req/s cap)."""
    global _last_hist_call
    kite = _get_kite_safe()
    if kite is None:
        return []
    with _hist_lock:
        elapsed = time.monotonic() - _last_hist_call
        if elapsed < 0.52:
            time.sleep(0.52 - elapsed)
        try:
            data = kite.historical_data(int(token), from_dt, to_dt, interval)
            _last_hist_call = time.monotonic()
            return data or []
        except Exception as e:
            _last_hist_call = time.monotonic()
            log.warning("[OrderFlowRoutes] Kite historical_data failed (%s %s): %s", token, interval, e)
            return []


def _kite_row_to_ts(row: dict[str, Any]) -> int:
    dt_val = row.get("date")
    if isinstance(dt_val, datetime):
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=IST)
        return int(dt_val.timestamp())
    if isinstance(dt_val, date):
        return int(datetime(dt_val.year, dt_val.month, dt_val.day, 9, 15, tzinfo=IST).timestamp())
    s = str(dt_val or "")
    try:
        parsed = datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        return int(parsed.timestamp())
    except Exception:
        return 0


def _compute_ema(closes: list[float], period: int) -> list[float]:
    if not closes:
        return []
    k = 2.0 / (period + 1.0)
    out = [float(closes[0])]
    for i in range(1, len(closes)):
        out.append(float(closes[i]) * k + out[-1] * (1.0 - k))
    return out


def _get_token_stream_sig(conn: sqlite3.Connection, token: int, of_token: int) -> tuple[Any, ...]:
    """Fast O(log N) per-token change signature so unrelated F&O flushes never wake this token's stream."""
    mem_rev = _writer.get_flushed_rev(token, of_token) if _writer else 0
    t1 = get_token_tail_sig(conn, token)
    t2 = t1 if of_token == token else get_token_tail_sig(conn, of_token)
    return (mem_rev, t1, t2)


def _get_prev_day_levels(token: int, meta: dict[str, Any], candles_display: list[dict[str, Any]], session_date: str | None = None) -> dict[str, float]:
    """
    Resolve PDH, PDL, PDC, PIV, TC, BC strictly from prior recorded session or cached/fetched Kite daily bars.
    Returns zeroed dict if unavailable (never fabricated).
    """
    ref_day_str = session_date or today_ist()
    ttl_key = ("prev_day", int(token), ref_day_str)
    now_mono = time.monotonic()
    with _cache_lock:
        hit = _meta_ttl_cache.get(ttl_key)
        if hit and (now_mono - hit[0]) < 60.0:
            return dict(hit[1])

    ref_date = datetime.strptime(ref_day_str, "%Y-%m-%d").date()
    ref_open_ts = int(datetime(ref_date.year, ref_date.month, ref_date.day, 0, 0, tzinfo=IST).timestamp())

    # 1. Check recorded daily bars before ref_open_ts
    recorded = load_1m_bars(token, since_ts=ref_open_ts - 10 * 86400, until_ts=ref_open_ts - 1, db_path=ORDERFLOW_DB_PATH)
    pdh = pdl = pdc = 0.0
    if recorded:
        daily = resample_bars(recorded, "D", exchange=meta["exchange"], tick_size=meta["tick"])
        if daily:
            prev = daily[-1]
            pdh, pdl, pdc = float(prev["h"]), float(prev["l"]), float(prev["c"])

    # 2. Check cached daily backfill or 360 ohlcv or Kite historical daily
    if pdh <= 0:
        bf_d = load_backfill_bars(token, "day", until_ts=ref_open_ts - 1, db_path=ORDERFLOW_DB_PATH)
        if not bf_d:
            bf_d = _load_360_ohlcv_ro(token, "day", until_ts=ref_open_ts - 1)
        if not bf_d:
            raw_d = _fetch_historical_throttled(
                token,
                datetime.combine(ref_date - timedelta(days=10), datetime.min.time()),
                datetime.combine(ref_date - timedelta(days=1), datetime.max.time().replace(microsecond=0)),
                "day",
            )
            if raw_d:
                to_save = []
                for r in raw_d:
                    ts_r = _kite_row_to_ts(r)
                    if ts_r > 0:
                        to_save.append((ts_r, r["open"], r["high"], r["low"], r["close"], r.get("volume") or 0))
                save_backfill_bars(token, "day", to_save, db_path=ORDERFLOW_DB_PATH)
                bf_d = load_backfill_bars(token, "day", until_ts=ref_open_ts - 1, db_path=ORDERFLOW_DB_PATH)
        if bf_d:
            prev = bf_d[-1]
            pdh, pdl, pdc = float(prev["h"]), float(prev["l"]), float(prev["c"])

    if pdh <= 0:
        return {"pdh": 0.0, "pdl": 0.0, "pdc": 0.0, "piv": 0.0, "tc": 0.0, "bc": 0.0}

    piv = (pdh + pdl + pdc) / 3.0
    bc = (pdh + pdl) / 2.0
    tc = 2.0 * piv - bc
    res_levels = {
        "pdh": round(pdh, 2),
        "pdl": round(pdl, 2),
        "pdc": round(pdc, 2),
        "piv": round(piv, 2),
        "tc": round(tc, 2),
        "bc": round(bc, 2),
    }
    with _cache_lock:
        if len(_meta_ttl_cache) > 512:
            _meta_ttl_cache.clear()
        _meta_ttl_cache[ttl_key] = (now_mono, res_levels)
    return dict(res_levels)


def _kite_interval_for(tf: str) -> str:
    return {"1m": "minute", "5m": "5minute", "15m": "15minute", "D": "day"}.get(tf, "5minute")


def _load_360_ohlcv_ro(token: int, interval: str, since_ts: int | None = None, until_ts: int | None = None) -> list[dict[str, Any]]:
    """Read-only indexed lookup from existing tradesignal_cache.db ohlcv table (0 Kite API calls)."""
    if not os.path.exists(TRADESIGNAL_DB_PATH):
        return []
    try:
        uri = f"file:{TRADESIGNAL_DB_PATH}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        q = "SELECT date, open, high, low, close, volume FROM ohlcv WHERE instrument_token = ? AND interval = ?"
        params: list[Any] = [int(token), str(interval)]
        if since_ts is not None:
            since_iso = datetime.fromtimestamp(max(0, int(since_ts) - 86400), tz=IST).strftime("%Y-%m-%d")
            q += " AND date >= ?"
            params.append(since_iso)
        if until_ts is not None:
            until_iso = datetime.fromtimestamp(int(until_ts) + 86400, tz=IST).strftime("%Y-%m-%d") + "T23:59:59"
            q += " AND date <= ?"
            params.append(until_iso)
        if since_ts is None and until_ts is None:
            q += " ORDER BY date DESC LIMIT 120"
            rows = list(reversed(conn.execute(q, params).fetchall()))
        else:
            q += " ORDER BY date ASC"
            rows = conn.execute(q, params).fetchall()
        conn.close()
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for r in rows:
        ts = _kite_row_to_ts({"date": r["date"]})
        if ts <= 0:
            continue
        if since_ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts > until_ts:
            continue
        out.append(
            {
                "token": int(token),
                "ts": ts,
                "o": float(r["open"]),
                "h": float(r["high"]),
                "l": float(r["low"]),
                "c": float(r["close"]),
                "vol": float(r["volume"] or 0),
                "buy_vol": 0.0,
                "sell_vol": 0.0,
                "bid_sum": 0.0,
                "ask_sum": 0.0,
                "depth_n": 0,
                "oi": 0.0,
                "cells": [],
            }
        )
    return out


def _list_available_dates(token: int, linked_token: int | None = None) -> list[str]:
    """Return sorted descending IST dates available across orderflow.db + tradesignal_cache.db."""
    dates: set[str] = set(list_recorded_dates(linked_token or token, db_path=ORDERFLOW_DB_PATH))
    if linked_token:
        dates.update(list_recorded_dates(token, db_path=ORDERFLOW_DB_PATH))
    if os.path.exists(TRADESIGNAL_DB_PATH):
        try:
            uri = f"file:{TRADESIGNAL_DB_PATH}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            for row in conn.execute(
                "SELECT DISTINCT substr(date, 1, 10) FROM ohlcv WHERE instrument_token IN (?, ?) AND interval IN ('5minute','15minute')",
                (int(token), int(linked_token or token)),
            ).fetchall():
                if row[0] and len(row[0]) == 10:
                    dates.add(row[0])
            conn.close()
        except Exception:
            pass
    return sorted(dates, reverse=True)[:30]


def _load_candles_for_session(
    token: int,
    meta: dict[str, Any],
    tf: str,
    target_date_str: str | None = None,
    allow_historical_fetch: bool = True,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    """
    Load candles for live session or historical replay date.
    For INDICES, combines price candles from index (or linked future fallback) with
    order flow / volume / depth from the linked front-month future.
    Returns (candles, order_flow_available, source_info).
    """
    cat = get_catalog()
    linked_fut = cat.get_linked_future(token) if meta["category"] == "IDX" else None
    of_token = linked_fut["token"] if linked_fut else token
    opt_expiry = cat.get_latest_option_expiry(meta["underlying"]) if meta.get("fno") else None
    source_info = {
        "symbol": meta["symbol"],
        "note": (
            f"Spot chart · Volume & est. order flow from {linked_fut['symbol']}"
            if linked_fut
            else None
        ),
        "linked_token": linked_fut["token"] if linked_fut else None,
        "linked_symbol": linked_fut["symbol"] if linked_fut else None,
        "low_liquidity_warning": meta["itype"] in ("CE", "PE"),
    }

    if target_date_str:
        d_obj = datetime.strptime(target_date_str, "%Y-%m-%d").date()
        # Include 3 prior days for indicator/baseline warmup on the chosen session date
        since_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 0, 0, tzinfo=IST).timestamp()) - 4 * 86400
        until_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 23, 59, 59, tzinfo=IST).timestamp())
    elif tf == "D":
        d_obj = datetime.strptime(today_ist(), "%Y-%m-%d").date()
        until_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 23, 59, 59, tzinfo=IST).timestamp())
        since_ts = until_ts - 120 * 86400
    else:
        # Look back 7 calendar days so weekends/holidays/off-market immediately load full historical session candles
        d_obj = datetime.strptime(today_ist(), "%Y-%m-%d").date()
        until_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 23, 59, 59, tzinfo=IST).timestamp())
        since_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 0, 0, tzinfo=IST).timestamp()) - 7 * 86400

    # 1. Load tick-recorded 1m bars for price token and OF token (restrict cell hydration in live intraday mode)
    cells_floor = None if (target_date_str or tf == "D") else max(since_ts, until_ts - 2 * 86400)
    raw_px = load_1m_bars(token, since_ts=since_ts, until_ts=until_ts, db_path=ORDERFLOW_DB_PATH, cells_since_ts=cells_floor)
    if tf != "D" and raw_px:
        raw_px = [b for b in raw_px if in_exchange_session(int(b["ts"]), meta["exchange"])]
    candles_px = resample_bars(raw_px, tf, exchange=meta["exchange"], tick_size=meta["tick"]) if raw_px else []

    raw_of = raw_px if of_token == token else load_1m_bars(of_token, since_ts=since_ts, until_ts=until_ts, db_path=ORDERFLOW_DB_PATH, cells_since_ts=cells_floor)
    if tf != "D" and of_token != token and raw_of:
        of_exch = linked_fut["exchange"] if linked_fut else meta["exchange"]
        raw_of = [b for b in raw_of if in_exchange_session(int(b["ts"]), of_exch)]
    candles_of = resample_bars(raw_of, tf, exchange=linked_fut["exchange"] if linked_fut else meta["exchange"], tick_size=meta["tick"]) if raw_of else []

    if linked_fut and candles_px and candles_of:
        of_map = {int(c["ts"]): c for c in candles_of}
        cum_acc = 0.0
        for c in candles_px:
            match = of_map.get(int(c["ts"]))
            if match:
                c["v"] = match["v"]
                c["buy"] = match["buy"]
                c["sell"] = match["sell"]
                c["d"] = match["d"]
                cum_acc += match["d"]
                c["cum"] = cum_acc
                c["ask"] = match["ask"]
                c["bid"] = match["bid"]
                c["cells"] = match["cells"]
            else:
                cum_acc += c["d"]
                c["cum"] = cum_acc

    has_real_of = any(bool(c.get("cells")) and float(c.get("v", 0) or 0) > 0 for c in candles_px[-20:])

    # 2. If historical date or insufficient recorded bars (< FETCH_MIN_CANDLES), merge/load cached 360 OHLCV / Kite historical
    need_live_today_bf = (
        not target_date_str
        and tf != "D"
        and is_market_hours()
        and allow_historical_fetch
        and (not candles_px or (int(time.time()) - int(candles_px[-1]["ts"]) > 120))
    )
    if (target_date_str and not candles_px) or (not target_date_str and len(candles_px) < FETCH_MIN_CANDLES) or need_live_today_bf:
        bf_tf = _kite_interval_for(tf)
        bf_bars = load_backfill_bars(token, bf_tf, since_ts=since_ts, until_ts=until_ts, db_path=ORDERFLOW_DB_PATH)
        ro_bars = _load_360_ohlcv_ro(token, bf_tf, since_ts=since_ts, until_ts=until_ts)
        if not bf_bars and not ro_bars and not target_date_str:
            all_360 = _load_360_ohlcv_ro(token, bf_tf)
            if all_360:
                ro_bars = all_360[-120:]
        merged_bf = {int(b["ts"]): b for b in ro_bars}
        for b in bf_bars:
            merged_bf[int(b["ts"])] = b
        bf_bars = [merged_bf[k] for k in sorted(merged_bf.keys())]

        # During live market hours, prior-day cache alone isn't enough: fetch today's intraday candles if missing/lagging.
        today_d = datetime.strptime(today_ist(), "%Y-%m-%d").date()
        today_open_ts = int(datetime(today_d.year, today_d.month, today_d.day, 9, 0, tzinfo=IST).timestamp())
        tf_sec = 60 if tf == "1m" else (300 if tf == "5m" else (900 if tf == "15m" else 86400))
        bf_latest_ts = int(bf_bars[-1]["ts"]) if bf_bars else 0
        now_sec = int(time.time())
        stale_today_bf = (
            need_live_today_bf
            and (bf_latest_ts < today_open_ts or (now_sec - bf_latest_ts > max(tf_sec * 2, 180)))
            and (time.monotonic() - _live_bf_attempt.get((token, bf_tf), 0.0) >= 45.0)
        )

        if (not bf_bars and allow_historical_fetch) or stale_today_bf:
            if stale_today_bf:
                _live_bf_attempt[(token, bf_tf)] = time.monotonic()
            fetch_since = today_open_ts if (stale_today_bf and bf_bars) else since_ts
            from_dt = datetime.fromtimestamp(fetch_since, tz=IST).replace(tzinfo=None)
            to_dt = datetime.fromtimestamp(min(until_ts, now_sec), tz=IST).replace(tzinfo=None)
            if target_date_str:
                to_dt = datetime.fromtimestamp(until_ts, tz=IST).replace(tzinfo=None)
            if from_dt < to_dt:
                hist_raw = _fetch_historical_throttled(token, from_dt, to_dt, bf_tf)
                if hist_raw:
                    save_backfill_bars(
                        token,
                        bf_tf,
                        [
                            (
                                _kite_row_to_ts(r),
                                r["open"],
                                r["high"],
                                r["low"],
                                r["close"],
                                r.get("volume") or 0,
                            )
                            for r in hist_raw
                            if _kite_row_to_ts(r) > 0
                        ],
                        db_path=ORDERFLOW_DB_PATH,
                    )
                    for b in load_backfill_bars(token, bf_tf, since_ts=since_ts, until_ts=until_ts, db_path=ORDERFLOW_DB_PATH):
                        merged_bf[int(b["ts"])] = b
                    bf_bars = [merged_bf[k] for k in sorted(merged_bf.keys())]

        # If IDX historical candles have zero volume (or missing today's linked fut volume), fetch linked future volume
        need_today_fut = bool(
            linked_fut and bf_bars and need_live_today_bf
            and any(int(b["ts"]) >= today_open_ts and float(b.get("vol") or 0) <= 0 for b in bf_bars)
        )
        if linked_fut and bf_bars and (all(b["vol"] == 0 for b in bf_bars) or stale_today_bf or need_today_fut):
            fut_map = {int(b["ts"]): b for b in _load_360_ohlcv_ro(of_token, bf_tf, since_ts=since_ts, until_ts=until_ts)}
            for b in load_backfill_bars(of_token, bf_tf, since_ts=since_ts, until_ts=until_ts, db_path=ORDERFLOW_DB_PATH):
                fut_map[int(b["ts"])] = b
            bf_fut = [fut_map[k] for k in sorted(fut_map.keys())]
            fut_latest_ts = int(bf_fut[-1]["ts"]) if bf_fut else 0
            fut_stale = (
                (stale_today_bf or need_today_fut)
                and fut_latest_ts < today_open_ts
                and (time.monotonic() - _live_bf_attempt.get((of_token, bf_tf), 0.0) >= 45.0)
            )
            if (not bf_fut or fut_stale) and allow_historical_fetch:
                if fut_stale:
                    _live_bf_attempt[(of_token, bf_tf)] = time.monotonic()
                fetch_since_fut = today_open_ts if (bf_fut and (stale_today_bf or need_today_fut)) else since_ts
                from_dt = datetime.fromtimestamp(fetch_since_fut, tz=IST).replace(tzinfo=None)
                to_dt = datetime.fromtimestamp(until_ts if target_date_str else min(until_ts, now_sec), tz=IST).replace(tzinfo=None)
                hist_fut = _fetch_historical_throttled(of_token, from_dt, to_dt, bf_tf)
                if hist_fut:
                    save_backfill_bars(
                        of_token,
                        bf_tf,
                        [(_kite_row_to_ts(r), r["open"], r["high"], r["low"], r["close"], r.get("volume") or 0) for r in hist_fut if _kite_row_to_ts(r) > 0],
                        db_path=ORDERFLOW_DB_PATH,
                    )
                    for b in load_backfill_bars(of_token, bf_tf, since_ts=since_ts, until_ts=until_ts, db_path=ORDERFLOW_DB_PATH):
                        fut_map[int(b["ts"])] = b
                    bf_fut = [fut_map[k] for k in sorted(fut_map.keys())]
            fut_vol_map = {int(b["ts"]): float(b["vol"]) for b in (bf_fut or [])}
            for b in bf_bars:
                if b["ts"] in fut_vol_map and fut_vol_map[b["ts"]] > 0:
                    b["vol"] = fut_vol_map[b["ts"]]

        if bf_bars:
            if tf != "D":
                bf_bars = [b for b in bf_bars if in_exchange_session(int(b["ts"]), meta["exchange"])]
            bf_candles = resample_bars(bf_bars, tf, exchange=meta["exchange"], tick_size=meta["tick"]) if tf == "D" else [
                {
                    "i": idx,
                    "ts": int(b["ts"]),
                    "label": datetime.fromtimestamp(int(b["ts"]), tz=IST).strftime("%d %b" if tf == "D" else "%H:%M"),
                    "o": float(b["o"]),
                    "h": float(b["h"]),
                    "l": float(b["l"]),
                    "c": float(b["c"]),
                    "v": float(b["vol"]),
                    "buy": 0.0,
                    "sell": 0.0,
                    "d": 0.0,
                    "cum": 0.0,
                    "ask": 0.0,
                    "bid": 0.0,
                    "oi": 0.0,
                    "cells": [],
                }
                for idx, b in enumerate(bf_bars)
            ]
            # Merge recorded tick candles over backfilled history by ts
            rec_map = {int(c["ts"]): c for c in candles_px}
            merged: dict[int, dict[str, Any]] = {int(c["ts"]): c for c in bf_candles}
            merged.update(rec_map)
            candles_px = [merged[k] for k in sorted(merged.keys())]
            for idx, c in enumerate(candles_px):
                c["i"] = idx
            has_real_of = bool(candles_px and any(bool(c.get("cells")) and float(c.get("v", 0) or 0) > 0 for c in candles_px[-min(12, len(candles_px)) :]))

    return candles_px, has_real_of, source_info


def _build_full_payload(
    token: int,
    tf: str = "5m",
    display_n: int = 60,
    replay_date: str | None = None,
    replay_upto: int | None = None,
    upto_ts: int | None = None,
    allow_historical_fetch: bool = True,
    compact_update: bool = False,
) -> dict[str, Any]:
    cat = get_catalog()
    meta = cat.get_by_token(token)
    if not meta:
        return {"error": "Instrument not found", "token": token}

    if tf not in TIMEFRAMES:
        tf = "5m"

    candles_all, of_available, source_info = _load_candles_for_session(
        token, meta, tf, target_date_str=replay_date, allow_historical_fetch=allow_historical_fetch
    )
    if tf == "5m" and len(candles_all) < 12 and not upto_ts:
        c15, of15, src15 = _load_candles_for_session(
            token, meta, "15m", target_date_str=replay_date, allow_historical_fetch=False
        )
        if len(c15) >= 12:
            tf = "15m"
            candles_all, of_available, source_info = c15, of15, src15

    if upto_ts is not None and upto_ts > 0:
        candles_all = [c for c in candles_all if int(c["ts"]) <= int(upto_ts)]
    elif replay_date and replay_upto is not None and replay_upto > 0:
        candles_all = candles_all[:replay_upto]

    # Fetch at least FETCH_MIN_CANDLES for warmup; show last `display_n`
    if len(candles_all) > max(FETCH_MIN_CANDLES, display_n):
        kept = candles_all[-max(FETCH_MIN_CANDLES, display_n) :]
    else:
        kept = candles_all
    for idx, c in enumerate(kept):
        c["i"] = idx

    show_from = max(0, len(kept) - display_n) if display_n > 0 else 0

    # Forming detection: live session and tick within 90s inside last bucket
    status_map = get_status_map(ORDERFLOW_DB_PATH)
    last_tick_ts = int(status_map.get("last_tick_ts", {}).get("value", "0") or 0)
    now_ts = int(time.time())
    stale = False
    forming = False
    mkt_open = is_market_hours()
    if replay_date is None and mkt_open:
        if last_tick_ts <= 0 or (now_ts - last_tick_ts) > 15:
            stale = True
        if kept:
            width = 60 if tf == "1m" else (300 if tf == "5m" else (900 if tf == "15m" else 86400))
            last_bts = int(kept[-1]["ts"])
            if last_tick_ts > 0 and (now_ts - last_tick_ts) <= FORMING_STALE_SEC and last_bts <= now_ts < last_bts + width:
                forming = True

    strike_step = cat.get_strike_step(meta["underlying"], meta["symbol"])
    opt_expiry = cat.get_latest_option_expiry(meta["underlying"]) if meta.get("fno") else None
    analysis = analyze_candles(
        kept,
        symbol=meta["symbol"],
        tick=meta["tick"],
        forming=forming,
        order_flow_available=of_available,
        strike_step=strike_step,
        opt_expiry=opt_expiry,
        analysis_window=40,
    )

    closes = [float(c["c"]) for c in kept]
    ema9 = [round(v, 2) for v in _compute_ema(closes, 9)]
    ema21 = [round(v, 2) for v in _compute_ema(closes, 21)]
    vwap_series = [round(v, 2) for v in analysis.pop("vwap_series", [])]
    analysis.pop("vwap", None)
    closed_slice = kept[:-1] if (forming and len(kept) > 1) else kept
    avg_vol = sum(float(c["v"]) for c in closed_slice[show_from:]) / max(1, len(closed_slice[show_from:]))

    eff_session_date = replay_date
    if not eff_session_date and kept:
        eff_session_date = datetime.fromtimestamp(int(kept[-1]["ts"]), tz=IST).strftime("%Y-%m-%d")
    prev_day = _get_prev_day_levels(token, meta, kept, session_date=eff_session_date)

    linked_tok = source_info.get("linked_token")
    if compact_update:
        recorded_dates = None
        available_dates = None
        if len(kept) > 3:
            kept = [{**c, "cells": []} if idx < len(kept) - 3 else c for idx, c in enumerate(kept)]
    else:
        dates_key = ("dates", int(token), int(linked_tok or 0))
        now_m = time.monotonic()
        cached_dates = None
        with _cache_lock:
            hit_d = _meta_ttl_cache.get(dates_key)
            if hit_d and (now_m - hit_d[0]) < 60.0:
                cached_dates = hit_d[1]
        if cached_dates is not None:
            recorded_dates, available_dates = cached_dates
        else:
            recorded_dates = list_recorded_dates(linked_tok or token, db_path=ORDERFLOW_DB_PATH)
            available_dates = _list_available_dates(token, linked_tok)
            with _cache_lock:
                _meta_ttl_cache[dates_key] = (now_m, (recorded_dates, available_dates))

    res = {
        "token": token,
        "symbol": meta["symbol"],
        "label": meta["label"],
        "exchange": meta["exchange"],
        "category": meta["category"],
        "tick": meta["tick"],
        "lot": meta["lot"],
        "tf": tf,
        "opt_expiry": opt_expiry,
        "source": source_info,
        "market": "open" if mkt_open else "closed",
        "stale": stale,
        "forming": forming,
        "order_flow_available": of_available,
        "replay_mode": bool(replay_date),
        "replay_date": replay_date,
        "compact": bool(compact_update),
        "candles": kept,
        "show_from": show_from,
        "prev_day": prev_day,
        "indicators": {
            "ema9": ema9,
            "ema21": ema21,
            "vwap": vwap_series,
            "avg_volume": round(avg_vol, 2),
        },
        "analysis": analysis,
    }
    if not compact_update:
        res["recorded_dates"] = recorded_dates
        res["available_dates"] = available_dates
    return res


def _badge_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    an = payload.get("analysis") or {}
    candles = payload.get("candles") or []
    last_c = candles[-1]["c"] if candles else 0.0
    pdc = (payload.get("prev_day") or {}).get("pdc") or (candles[0]["o"] if candles else 0.0)
    chg_pct = ((last_c - pdc) / pdc * 100.0) if pdc else 0.0

    if payload.get("stale"):
        badge, tone = "Stale", "warn"
    elif an.get("collecting"):
        badge, tone = "Collecting", "plain"
    else:
        dec = an.get("decision") or {}
        act = dec.get("action", "NONE")
        st = (dec.get("state") or "Watch").lower()
        if act == "CE":
            badge, tone = f"CE {st}", "good"
        elif act == "PE":
            badge, tone = f"PE {st}", "bad"
        else:
            badge, tone = "No trade", "plain"

    return {
        "token": payload["token"],
        "symbol": payload["symbol"],
        "badge": badge,
        "tone": tone,
        "ltp": round(float(last_c), 2),
        "chg_pct": round(float(chg_pct), 2),
    }


# ── Routes ────────────────────────────────────────────────────────────────────

@orderflow_bp.route("/health")
def api_health():
    _ensure_orderflow_ready()
    smap = get_status_map(ORDERFLOW_DB_PATH)
    gtm = _get_gtm_safe()
    kite = _get_kite_safe()
    connected = bool(gtm and getattr(gtm, "kws", None) and gtm.kws.is_connected())
    last_tick_ts = int(smap.get("last_tick_ts", {}).get("value", "0") or 0)
    now = int(time.time())
    db_size = os.path.getsize(ORDERFLOW_DB_PATH) if os.path.exists(ORDERFLOW_DB_PATH) else 0
    return jsonify(
        {
            "ok": True,
            "recorder_connected": connected or smap.get("recorder_connected", {}).get("value") == "1",
            "last_tick_ts": last_tick_ts,
            "last_tick_age": (now - last_tick_ts) if last_tick_ts > 0 else None,
            "subscribed_count": len(_watched_tokens),
            "max_ws_instruments": MAX_WS_INSTRUMENTS,
            "max_tabs": MAX_TABS,
            "login_needed": kite is None,
            "market": "open" if is_market_hours() else "closed",
            "db_size_bytes": db_size,
            "ignored_outside_session": int(smap.get("ignored_outside_session", {}).get("value", "0") or 0),
        }
    )


@orderflow_bp.route("/search")
def api_search():
    q = request.args.get("q", "")
    try:
        limit = max(1, min(50, int(request.args.get("limit", 20))))
    except Exception:
        limit = 20
    return jsonify(get_catalog().search(q, limit=limit))


@orderflow_bp.route("/instrument/<int:token>")
def api_instrument(token: int):
    cat = get_catalog()
    meta = cat.get_by_token(token)
    if not meta:
        return jsonify({"error": "Instrument not found"}), 404
    linked = cat.get_linked_future(token) if meta["category"] == "IDX" else None
    ex = meta["exchange"]
    sess = EXCHANGE_SESSIONS.get(ex, EXCHANGE_SESSIONS["NSE"])
    return jsonify(
        {
            **meta,
            "linked_future": linked,
            "opt_expiry": cat.get_latest_option_expiry(meta["underlying"]) if meta.get("fno") else None,
            "session": {"open": sess[0].strftime("%H:%M"), "close": sess[1].strftime("%H:%M")},
            "recorded_dates": list_recorded_dates((linked["token"] if linked else token), db_path=ORDERFLOW_DB_PATH),
        }
    )


@orderflow_bp.route("/watch", methods=["POST"])
def api_watch_add():
    _ensure_orderflow_ready()
    data = request.get_json(silent=True) or {}
    try:
        token = int(data.get("token"))
    except Exception:
        return jsonify({"error": "Valid integer token required"}), 400

    cat = get_catalog()
    meta = cat.get_by_token(token)
    if not meta:
        return jsonify({"error": "Instrument not found"}), 404

    current_watch = get_active_watch_tokens(grace_sec=UNWATCH_GRACE_SEC, db_path=ORDERFLOW_DB_PATH)
    gtm = _get_gtm_safe()
    existing_gtm_count = len(getattr(gtm, "active_tokens", set())) if gtm else len(current_watch)
    if token not in current_watch and existing_gtm_count >= MAX_WS_INSTRUMENTS:
        return jsonify({"error": f"WebSocket instrument limit reached ({MAX_WS_INSTRUMENTS})."}), 429

    add_watch(token, symbol=meta["symbol"], db_path=ORDERFLOW_DB_PATH)
    linked = cat.get_linked_future(token) if meta["category"] == "IDX" else None
    if linked:
        add_watch(linked["token"], symbol=linked["symbol"], linked_from=token, db_path=ORDERFLOW_DB_PATH)

    _sync_watch_subscriptions()
    return jsonify({"ok": True, "token": token, "symbol": meta["symbol"], "linked_future": linked})


@orderflow_bp.route("/watch/<int:token>", methods=["DELETE"])
def api_watch_remove(token: int):
    mark_unwatch(token, db_path=ORDERFLOW_DB_PATH)
    _sync_watch_subscriptions()
    return jsonify({"ok": True, "token": token})


@orderflow_bp.route("/footprint")
def api_footprint():
    _ensure_orderflow_ready()
    try:
        token = int(request.args.get("token", 0))
    except Exception:
        return jsonify({"error": "Invalid token"}), 400
    tf = request.args.get("tf", "5m")
    date_str = (request.args.get("date") or "").strip() or None
    upto_raw = request.args.get("upto")
    upto = int(upto_raw) if (upto_raw and str(upto_raw).isdigit()) else None
    upto_ts_raw = request.args.get("upto_ts")
    upto_ts = int(upto_ts_raw) if (upto_ts_raw and str(upto_ts_raw).isdigit()) else None
    try:
        n = max(1, min(200, int(request.args.get("n", 60))))
    except Exception:
        n = 60
    if token <= 0:
        return jsonify({"error": "token is required"}), 400
    payload = _build_full_payload(token, tf=tf, display_n=n, replay_date=date_str, replay_upto=upto, upto_ts=upto_ts)
    if "error" in payload:
        return jsonify(payload), 404
    return jsonify(payload)


@orderflow_bp.route("/replay")
def api_replay():
    """
    Candle-by-candle Historical Replay endpoint.
    Returns full recorded day (with footprint & order flow) when in orderflow.db,
    or Kite historical OHLCV flagged order_flow_available=false (cached on first fetch).
    Optional `upto` truncates candles to simulate step-by-step replay with zero look-ahead.
    """
    try:
        token = int(request.args.get("token", 0))
    except Exception:
        return jsonify({"error": "Invalid token"}), 400
    date_str = (request.args.get("date") or "").strip()
    tf = request.args.get("tf", "5m")
    upto_raw = request.args.get("upto")
    upto = int(upto_raw) if (upto_raw and str(upto_raw).isdigit()) else None

    if token <= 0 or not date_str:
        return jsonify({"error": "token and date (YYYY-MM-DD) are required"}), 400
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "Invalid date format, expected YYYY-MM-DD"}), 400

    # Fast cache check when stepping through replay
    conn = get_conn(ORDERFLOW_DB_PATH)
    try:
        d_ver = get_data_version(conn)
    finally:
        conn.close()
    cache_key = ("replay", token, tf, date_str, upto, d_ver)
    with _cache_lock:
        cached = _analysis_cache.get(cache_key)
    if cached:
        return jsonify(cached)

    payload = _build_full_payload(
        token,
        tf=tf,
        display_n=120,
        replay_date=date_str,
        replay_upto=upto,
        allow_historical_fetch=True,
    )
    if "error" in payload:
        return jsonify(payload), 404

    with _cache_lock:
        if len(_analysis_cache) > 128:
            _analysis_cache.clear()
        _analysis_cache[cache_key] = payload
    return jsonify(payload)


@orderflow_bp.route("/summary")
def api_summary():
    raw = (request.args.get("tokens") or "").strip()
    if not raw:
        return jsonify({"items": []})
    tokens = []
    for p in raw.split(","):
        p = p.strip()
        if p.isdigit():
            tokens.append(int(p))
    out = []
    cat = get_catalog()
    conn = get_conn(ORDERFLOW_DB_PATH)
    try:
        for tok in tokens[:MAX_TABS]:
            meta = cat.get_by_token(tok)
            linked = cat.get_linked_future(tok) if (meta and meta.get("category") == "IDX") else None
            of_tok = int(linked["token"]) if linked else tok
            sig = _get_token_stream_sig(conn, tok, of_tok)
            ck = ("summary", tok, "5m", sig)
            with _cache_lock:
                cached = _analysis_cache.get(ck)
            if cached:
                out.append(cached)
                continue
            payload = _build_full_payload(tok, tf="5m", display_n=60, allow_historical_fetch=False)
            if "error" not in payload:
                badge = _badge_from_payload(payload)
                with _cache_lock:
                    if len(_analysis_cache) > 256:
                        _analysis_cache.clear()
                    _analysis_cache[ck] = badge
                out.append(badge)
    finally:
        conn.close()
    return jsonify({"items": out})


@orderflow_bp.route("/stream")
def api_stream():
    _ensure_orderflow_ready()
    try:
        token = int(request.args.get("token", 0))
    except Exception:
        return jsonify({"error": "Invalid token"}), 400
    tf = request.args.get("tf", "5m")
    skip_initial = request.args.get("skip_initial") == "1"
    compact = request.args.get("compact") == "1"
    if token <= 0:
        return jsonify({"error": "token is required"}), 400

    cat = get_catalog()
    meta = cat.get_by_token(token)
    linked = cat.get_linked_future(token) if (meta and meta.get("category") == "IDX") else None
    of_token = int(linked["token"]) if linked else token

    def generate():
        last_sig: tuple[Any, ...] | None = None
        last_emit = 0.0
        last_beat = 0.0
        last_conn_state = None
        first_emit = True
        conn = get_conn(ORDERFLOW_DB_PATH)
        try:
            if skip_initial:
                try:
                    last_sig = _get_token_stream_sig(conn, token, of_token)
                except sqlite3.Error:
                    last_sig = None
                first_emit = False
                last_beat = time.monotonic()

            while True:
                try:
                    sig = _get_token_stream_sig(conn, token, of_token)
                except sqlite3.Error:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = get_conn(ORDERFLOW_DB_PATH)
                    sig = _get_token_stream_sig(conn, token, of_token)

                now = time.monotonic()
                gtm = _get_gtm_safe()
                conn_state = bool(gtm and getattr(gtm, "kws", None) and gtm.kws.is_connected())
                if conn_state != last_conn_state:
                    last_conn_state = conn_state
                    yield f"event: status\ndata: {json.dumps({'connected': conn_state, 'ts': int(time.time())})}\n\n"

                should_emit = first_emit or (sig != last_sig and (now - last_emit) >= 1.0)
                if should_emit:
                    last_sig = sig
                    last_emit = now
                    use_compact = bool(compact and not first_emit)
                    payload = _build_full_payload(
                        token,
                        tf=tf,
                        display_n=60,
                        allow_historical_fetch=(first_emit or is_market_hours()),
                        compact_update=use_compact,
                    )
                    first_emit = False
                    yield f"event: analysis\ndata: {json.dumps(payload)}\n\n"
                    last_beat = now
                elif now - last_beat >= STREAM_BEAT_SEC:
                    yield f"event: beat\ndata: {json.dumps({'ts': int(time.time())})}\n\n"
                    last_beat = now

                time.sleep(STREAM_POLL_SEC)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@orderflow_bp.route("/export")
def api_export():
    try:
        token = int(request.args.get("token", 0))
    except Exception:
        return jsonify({"error": "Invalid token"}), 400
    date_str = (request.args.get("date") or today_ist()).strip()
    try:
        d_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "Invalid date"}), 400
    since_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 0, 0, tzinfo=IST).timestamp())
    until_ts = since_ts + 86399
    csv_txt = export_csv(token, since_ts=since_ts, until_ts=until_ts, db_path=ORDERFLOW_DB_PATH)
    return Response(
        csv_txt,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=orderflow_{token}_{date_str}.csv"},
    )
