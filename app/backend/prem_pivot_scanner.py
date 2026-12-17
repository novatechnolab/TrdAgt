"""
Prem Pivot + OI Increment Frequency Scanner (360° Command Center).

Captures F&O option contracts within a configurable premium range (default ₹0.5–₹5.0),
computes previous-day Option CPR levels (Pivot / TC / BC via cpr_utils), measures
Price-to-Pivot gap %, and tracks real-time contract OI, Day OI Δ% (vs options_eod_baseline),
and intraday OI increment rate & frequency.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from cpr_utils import calculate_cpr
from session_utils import IST, is_market_hours, now_ist

log = logging.getLogger("PremPivotScanner")

_lock = threading.Lock()
_quote_cache: dict[str, Any] = {"ts": 0.0, "session_date": None, "quotes": {}}
_QUOTE_CACHE_TTL_SEC = 18.0
_QUOTE_STALE_SEC = 35.0
_WS_TICK_MAX_AGE_SEC = 120.0
_eod_quote_fetched_dates: set[str] = set()
_meta_cache: dict[str, Any] = {"ts": 0.0, "session_date": None, "data": None}
_META_CACHE_TTL_SEC = 600.0
_spot_oi_cache: dict[str, Any] = {"ts": 0.0, "session_date": None, "in_mkt": None, "data": None}
_SPOT_OI_CACHE_TTL_SEC = 10.0
_scan_resp_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
_SCAN_RESP_TTL_SEC = 6.0

# In-memory intraday OI sample history: {session_date: {token: [(ts_epoch, oi), ...]}}
_oi_history_date: str | None = None
_oi_history: dict[int, list[tuple[int, int]]] = {}
_MAX_OI_SAMPLES = 90

_tables_ready = False
_cpr_mem_cache: dict[str, dict[int, dict[str, Any]]] = {}

_cpr_warm_lock = threading.Lock()
_cpr_warm_gen = 0
_cpr_warm_state: dict[str, Any] = {
    "running": False,
    "session_date": None,
    "min_price": 0.5,
    "max_price": 5.0,
    "total": 0,
    "done": 0,
    "fetched": 0,
    "cached": 0,
    "errors": 0,
    "message": "Idle",
    "finished_at": None,
}


def _db_path() -> str:
    return os.environ.get("DB_PATH") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "tradesignal_cache.db"
    )


def _open_ro_db() -> sqlite3.Connection:
    path = _db_path()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15.0)
    except Exception:
        conn = sqlite3.connect(path, timeout=15.0)
    try:
        conn.execute("PRAGMA busy_timeout=15000;")
    except Exception:
        pass
    return conn


def _open_rw_db(timeout_sec: float = 20.0) -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=timeout_sec)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(timeout_sec * 1000)};")
    except Exception:
        pass
    return conn


def _ensure_tables(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
    except Exception:
        pass
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS option_cpr_cache (
            session_date TEXT NOT NULL,
            token INTEGER NOT NULL,
            tradingsymbol TEXT,
            ref_date TEXT,
            pdh REAL,
            pdl REAL,
            pdc REAL,
            pivot REAL,
            bc REAL,
            tc REAL,
            avg_vol REAL DEFAULT NULL,
            prev_vol INTEGER DEFAULT NULL,
            updated_at TEXT,
            PRIMARY KEY (session_date, token)
        )
        """
    )
    for col_ddl in (
        "ALTER TABLE option_cpr_cache ADD COLUMN avg_vol REAL DEFAULT NULL",
        "ALTER TABLE option_cpr_cache ADD COLUMN prev_vol INTEGER DEFAULT NULL",
    ):
        try:
            conn.execute(col_ddl)
        except Exception:
            pass
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS option_oi_samples (
            session_date TEXT NOT NULL,
            token INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            oi INTEGER NOT NULL,
            PRIMARY KEY (session_date, token, ts)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS option_eod_quotes (
            session_date TEXT NOT NULL,
            token INTEGER NOT NULL,
            vol INTEGER DEFAULT 0,
            oi INTEGER DEFAULT 0,
            PRIMARY KEY (session_date, token)
        )
        """
    )


def _ensure_tables_once() -> None:
    global _tables_ready
    with _lock:
        if _tables_ready:
            return
    try:
        with _open_rw_db() as conn:
            _ensure_tables(conn)
            conn.execute("DELETE FROM option_cpr_cache WHERE session_date < date('now', '-10 days')")
            conn.execute("DELETE FROM option_oi_samples WHERE session_date < date('now', '-3 days')")
            conn.execute("DELETE FROM option_eod_quotes WHERE session_date < date('now', '-5 days')")
            conn.commit()
        with _lock:
            _tables_ready = True
    except Exception as exc:
        log.debug(f"[PremPivot] Deferred table init (DB busy): {exc}")


def _expected_session_date() -> str:
    now_dt = now_ist()
    try:
        from session_utils import NSE_HOLIDAYS
        target = now_dt.date()
        if now_dt.hour < 9:
            target = target - timedelta(days=1)
        while target.weekday() >= 5 or target in NSE_HOLIDAYS:
            target = target - timedelta(days=1)
        return target.strftime("%Y-%m-%d")
    except Exception:
        return now_dt.strftime("%Y-%m-%d")


def _reset_oi_history_if_needed(session_date: str, conn: sqlite3.Connection | None = None) -> None:
    global _oi_history_date
    with _lock:
        if _oi_history_date == session_date and _oi_history:
            return
        if _oi_history_date != session_date:
            _oi_history.clear()
            _oi_history_date = session_date
        if conn is not None and not _oi_history:
            try:
                rows = conn.execute(
                    "SELECT token, ts, oi FROM option_oi_samples WHERE session_date = ? ORDER BY token ASC, ts ASC",
                    (session_date,),
                ).fetchall()
                for tok, ts, oi in rows:
                    lst = _oi_history.setdefault(int(tok), [])
                    lst.append((int(ts), int(oi)))
                    if len(lst) > _MAX_OI_SAMPLES:
                        del lst[0 : len(lst) - _MAX_OI_SAMPLES]
            except Exception:
                pass


def _record_oi_samples(
    session_date: str,
    token_oi_pairs: list[tuple[int, int]],
    now_ts: int,
    persist_tokens: set[int] | None = None,
) -> None:
    global _oi_history_date
    if not token_oi_pairs:
        return
    to_persist: list[tuple[str, int, int, int]] = []
    with _lock:
        if _oi_history_date != session_date:
            _oi_history.clear()
            _oi_history_date = session_date
        for tok, oi in token_oi_pairs:
            if oi <= 0:
                continue
            lst = _oi_history.setdefault(tok, [])
            if lst:
                last_ts, last_oi = lst[-1]
                # Deduplicate rapid refreshes (<20s) unless OI visibly stepped
                if (now_ts - last_ts) < 20 and oi == last_oi:
                    continue
                if now_ts <= last_ts:
                    continue
            lst.append((now_ts, oi))
            if len(lst) > _MAX_OI_SAMPLES:
                del lst[0 : len(lst) - _MAX_OI_SAMPLES]
            if persist_tokens is None or tok in persist_tokens:
                to_persist.append((session_date, tok, now_ts, oi))

    if to_persist:
        try:
            with _open_rw_db(timeout_sec=1.5) as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO option_oi_samples (session_date, token, ts, oi) VALUES (?, ?, ?, ?)",
                    to_persist,
                )
                conn.commit()
        except Exception:
            pass


def _compute_oi_velocity(samples: list[tuple[int, int]], cur_oi: int) -> dict[str, Any]:
    """
    Compute intraday OI increment rate and increment frequency from recorded samples.

    Returns:
      - oi_samples: int
      - oi_incr_steps: int (number of polls where OI > previous poll)
      - oi_total_steps: int (total step intervals)
      - oi_incr_freq_pct: float (0..100)
      - oi_incr_streak: int (consecutive rising steps ending now)
      - oi_rate_pct_min: float (% per minute over recent <=15m window)
      - oi_rate_abs_min: float (qty per minute over recent <=15m window)
      - oi_recent_delta: int (qty added over recent <=15m window)
    """
    if not samples or len(samples) < 2:
        return {
            "oi_samples": len(samples) if samples else (1 if cur_oi > 0 else 0),
            "oi_incr_steps": 0,
            "oi_total_steps": 0,
            "oi_incr_freq_pct": 0.0,
            "oi_incr_streak": 0,
            "oi_rate_pct_min": 0.0,
            "oi_rate_abs_min": 0.0,
            "oi_recent_delta": 0,
        }

    incr_steps = 0
    total_steps = len(samples) - 1
    for i in range(1, len(samples)):
        if samples[i][1] > samples[i - 1][1]:
            incr_steps += 1

    streak = 0
    for i in range(len(samples) - 1, 0, -1):
        if samples[i][1] > samples[i - 1][1]:
            streak += 1
        else:
            break

    last_ts, last_oi = samples[-1]
    cutoff_ts = last_ts - 900  # 15-min lookback window
    ref_ts, ref_oi = samples[0]
    for s_ts, s_oi in samples[:-1]:
        if s_ts >= cutoff_ts:
            ref_ts, ref_oi = s_ts, s_oi
            break

    elapsed_min = max(1.0, (last_ts - ref_ts) / 60.0)
    recent_delta = int(last_oi - ref_oi)
    rate_abs_min = recent_delta / elapsed_min
    rate_pct_min = ((recent_delta / ref_oi) * 100.0 / elapsed_min) if ref_oi > 0 else 0.0

    return {
        "oi_samples": len(samples),
        "oi_incr_steps": incr_steps,
        "oi_total_steps": total_steps,
        "oi_incr_freq_pct": round((incr_steps / total_steps) * 100.0, 1) if total_steps > 0 else 0.0,
        "oi_incr_streak": streak,
        "oi_rate_pct_min": round(rate_pct_min, 3),
        "oi_rate_abs_min": int(round(rate_abs_min)),
        "oi_recent_delta": recent_delta,
    }


def _load_option_meta_and_prev_oi(
    conn: sqlite3.Connection, session_date: str
) -> tuple[dict[int, dict[str, Any]], dict[tuple[str, float, str], dict[str, Any]], dict[str, int], dict[str, int]]:
    """Load NFO option metadata + previous trading day's EOD OI (cached 10m per session_date)."""
    now_m = time.time()
    with _lock:
        if (
            _meta_cache["data"] is not None
            and _meta_cache["session_date"] == session_date
            and (now_m - float(_meta_cache["ts"] or 0.0)) < _META_CACHE_TTL_SEC
        ):
            return _meta_cache["data"]
    by_token: dict[int, dict[str, Any]] = {}
    by_key: dict[tuple[str, float, str], dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT instrument_token, tradingsymbol, name, strike, instrument_type, expiry, COALESCE(lot_size, 1) "
            "FROM instruments WHERE exchange = 'NFO' AND instrument_type IN ('CE', 'PE') "
            "ORDER BY expiry ASC"
        ).fetchall()
        for tok, tsym, name, strike, itype, expiry, lot_sz in rows:
            itok = int(tok)
            info = {
                "token": itok,
                "tradingsymbol": tsym or "",
                "symbol": (name or "").upper(),
                "strike": float(strike or 0.0),
                "opt_type": (itype or "").upper(),
                "expiry": str(expiry or "")[:10],
                "lot_size": max(1, int(lot_sz or 1)),
            }
            by_token[itok] = info
            k = (info["symbol"], info["strike"], info["opt_type"])
            # Keep earliest expiry (matches scanner near-month contract selection)
            if k not in by_key:
                by_key[k] = info
    except Exception as exc:
        log.warning(f"[PremPivot] Failed to load NFO instruments: {exc}")

    prev_oi_by_tsym: dict[str, int] = {}
    snap_oi_by_tsym: dict[str, int] = {}
    try:
        # Load most recent prior EOD OI per tradingsymbol within last 10 days (< session_date)
        rows = conn.execute(
            "SELECT date, tradingsymbol, eod_oi FROM options_eod_baseline "
            "WHERE date >= date(?, '-10 days') AND date < ? AND eod_oi > 0 "
            "ORDER BY date DESC",
            (session_date, session_date),
        ).fetchall()
        for d_s, tsym, eod_oi in rows:
            if tsym and tsym not in prev_oi_by_tsym:
                prev_oi_by_tsym[tsym] = int(eod_oi or 0)
        # Also load today's session_date EOD OI if populated (for post-market fallback when kite is None)
        for tsym, eod_oi in conn.execute(
            "SELECT tradingsymbol, eod_oi FROM options_eod_baseline WHERE date = ? AND eod_oi > 0",
            (session_date,),
        ).fetchall():
            if tsym:
                snap_oi_by_tsym[tsym] = int(eod_oi or 0)
    except Exception as exc:
        log.warning(f"[PremPivot] Failed to load options_eod_baseline: {exc}")

    # Overlay ws_reta_baseline for session_date (which stores prev_oi keyed by token)
    try:
        for tok, p_oi, _ in conn.execute(
            "SELECT token, prev_oi, prev_close FROM ws_reta_baseline WHERE trade_date = ? AND prev_oi > 0",
            (session_date,),
        ).fetchall():
            meta = by_token.get(int(tok))
            if meta and meta.get("tradingsymbol") and meta["tradingsymbol"] not in prev_oi_by_tsym:
                prev_oi_by_tsym[meta["tradingsymbol"]] = int(p_oi or 0)
    except Exception:
        pass

    result_tuple = (by_token, by_key, prev_oi_by_tsym, snap_oi_by_tsym)
    if by_token:
        with _lock:
            _meta_cache["ts"] = time.time()
            _meta_cache["session_date"] = session_date
            _meta_cache["data"] = result_tuple
    return result_tuple


def _normalize_buildup_code(label: str | None) -> tuple[str, str]:
    raw = str(label or "").strip()
    low = raw.lower()
    if not raw or raw in ("—", "-"):
        return "—", "No Buildup Data"
    if low == "lb" or "long build" in low:
        return "LB", "Long Buildup"
    if low == "sb" or "short build" in low:
        return "SB", "Short Buildup"
    if low == "sc" or "short covering" in low:
        return "SC", "Short Covering"
    if low == "lu" or "long unwinding" in low:
        return "LU", "Long Unwinding"
    if "flat" in low or "neutral" in low:
        return "FLAT", "Flat"
    return raw[:6].upper(), raw


def _load_spot_buildup_map(
    conn: sqlite3.Connection, session_date: str, in_mkt: bool = False
) -> dict[str, dict[str, Any]]:
    """Load symbol -> Futures Buildup (LB/SB/SC/LU/FLAT). Strictly requires today's session_date during live hours."""
    out: dict[str, dict[str, Any]] = {}
    stocks: list[dict[str, Any]] = []
    try:
        import sys
        srv = sys.modules.get("server")
        if srv is not None:
            cache = getattr(srv, "_fut_buildup_cache", None)
            lock = getattr(srv, "_fut_buildup_lock", None)
            if isinstance(cache, dict) and lock is not None:
                with lock:
                    payload = cache.get("data")
                if isinstance(payload, dict) and isinstance(payload.get("stocks"), list) and payload["stocks"]:
                    snap_d = str(payload.get("snapshot_date") or "")[:10]
                    if (not in_mkt) or (snap_d == session_date):
                        stocks = list(payload["stocks"])
    except Exception:
        pass

    if not stocks:
        try:
            if in_mkt:
                row = conn.execute(
                    "SELECT payload_json FROM fno_futures_buildup_snapshot "
                    "WHERE date = ? ORDER BY id DESC LIMIT 1",
                    (session_date,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT payload_json FROM fno_futures_buildup_snapshot "
                    "WHERE date <= ? ORDER BY id DESC LIMIT 1",
                    (session_date,),
                ).fetchone()
                if not row:
                    row = conn.execute(
                        "SELECT payload_json FROM fno_futures_buildup_snapshot ORDER BY id DESC LIMIT 1"
                    ).fetchone()
            if row and row[0]:
                payload = json.loads(row[0])
                if isinstance(payload, dict) and isinstance(payload.get("stocks"), list):
                    stocks = payload["stocks"]
        except Exception as exc:
            log.warning(f"[PremPivot] Failed to load fno_futures_buildup_snapshot: {exc}")

    for s in stocks:
        if not isinstance(s, dict):
            continue
        sym = str(s.get("symbol") or "").strip().upper()
        if not sym:
            continue
        code, full_lbl = _normalize_buildup_code(s.get("buildup"))
        out[sym] = {
            "spot_buildup": code,
            "spot_buildup_full": full_lbl,
            "spot_chg_pct": s.get("spot_chg_pct"),
            "fut_chg_pct": s.get("fut_chg_pct"),
            "fut_oi_chg_pct": s.get("oi_chg_pct"),
            "spot_ltp": s.get("ltp"),
            "fut_ltp": s.get("fut_ltp"),
            "spot_open": s.get("spot_open"),
        }
    return out


def _load_spot_oi_map(
    conn: sqlite3.Connection, session_date: str, in_mkt: bool = False
) -> dict[str, dict[str, Any]]:
    """Load PremGain Spot/Underlying OI% state + timeline (cached 10s; live hours never fall back to prior day)."""
    now_m = time.time()
    with _lock:
        if (
            _spot_oi_cache["data"] is not None
            and _spot_oi_cache["session_date"] == session_date
            and _spot_oi_cache["in_mkt"] == in_mkt
            and (now_m - float(_spot_oi_cache["ts"] or 0.0)) < _SPOT_OI_CACHE_TTL_SEC
        ):
            return _spot_oi_cache["data"]

    out: dict[str, dict[str, Any]] = {}
    oi_date = session_date
    try:
        rows = conn.execute(
            "SELECT symbol, base_oi_pct, last_oi_pct, curr_oi_pct, delta_oi_pct "
            "FROM oi_spurt_session_state WHERE date = ?",
            (oi_date,),
        ).fetchall()
        if not rows and not in_mkt:
            drow = conn.execute(
                "SELECT MAX(date) FROM oi_spurt_session_state WHERE date <= ?",
                (session_date,),
            ).fetchone()
            if drow and drow[0]:
                oi_date = str(drow[0])
                rows = conn.execute(
                    "SELECT symbol, base_oi_pct, last_oi_pct, curr_oi_pct, delta_oi_pct "
                    "FROM oi_spurt_session_state WHERE date = ?",
                    (oi_date,),
                ).fetchall()
        for sym, base_pct, last_pct, curr_pct, delta_pct in rows:
            sym_u = str(sym or "").strip().upper()
            if not sym_u:
                continue
            b_val = round(float(base_pct), 2) if base_pct is not None else None
            c_val = round(float(curr_pct), 2) if curr_pct is not None else None
            net_val = round(c_val - b_val, 2) if (c_val is not None and b_val is not None) else None
            out[sym_u] = {
                "spot_base_oi_pct": b_val,
                "spot_curr_oi_pct": c_val,
                "spot_oi_net_delta": net_val,
                "spot_oi_last_delta": round(float(delta_pct), 2) if delta_pct is not None else 0.0,
                "spot_oi_incr_steps": 0,
                "spot_oi_total_steps": 0,
                "spot_oi_incr_freq_pct": 0.0,
                "spot_oi_rate_pct_min": 0.0,
                "spot_oi_hist_preview": "",
            }
    except Exception as exc:
        log.warning(f"[PremPivot] Failed to load oi_spurt_session_state: {exc}")

    try:
        tl_rows = conn.execute(
            "SELECT symbol, snapshot_time, snapshot_ts, curr_oi_pct "
            "FROM nse_oi_spurt_timeline WHERE date = ? "
            "ORDER BY symbol ASC, snapshot_ts ASC, id ASC",
            (oi_date,),
        ).fetchall()
        try:
            d_obj = datetime.strptime(oi_date, "%Y-%m-%d")
            mkt_open_ts = d_obj.replace(hour=9, minute=15, second=30, tzinfo=IST).timestamp()
            mkt_close_ts = d_obj.replace(hour=15, minute=30, second=59, tzinfo=IST).timestamp()
        except Exception:
            mkt_open_ts, mkt_close_ts = 0.0, float("inf")
        by_sym: dict[str, list[tuple[float, str, float]]] = {}
        for sym, s_time, s_ts, c_pct in tl_rows:
            sym_u = str(sym or "").strip().upper()
            if not sym_u or s_ts is None or c_pct is None:
                continue
            ts_f = float(s_ts)
            if mkt_close_ts > mkt_open_ts and (ts_f < mkt_open_ts or ts_f > mkt_close_ts):
                continue
            by_sym.setdefault(sym_u, []).append((ts_f, str(s_time or ""), float(c_pct)))

        for sym_u, samples in by_sym.items():
            entry = out.setdefault(
                sym_u,
                {
                    "spot_base_oi_pct": round(samples[0][2], 2),
                    "spot_curr_oi_pct": round(samples[-1][2], 2),
                    "spot_oi_net_delta": round(samples[-1][2] - samples[0][2], 2),
                    "spot_oi_last_delta": 0.0,
                    "spot_oi_incr_steps": 0,
                    "spot_oi_total_steps": 0,
                    "spot_oi_incr_freq_pct": 0.0,
                    "spot_oi_rate_pct_min": 0.0,
                    "spot_oi_hist_preview": "",
                },
            )
            total_steps = max(0, len(samples) - 1)
            incr_steps = 0
            for i in range(1, len(samples)):
                if samples[i][2] > samples[i - 1][2]:
                    incr_steps += 1
            rate_min = 0.0
            if len(samples) >= 2:
                last_ts, _, last_val = samples[-1]
                cutoff = last_ts - 900.0
                ref_ts, _, ref_val = samples[0]
                for s_ts, _, s_val in samples[:-1]:
                    if s_ts >= cutoff:
                        ref_ts, ref_val = s_ts, s_val
                        break
                elapsed_min = max(1.0, (last_ts - ref_ts) / 60.0)
                rate_min = round((last_val - ref_val) / elapsed_min, 2)
            preview = " → ".join(f"{t or ''} {v:+.1f}%".strip() for _, t, v in samples[-5:])
            entry["spot_oi_incr_steps"] = incr_steps
            entry["spot_oi_total_steps"] = total_steps
            entry["spot_oi_incr_freq_pct"] = round((incr_steps / total_steps) * 100.0, 1) if total_steps > 0 else 0.0
            entry["spot_oi_rate_pct_min"] = rate_min
            entry["spot_oi_hist_preview"] = preview
    except Exception as exc:
        log.warning(f"[PremPivot] Failed to load nse_oi_spurt_timeline: {exc}")

    with _lock:
        _spot_oi_cache["ts"] = time.time()
        _spot_oi_cache["session_date"] = session_date
        _spot_oi_cache["in_mkt"] = in_mkt
        _spot_oi_cache["data"] = out
    return out


def _load_cpr_map(conn: sqlite3.Connection, session_date: str) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT token, tradingsymbol, ref_date, pdh, pdl, pdc, pivot, bc, tc, avg_vol, prev_vol "
            "FROM option_cpr_cache WHERE session_date = ?",
            (session_date,),
        ).fetchall()
        for tok, tsym, ref_d, pdh, pdl, pdc, piv, bc, tc, avg_v, prev_v in rows:
            out[int(tok)] = {
                "token": int(tok),
                "tradingsymbol": tsym,
                "ref_date": ref_d,
                "pdh": float(pdh or 0.0),
                "pdl": float(pdl or 0.0),
                "pdc": float(pdc or 0.0),
                "pivot": float(piv or 0.0),
                "bc": float(bc or 0.0),
                "tc": float(tc or 0.0),
                "avg_vol": float(avg_v) if avg_v is not None else None,
                "prev_vol": int(prev_v) if prev_v is not None else None,
            }
    except Exception as exc:
        log.debug(f"[PremPivot] option_cpr_cache read note: {exc}")
    with _lock:
        mem = _cpr_mem_cache.get(session_date)
        if mem:
            out.update(mem)
    return out


def _collect_universe_candidates(
    conn: sqlite3.Connection,
    session_date: str,
    by_token: dict[int, dict[str, Any]],
    by_key: dict[tuple[str, float, str], dict[str, Any]],
    kite: Any,
    in_mkt: bool,
    force_quote: bool = False,
) -> tuple[dict[int, dict[str, Any]], str]:
    """
    Gather tracked F&O option contracts with live/EOD price, open, volume & OI.
    Reuses live WS/PremGain quotes first to minimize Kite quote calls.
    """
    from option_gainers_scanner import get_board_state

    state = get_board_state()
    board_date_s = str(state.get("date") or "")[:10]
    board_is_today = bool(board_date_s == session_date)
    open_premiums: dict[int, float] = (state.get("open_premiums") or {}) if (not in_mkt or board_is_today) else {}
    board_contracts: dict[int, dict[str, Any]] = (state.get("board_contracts") or {}) if (not in_mkt or board_is_today) else {}
    candidates: dict[int, dict[str, Any]] = {}
    now_dt = now_ist()
    is_post_close = (now_dt.weekday() >= 5) or (now_dt.hour > 15) or (now_dt.hour == 15 and now_dt.minute >= 30)
    source_mode = "live" if in_mkt else ("eod_snapshot" if is_post_close else "premarket_prev_eod")

    if board_contracts:
        for raw_tok, info in board_contracts.items():
            tok = int(raw_tok)
            meta = by_token.get(tok) or {}
            sym = (info.get("symbol") or meta.get("symbol") or "").upper()
            strike = float(info.get("strike") or meta.get("strike") or 0.0)
            opt_type = (info.get("opt_type") or meta.get("opt_type") or "").upper()
            tsym = meta.get("tradingsymbol") or ""
            expiry = info.get("expiry") or meta.get("expiry") or ""
            candidates[tok] = {
                "token": tok,
                "tradingsymbol": tsym,
                "symbol": sym,
                "strike": strike,
                "opt_type": opt_type,
                "expiry": expiry,
                "is_opening": bool(info.get("is_opening")),
                "open_prem": float(open_premiums.get(raw_tok) or open_premiums.get(tok) or 0.0),
                "ltp": 0.0,
                "oi": 0,
                "vol": 0,
                "pdc_quote": 0.0,
            }

    if in_mkt and not candidates:
        return candidates, "initializing_live"

    # Strictly outside live market hours, seed from fno_gainers_snapshots (never leak yesterday during live hours!)
    if not in_mkt:
        try:
            snap_row = conn.execute(
                "SELECT snapshot_date, snapshot_json FROM fno_gainers_snapshots "
                "WHERE snapshot_date <= ? ORDER BY snapshot_date DESC LIMIT 1",
                (session_date,),
            ).fetchone()
            if snap_row and snap_row[1]:
                snap = json.loads(snap_row[1])
                snap_date = snap_row[0]
                if not in_mkt:
                    source_mode = f"eod_snapshot ({snap_date})"
                for stk in snap.get("stocks", []):
                    sym = (stk.get("symbol") or "").upper()
                    for c in stk.get("contracts", []):
                        strike = float(c.get("strike") or 0.0)
                        opt_type = (c.get("opt_type") or "").upper()
                        tok = int(c.get("token") or c.get("instrument_token") or 0)
                        meta = by_token.get(tok) if tok else by_key.get((sym, strike, opt_type))
                        if not tok and meta:
                            tok = meta["token"]
                        if not tok:
                            continue
                        cur = candidates.get(tok)
                        if cur is None:
                            candidates[tok] = {
                                "token": tok,
                                "tradingsymbol": (meta or {}).get("tradingsymbol", ""),
                                "symbol": sym,
                                "strike": strike,
                                "opt_type": opt_type,
                                "expiry": c.get("expiry") or (meta or {}).get("expiry", ""),
                                "is_opening": bool(c.get("is_opening")),
                                "open_prem": float(c.get("open_prem") or 0.0),
                                "ltp": float(c.get("ltp") or 0.0),
                                "oi": int(c.get("oi") or 0),
                                "vol": int(c.get("volume") or 0),
                                "pdc_quote": 0.0,
                            }
                        else:
                            if cur["ltp"] <= 0 and c.get("ltp"):
                                cur["ltp"] = float(c["ltp"])
                            if cur["open_prem"] <= 0 and c.get("open_prem"):
                                cur["open_prem"] = float(c["open_prem"])
        except Exception as exc:
            log.warning(f"[PremPivot] DB snapshot seed failed: {exc}")

    # Seed EOD volume/OI cache from SQLite option_eod_quotes ONLY post-close (never during live or pre-open)
    if not in_mkt and is_post_close:
        try:
            for e_tok, e_vol, e_oi in conn.execute(
                "SELECT token, vol, oi FROM option_eod_quotes WHERE session_date = ?",
                (session_date,),
            ).fetchall():
                it = candidates.get(int(e_tok))
                if it:
                    if int(e_vol or 0) > 0 and it.get("vol", 0) <= 0:
                        it["vol"] = int(e_vol)
                    if int(e_oi or 0) > 0 and it.get("oi", 0) <= 0:
                        it["oi"] = int(e_oi)
        except Exception:
            pass

    # Step A: Fetch/reuse batched kite.quote() first (date-scoped & stale-guarded)
    all_tokens = list(candidates.keys())
    now_mono = time.time()
    quote_ts_used = 0.0
    need_eod_once = (
        not in_mkt
        and is_post_close
        and session_date not in _eod_quote_fetched_dates
        and any(int(c.get("vol") or 0) <= 0 for c in candidates.values())
    )
    if kite and all_tokens and (in_mkt or need_eod_once or force_quote):
        cached_quotes: dict[int, dict[str, Any]] = {}
        with _lock:
            cache_same_day = (_quote_cache.get("session_date") == session_date)
            cache_ts = float(_quote_cache.get("ts") or 0.0)
            cache_age = now_mono - cache_ts
            if not force_quote and cache_same_day and _quote_cache.get("quotes") and cache_age < _QUOTE_CACHE_TTL_SEC:
                cached_quotes = dict(_quote_cache["quotes"])
                quote_ts_used = cache_ts

        if not cached_quotes and (in_mkt or need_eod_once or force_quote):
            try:
                from option_gainers_scanner import extract_depth_bid_ask_spread, extract_spot_depth_ratio
            except Exception:
                extract_depth_bid_ask_spread = None
                extract_spot_depth_ratio = None
            fetched_quotes: dict[int, dict[str, Any]] = {}
            for i in range(0, len(all_tokens), 500):
                batch = all_tokens[i : i + 500]
                try:
                    qs = kite.quote(batch)
                    for tkey, q in qs.items():
                        itok = int(tkey)
                        ohlc = q.get("ohlc") or {}
                        ltp_v = float(q.get("last_price") or 0.0)
                        p_bid = p_ask = p_sp = p_sp_pct = None
                        p_dep = p_bpct = p_spct = None
                        if in_mkt and extract_depth_bid_ask_spread is not None:
                            p_bid, p_ask, p_sp, p_sp_pct = extract_depth_bid_ask_spread(q.get("depth"), ltp_v)
                        if in_mkt and extract_spot_depth_ratio is not None:
                            p_dep, p_bpct, p_spct = extract_spot_depth_ratio(q)
                        fetched_quotes[itok] = {
                            "ltp": ltp_v,
                            "open": float(ohlc.get("open") or 0.0),
                            "pdc": float(ohlc.get("close") or 0.0),
                            "oi": int(q.get("oi") or 0),
                            "vol": int(q.get("volume") or 0),
                            "prem_bid": p_bid,
                            "prem_ask": p_ask,
                            "prem_spread": p_sp,
                            "prem_spread_pct": p_sp_pct,
                            "prem_depth": p_dep,
                            "prem_depth_buy_pct": p_bpct,
                            "prem_depth_sell_pct": p_spct,
                        }
                except Exception as exc:
                    log.warning(f"[PremPivot] Quote batch failed: {exc}")
                if i + 500 < len(all_tokens):
                    time.sleep(0.10)
            if fetched_quotes:
                quote_ts_used = time.time()
                with _lock:
                    _quote_cache["ts"] = quote_ts_used
                    _quote_cache["session_date"] = session_date
                    _quote_cache["quotes"] = fetched_quotes
                cached_quotes = fetched_quotes
                if not in_mkt and is_post_close:
                    _eod_quote_fetched_dates.add(session_date)
                    try:
                        eq_rows = [
                            (session_date, int(tk), int(qv.get("vol") or 0), int(qv.get("oi") or 0))
                            for tk, qv in fetched_quotes.items()
                            if int(qv.get("vol") or 0) > 0 or int(qv.get("oi") or 0) > 0
                        ]
                        if eq_rows:
                            with _open_rw_db() as wconn:
                                _ensure_tables(wconn)
                                wconn.executemany(
                                    "INSERT OR REPLACE INTO option_eod_quotes (session_date, token, vol, oi) VALUES (?, ?, ?, ?)",
                                    eq_rows,
                                )
                                wconn.commit()
                    except Exception as eq_exc:
                        log.debug(f"[PremPivot] option_eod_quotes save note: {eq_exc}")

        depth_is_fresh = in_mkt and quote_ts_used > 0 and (time.time() - quote_ts_used) <= _QUOTE_STALE_SEC
        for tok, item in candidates.items():
            q = cached_quotes.get(tok)
            if q:
                if q["ltp"] > 0:
                    item["ltp"] = q["ltp"]
                if item["open_prem"] <= 0 and q["open"] > 0:
                    item["open_prem"] = q["open"]
                if q["pdc"] > 0:
                    item["pdc_quote"] = q["pdc"]
                if q["oi"] > 0:
                    item["oi"] = q["oi"]
                if q["vol"] > 0:
                    item["vol"] = q["vol"]
                if depth_is_fresh:
                    item["prem_bid"] = q.get("prem_bid")
                    item["prem_ask"] = q.get("prem_ask")
                    item["prem_spread"] = q.get("prem_spread")
                    item["prem_spread_pct"] = q.get("prem_spread_pct")
                    item["prem_depth"] = q.get("prem_depth")
                    item["prem_depth_buy_pct"] = q.get("prem_depth_buy_pct")
                    item["prem_depth_sell_pct"] = q.get("prem_depth_sell_pct")

    # Step B: Overlay FRESH WSRetATracker ticks AFTER quote cache so 1s-fresh ticks never get overwritten by 18s-old quotes
    if in_mkt:
        try:
            import ws_reta_tracker as wrt
            with wrt._lock:
                tick_snap = dict(wrt._ticks)
            ws_now = time.time()
            for tok, item in candidates.items():
                t = tick_snap.get(tok)
                if not t or float(t.get("ltp") or 0.0) <= 0:
                    continue
                t_ts = float(t.get("ts") or 0.0)
                if (ws_now - t_ts) > _WS_TICK_MAX_AGE_SEC:
                    continue
                if quote_ts_used <= 0 or t_ts >= quote_ts_used or item["ltp"] <= 0:
                    item["ltp"] = float(t["ltp"])
                    if int(t.get("oi") or 0) > 0:
                        item["oi"] = int(t["oi"])
                    if int(t.get("vol") or 0) > 0:
                        item["vol"] = int(t["vol"])
                    if float(t.get("ohlc_close") or 0.0) > 0:
                        item["pdc_quote"] = float(t["ohlc_close"])
        except Exception:
            pass

    return candidates, source_mode


def get_prem_pivot_cpr_status() -> dict[str, Any]:
    with _cpr_warm_lock:
        return dict(_cpr_warm_state)


def start_prem_pivot_cpr_warm(
    kite: Any,
    tokens: list[int] | None = None,
    min_price: float = 0.5,
    max_price: float = 5.0,
    gainers_only: bool = True,
) -> dict[str, Any]:
    """
    Background worker: fetch previous trading day's PDH/PDL/PDC once per day
    for option contracts inside [min_price, max_price] and store in option_cpr_cache.
    """
    global _cpr_warm_gen
    if not kite:
        return {"ok": False, "error": "Kite session not connected", **get_prem_pivot_cpr_status()}

    session_date = _expected_session_date()
    in_mkt = is_market_hours()
    min_p = max(0.05, float(min_price))
    max_p = max(min_p, float(max_price))

    with _cpr_warm_lock:
        if (
            _cpr_warm_state["running"]
            and abs(float(_cpr_warm_state.get("min_price") or 0) - min_p) < 0.01
            and abs(float(_cpr_warm_state.get("max_price") or 0) - max_p) < 0.01
            and not tokens
        ):
            return {"ok": True, "already_running": True, **dict(_cpr_warm_state)}
        _cpr_warm_gen += 1
        my_gen = _cpr_warm_gen

    _ensure_tables_once()
    with _open_ro_db() as conn:
        by_token, by_key, _ = _load_option_meta_and_prev_oi(conn, session_date)[:3]
        existing_cpr = _load_cpr_map(conn, session_date)
        candidates, _ = _collect_universe_candidates(conn, session_date, by_token, by_key, kite, in_mkt)

    def _in_warm_scope(c: dict[str, Any]) -> bool:
        px = float(c.get("ltp") or c.get("open_prem") or 0.0)
        if not (min_p <= px <= max_p):
            return False
        if gainers_only:
            op = float(c.get("open_prem") or 0.0)
            if op <= 0 or px <= op:
                return False
        return True

    def _needs_sync(tok_i: int) -> bool:
        rec = existing_cpr.get(tok_i)
        return (rec is None) or (rec.get("avg_vol") is None)

    if tokens:
        target_tokens = [int(t) for t in tokens if _needs_sync(int(t))]
    else:
        filtered = [c for c in candidates.values() if _in_warm_scope(c)]
        # Prioritize uncached CPR first, then by OI/vol notional turnover + intraday gain%
        filtered.sort(key=lambda c: (
            0 if int(c["token"]) not in existing_cpr else 1,
            -(float(c.get("ltp") or 0.0) * max(int(c.get("oi") or 0), int(c.get("vol") or 0))),
            -(((float(c.get("ltp") or 0.0) - float(c.get("open_prem") or 1.0)) / max(0.05, float(c.get("open_prem") or 1.0)))),
        ))
        target_tokens = [int(c["token"]) for c in filtered if _needs_sync(int(c["token"]))]

    total = len(target_tokens) + sum(
        1 for c in candidates.values()
        if _in_warm_scope(c) and not _needs_sync(int(c["token"]))
    )
    already_cached = max(0, total - len(target_tokens))

    if not target_tokens:
        with _cpr_warm_lock:
            _cpr_warm_state.update({
                "running": False,
                "session_date": session_date,
                "total": total,
                "done": total,
                "fetched": 0,
                "cached": already_cached,
                "errors": 0,
                "message": f"All {total} option CPR levels cached for {session_date}",
                "finished_at": now_ist().strftime("%H:%M:%S"),
            })
        return {"ok": True, **get_prem_pivot_cpr_status()}

    with _cpr_warm_lock:
        _cpr_warm_state.update({
            "running": True,
            "session_date": session_date,
            "min_price": min_p,
            "max_price": max_p,
            "total": total,
            "done": already_cached,
            "fetched": 0,
            "cached": already_cached,
            "errors": 0,
            "message": f"Syncing {len(target_tokens)}/{total} option CPR pivots (₹{min_p:g}–₹{max_p:g})...",
            "finished_at": None,
        })

    def _worker() -> None:
        from cpr_utils import _get_previous_day_bar_for_cpr

        ref_dt = datetime.strptime(session_date, "%Y-%m-%d").date()
        from_dt = ref_dt - timedelta(days=30)
        to_dt = ref_dt

        def _flush_cpr_batch(batch_rows: list[tuple[Any, ...]]) -> None:
            if not batch_rows:
                return
            for retry in range(3):
                try:
                    with _open_rw_db() as conn:
                        _ensure_tables(conn)
                        conn.executemany(
                            """
                            INSERT OR REPLACE INTO option_cpr_cache
                            (session_date, token, tradingsymbol, ref_date, pdh, pdl, pdc, pivot, bc, tc, avg_vol, prev_vol, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            batch_rows,
                        )
                        conn.commit()
                    return
                except Exception as w_exc:
                    if "locked" in str(w_exc).lower() and retry < 2:
                        time.sleep(0.5 * (retry + 1))
                        continue
                    log.debug(f"[PremPivot] CPR DB batch flush note: {w_exc}")
                    return

        try:
            pending_rows: list[tuple[Any, ...]] = []
            for tok in target_tokens:
                if _cpr_warm_gen != my_gen:
                    _flush_cpr_batch(pending_rows)
                    return
                fetched_ok = False
                for attempt in range(2):
                    try:
                        time.sleep(0.38)
                        hist = kite.historical_data(int(tok), from_dt, to_dt, "day")
                        prev_bars = []
                        last = None
                        if hist:
                            for bar in hist:
                                bd = bar.get("date")
                                if hasattr(bd, "date"):
                                    bd = bd.date()
                                if bd < ref_dt:
                                    prev_bars.append(bar)
                            if prev_bars:
                                last = prev_bars[-1]
                            else:
                                last = _get_previous_day_bar_for_cpr(hist)
                                if last:
                                    prev_bars = [last]
                        if last:
                            pdh = float(last.get("high") or 0.0)
                            pdl = float(last.get("low") or 0.0)
                            pdc = float(last.get("close") or 0.0)
                            pos_vols = [float(b.get("volume") or 0.0) for b in prev_bars if float(b.get("volume") or 0.0) > 0]
                            avg_vol_val = round(sum(pos_vols) / len(pos_vols), 1) if pos_vols else 0.0
                            prev_vol_val = int(last.get("volume") or 0)
                            if pdh > 0 and pdl > 0 and pdc > 0 and pdh >= pdl:
                                cpr = calculate_cpr(pdh, pdl, pdc)
                                if cpr:
                                    bd = last.get("date")
                                    ref_s = bd.strftime("%Y-%m-%d") if hasattr(bd, "strftime") else str(bd)[:10]
                                    tsym = (by_token.get(tok) or {}).get("tradingsymbol", "")
                                    with _lock:
                                        _cpr_mem_cache.setdefault(session_date, {})[int(tok)] = {
                                            "token": int(tok),
                                            "tradingsymbol": tsym,
                                            "ref_date": ref_s,
                                            **cpr,
                                            "avg_vol": avg_vol_val,
                                            "prev_vol": prev_vol_val,
                                        }
                                    pending_rows.append((
                                        session_date, tok, tsym, ref_s,
                                        cpr["pdh"], cpr["pdl"], cpr["pdc"],
                                        cpr["pivot"], cpr["bc"], cpr["tc"],
                                        avg_vol_val, prev_vol_val,
                                        now_ist().strftime("%H:%M:%S"),
                                    ))
                                    if len(pending_rows) >= 6:
                                        _flush_cpr_batch(pending_rows)
                                        pending_rows.clear()
                                        with _lock:
                                            _scan_resp_cache.clear()
                                    fetched_ok = True
                        break
                    except Exception as exc:
                        msg = str(exc).lower()
                        if "429" in msg or "too many" in msg or "rate" in msg:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break
                with _cpr_warm_lock:
                    _cpr_warm_state["done"] += 1
                    if fetched_ok:
                        _cpr_warm_state["fetched"] += 1
                    else:
                        _cpr_warm_state["errors"] += 1
                    _cpr_warm_state["message"] = (
                        f"Option CPR {session_date}: {_cpr_warm_state['done']}/{_cpr_warm_state['total']} "
                        f"(+{_cpr_warm_state['fetched']} synced, {_cpr_warm_state['cached']} cached)"
                    )
            _flush_cpr_batch(pending_rows)

            with _cpr_warm_lock:
                if _cpr_warm_gen == my_gen:
                    _cpr_warm_state["running"] = False
                    _cpr_warm_state["finished_at"] = now_ist().strftime("%H:%M:%S")
                    _cpr_warm_state["message"] = (
                        f"Option CPR ready: {_cpr_warm_state['fetched'] + _cpr_warm_state['cached']}/{_cpr_warm_state['total']} "
                        f"({_cpr_warm_state['errors']} no-prior-OHLC)"
                    )
        except Exception as exc:
            with _cpr_warm_lock:
                if _cpr_warm_gen == my_gen:
                    _cpr_warm_state["running"] = False
                    _cpr_warm_state["finished_at"] = now_ist().strftime("%H:%M:%S")
                    _cpr_warm_state["message"] = f"Option CPR sync failed: {exc}"

    threading.Thread(target=_worker, daemon=True, name="PremPivotCprWarm").start()
    return {"ok": True, **get_prem_pivot_cpr_status()}


def scan_prem_pivot_oi(
    kite: Any = None,
    min_price: float = 0.5,
    max_price: float = 5.0,
    pivot_filter: str = "above_pivot",
    max_gap_pct: float | None = None,
    near_pct: float = 10.0,
    opt_type: str = "ALL",
    min_oi_chg_pct: float | None = None,
    sort_mode: str = "combo",
    gainers_only: bool = True,
    auto_warm_cpr: bool = False,
) -> dict[str, Any]:
    """
    Scan F&O option premiums in [min_price, max_price], join Option CPR + OI + OI Rate/Freq.

    By default ('above_pivot'), strictly keeps premiums with Pivot Gap >= 0% (no negatives):
      - ltp == pivot -> 0.00%
      - ltp > pivot  -> +X.XX%
    """
    min_p = max(0.05, float(min_price))
    max_p = max(min_p, float(max_price))
    near_pct = max(0.5, min(50.0, float(near_pct)))
    pivot_filter = str(pivot_filter or "above_pivot").lower()
    opt_type = str(opt_type or "ALL").upper()
    sort_mode = str(sort_mode or "combo").lower()
    in_mkt = is_market_hours()
    session_date = _expected_session_date()
    resp_key = (session_date, in_mkt, round(min_p, 2), round(max_p, 2), pivot_filter, max_gap_pct, opt_type, min_oi_chg_pct, sort_mode, gainers_only)
    now_mono = time.time()
    with _lock:
        cached_resp = _scan_resp_cache.get(resp_key)
        if cached_resp and (now_mono - float(cached_resp.get("ts") or 0.0)) < _SCAN_RESP_TTL_SEC:
            out = dict(cached_resp["payload"])
            out["cpr_warm"] = get_prem_pivot_cpr_status()
            return out

    now_ts = int(now_mono)
    now_dt = now_ist()
    if in_mkt:
        elapsed_mins = max(1.0, min(375.0, (now_dt.hour - 9) * 60 + now_dt.minute - 15 + (now_dt.second / 60.0)))
    else:
        elapsed_mins = 375.0

    _ensure_tables_once()
    with _open_ro_db() as conn:
        _reset_oi_history_if_needed(session_date, conn)
        by_token, by_key, prev_oi_by_tsym, snap_oi_by_tsym = _load_option_meta_and_prev_oi(conn, session_date)
        cpr_map = _load_cpr_map(conn, session_date)
        spot_oi_map = _load_spot_oi_map(conn, session_date, in_mkt=in_mkt)
        spot_buildup_map = _load_spot_buildup_map(conn, session_date, in_mkt=in_mkt)
        candidates, source_mode = _collect_universe_candidates(conn, session_date, by_token, by_key, kite, in_mkt)

    # Filter into configurable price band, positive intraday gainers, & option type first
    band_items: list[dict[str, Any]] = []
    for tok, item in candidates.items():
        if opt_type in ("CE", "PE") and item["opt_type"] != opt_type:
            continue
        px = float(item["ltp"] or 0.0)
        if px <= 0:
            continue
        if not (min_p <= px <= max_p):
            continue
        if gainers_only:
            op = float(item.get("open_prem") or 0.0)
            if op <= 0 or px <= op:
                continue
        band_items.append(item)

    # Record live OI samples for contracts in band
    if in_mkt and band_items:
        band_toks = {int(c["token"]) for c in band_items}
        _record_oi_samples(
            session_date,
            [(int(c["token"]), int(c.get("oi") or 0)) for c in band_items if int(c.get("oi") or 0) > 0],
            now_ts,
            persist_tokens=band_toks,
        )

    cpr_synced_in_band = sum(1 for it in band_items if int(it["token"]) in cpr_map)
    missing_cpr_tokens: list[int] = []
    rows_out: list[dict[str, Any]] = []

    with _lock:
        hist_copy = {tok: list(_oi_history.get(tok) or []) for tok in (int(c["token"]) for c in band_items)}

    for item in band_items:
        tok = int(item["token"])
        tsym = item["tradingsymbol"] or ""
        ltp = float(item["ltp"] or 0.0)
        open_p = float(item["open_prem"] or 0.0)
        gain_pct = round(((ltp - open_p) / open_p) * 100.0, 1) if open_p > 0 else 0.0

        cur_oi = int(item.get("oi") or 0)
        if cur_oi <= 0 and (not in_mkt or not kite) and tsym:
            cur_oi = int(snap_oi_by_tsym.get(tsym, 0))
        prev_oi = int(prev_oi_by_tsym.get(tsym, 0))
        oi_delta = (cur_oi - prev_oi) if (cur_oi > 0 and prev_oi > 0) else 0
        oi_chg_pct = round(((cur_oi - prev_oi) / prev_oi) * 100.0, 1) if (cur_oi > 0 and prev_oi > 0) else None

        if min_oi_chg_pct is not None and (oi_chg_pct is None or oi_chg_pct < float(min_oi_chg_pct)):
            continue

        vel = _compute_oi_velocity(hist_copy.get(tok) or [], cur_oi)
        cpr = cpr_map.get(tok)
        if not cpr:
            missing_cpr_tokens.append(tok)

        pivot = float(cpr["pivot"]) if cpr and cpr.get("pivot") else None
        tc = float(cpr["tc"]) if cpr and cpr.get("tc") else None
        bc = float(cpr["bc"]) if cpr and cpr.get("bc") else None
        pdh = float(cpr["pdh"]) if cpr and cpr.get("pdh") else None
        pdl = float(cpr["pdl"]) if cpr and cpr.get("pdl") else None

        piv_gap_pct = round(((ltp - pivot) / pivot) * 100.0, 2) if (pivot and pivot > 0) else None
        if piv_gap_pct is not None and abs(piv_gap_pct) < 0.005:
            piv_gap_pct = 0.0
        piv_abs_gap_pct = round(abs(piv_gap_pct), 2) if piv_gap_pct is not None else None
        tc_gap_pct = round(((ltp - tc) / tc) * 100.0, 2) if (tc and tc > 0) else None

        # Strictly enforce Pivot Gap >= 0% (0.00% or above 0%, NO negative) when not 'all'
        if cpr is not None:
            if pivot_filter != "all":
                if piv_gap_pct is None or piv_gap_pct < 0.0:
                    continue
                if max_gap_pct is not None and piv_gap_pct > float(max_gap_pct):
                    continue
        elif pivot_filter != "all" and cpr_synced_in_band > 0:
            continue

        sym_u = (item["symbol"] or "").upper()
        soi = spot_oi_map.get(sym_u) or {}
        spot_base_oi = soi.get("spot_base_oi_pct")
        spot_curr_oi = soi.get("spot_curr_oi_pct")
        spot_net_delta = soi.get("spot_oi_net_delta")
        spot_last_delta = float(soi.get("spot_oi_last_delta") or 0.0)
        spot_incr_steps = int(soi.get("spot_oi_incr_steps") or 0)
        spot_total_steps = int(soi.get("spot_oi_total_steps") or 0)
        spot_incr_freq = float(soi.get("spot_oi_incr_freq_pct") or 0.0)
        spot_rate_min = float(soi.get("spot_oi_rate_pct_min") or 0.0)
        spot_hist_tip = soi.get("spot_oi_hist_preview") or ""

        binfo = spot_buildup_map.get(sym_u) or {}
        spot_buildup = binfo.get("spot_buildup") or "—"
        spot_buildup_full = binfo.get("spot_buildup_full") or "No Buildup Data"

        cur_vol = int(item.get("vol") or 0)
        lot_size = int((by_token.get(tok) or {}).get("lot_size") or 1)
        vol_lots = int(round(cur_vol / lot_size)) if (cur_vol > 0 and lot_size > 0) else 0
        avg_vol_val = cpr.get("avg_vol") if cpr else None
        prev_vol_val = cpr.get("prev_vol") if cpr else None
        prem_rvol = None
        if avg_vol_val is not None and avg_vol_val > 0 and cur_vol > 0:
            expected_vol = float(avg_vol_val) * (elapsed_mins / 375.0)
            if expected_vol > 0:
                prem_rvol = round(cur_vol / expected_vol, 1)
        prem_rvol_is_new = bool(avg_vol_val is not None and avg_vol_val == 0 and cur_vol > 0)

        # Composite rank score: least Pivot Gap (>= 0%) + Spot Current OI, Spot OI Rate/m, Spot Incr Freq & Prem Day OI%
        spot_curr_boost = min(50.0, max(0.0, spot_curr_oi or 0.0)) * 0.8
        spot_net_boost = min(30.0, max(0.0, spot_net_delta or 0.0)) * 1.5
        spot_rate_boost = (spot_incr_freq * 0.35) + (min(5.0, max(0.0, spot_rate_min)) * 8.0)
        prem_oi_boost = min(200.0, max(0.0, oi_chg_pct or 0.0)) * 0.15
        if piv_gap_pct is not None:
            prox_score = max(0.0, 60.0 - min(60.0, max(0.0, piv_gap_pct)))
            has_cpr_rank = 1
        else:
            prox_score = 0.0
            has_cpr_rank = 0
        combo_score = round(prox_score + spot_curr_boost + spot_net_boost + spot_rate_boost + prem_oi_boost, 1)

        rows_out.append({
            "token": tok,
            "tradingsymbol": tsym,
            "symbol": item["symbol"],
            "strike": item["strike"],
            "opt_type": item["opt_type"],
            "spot_buildup": spot_buildup,
            "spot_buildup_full": spot_buildup_full,
            "spot_ltp": binfo.get("spot_ltp"),
            "fut_ltp": binfo.get("fut_ltp"),
            "spot_open": binfo.get("spot_open"),
            "prem_bid": item.get("prem_bid") if in_mkt else None,
            "prem_ask": item.get("prem_ask") if in_mkt else None,
            "prem_spread": item.get("prem_spread") if in_mkt else None,
            "prem_spread_pct": item.get("prem_spread_pct") if in_mkt else None,
            "prem_depth": item.get("prem_depth") if in_mkt else None,
            "prem_depth_buy_pct": item.get("prem_depth_buy_pct") if in_mkt else None,
            "prem_depth_sell_pct": item.get("prem_depth_sell_pct") if in_mkt else None,
            "expiry": item.get("expiry", ""),
            "is_opening": bool(item.get("is_opening")),
            "ltp": round(ltp, 2),
            "open_prem": round(open_p, 2),
            "gain_pct": gain_pct,
            "prem_vol": cur_vol,
            "prem_vol_lots": vol_lots,
            "lot_size": lot_size,
            "prem_avg_vol": avg_vol_val,
            "prem_prev_vol": prev_vol_val,
            "prem_rvol": prem_rvol,
            "prem_rvol_is_new": prem_rvol_is_new,
            "pdh": pdh,
            "pdl": pdl,
            "pivot": pivot,
            "bc": bc,
            "tc": tc,
            "piv_gap_pct": piv_gap_pct,
            "piv_abs_gap_pct": piv_abs_gap_pct,
            "tc_gap_pct": tc_gap_pct,
            "cur_oi": cur_oi,
            "prev_oi": prev_oi,
            "oi_delta": oi_delta,
            "oi_chg_pct": oi_chg_pct,
            "spot_base_oi_pct": spot_base_oi,
            "spot_curr_oi_pct": spot_curr_oi,
            "spot_oi_net_delta": spot_net_delta,
            "spot_oi_last_delta": spot_last_delta,
            "spot_oi_incr_steps": spot_incr_steps,
            "spot_oi_total_steps": spot_total_steps,
            "spot_oi_incr_freq_pct": spot_incr_freq,
            "spot_oi_rate_pct_min": spot_rate_min,
            "spot_oi_hist_preview": spot_hist_tip,
            "oi_samples": vel["oi_samples"],
            "oi_incr_steps": vel["oi_incr_steps"],
            "oi_total_steps": vel["oi_total_steps"],
            "oi_incr_freq_pct": vel["oi_incr_freq_pct"],
            "oi_incr_streak": vel["oi_incr_streak"],
            "oi_rate_pct_min": vel["oi_rate_pct_min"],
            "oi_rate_abs_min": vel["oi_rate_abs_min"],
            "oi_recent_delta": vel["oi_recent_delta"],
            "combo_score": combo_score,
            "_has_cpr": has_cpr_rank,
        })

    if auto_warm_cpr and missing_cpr_tokens and kite:
        start_prem_pivot_cpr_warm(kite=kite, min_price=min_p, max_price=max_p, gainers_only=gainers_only)

    # Sort modes
    if sort_mode == "gap":
        rows_out.sort(key=lambda r: (
            0 if r["_has_cpr"] else 1,
            r["piv_abs_gap_pct"] if r["piv_abs_gap_pct"] is not None else 1e9,
            -r["spot_oi_rate_pct_min"],
            -(r["spot_curr_oi_pct"] if r["spot_curr_oi_pct"] is not None else -1e9),
        ))
    elif sort_mode == "oi_rate":
        rows_out.sort(key=lambda r: (
            -r["spot_oi_rate_pct_min"],
            -r["spot_oi_incr_freq_pct"],
            -(r["spot_curr_oi_pct"] if r["spot_curr_oi_pct"] is not None else -1e9),
            r["piv_abs_gap_pct"] if r["piv_abs_gap_pct"] is not None else 1e9,
        ))
    elif sort_mode == "oi_chg":
        rows_out.sort(key=lambda r: (
            -(r["oi_chg_pct"] if r["oi_chg_pct"] is not None else -1e9),
            -(r["spot_curr_oi_pct"] if r["spot_curr_oi_pct"] is not None else -1e9),
            r["piv_abs_gap_pct"] if r["piv_abs_gap_pct"] is not None else 1e9,
        ))
    elif sort_mode == "spot_oi":
        rows_out.sort(key=lambda r: (
            -(r["spot_curr_oi_pct"] if r["spot_curr_oi_pct"] is not None else -1e9),
            -r["spot_oi_rate_pct_min"],
            r["piv_abs_gap_pct"] if r["piv_abs_gap_pct"] is not None else 1e9,
        ))
    elif sort_mode == "rvol":
        rows_out.sort(key=lambda r: (
            -(r["prem_rvol"] if r["prem_rvol"] is not None else (0.01 if r.get("prem_rvol_is_new") else -1e9)),
            -(r["prem_vol"] or 0),
            r["piv_abs_gap_pct"] if r["piv_abs_gap_pct"] is not None else 1e9,
        ))
    else:
        # 'combo': prioritizes CPR-synced contracts closest/above pivot + Spot OI & Rate + Prem Day OI%
        rows_out.sort(key=lambda r: (
            0 if r["_has_cpr"] else 1,
            -r["combo_score"],
            r["piv_abs_gap_pct"] if r["piv_abs_gap_pct"] is not None else 1e9,
            -(r["spot_curr_oi_pct"] if r["spot_curr_oi_pct"] is not None else -1e9),
        ))

    for r in rows_out:
        r.pop("_has_cpr", None)

    payload_out = {
        "contracts": rows_out,
        "count": len(rows_out),
        "band_count": len(band_items),
        "cpr_synced_count": len(band_items) - len(missing_cpr_tokens),
        "cpr_missing_count": len(missing_cpr_tokens),
        "cpr_warm": get_prem_pivot_cpr_status(),
        "session_date": session_date,
        "market_open": in_mkt,
        "source_mode": source_mode,
        "min_price": min_p,
        "max_price": max_p,
        "pivot_filter": pivot_filter,
        "near_pct": near_pct,
        "opt_type": opt_type,
        "sort_mode": sort_mode,
        "generated_ts": int(time.time()),
    }
    if source_mode != "initializing_live":
        with _lock:
            if len(_scan_resp_cache) > 12:
                _scan_resp_cache.clear()
            _scan_resp_cache[resp_key] = {"ts": time.time(), "payload": payload_out}
    return payload_out
