#!/usr/bin/env python3
"""
Standalone (uncommitted) Excel exporter for Vol Imbalance Board + collapsible 60-day Daily candlestick charts.
Reads directly from app/backend/tradesignal_cache.db and writes an .xlsx with native Excel +/- row grouping.

Usage:
  /home/rajk/Documents/TradeSignal005/TestEnv/.venv/bin/python export_vol_imbalance_xlsx.py
  /home/rajk/Documents/TradeSignal005/TestEnv/.venv/bin/python export_vol_imbalance_xlsx.py --filter bull --limit 50
"""
import argparse
import io
import os
import sqlite3
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import xlsxwriter

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT_DIR, "app", "backend", "tradesignal_cache.db")
DEFAULT_OUT_DIR = os.path.join(os.path.expanduser("~"), "Documents", "TradeSignal005")


def _render_daily_candle_png(df_ohlcv: pd.DataFrame, symbol: str) -> io.BytesIO:
    """Render a compact 60-day Daily candlestick + EMA9/EMA21/VWAP/Volume chart to an in-memory PNG."""
    df = df_ohlcv.tail(60).reset_index(drop=True)
    closes = df["close"].astype(float)
    ema9 = closes.ewm(span=9, adjust=False).mean()
    ema21 = closes.ewm(span=21, adjust=False).mean()
    typ = (df["high"].astype(float) + df["low"].astype(float) + closes) / 3.0
    vol = df["volume"].astype(float)
    roll_vol = vol.rolling(20, min_periods=1).sum()
    vwap = (typ * vol).rolling(20, min_periods=1).sum() / roll_vol.replace(0, 1)

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(8.8, 3.1), gridspec_kw={"height_ratios": [3.5, 1]}, sharex=True
    )
    fig.patch.set_facecolor("#0f172a")
    for ax in (ax1, ax2):
        ax.set_facecolor("#0f172a")
        ax.tick_params(colors="#94a3b8", labelsize=7)
        for spine in ax.spines.values():
            spine.set_color("#334155")

    xs = range(len(df))
    for i, r in df.iterrows():
        o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
        clr = "#10b981" if c >= o else "#f43f5e"
        ax1.plot([i, i], [l, h], color=clr, linewidth=0.9)
        ax1.bar(i, max(abs(c - o), (h - l) * 0.03), bottom=min(o, c), width=0.58, color=clr, edgecolor=clr, linewidth=0.4)
        ax2.bar(i, float(r["volume"]), width=0.58, color=clr, alpha=0.55)

    ax1.plot(xs, ema9, color="#38bdf8", linewidth=1.1, label="EMA9")
    ax1.plot(xs, ema21, color="#f97316", linewidth=1.1, label="EMA21")
    ax1.plot(xs, vwap, color="#22c55e", linewidth=1.0, linestyle="--", label="20d VWAP")
    ax1.set_title(f"{symbol} · 1D (Last {len(df)} Sessions)", color="#e2e8f0", fontsize=9, fontweight="bold", loc="left")
    ax1.legend(loc="upper left", frameon=False, fontsize=7, labelcolor="#cbd5e1", ncol=3)
    ax1.grid(color="#1e293b", linewidth=0.5)
    ax2.grid(color="#1e293b", linewidth=0.5)

    step = max(1, len(df) // 8)
    ticks = list(range(0, len(df), step))
    labels = [str(df.loc[t, "date"])[:10] for t in ticks]
    ax2.set_xticks(ticks)
    ax2.set_xticklabels(labels, fontsize=7, color="#94a3b8")

    plt.tight_layout(pad=0.6)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=115, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


def export_excel(target_date: str = None, flt: str = "all", limit: int = 0, out_path: str = None):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    if not target_date:
        r = conn.execute("SELECT MAX(session_date) AS d FROM vol_imbalance_history WHERE interval = 'day'").fetchone()
        target_date = r["d"] if r and r["d"] else None
    if not target_date:
        raise RuntimeError("No data in vol_imbalance_history.")

    rows = conn.execute(
        "SELECT * FROM vol_imbalance_history WHERE interval = 'day' AND session_date = ? ORDER BY ABS(gap_ema9_pct) DESC",
        (target_date,),
    ).fetchall()

    filtered = []
    for r in rows:
        v = str(r["actionable_verdict"] or "")
        if flt == "bull" and not ("BULL" in v or "BUY" in v):
            continue
        if flt == "bear" and not ("BEAR" in v or "SELL" in v):
            continue
        filtered.append(r)
    if limit > 0:
        filtered = filtered[:limit]

    if not out_path:
        suffix = f"_{flt}" if flt != "all" else ""
        os.makedirs(DEFAULT_OUT_DIR, exist_ok=True)
        out_path = os.path.join(DEFAULT_OUT_DIR, f"vol_imbalance_export_{target_date}{suffix}.xlsx")

    wb = xlsxwriter.Workbook(out_path)
    ws = wb.add_worksheet("Vol Imbalance")
    ws_charts = wb.add_worksheet("Charts")

    hdr_fmt = wb.add_format({"bold": True, "bg_color": "#0f172a", "font_color": "#38bdf8", "border": 1, "align": "center"})
    sym_fmt = wb.add_format({"bold": True, "font_color": "#0284c7", "underline": 1, "border": 1})
    back_fmt = wb.add_format({"bold": True, "font_color": "#38bdf8", "bg_color": "#0f172a", "underline": 1, "border": 1, "align": "center"})
    chart_hdr_fmt = wb.add_format({"bold": True, "bg_color": "#0f172a", "font_color": "#e2e8f0", "border": 1})
    num_fmt = wb.add_format({"num_format": "#,##0.00", "border": 1, "align": "right"})
    pos_pct = wb.add_format({"num_format": "+0.00\"%\"", "font_color": "#15803d", "bold": True, "border": 1, "align": "center"})
    neg_pct = wb.add_format({"num_format": "0.00\"%\"", "font_color": "#b91c1c", "bold": True, "border": 1, "align": "center"})
    txt_fmt = wb.add_format({"border": 1})

    headers = ["Symbol", "Price", "% Change", "Candle", "Gap% (E9)", "Gap% (VW)", "Verdict"]
    for col, h in enumerate(headers):
        ws.write(0, col, h, hdr_fmt)
    ws.set_column(0, 0, 16)
    ws.set_column(1, 2, 12)
    ws.set_column(3, 3, 18)
    ws.set_column(4, 5, 12)
    ws.set_column(6, 6, 30)
    ws.freeze_panes(1, 0)

    ws_charts.set_column(0, 0, 22)
    ws_charts.set_column(1, 6, 16)

    row_idx = 1
    chart_row = 0
    for s in filtered:
        sym = s["symbol"]
        chg = float(s["chg_pct"] or 0.0)
        ws.write_url(row_idx, 0, f"internal:Charts!A{chart_row + 1}", sym_fmt, sym)
        ws.write_number(row_idx, 1, float(s["close"] or 0.0), num_fmt)
        ws.write_number(row_idx, 2, chg, pos_pct if chg >= 0 else neg_pct)
        ws.write(row_idx, 3, s["candle_pattern"] or "—", txt_fmt)
        ws.write_number(row_idx, 4, float(s["gap_ema9_pct"] or 0.0), pos_pct if (s["gap_ema9_pct"] or 0) >= 0 else neg_pct)
        ws.write_number(row_idx, 5, float(s["gap_vwap_pct"] or 0.0), pos_pct if (s["gap_vwap_pct"] or 0) >= 0 else neg_pct)
        ws.write(row_idx, 6, s["actionable_verdict"] or "—", txt_fmt)

        # Chart block on Sheet 2 ('Charts')
        ws_charts.write_url(chart_row, 0, f"internal:'Vol Imbalance'!A{row_idx + 1}", back_fmt, "← Back to Table")
        ws_charts.write(chart_row, 1, sym, chart_hdr_fmt)
        ws_charts.write(chart_row, 2, f"₹{float(s['close'] or 0.0):,.2f} ({chg:+.2f}%)", chart_hdr_fmt)
        ws_charts.write(chart_row, 3, s["actionable_verdict"] or "—", chart_hdr_fmt)

        tok = int(s["token"] or 0)
        ohlcv = pd.DataFrame()
        if tok > 0:
            ohlcv = pd.read_sql_query(
                "SELECT date, open, high, low, close, volume FROM ohlcv WHERE instrument_token = ? AND interval = 'day' AND substr(date,1,10) <= ? ORDER BY date ASC",
                conn, params=(tok, target_date),
            )
        if ohlcv.empty:
            ohlcv = pd.read_sql_query(
                """SELECT o.date, o.open, o.high, o.low, o.close, o.volume
                   FROM ohlcv o JOIN instruments i ON o.instrument_token = i.instrument_token
                   WHERE i.tradingsymbol = ? AND o.interval = 'day' AND substr(o.date,1,10) <= ?
                   ORDER BY o.date ASC""",
                conn, params=(sym, target_date),
            )

        if not ohlcv.empty:
            png_buf = _render_daily_candle_png(ohlcv, sym)
            ws_charts.insert_image(chart_row + 1, 0, f"{sym}.png", {
                "image_data": png_buf,
                "x_offset": 4,
                "y_offset": 4,
                "x_scale": 0.90,
                "y_scale": 0.90,
            })
        else:
            ws_charts.write(chart_row + 1, 0, f"No OHLCV candles found for {sym}", txt_fmt)

        row_idx += 1
        chart_row += 18

    wb.close()
    conn.close()
    return out_path, len(filtered), target_date


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=None, help="Session date YYYY-MM-DD (default: latest)")
    parser.add_argument("--filter", default="all", choices=["all", "bull", "bear"])
    parser.add_argument("--limit", type=int, default=0, help="Max rows (0 = all)")
    parser.add_argument("--out", default=None, help="Output .xlsx path")
    args = parser.parse_args()
    path, cnt, d = export_excel(args.date, args.filter, args.limit, args.out)
    print(f"Exported {cnt} stocks for {d} -> {path}")

