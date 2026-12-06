"""
vi_ml_engine.py — SQLite-Only Day-by-Day Self-Learning Verdict Booster
======================================================================
Reads exclusively from `vol_imbalance_history` in `tradesignal_cache.db`
(zero Kite connection required). Grades prior predictions against actual
next-day moves, retrains a shallow LightGBM classifier, and scores all
F&O stocks for tomorrow's actionable picks (ready by 3:15 PM IST).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

log = logging.getLogger("VIMLEngine")

FEATURE_COLS = [
    "chg_pct",
    "chg_pct_lag1",
    "ret_3d_sum",
    "rel_strength_nifty",
    "chg_zscore",
    "delta_ratio",
    "delta_ratio_lag1",
    "delta_ratio_3d_mean",
    "signed_rvol",
    "rvol",
    "rvol_lag1",
    "rvol_rel_mkt",
    "candle_body_pct",
    "upper_wick_pct",
    "lower_wick_pct",
    "candle_dir_code",
    "clv",
    "clv_3d_mean",
    "bar_range_pct",
    "bar_range_3d_ratio",
    "gap_ema9_pct",
    "gap_ema21_pct",
    "gap_vwap_pct",
    "vwap_chg",
    "ema9_slope_pct",
    "ema21_slope_pct",
    "ema_spread_pct",
    "ema_spread_chg",
    "rsi",
    "rsi_chg",
    "macd_hist",
    "macd_hist_chg",
    "adx",
    "mkt_breadth_chg",
    "mkt_breadth_delta",
]

MIN_FULL_SESSION_ROWS = 50
DAILY_TOP_K = 5
RECENCY_HALF_LIFE_DAYS = 45.0


def _compute_recency_weights(session_dates: pd.Series, half_life: float = RECENCY_HALF_LIFE_DAYS) -> np.ndarray:
    """Exponential sample weights favoring recent trading sessions."""
    ordered = sorted(session_dates.unique())
    age_map = {dt_val: (len(ordered) - 1 - idx) for idx, dt_val in enumerate(ordered)}
    return np.array([np.exp(-age_map[dt_val] / half_life) for dt_val in session_dates], dtype=float)


def _get_db_path() -> str:
    env_db = os.environ.get("DB_PATH")
    if env_db:
        return env_db
    return os.path.join(os.path.dirname(__file__), "tradesignal_cache.db")


def _ensure_ml_tables(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS vi_ml_predictions (
            session_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            close_price REAL,
            chg_pct REAL,
            rule_verdict TEXT,
            ml_signal TEXT,
            bull_prob REAL,
            bear_prob REAL,
            win_prob REAL,
            drivers_json TEXT,
            rvol REAL,
            delta_ratio REAL,
            gap_ema9_pct REAL,
            actual_next_chg_pct REAL,
            actual_next_date TEXT,
            is_win INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (session_date, symbol)
        );
        CREATE INDEX IF NOT EXISTS idx_viml_pred_date ON vi_ml_predictions(session_date);

        CREATE TABLE IF NOT EXISTS vi_ml_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            train_rows INTEGER,
            train_days INTEGER,
            wf_accuracy REAL,
            wf_bull_precision REAL,
            wf_bear_precision REAL,
            graded_total INTEGER,
            graded_wins INTEGER,
            graded_win_rate REAL,
            top_features_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)


def _encode_rule_dir(verdict: Any) -> float:
    v = str(verdict or "").upper()
    if "BULL" in v or "BUY" in v:
        return 1.0
    if "BEAR" in v or "SELL" in v:
        return -1.0
    return 0.0


def _encode_fut_bu(bu: Any) -> float:
    b = str(bu or "").lower()
    if "long build" in b:
        return 1.0
    if "short build" in b:
        return -1.0
    if "short cover" in b:
        return 0.5
    if "long unwind" in b:
        return -0.5
    return 0.0


def _encode_candle_dir(tag: Any) -> float:
    t = str(tag or "").lower()
    if "bull" in t or "hammer" in t or "piercing" in t or "🟢" in t:
        return 1.0
    if "bear" in t or "shooting" in t or "evening" in t or "dark cloud" in t or "🔻" in t:
        return -1.0
    return 0.0


def _encode_candle_type(ctype: Any) -> float:
    c = str(ctype or "").lower()
    if "continuation" in c:
        return 1.0
    if "reversal" in c:
        return -1.0
    return 0.0


def _encode_vwap_stance(stance: Any) -> float:
    s = str(stance or "").lower()
    if "bull" in s or "above" in s or "🟢" in s:
        return 1.0
    if "bear" in s or "below" in s or "🔴" in s:
        return -1.0
    return 0.0


def _load_daily_history(conn: sqlite3.Connection) -> pd.DataFrame:
    df = pd.read_sql_query(
        """
        SELECT session_date, symbol, open, high, low, close, chg_pct,
               vwap, vwap_stance, vwap_chg, ema9, ema21,
               candle_tag, candle_type, gap_ema9_pct, gap_vwap_pct, rvol, delta_ratio,
               rsi, macd, macd_hist, adx, actionable_verdict
        FROM vol_imbalance_history
        WHERE interval = 'day' AND session_date IS NOT NULL
        ORDER BY symbol ASC, session_date ASC
        """,
        conn,
    )
    if df.empty:
        return df

    num_cols = [
        "open", "high", "low", "close", "chg_pct", "vwap", "vwap_chg",
        "ema9", "ema21", "gap_ema9_pct", "gap_vwap_pct", "rvol", "delta_ratio",
        "rsi", "macd", "macd_hist", "adx",
    ]
    for c in num_cols:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    # Exclude tiny partial sessions (< 50 stocks) so shift(-1) labels align cleanly
    sess_counts = df.groupby("session_date")["symbol"].transform("count")
    if (sess_counts >= MIN_FULL_SESSION_ROWS).any():
        df = df[sess_counts >= MIN_FULL_SESSION_ROWS].copy()

    df["signed_rvol"] = df["rvol"].fillna(1.0) * np.sign(df["delta_ratio"].fillna(0.0))

    # Daily candle geometry & microstructure
    c_range = (df["high"] - df["low"]).replace(0, np.nan)
    close_safe = df["close"].replace(0, np.nan)
    df["candle_body_pct"] = ((df["close"] - df["open"]) / c_range).fillna(0.0).clip(-1.0, 1.0)
    upper_body = df[["open", "close"]].max(axis=1)
    lower_body = df[["open", "close"]].min(axis=1)
    df["upper_wick_pct"] = ((df["high"] - upper_body) / c_range).fillna(0.0).clip(0.0, 1.0)
    df["lower_wick_pct"] = ((lower_body - df["low"]) / c_range).fillna(0.0).clip(0.0, 1.0)
    df["candle_dir_code"] = df["candle_tag"].apply(_encode_candle_dir)
    df["bar_range_pct"] = ((df["high"] - df["low"]) / close_safe * 100.0).fillna(0.0)
    df["clv"] = (((df["close"] - df["low"]) - (df["high"] - df["close"])) / c_range).fillna(0.0).clip(-1.0, 1.0)

    # EMA9 / EMA21 alignment
    ema21_safe = df["ema21"].replace(0, np.nan)
    df["ema_spread_pct"] = (((df["ema9"] - df["ema21"]) / ema21_safe) * 100.0).fillna(0.0)
    df["gap_ema21_pct"] = (((df["close"] - df["ema21"]) / ema21_safe) * 100.0).fillna(0.0)

    # Relative strength vs Nifty & cross-sectional market regime per session_date
    nifty_df = df[df["symbol"] == "NIFTY"][["session_date", "chg_pct"]].drop_duplicates("session_date")
    nifty_df = nifty_df.rename(columns={"chg_pct": "_nifty_chg"})
    df = df.merge(nifty_df, on="session_date", how="left")
    df["rel_strength_nifty"] = df["chg_pct"] - df["_nifty_chg"].fillna(0.0)
    df.drop(columns=["_nifty_chg"], inplace=True)

    sess_stats = df.groupby("session_date").agg(
        mkt_breadth_chg=("chg_pct", lambda s: float((s > 0).mean())),
        mkt_breadth_delta=("delta_ratio", lambda s: float((s > 0).mean())),
        _mkt_avg_rvol=("rvol", "mean"),
        _mkt_avg_chg=("chg_pct", "mean"),
        _mkt_std_chg=("chg_pct", lambda s: float(s.std() or 1.0)),
    ).reset_index()
    df = df.merge(sess_stats, on="session_date", how="left")
    df["chg_zscore"] = ((df["chg_pct"] - df["_mkt_avg_chg"]) / df["_mkt_std_chg"].replace(0, 1.0)).fillna(0.0)
    df["rvol_rel_mkt"] = (df["rvol"] / df["_mkt_avg_rvol"].replace(0, 1.0)).fillna(1.0)
    df.drop(columns=["_mkt_avg_rvol", "_mkt_avg_chg", "_mkt_std_chg"], inplace=True)

    df.sort_values(["symbol", "session_date"], inplace=True)
    grp = df.groupby("symbol", sort=False)
    df["delta_ratio_lag1"] = grp["delta_ratio"].shift(1)
    df["rvol_lag1"] = grp["rvol"].shift(1)
    df["chg_pct_lag1"] = grp["chg_pct"].shift(1)
    df["delta_ratio_3d_mean"] = grp["delta_ratio"].transform(lambda s: s.rolling(3, min_periods=1).mean())
    df["ret_3d_sum"] = grp["chg_pct"].transform(lambda s: s.rolling(3, min_periods=1).sum())
    df["clv_3d_mean"] = grp["clv"].transform(lambda s: s.rolling(3, min_periods=1).mean())
    df["bar_range_3d_ratio"] = (
        df["bar_range_pct"] / grp["bar_range_pct"].transform(lambda s: s.rolling(5, min_periods=1).mean()).replace(0, np.nan)
    ).fillna(1.0)

    ema9_prev = grp["ema9"].shift(1).replace(0, np.nan)
    ema21_prev = grp["ema21"].shift(1).replace(0, np.nan)
    df["ema9_slope_pct"] = (((df["ema9"] - ema9_prev) / ema9_prev) * 100.0).fillna(0.0)
    df["ema21_slope_pct"] = (((df["ema21"] - ema21_prev) / ema21_prev) * 100.0).fillna(0.0)

    macd_hist_lag1 = grp["macd_hist"].shift(1)
    df["macd_hist_chg"] = (df["macd_hist"] - macd_hist_lag1).fillna(0.0)
    df["rsi_chg"] = (df["rsi"] - grp["rsi"].shift(1)).fillna(0.0)
    ema_spread_lag1 = grp["ema_spread_pct"].shift(1)
    df["ema_spread_chg"] = (df["ema_spread_pct"] - ema_spread_lag1).fillna(0.0)

    # Next-day outcome target (from actual t+1 full session of the same symbol)
    df["next_chg_pct"] = grp["chg_pct"].shift(-1)
    df["next_date"] = grp["session_date"].shift(-1)
    return df


def _grade_past_predictions(conn: sqlite3.Connection, df: pd.DataFrame) -> tuple[int, int, float]:
    """Grade ungraded rows in vi_ml_predictions using actual next-day chg_pct."""
    if df.empty:
        return 0, 0, 0.0

    actual_map = {
        (r.session_date, r.symbol): (
            float(r.next_chg_pct) if pd.notna(r.next_chg_pct) else None,
            r.next_date if pd.notna(r.next_date) else None,
        )
        for r in df[["session_date", "symbol", "next_chg_pct", "next_date"]].itertuples(index=False)
    }

    rows = conn.execute(
        "SELECT session_date, symbol, ml_signal FROM vi_ml_predictions WHERE actual_next_chg_pct IS NULL"
    ).fetchall()

    updates = []
    for sdate, sym, sig in rows:
        nxt_chg, nxt_date = actual_map.get((sdate, sym), (None, None))
        if nxt_chg is None:
            continue
        is_win = None
        sig_up = (sig or "").upper()
        if "BULL" in sig_up:
            is_win = 1 if nxt_chg >= 0.5 else 0
        elif "BEAR" in sig_up:
            is_win = 1 if nxt_chg <= -0.5 else 0
        updates.append((nxt_chg, nxt_date, is_win, sdate, sym))

    if updates:
        conn.executemany(
            """
            UPDATE vi_ml_predictions
            SET actual_next_chg_pct = ?, actual_next_date = ?, is_win = ?
            WHERE session_date = ? AND symbol = ?
            """,
            updates,
        )
        conn.commit()

    tot, wins = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(is_win), 0) FROM vi_ml_predictions WHERE is_win IS NOT NULL"
    ).fetchone()
    tot = int(tot or 0)
    wins = int(wins or 0)
    rate = round((wins / tot) * 100.0, 1) if tot > 0 else 0.0
    return tot, wins, rate


def _build_model():
    from lightgbm import LGBMClassifier
    return LGBMClassifier(
        objective="binary",
        max_depth=3,
        num_leaves=7,
        n_estimators=90,
        learning_rate=0.05,
        min_child_samples=30,
        subsample=0.8,
        colsample_bytree=0.8,
        reg_lambda=2.0,
        random_state=42,
        verbose=-1,
    )


def _rolling_side_cutoffs(
    conn: sqlite3.Connection,
    base_cut: float = 0.42,
    tight_cut: float = 0.55,
    window: int = 15,
    min_wr: float = 0.45,
) -> tuple[float, float]:
    """Tighten Bull/Bear probability floor when trailing graded win rate drops below min_wr."""
    cutoffs = {}
    for side in ("BULL", "BEAR"):
        rows = conn.execute(
            """
            SELECT is_win FROM vi_ml_predictions
            WHERE is_win IS NOT NULL AND UPPER(ml_signal) LIKE ?
            ORDER BY session_date DESC, created_at DESC
            LIMIT ?
            """,
            (f"%{side}%", window),
        ).fetchall()
        if len(rows) >= 5:
            wr = sum(int(r[0] or 0) for r in rows) / len(rows)
            cutoffs[side] = tight_cut if wr < min_wr else base_cut
        else:
            cutoffs[side] = base_cut
    return cutoffs["BULL"], cutoffs["BEAR"]


def _score_candidates(
    bull_probs: np.ndarray,
    bear_probs: np.ndarray,
    bull_cut: float = 0.42,
    bear_cut: float = 0.42,
    top_k: int = DAILY_TOP_K,
) -> list[tuple[str, float]]:
    """Assign HIGH-CONV/LEAN signals for top_k strongest Bull/Bear edges; others SKIP / CHOP."""
    picks: list[tuple[int, str, float]] = []
    out: list[tuple[str, float]] = []
    for idx in range(len(bull_probs)):
        bp = float(bull_probs[idx])
        sp = float(bear_probs[idx])
        margin = bp - sp
        sig = "SKIP / CHOP"
        win_p = round(max(bp, sp) * 100.0, 1)
        if bp >= bull_cut and margin >= 0.05:
            sig = "HIGH-CONV BULL" if bp >= 0.52 else "BULL LEAN"
            win_p = round(bp * 100.0, 1)
            picks.append((idx, sig, bp))
        elif sp >= bear_cut and -margin >= 0.05:
            sig = "HIGH-CONV BEAR" if sp >= 0.52 else "BEAR LEAN"
            win_p = round(sp * 100.0, 1)
            picks.append((idx, sig, sp))
        out.append((sig, win_p))

    if top_k > 0 and len(picks) > top_k:
        top_indices = {i for i, _, _ in sorted(picks, key=lambda x: x[2], reverse=True)[:top_k]}
        for idx, sig, _ in picks:
            if idx not in top_indices:
                bp = float(bull_probs[idx])
                sp = float(bear_probs[idx])
                out[idx] = ("SKIP / CHOP", round(max(bp, sp) * 100.0, 1))
    return out


def _watch_level_label(row: pd.Series, bp: float, sp: float) -> str:
    """Return conditional W-LVL entry trigger for selective non-extended setups, else SKIP / CHOP."""
    def _num(key: str) -> float:
        v = row.get(key)
        return 0.0 if v is None or pd.isna(v) else float(v)

    if abs(_num("chg_pct")) > 1.5:
        return "SKIP / CHOP"

    adx = _num("adx")
    ema_sp = _num("ema_spread_pct")
    low_wick = _num("lower_wick_pct")
    up_wick = _num("upper_wick_pct")
    body_abs = abs(_num("candle_body_pct"))
    cdir = _num("candle_dir_code")
    prev_chg = _num("chg_pct_lag1")
    rsi = _num("rsi")
    hi = _num("high")
    lo = _num("low")

    ml_bull_wait = adx >= 20.0 and bp >= 0.45 and (bp - sp) >= 0.05 and ema_sp >= 0.0
    ml_bear_wait = adx >= 20.0 and sp >= 0.45 and (sp - bp) >= 0.05 and ema_sp <= 0.0
    up_rev = adx >= 25.0 and ema_sp > 0.0 and prev_chg < 0.0 and rsi < 72.0 and ((low_wick >= 0.50 and body_abs <= 0.35) or cdir > 0.0)
    dn_rev = adx >= 25.0 and ema_sp < 0.0 and prev_chg > 0.0 and rsi > 28.0 and ((up_wick >= 0.50 and body_abs <= 0.35) or cdir < 0.0)

    if hi > 0 and (up_rev or ml_bull_wait):
        lvl = f"{hi:.2f}" if hi < 100 else f"{hi:.1f}"
        return f"W-LVL: ENTER > ₹{lvl}"

    if lo > 0 and (dn_rev or ml_bear_wait):
        lvl = f"{lo:.2f}" if lo < 100 else f"{lo:.1f}"
        return f"W-LVL: ENTER < ₹{lvl}"

    return "SKIP / CHOP"


def _format_drivers(row: pd.Series, top_feats: list[str]) -> list[str]:
    labels = {
        "rvol": lambda v: f"RVOL {v:.1f}x",
        "rvol_lag1": lambda v: f"PrevVol {v:.1f}x",
        "rvol_rel_mkt": lambda v: f"RelVol {v:.1f}x",
        "delta_ratio": lambda v: f"Delta {v*100:+.0f}%",
        "delta_ratio_lag1": lambda v: f"PrevDlt {v*100:+.0f}%",
        "delta_ratio_3d_mean": lambda v: f"Dlt3D {v*100:+.0f}%",
        "gap_ema9_pct": lambda v: f"GapE9 {v:+.1f}%",
        "gap_vwap_pct": lambda v: f"GapVW {v:+.1f}%",
        "rsi": lambda v: f"RSI {v:.0f}",
        "adx": lambda v: f"ADX {v:.0f}",
        "signed_rvol": lambda v: f"Flow {v:+.1f}x",
        "chg_pct": lambda v: f"Chg {v:+.1f}%",
        "chg_pct_lag1": lambda v: f"PrevChg {v:+.1f}%",
        "chg_zscore": lambda v: f"Z {v:+.1f}",
        "macd_hist": lambda v: f"MACDh {v:+.2f}",
        "rel_strength_nifty": lambda v: f"RelStr {v:+.1f}%",
        "ret_3d_sum": lambda v: f"3D {v:+.1f}%",
        "candle_body_pct": lambda v: f"Body {v*100:+.0f}%",
        "upper_wick_pct": lambda v: f"UpWick {v*100:.0f}%",
        "lower_wick_pct": lambda v: f"LowWick {v*100:.0f}%",
        "clv": lambda v: f"CLV {v:+.2f}",
        "clv_3d_mean": lambda v: f"CLV3D {v:+.2f}",
        "bar_range_pct": lambda v: f"Rng {v:.1f}%",
        "bar_range_3d_ratio": lambda v: f"RngX {v:.1f}x",
        "ema9_slope_pct": lambda v: f"EMA9slp {v:+.2f}%",
        "ema21_slope_pct": lambda v: f"EMA21slp {v:+.2f}%",
        "ema_spread_pct": lambda v: f"EMA9-21 {v:+.2f}%",
        "gap_ema21_pct": lambda v: f"GapE21 {v:+.1f}%",
        "macd_hist_chg": lambda v: f"MACDΔ {v:+.2f}",
        "rsi_chg": lambda v: f"RSIΔ {v:+.1f}",
        "ema_spread_chg": lambda v: f"EMAΔ {v:+.2f}%",
    }
    session_wide = {"mkt_breadth_chg", "mkt_breadth_delta"}
    out = []
    for f in [feat for feat in top_feats if feat not in session_wide]:
        val = row.get(f)
        if pd.isna(val):
            continue
        fmt = labels.get(f)
        out.append(fmt(float(val)) if fmt else f"{f} {float(val):.2f}")
        if len(out) >= 3:
            break
    return out


def run_ml_pipeline(target_date: str | None = None) -> dict[str, Any]:
    """Grade prior predictions, train LightGBM on SQLite history, and score latest session."""
    with sqlite3.connect(_get_db_path(), timeout=15.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        _ensure_ml_tables(conn)
        df = _load_daily_history(conn)
        if df.empty:
            return {"ok": False, "error": "No daily rows in vol_imbalance_history yet."}

        graded_total, graded_wins, graded_win_rate = _grade_past_predictions(conn, df)

        labeled = df[df["next_chg_pct"].notna()].copy()
        if len(labeled) < 100:
            return {"ok": False, "error": f"Need >= 100 labeled rows to train (found {len(labeled)})."}

        y_bull_all = (labeled["next_chg_pct"] >= 0.5).astype(int)
        y_bear_all = (labeled["next_chg_pct"] <= -0.5).astype(int)

        unique_dates = sorted(labeled["session_date"].unique())
        wf_acc = 0.0
        wf_bull_prec = 0.0
        wf_bear_prec = 0.0

        # Walk-forward validation on the most recent 2 labeled full sessions
        if len(unique_dates) >= 4:
            split_date = unique_dates[-2]
            tr_mask = labeled["session_date"] < split_date
            va_mask = labeled["session_date"] >= split_date
            tr_df = labeled[tr_mask]
            va_df = labeled[va_mask]
            if len(tr_df) >= 80 and len(va_df) >= 20:
                wf_bull = _build_model()
                wf_bear = _build_model()
                wf_weights = _compute_recency_weights(tr_df["session_date"])
                wf_bull.fit(tr_df[FEATURE_COLS], y_bull_all[tr_mask], sample_weight=wf_weights)
                wf_bear.fit(tr_df[FEATURE_COLS], y_bear_all[tr_mask], sample_weight=wf_weights)
                va_bp = wf_bull.predict_proba(va_df[FEATURE_COLS])[:, 1]
                va_sp = wf_bear.predict_proba(va_df[FEATURE_COLS])[:, 1]
                wf_hits, bull_hits, bear_hits = [], [], []
                for dt_val in sorted(va_df["session_date"].unique()):
                    d_idx = (va_df["session_date"] == dt_val).to_numpy()
                    scored = _score_candidates(va_bp[d_idx], va_sp[d_idx], top_k=DAILY_TOP_K)
                    nxts = va_df.loc[d_idx, "next_chg_pct"].to_numpy()
                    for (sig_v, _), nxt_v in zip(scored, nxts):
                        if "BULL" in sig_v:
                            hit = 1.0 if nxt_v >= 0.5 else 0.0
                            wf_hits.append(hit)
                            bull_hits.append(hit)
                        elif "BEAR" in sig_v:
                            hit = 1.0 if nxt_v <= -0.5 else 0.0
                            wf_hits.append(hit)
                            bear_hits.append(hit)
                if wf_hits:
                    wf_acc = round(float(np.mean(wf_hits) * 100.0), 1)
                bull_all_mask = (va_bp >= 0.42) & ((va_bp - va_sp) >= 0.05)
                bear_all_mask = (va_sp >= 0.42) & ((va_sp - va_bp) >= 0.05)
                if bull_hits:
                    wf_bull_prec = round(float(np.mean(bull_hits) * 100.0), 1)
                elif bull_all_mask.any():
                    wf_bull_prec = round(float((va_df.loc[bull_all_mask, "next_chg_pct"] >= 0.5).mean() * 100.0), 1)
                if bear_hits:
                    wf_bear_prec = round(float(np.mean(bear_hits) * 100.0), 1)
                elif bear_all_mask.any():
                    wf_bear_prec = round(float((va_df.loc[bear_all_mask, "next_chg_pct"] <= -0.5).mean() * 100.0), 1)

        # Full train on all clean full-session history up to today with 45-day recency decay
        bull_model = _build_model()
        bear_model = _build_model()
        full_weights = _compute_recency_weights(labeled["session_date"])
        bull_model.fit(labeled[FEATURE_COLS], y_bull_all, sample_weight=full_weights)
        bear_model.fit(labeled[FEATURE_COLS], y_bear_all, sample_weight=full_weights)

        comb_imp = bull_model.feature_importances_ + bear_model.feature_importances_
        importances = dict(zip(FEATURE_COLS, [int(x) for x in comb_imp]))
        top_feats = [k for k, _ in sorted(importances.items(), key=lambda kv: kv[1], reverse=True)][:6]

        score_date = target_date or str(df["session_date"].max())
        score_df = df[df["session_date"] == score_date].copy()
        if score_df.empty:
            return {"ok": False, "error": f"No Vol Imbalance rows found for {score_date}."}

        bull_probs = bull_model.predict_proba(score_df[FEATURE_COLS])[:, 1]
        bear_probs = bear_model.predict_proba(score_df[FEATURE_COLS])[:, 1]
        bull_cut, bear_cut = _rolling_side_cutoffs(conn)
        scored_picks = _score_candidates(bull_probs, bear_probs, bull_cut=bull_cut, bear_cut=bear_cut, top_k=DAILY_TOP_K)

        pred_rows = []
        for idx, (_, r) in enumerate(score_df.iterrows()):
            bp_raw = float(bull_probs[idx])
            sp_raw = float(bear_probs[idx])
            b_prob = round(bp_raw * 100.0, 1)
            s_prob = round(sp_raw * 100.0, 1)
            sig, win_p = scored_picks[idx]
            if sig == "SKIP / CHOP":
                sig = _watch_level_label(r, bp_raw, sp_raw)

            drivers = _format_drivers(r, top_feats)
            pred_rows.append((
                score_date,
                str(r["symbol"]),
                round(float(r["close"] or 0.0), 2),
                round(float(r["chg_pct"] or 0.0), 2),
                str(r.get("actionable_verdict") or ""),
                sig,
                b_prob,
                s_prob,
                win_p,
                json.dumps(drivers),
                round(float(r["rvol"] or 0.0), 2),
                round(float(r["delta_ratio"] or 0.0), 3),
                round(float(r["gap_ema9_pct"] or 0.0), 2),
            ))

        conn.executemany(
            """
            INSERT OR REPLACE INTO vi_ml_predictions (
                session_date, symbol, close_price, chg_pct, rule_verdict,
                ml_signal, bull_prob, bear_prob, win_prob, drivers_json,
                rvol, delta_ratio, gap_ema9_pct
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            pred_rows,
        )
        conn.execute(
            """
            INSERT INTO vi_ml_metrics (
                run_date, train_rows, train_days, wf_accuracy,
                wf_bull_precision, wf_bear_precision,
                graded_total, graded_wins, graded_win_rate, top_features_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                score_date, len(labeled), len(unique_dates), wf_acc,
                wf_bull_prec, wf_bear_prec,
                graded_total, graded_wins, graded_win_rate, json.dumps(top_feats),
            ),
        )
        conn.commit()

    return {
        "ok": True,
        "session_date": score_date,
        "scored_count": len(pred_rows),
        "train_rows": len(labeled),
        "train_days": len(unique_dates),
        "wf_accuracy": wf_acc,
        "wf_bull_precision": wf_bull_prec,
        "wf_bear_precision": wf_bear_prec,
        "graded_win_rate": graded_win_rate,
        "top_features": top_feats,
    }


def get_ml_dashboard_payload(session_date: str | None = None) -> dict[str, Any]:
    """Return latest 3:15 PM predictions, yesterday's graded scorecard, and model metrics."""
    with sqlite3.connect(_get_db_path(), timeout=10.0) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_ml_tables(conn)

        if not session_date:
            row = conn.execute("SELECT MAX(session_date) FROM vi_ml_predictions").fetchone()
            session_date = row[0] if row and row[0] else None

        preds = []
        if session_date:
            candle_rows = conn.execute(
                """
                SELECT symbol, open, high, low, close, candle_tag, candle_pattern
                FROM vol_imbalance_history
                WHERE interval = 'day' AND session_date = ?
                """,
                (session_date,),
            ).fetchall()
            candle_map = {str(cr["symbol"]): dict(cr) for cr in candle_rows}

            rows = conn.execute(
                """
                SELECT * FROM vi_ml_predictions
                WHERE session_date = ?
                ORDER BY win_prob DESC, rvol DESC
                """,
                (session_date,),
            ).fetchall()
            for r in rows:
                d = dict(r)
                d["drivers"] = json.loads(d.pop("drivers_json", "[]") or "[]")
                cm = candle_map.get(str(d.get("symbol") or ""), {})
                d["open"] = cm.get("open")
                d["high"] = cm.get("high")
                d["low"] = cm.get("low")
                d["close"] = cm.get("close") if cm.get("close") is not None else d.get("close_price")
                d["candle_tag"] = cm.get("candle_tag") or "—"
                d["candle_pattern"] = cm.get("candle_pattern") or d["candle_tag"]
                preds.append(d)

        # Yesterday's graded scorecard (most recent date with actual_next_chg_pct)
        scorecard_date_row = conn.execute(
            "SELECT MAX(session_date) FROM vi_ml_predictions WHERE is_win IS NOT NULL"
        ).fetchone()
        scorecard_date = scorecard_date_row[0] if scorecard_date_row and scorecard_date_row[0] else None
        scorecard = []
        if scorecard_date:
            s_rows = conn.execute(
                """
                SELECT symbol, ml_signal, win_prob, close_price, actual_next_chg_pct, actual_next_date, is_win
                FROM vi_ml_predictions
                WHERE session_date = ? AND is_win IS NOT NULL
                ORDER BY win_prob DESC
                LIMIT 30
                """,
                (scorecard_date,),
            ).fetchall()
            scorecard = [dict(r) for r in s_rows]

        metrics_row = conn.execute(
            "SELECT * FROM vi_ml_metrics ORDER BY id DESC LIMIT 1"
        ).fetchone()
        metrics = dict(metrics_row) if metrics_row else {}
        if "top_features_json" in metrics:
            metrics["top_features"] = json.loads(metrics.pop("top_features_json") or "[]")

        nifty_bias = {}
        if session_date:
            n_row = conn.execute(
                """
                SELECT chg_pct, delta_ratio, pe_oi_pct, ce_oi_pct, actionable_verdict
                FROM vol_imbalance_history
                WHERE interval = 'day' AND session_date = ? AND symbol = 'NIFTY'
                LIMIT 1
                """,
                (session_date,),
            ).fetchone()
            b_row = conn.execute(
                """
                SELECT AVG(CASE WHEN COALESCE(delta_ratio, 0) > 0 THEN 100.0 ELSE 0.0 END)
                FROM vol_imbalance_history
                WHERE interval = 'day' AND session_date = ? AND symbol != 'NIFTY'
                """,
                (session_date,),
            ).fetchone()
            breadth_pct = round(float(b_row[0]), 1) if b_row and b_row[0] is not None else None
            if n_row:
                n_chg = float(n_row["chg_pct"] or 0.0)
                n_delta = float(n_row["delta_ratio"] or 0.0)
                n_skew = float(n_row["pe_oi_pct"] or 0.0) - float(n_row["ce_oi_pct"] or 0.0)
                n_rule = _encode_rule_dir(n_row["actionable_verdict"])
                score = max(-1.0, min(1.0, 0.45 * n_delta + 0.35 * n_rule + 0.20 * max(-1.0, min(1.0, n_skew / 25.0))))
                label = "BULLISH" if score >= 0.20 else ("BEARISH" if score <= -0.20 else "NEUTRAL")
                nifty_bias = {
                    "label": label,
                    "score": round(score, 2),
                    "nifty_chg_pct": round(n_chg, 2),
                    "nifty_delta_pct": round(n_delta * 100.0, 1),
                    "breadth_pct": breadth_pct,
                }

    return {
        "session_date": session_date,
        "predictions": preds,
        "scorecard_date": scorecard_date,
        "scorecard": scorecard,
        "metrics": metrics,
        "nifty_bias": nifty_bias,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def backfill_daily_history_from_ohlcv(days: int = 100, warmup_days: int = 50) -> dict[str, Any]:
    """Backfill daily indicator rows into vol_imbalance_history from local SQLite ohlcv (zero Kite calls)."""
    import sys

    backend_dir = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(os.path.dirname(backend_dir))
    for p in (root_dir, backend_dir):
        if p not in sys.path:
            sys.path.insert(0, p)

    import candle_volume_imbalance as cvi
    from session_utils import NSE_HOLIDAYS

    def _sf(val, digits=4):
        try:
            f = float(val)
            return round(f, digits) if np.isfinite(f) else 0.0
        except Exception:
            return 0.0

    cfg = {
        "rvol_high": 1.5, "rvol_climax": 2.0, "delta_ratio": 0.40,
        "clv_trigger": 0.60, "cross_min_sep": 0.10, "overext_bull": 3.5, "overext_bear": -3.5,
    }
    db_path = _get_db_path()
    with sqlite3.connect(db_path, timeout=20.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        syms = conn.execute(
            """
            SELECT symbol, MAX(token), MAX(tradingsymbol), MAX(exchange), MAX(is_commodity)
            FROM vol_imbalance_history
            WHERE interval = 'day' AND token > 0
            GROUP BY symbol
            """
        ).fetchall()
        ohlcv_df = pd.read_sql_query(
            """
            SELECT instrument_token, date, open AS Open, high AS High,
                   low AS Low, close AS Close, volume AS Volume
            FROM ohlcv
            WHERE interval = 'day'
            ORDER BY instrument_token ASC, date ASC
            """,
            conn,
        )
        if ohlcv_df.empty or not syms:
            return {"ok": False, "error": "Missing ohlcv or symbol metadata."}

        ohlcv_df["date"] = pd.to_datetime(ohlcv_df["date"])
        by_tok = {tok: g.reset_index(drop=True) for tok, g in ohlcv_df.groupby("instrument_token")}

        before_cnt = int(conn.execute("SELECT COUNT(*) FROM vol_imbalance_history WHERE interval = 'day'").fetchone()[0])
        insert_rows = []
        symbols_done = 0
        for sym, tok, ts, exch, is_comm in syms:
            g = by_tok.get(tok)
            if g is None or len(g) < 40:
                continue
            g = g.iloc[-(days + warmup_days):].copy().reset_index(drop=True)
            ind = cvi.compute_indicators(g, bool(is_comm), g["date"].iloc[-1].date(), is_intraday=False)
            ind = cvi.detect_divergences(ind)
            ind = cvi.evaluate_signals(ind, cfg)
            ind["chg_pct"] = ind["Close"].pct_change() * 100.0
            tail = ind.iloc[-(days + 1):]
            symbols_done += 1
            for _, row in tail.iterrows():
                dt_obj = row["date"].date()
                if dt_obj.weekday() >= 5 or dt_obj in NSE_HOLIDAYS or pd.isna(row["chg_pct"]):
                    continue
                d_str = dt_obj.strftime("%Y-%m-%d")
                c_px = _sf(row["Close"], 2)
                insert_rows.append((
                    sym, "day", d_str, d_str, ts or sym, d_str,
                    _sf(row["Open"], 2), _sf(row["High"], 2), _sf(row["Low"], 2), c_px, c_px,
                    _sf(row["chg_pct"], 2), _sf(row["VWAP"], 2), str(row.get("VWAP_Stance", "")), _sf(row.get("VWAP_Chg", 0.0), 4),
                    _sf(row["EMA9"], 2), _sf(row["EMA21"], 2),
                    str(row.get("Candle_Tag", "—")), str(row.get("Candle_Pattern", "—")), str(row.get("Candle_Type", "—")),
                    _sf(row["Gap_EMA9_Pct"], 2), _sf(row["Gap_VWAP_Pct"], 2),
                    _sf(row["Volume"], 0), "", _sf(row.get("CumVol", 0.0), 0), "",
                    _sf(row["Delta"], 0), _sf(row["DeltaRatio"], 3), str(row.get("Volume_Control", "—")),
                    _sf(row["RVOL"], 2), str(row.get("Volume_Activity", "—")),
                    _sf(row["RSI"], 1), str(row.get("RSI_Status", "—")), "",
                    _sf(row["MACD"], 4), 0.0, _sf(row["MACD_Hist"], 4), str(row.get("MACD_Status", "—")), "",
                    _sf(row["ADX"], 1), str(row.get("Market_Regime", "—")), str(row.get("Divergence", "—")),
                    "", int(tok or 0), str(exch or ""), 1 if is_comm else 0,
                ))

        if insert_rows:
            conn.executemany(
                """
                INSERT OR IGNORE INTO vol_imbalance_history (
                    symbol, interval, bar_date_iso, session_date, tradingsymbol, time_label,
                    open, high, low, close, price, chg_pct, vwap, vwap_stance, vwap_chg,
                    ema9, ema21, candle_tag, candle_pattern, candle_type,
                    gap_ema9_pct, gap_vwap_pct, volume, vol_fmt, cum_vol, cum_vol_fmt,
                    delta, delta_ratio, vol_control, rvol, vol_activity,
                    rsi, rsi_status, rsi_meaning, macd, macd_signal, macd_hist, macd_status, macd_meaning,
                    adx, market_regime, divergence, actionable_verdict,
                    token, exchange, is_commodity
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                insert_rows,
            )
            conn.commit()
        after_cnt = int(conn.execute("SELECT COUNT(*) FROM vol_imbalance_history WHERE interval = 'day'").fetchone()[0])

    return {
        "ok": True,
        "symbols_processed": symbols_done,
        "rows_attempted": len(insert_rows),
        "rows_inserted": after_cnt - before_cnt,
        "total_day_rows": after_cnt,
    }
