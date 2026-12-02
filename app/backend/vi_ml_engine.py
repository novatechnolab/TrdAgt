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
    "vwap_chg",
    "gap_ema9_pct",
    "gap_vwap_pct",
    "rvol",
    "delta_ratio",
    "rsi",
    "macd",
    "macd_hist",
    "adx",
    "oi_change_pct",
    "futures_oi_chg_pct",
    "ce_oi_pct",
    "pe_oi_pct",
    "signed_rvol",
    "oi_skew",
    "delta_ratio_lag1",
    "rvol_lag1",
    "chg_pct_lag1",
    "delta_ratio_3d_mean",
    "rule_dir",
    "fut_bu_code",
    "rel_strength_nifty",
    "dxcnt",
    "ret_3d_sum",
    "candle_body_pct",
    "upper_wick_pct",
    "lower_wick_pct",
    "candle_dir_code",
    "candle_type_code",
    "candle_body_lag1",
    "candle_dir_lag1",
    "candle_type_lag1",
    "ema9_slope_pct",
    "ema21_slope_pct",
    "ema_spread_pct",
    "gap_ema21_pct",
    "vwap_stance_code",
    "macd_hist_chg",
    "macd_cross_dir",
    "rsi_chg",
    "ema_spread_chg",
    "ema_cross_dir",
]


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
               rsi, macd, macd_hist, adx, actionable_verdict,
               oi_change_pct, futures_buildup, futures_oi_chg_pct,
               ce_oi_pct, pe_oi_pct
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
        "rsi", "macd", "macd_hist", "adx", "oi_change_pct",
        "futures_oi_chg_pct", "ce_oi_pct", "pe_oi_pct",
    ]
    for c in num_cols:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    df["signed_rvol"] = df["rvol"].fillna(1.0) * np.sign(df["delta_ratio"].fillna(0.0))
    df["oi_skew"] = df["pe_oi_pct"].fillna(0.0) - df["ce_oi_pct"].fillna(0.0)
    df["rule_dir"] = df["actionable_verdict"].apply(_encode_rule_dir)
    df["fut_bu_code"] = df["futures_buildup"].apply(_encode_fut_bu)
    df["vwap_stance_code"] = df["vwap_stance"].apply(_encode_vwap_stance)

    # Daily Candle geometry & pattern encoding
    c_range = (df["high"] - df["low"]).replace(0, np.nan)
    df["candle_body_pct"] = ((df["close"] - df["open"]) / c_range).fillna(0.0).clip(-1.0, 1.0)
    upper_body = df[["open", "close"]].max(axis=1)
    lower_body = df[["open", "close"]].min(axis=1)
    df["upper_wick_pct"] = ((df["high"] - upper_body) / c_range).fillna(0.0).clip(0.0, 1.0)
    df["lower_wick_pct"] = ((lower_body - df["low"]) / c_range).fillna(0.0).clip(0.0, 1.0)
    df["candle_dir_code"] = df["candle_tag"].apply(_encode_candle_dir)
    df["candle_type_code"] = df["candle_type"].apply(_encode_candle_type)

    # EMA9 / EMA21 alignment
    ema21_safe = df["ema21"].replace(0, np.nan)
    df["ema_spread_pct"] = (((df["ema9"] - df["ema21"]) / ema21_safe) * 100.0).fillna(0.0)
    df["gap_ema21_pct"] = (((df["close"] - df["ema21"]) / ema21_safe) * 100.0).fillna(0.0)

    # Relative strength vs Nifty per session_date (varies per stock & day, no date overfitting)
    nifty_df = df[df["symbol"] == "NIFTY"][["session_date", "chg_pct"]].drop_duplicates("session_date")
    nifty_df = nifty_df.rename(columns={"chg_pct": "_nifty_chg"})
    df = df.merge(nifty_df, on="session_date", how="left")
    df["rel_strength_nifty"] = df["chg_pct"] - df["_nifty_chg"].fillna(0.0)
    df.drop(columns=["_nifty_chg"], inplace=True)

    # Multi-day DXCNT streak from dxcnt_daily_cache (offline SQLite)
    dxcnt_map: dict[tuple[str, str], float] = {}
    try:
        for d_date, d_json in conn.execute("SELECT date, data_json FROM dxcnt_daily_cache").fetchall():
            if not d_date or not d_json:
                continue
            parsed = json.loads(d_json)
            for sym_k, val in parsed.items():
                dxcnt_map[(d_date, str(sym_k))] = float(val or 0.0)
    except Exception:
        pass
    df["dxcnt"] = [dxcnt_map.get((sd, sy), 0.0) for sd, sy in zip(df["session_date"], df["symbol"])]

    grp = df.groupby("symbol", sort=False)
    df["delta_ratio_lag1"] = grp["delta_ratio"].shift(1)
    df["rvol_lag1"] = grp["rvol"].shift(1)
    df["chg_pct_lag1"] = grp["chg_pct"].shift(1)
    df["delta_ratio_3d_mean"] = grp["delta_ratio"].transform(lambda s: s.rolling(3, min_periods=1).mean())
    df["ret_3d_sum"] = grp["chg_pct"].transform(lambda s: s.rolling(3, min_periods=1).sum())

    # Previous day's candle & EMA9/EMA21 day-over-day slopes
    df["candle_body_lag1"] = grp["candle_body_pct"].shift(1)
    df["candle_dir_lag1"] = grp["candle_dir_code"].shift(1)
    df["candle_type_lag1"] = grp["candle_type_code"].shift(1)
    ema9_prev = grp["ema9"].shift(1).replace(0, np.nan)
    ema21_prev = grp["ema21"].shift(1).replace(0, np.nan)
    df["ema9_slope_pct"] = (((df["ema9"] - ema9_prev) / ema9_prev) * 100.0).fillna(0.0)
    df["ema21_slope_pct"] = (((df["ema21"] - ema21_prev) / ema21_prev) * 100.0).fillna(0.0)

    # Momentum & Crossover transitions (MACD, RSI, EMA9/EMA21)
    macd_hist_lag1 = grp["macd_hist"].shift(1)
    df["macd_hist_chg"] = (df["macd_hist"] - macd_hist_lag1).fillna(0.0)
    df["macd_cross_dir"] = np.where(
        (df["macd_hist"] > 0) & (macd_hist_lag1 <= 0), 1.0,
        np.where((df["macd_hist"] < 0) & (macd_hist_lag1 >= 0), -1.0, 0.0),
    )
    df["rsi_chg"] = (df["rsi"] - grp["rsi"].shift(1)).fillna(0.0)
    ema_spread_lag1 = grp["ema_spread_pct"].shift(1)
    df["ema_spread_chg"] = (df["ema_spread_pct"] - ema_spread_lag1).fillna(0.0)
    df["ema_cross_dir"] = np.where(
        (df["ema_spread_pct"] > 0) & (ema_spread_lag1 <= 0), 1.0,
        np.where((df["ema_spread_pct"] < 0) & (ema_spread_lag1 >= 0), -1.0, 0.0),
    )

    # Next-day outcome target (from actual t+1 row of the same symbol)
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
        objective="multiclass",
        num_class=3,
        max_depth=3,
        num_leaves=7,
        n_estimators=80,
        learning_rate=0.06,
        min_child_samples=25,
        subsample=0.85,
        colsample_bytree=0.85,
        class_weight="balanced",
        random_state=42,
        verbose=-1,
    )


def _format_drivers(row: pd.Series, top_feats: list[str]) -> list[str]:
    labels = {
        "rvol": lambda v: f"RVOL {v:.1f}x",
        "delta_ratio": lambda v: f"Delta {v*100:+.0f}%",
        "gap_ema9_pct": lambda v: f"GapE9 {v:+.1f}%",
        "gap_vwap_pct": lambda v: f"GapVW {v:+.1f}%",
        "rsi": lambda v: f"RSI {v:.0f}",
        "adx": lambda v: f"ADX {v:.0f}",
        "signed_rvol": lambda v: f"Flow {v:+.1f}x",
        "oi_skew": lambda v: f"OI Skew {v:+.1f}%",
        "futures_oi_chg_pct": lambda v: f"FutOI {v:+.1f}%",
        "chg_pct": lambda v: f"Chg {v:+.1f}%",
        "macd_hist": lambda v: f"MACDh {v:+.2f}",
        "rel_strength_nifty": lambda v: f"RelStr {v:+.1f}%",
        "dxcnt": lambda v: f"DXCNT {v:+.0f}D",
        "ret_3d_sum": lambda v: f"3D {v:+.1f}%",
        "candle_body_pct": lambda v: f"Body {v*100:+.0f}%",
        "upper_wick_pct": lambda v: f"UpWick {v*100:.0f}%",
        "lower_wick_pct": lambda v: f"LowWick {v*100:.0f}%",
        "ema9_slope_pct": lambda v: f"EMA9slp {v:+.2f}%",
        "ema21_slope_pct": lambda v: f"EMA21slp {v:+.2f}%",
        "ema_spread_pct": lambda v: f"EMA9-21 {v:+.2f}%",
        "gap_ema21_pct": lambda v: f"GapE21 {v:+.1f}%",
        "macd_hist_chg": lambda v: f"MACDΔ {v:+.2f}",
        "rsi_chg": lambda v: f"RSIΔ {v:+.1f}",
        "ema_spread_chg": lambda v: f"EMAΔ {v:+.2f}%",
    }
    out = []
    for f in top_feats:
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

        # 3-class target: 0 = Bearish (<= -0.75%), 1 = Neutral, 2 = Bullish (>= +0.75%)
        labeled["target"] = np.where(
            labeled["next_chg_pct"] >= 0.75, 2,
            np.where(labeled["next_chg_pct"] <= -0.75, 0, 1)
        )

        unique_dates = sorted(labeled["session_date"].unique())
        wf_acc = 0.0
        wf_bull_prec = 0.0
        wf_bear_prec = 0.0

        # Walk-forward validation on the most recent 2 labeled dates
        if len(unique_dates) >= 4:
            split_date = unique_dates[-2]
            tr_df = labeled[labeled["session_date"] < split_date]
            va_df = labeled[labeled["session_date"] >= split_date]
            if len(tr_df) >= 80 and len(va_df) >= 20:
                wf_model = _build_model()
                wf_model.fit(tr_df[FEATURE_COLS], tr_df["target"])
                va_preds = wf_model.predict(va_df[FEATURE_COLS])
                wf_acc = round(float((va_preds == va_df["target"]).mean() * 100.0), 1)
                bull_mask = va_preds == 2
                bear_mask = va_preds == 0
                if bull_mask.any():
                    wf_bull_prec = round(float((va_df.loc[bull_mask, "next_chg_pct"] > 0).mean() * 100.0), 1)
                if bear_mask.any():
                    wf_bear_prec = round(float((va_df.loc[bear_mask, "next_chg_pct"] < 0).mean() * 100.0), 1)

        # Full train on all labeled history up to today
        model = _build_model()
        model.fit(labeled[FEATURE_COLS], labeled["target"])

        importances = dict(zip(FEATURE_COLS, [int(x) for x in model.feature_importances_]))
        top_feats = [k for k, _ in sorted(importances.items(), key=lambda kv: kv[1], reverse=True)][:6]

        score_date = target_date or str(df["session_date"].max())
        score_df = df[df["session_date"] == score_date].copy()
        if score_df.empty:
            return {"ok": False, "error": f"No Vol Imbalance rows found for {score_date}."}

        probs = model.predict_proba(score_df[FEATURE_COLS])
        # Classes are [0 (Bear), 1 (Neutral), 2 (Bull)]
        bear_probs = probs[:, 0] * 100.0
        bull_probs = probs[:, 2] * 100.0

        pred_rows = []
        for idx, (_, r) in enumerate(score_df.iterrows()):
            b_prob = round(float(bull_probs[idx]), 1)
            s_prob = round(float(bear_probs[idx]), 1)
            if b_prob >= s_prob and b_prob >= 55.0:
                sig = "HIGH-CONV BULL"
                win_p = b_prob
            elif b_prob >= s_prob and b_prob >= 42.0:
                sig = "BULL LEAN"
                win_p = b_prob
            elif s_prob > b_prob and s_prob >= 55.0:
                sig = "HIGH-CONV BEAR"
                win_p = s_prob
            elif s_prob > b_prob and s_prob >= 42.0:
                sig = "BEAR LEAN"
                win_p = s_prob
            else:
                sig = "SKIP / CHOP"
                win_p = round(float(max(b_prob, s_prob)), 1)

            # Trend & Flow Sanity Guardrail: prevent counter-trend oversold/overbought traps
            ema_spread = float(r.get("ema_spread_pct") or 0.0)
            ema9_slp = float(r.get("ema9_slope_pct") or 0.0)
            delta_r = float(r.get("delta_ratio") or 0.0)
            if sig in ("HIGH-CONV BULL", "BULL LEAN") and ema_spread < 0 and ema9_slp < 0 and delta_r < -0.25:
                sig = "SKIP / CHOP"
            elif sig in ("HIGH-CONV BEAR", "BEAR LEAN") and ema_spread > 0 and ema9_slp > 0 and delta_r > 0.25:
                sig = "SKIP / CHOP"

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
